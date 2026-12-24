#!/usr/bin/env python3
"""施設DBの薬局・病院・診療所・歯科診療所に、厚生労働省「医療情報ネット」オープンデータ（opendata_mhlw.py が
取得したもの）の営業時間・診療時間を入れる（osm_sqlite.py から使う）。標準ライブラリのみ。

方針（2026-12-24 に決定）:
  - 医療情報ネットの施設と施設DBの同じ種類の行を、名前の近さと距離で照合する（強の基準のみ。
    check_pharmacy_match.py と同じ考え方: MATCH_M 以内で、業種の一般語を除いた名前の 2-gram の
    Dice 係数が DICE_OK 以上か、片方の名前がもう片方に含まれる）。点数の高い組から一対一に決める。
  - 照合できた行は、名前・座標（OSM は建物の位置）をそのままにして、opening_hours を医療情報ネットの
    時間に置き換える（OSM の営業時間は使わない）。ただし公式データ（ATP・チェーン公式）の行で
    営業時間があるものはそのまま（ドラッグストアの売場の時間で、薬局の開店時間とは違うことがある）。
  - 照合できなかった施設は、公式データの行として足す（osm 列の型 3。名前は医療情報ネットの名称から
    法人の種類の前置きを除いたもの。診療所・病院は略称があれば略称）。同じ建物に別の診療所がある
    ことは多いので、名前の近くない近くの行とは照合しない（弱の照合はしない）。
  - 時間は曜日ごとの時間帯から作る（薬局は開店時間帯 1〜4、病院・診療所は全診療科の診療時間帯を
    合わせたもの。診療時間が無い行は外来受付時間）。毎週休みの曜日は off。営業する曜日なのに
    時間が無いときは、時間を作らない（不明な曜日を表せないため）。
  - 第N週の休み・祝日の休み・その他の休み（GW・お盆など）は、日本語の補足文（opening_hours:note）にする。
  - 歯科診療所（2026-12-25 に追加）は施設DBの dentist の行と照合する。OSM で clinic・doctors に
    なっている歯科（名前に「歯科」「デンタル」など）とも照合し、そのときは分類を dentist に直す。
    逆に、歯科でない診療所・病院は dentist の行とは照合しない。
  - attrs の opening_hours:source に mhlw を入れる（places_bin.py はこれと公式データの行の営業時間
    だけをアプリに入れる）。

列（オープンデータ定義書 https://www.mhlw.go.jp/content/11121000/001306376.xlsx。2026-12 時点）:
  薬局: ID / 名称 / フリガナ / 所在地座標（緯度・経度）/ 薬局のホームページアドレス /
        営業日（月〜日・祝）/ 定期閉店第N週（曜日）/ 祝日 / その他の閉店日（GW、お盆等）/
        <曜日>_開店時間帯<1-4>_開始時間・終了時間
  病院・診療所の施設票: ID / 正式名称 / 正式名称（フリガナ）/ 略称 / 所在地座標 /
        案内用ホームページアドレス / 毎週決まった曜日に休診（曜日）/
        決まった週に休診（定期週）第N週（曜日）/ 祝日に休診 / その他の休診日（GW、お盆等）
  病院・診療所の診療科・診療時間票: ID / 診療時間帯 / <曜日>_診療開始時間・診療終了時間 /
        <曜日>_外来受付開始時間・外来受付終了時間
  曜日・週の列は 1 = 開店（診療）・0 = 閉店（休診）。列名は全角・半角の違いを NFKC で吸収して引く。
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import unicodedata

MATCH_M = 150.0      # この距離以内で名前が近ければ同じ施設
DICE_OK = 0.5
OFFICIAL_TYPE = "official"   # 施設DBの osm_type（write_db で型コード 3 になる）
HOURS_SOURCE = "mhlw"        # attrs の opening_hours:source
NOTE_MAX = 80                # 「その他の休み」の文の長さの上限

DAYS = "月火水木金土日"
OSM_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]

# 医療情報ネットの種類 → (施設DBの細分類, 照合する施設DBの細分類)
KINDS = {
    "pharmacy": ("pharmacy", {"pharmacy"}),
    "clinic": ("clinic", {"clinic", "doctors", "hospital", "social_facility"}),
    "hospital": ("hospital", {"hospital", "clinic", "doctors", "social_facility"}),
    "dental": ("dentist", {"dentist", "clinic", "doctors"}),
}
# OSM で福祉施設（social_facility）の分類になっている診療所・病院は、名前に次の語があるときだけ照合する
# （「特別養護老人ホーム〇〇」と、その中の「特別養護老人ホーム〇〇診療所」を同じにしないため）
MEDICAL_WORD = re.compile(r"診療所|病院|医院|クリニック")
# 歯科の名前（OSM で clinic・doctors になっている歯科を見分ける）
DENTAL_WORD = re.compile(r"歯科|歯医者|デンタル|dental|矯正", re.I)
SAME_BRANCH_M = 60.0   # 支店名（「〜店」）が同じでこの距離以内なら同じ店（ドラッグストアの中の調剤薬局など）

_CORP_WORD = (r"(?:株式会社|有限会社|合同会社|合資会社|医療法人(?:社団|財団)?|社会医療法人(?:社団|財団)?|"
              r"一般社団法人|公益社団法人|一般財団法人|公益財団法人|社団法人|財団法人|社会福祉法人|"
              r"独立行政法人|地方独立行政法人|国立大学法人|学校法人|宗教法人|特定医療法人)")
# 法人（会社以外）の前置きと法人名（「医療法人社団洛和会」「社会福祉法人長生園」の「…会」まで）
_NONPROFIT = re.compile(r"^(?!株式会社|有限会社|合同会社|合資会社)" + _CORP_WORD + r"(?:\s*\S{1,12}?会(?=\S))?\s*")
_FACILITY_WORD = re.compile(r"薬局|薬店|ファーマシー|調剤|診療所|病院|医院|クリニック|歯科|眼科|内科|外科")
_DROP = re.compile(r"株式会社|有限会社|合同会社|\(株\)|\(有\)|医療法人|社団|財団|調剤薬局|保険薬局|薬局|"
                   r"薬店|ドラッグストア|ドラッグ|調剤|クリニック|診療所|医院|病院|pharmacy|clinic|hospital")


# ============================================================
# CSV の読み込み
# ============================================================

def _nk(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def read_csv(path: str) -> list[dict[str, str]]:
    """列名を NFKC にした dict の一覧（「第１週」と「第1週」を同じ列として引けるように）。"""
    with open(path, encoding="utf-8-sig", newline="") as f:
        r = csv.reader(f)
        head = [_nk(h) for h in next(r)]
        return [dict(zip(head, row)) for row in r]


def require(rows: list[dict], cols: list[str], path: str) -> None:
    if not rows:
        return
    missing = [c for c in cols if _nk(c) not in rows[0]]
    if missing:
        raise RuntimeError(f"{path}: 列が見つかりません: {missing}（あるのは {list(rows[0])[:30]} …）")


def _get(row: dict, col: str) -> str:
    return (row.get(_nk(col)) or "").strip()


# ============================================================
# 時間
# ============================================================

def _minutes(t: str) -> int | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", _nk(t))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 30 or mi > 59:
        return None
    return h * 60 + mi


def _span(start: str, end: str) -> tuple[int, int] | None:
    a, b = _minutes(start), _minutes(end)
    if a is None or b is None or a >= 1440 or a == b:
        return None
    if b < a:
        b += 1440  # 翌日にまたがる（終了 00:00 は 24:00）
    return (a, b) if b - a <= 1440 else None


def _union(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def osm_hours(week: list[list[tuple[int, int]] | None]) -> str:
    """月〜日の時間帯（[] は休み、None は不明）→ opening_hours（places_bin.parse_hours が読む書式）。
    不明な曜日がある・全曜日休みなら ''。"""
    if any(d is None for d in week) or not any(week):
        return ""
    vals = [",".join(f"{_hm(a)}-{_hm(b)}" for a, b in d) or "off" for d in week]
    groups: list[tuple[int, int, str]] = []
    for i, v in enumerate(vals):
        if groups and groups[-1][2] == v and groups[-1][1] == i - 1:
            groups[-1] = (groups[-1][0], i, v)
        else:
            groups.append((i, i, v))
    by_val: dict[str, list[str]] = {}
    for a, b, v in groups:
        d = OSM_DAYS[a] if a == b else (f"{OSM_DAYS[a]},{OSM_DAYS[b]}" if b == a + 1
                                         else f"{OSM_DAYS[a]}-{OSM_DAYS[b]}")
        by_val.setdefault(v, []).append(d)
    # 休み（off）は最後に書く（後の規則が前を上書きするので、どの順でも同じ意味）
    items = sorted(by_val.items(), key=lambda kv: kv[0] == "off")
    return "; ".join(f"{','.join(ds)} {v}" for v, ds in items)


def closed_note(weekly_open: list[bool], nth: dict[int, list[int]], holiday_closed: bool,
                other: str) -> str:
    """休みの補足文（日本語）。nth は 曜日番号 → 休みの週（1〜5）。"""
    parts = []
    for d in range(7):
        weeks = sorted(nth.get(d, []))
        if weekly_open[d] and weeks and len(weeks) < 5:
            parts.append(f"第{'・'.join(str(w) for w in weeks)}{DAYS[d]}曜休み")
    if holiday_closed:
        parts.append("祝日休み")
    other = re.sub(r"\s+", " ", (other or "").replace("（改行）", " ")).strip()
    if other:
        if len(other) > NOTE_MAX:
            other = other[:NOTE_MAX - 1] + "…"
        parts.append(f"その他の休み: {other}")
    return "。".join(parts)


# ============================================================
# 施設
# ============================================================

def clean_name(name: str) -> str:
    """法人の前置きを除く。
    - 空白で区切られた先頭の語が法人名（「医療法人社団 山田会 」「株式会社〇〇 」）なら、その語まで除く。
      ただし残りに施設の語（薬局・診療所など）が無ければ、法人の種類の語（「株式会社」）だけを除く
      （「有限会社ABC薬局 御所西」→「ABC薬局 御所西」。支店名だけにしない）。
    - 空白の無い会社以外の法人（「公益社団法人信和会川端診療所」）は、法人の種類と「…会」までを除く。
    - 「株式会社京都薬局」のように空白の無い会社名は店名なのでそのまま。"""
    name = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip()
    parts = name.split(" ")
    if len(parts) >= 2 and re.match(_CORP_WORD, parts[0]):
        k = 1
        # 「医療法人社団 山田会 山田内科」: 種類の語だけの語の次の法人名（…会）も除く
        if re.fullmatch(_CORP_WORD, parts[0]) and len(parts) >= 3 and parts[1].endswith("会"):
            k = 2
        rest = " ".join(parts[k:])
        if _FACILITY_WORD.search(rest):
            return rest
        return re.sub("^" + _CORP_WORD, "", name).strip() or name
    out = _NONPROFIT.sub("", name).strip()
    return out if out and _FACILITY_WORD.search(out) else name


def _key(kind: str, fid: str) -> int:
    return int(hashlib.sha1(f"mhlw:{kind}:{fid}".encode("utf-8")).hexdigest()[:15], 16)


def _flag0(row: dict, col: str) -> bool:
    """曜日・週の列が 0（閉店・休診）か。空は 0 とみなさない。"""
    return _get(row, col) == "0"


def load_pharmacies(path: str, bbox) -> list[dict]:
    rows = read_csv(path)
    require(rows, ["ID", "名称", "所在地座標（緯度）", "所在地座標（経度）"], path)
    out = []
    for row in rows:
        fac = _facility(row, "pharmacy", _get(row, "名称"), _get(row, "フリガナ"),
                        _get(row, "薬局のホームページアドレス"), bbox)
        if fac is None:
            continue
        week: list[list[tuple[int, int]] | None] = []
        weekly_open = []
        for d in DAYS:
            if _flag0(row, f"営業日（{d}）"):
                week.append([])
                weekly_open.append(False)
                continue
            weekly_open.append(True)
            spans = [s for k in range(1, 5)
                     if (s := _span(_get(row, f"{d}_開店時間帯{k}_開始時間"), _get(row, f"{d}_開店時間帯{k}_終了時間")))]
            week.append(_union(spans) or None)
        nth = {i: [w for w in range(1, 6) if _flag0(row, f"定期閉店第{w}週（{d}）")] for i, d in enumerate(DAYS)}
        holiday = _flag0(row, "営業日（祝）") or _flag0(row, "祝日")
        fac["hours"] = osm_hours(week)
        fac["note"] = closed_note(weekly_open, nth, holiday, _get(row, "その他の閉店日（GW、お盆等）"))
        out.append(fac)
    return out


def load_medical(facility_path: str, hours_path: str, kind: str, bbox) -> list[dict]:
    rows = read_csv(facility_path)
    require(rows, ["ID", "正式名称", "所在地座標（緯度）", "所在地座標（経度）"], facility_path)
    hours_rows = read_csv(hours_path) if hours_path and os.path.exists(hours_path) else []
    require(hours_rows, ["ID"], hours_path)
    spans_of: dict[str, list[list[tuple[int, int]]]] = {}
    for h in hours_rows:
        per = spans_of.setdefault(_get(h, "ID"), [[] for _ in range(7)])
        for i, d in enumerate(DAYS):
            s = (_span(_get(h, f"{d}_診療開始時間"), _get(h, f"{d}_診療終了時間"))
                 or _span(_get(h, f"{d}_外来受付開始時間"), _get(h, f"{d}_外来受付終了時間")))
            if s:
                per[i].append(s)
    out = []
    for row in rows:
        name = _get(row, "略称") or _get(row, "正式名称")
        kana = _get(row, "略称（フリガナ）") if _get(row, "略称") else _get(row, "正式名称（フリガナ）")
        fac = _facility(row, kind, name, kana, _get(row, "案内用ホームページアドレス"), bbox)
        if fac is None:
            continue
        per = spans_of.get(_get(row, "ID"))
        week: list[list[tuple[int, int]] | None] = []
        weekly_open = []
        for i, d in enumerate(DAYS):
            if _flag0(row, f"毎週決まった曜日に休診（{d}）"):
                week.append([])
                weekly_open.append(False)
                continue
            weekly_open.append(True)
            week.append(_union(per[i]) or None if per else None)
        nth = {i: [w for w in range(1, 6) if _flag0(row, f"決まった週に休診（定期週）第{w}週（{d}）")]
               for i, d in enumerate(DAYS)}
        fac["hours"] = osm_hours(week)
        fac["note"] = closed_note(weekly_open, nth, _flag0(row, "祝日に休診"),
                                  _get(row, "その他の休診日（GW、お盆等）"))
        out.append(fac)
    return out


def _facility(row: dict, kind: str, name: str, kana: str, url: str, bbox) -> dict | None:
    lon0, lat0, lon1, lat1 = bbox
    try:
        lat, lon = float(_get(row, "所在地座標（緯度）")), float(_get(row, "所在地座標（経度）"))
    except ValueError:
        return None
    name = clean_name(name)
    if not name or not (lat0 <= lat <= lat1 and lon0 <= lon <= lon1):
        return None
    return dict(id=_get(row, "ID"), kind=kind, name=name, kana=_nk(kana), url=url, lat=lat, lon=lon)


def load_all(mhlw_dir: str, bbox) -> list[dict]:
    """opendata_mhlw.py の出力フォルダ（data/master/opendata/mhlw/<時点>/）の薬局・病院・診療所・歯科診療所。"""
    out = []
    p = os.path.join(mhlw_dir, "pharmacy.csv")
    if os.path.exists(p):
        out += load_pharmacies(p, bbox)
    for kind in ("hospital", "clinic", "dental"):
        p = os.path.join(mhlw_dir, f"{kind}_facility.csv")
        if os.path.exists(p):
            out += load_medical(p, os.path.join(mhlw_dir, f"{kind}_hours.csv"), kind, bbox)
    return dedupe(out)


SAME_FAC_M = 50.0  # 医療情報ネットの中で、同じ名前でこの距離以内のものは同じ施設（二重の届出など）


def dedupe(facs: list[dict]) -> list[dict]:
    """同じ名前で SAME_FAC_M 以内の施設を 1 件にする（時間のあるほうを残す）。"""
    out: list[dict] = []
    by_name: dict[str, list[dict]] = {}
    for f in sorted(facs, key=lambda f: not f["hours"]):
        k = _norm(f["name"])
        if any(_dist_m(f["lat"], f["lon"], o["lat"], o["lon"]) <= SAME_FAC_M for o in by_name.get(k, ())):
            continue
        by_name.setdefault(k, []).append(f)
        out.append(f)
    return out


# ============================================================
# 照合と取り込み
# ============================================================

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.replace("ヶ", "ケ").replace("ヵ", "カ")  # 梅ヶ丘・梅ケ丘
    s = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)
    return re.sub(r"[\s\-_・ー()（）「」『』.,、。]", "", s)


def _core(s: str) -> str:
    return _DROP.sub("", _norm(s))


def _dice(a: str, b: str) -> float:
    x = {a[i:i + 2] for i in range(len(a) - 1)} if len(a) >= 2 else ({a} if a else set())
    y = {b[i:i + 2] for i in range(len(b) - 1)} if len(b) >= 2 else ({b} if b else set())
    return 2 * len(x & y) / (len(x) + len(y)) if x and y else 0.0


def _dist_m(la1, lo1, la2, lo2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _branch(s: str) -> str:
    """末尾の支店名（空白区切りの最後の語が「店」で終わるとき）。無ければ ''。"""
    parts = unicodedata.normalize("NFKC", s or "").split()
    return _norm(parts[-1]) if len(parts) >= 2 and parts[-1].endswith("店") else ""


def _score(rec: dict, fac: dict) -> float | None:
    d = _dist_m(rec["lat"], rec["lon"], fac["lat"], fac["lon"])
    if d > MATCH_M:
        return None
    if fac["kind"] == "dental" and rec["subcategory"] != "dentist" and not DENTAL_WORD.search(
            f"{rec['name_ja'] or ''} {rec['name_en'] or ''}"):
        return None  # 歯科は、歯科の名前の clinic・doctors の行とだけ
    if fac["kind"] != "dental" and DENTAL_WORD.search(rec["name_ja"] or "") and not DENTAL_WORD.search(fac["name"]):
        return None  # 「山田歯科クリニック」（OSM の clinic）と診療所の「山田クリニック」を同じにしない
    if rec["subcategory"] == "social_facility" and not (
            MEDICAL_WORD.search(rec["name_ja"] or "") and MEDICAL_WORD.search(fac["name"])):
        return None
    names = [rec["name_ja"], rec["name_en"], *[a for a in (rec.get("name_alt") or "").split(";") if a]]
    b = _core(fac["name"])
    best = 0.0
    for n in names:
        a = _core(n)
        if not a or not b:
            continue
        sim = _dice(a, b)
        if sim >= DICE_OK or a in b or b in a:
            best = max(best, 1 + sim)
    if best:
        return best - d / 1000
    if d <= SAME_BRANCH_M and (br := _branch(fac["name"])) and br == _branch(rec["name_ja"]):
        # 名前は違うが支店名が同じ（ほんべ薬局 長岡京駅前店 ⇔ ココカラファイン 長岡京駅前店）。
        # 名前の近い組（1 以上）より低い点数にして、名前の近い組を先に決める
        return 0.5 - d / 1000
    return None


def _record(fac: dict) -> dict:
    sub = KINDS[fac["kind"]][0]
    tags = {"healthcare": sub, "opening_hours:source": HOURS_SOURCE}
    if fac["kind"] in ("pharmacy", "dental"):
        tags["amenity"] = sub
    if fac["hours"]:
        tags["opening_hours"] = fac["hours"]
    if fac["note"]:
        tags["opening_hours:note"] = fac["note"]
    if fac["url"]:
        tags["website"] = fac["url"]
    return dict(
        osm_type=OFFICIAL_TYPE, osm_id=_key(fac["kind"], fac["id"]),
        name_ja=fac["name"], name_en="", name_kana=fac["kana"], name_alt="", name_zh="",
        category="medical", subcategory=KINDS[fac["kind"]][0],
        lat=fac["lat"], lon=fac["lon"], brand="", operator="",
        opening_hours=fac["hours"], phone="", website=fac["url"],
        tags_json=json.dumps(tags, ensure_ascii=False, sort_keys=True),
        extent_m=0.0,
    )


def _set_hours(rec: dict, fac: dict) -> bool:
    """照合できた行に医療情報ネットの時間を入れる。入れたら True。"""
    official = rec.get("osm_type") in ("atp", OFFICIAL_TYPE)
    if official and rec.get("opening_hours"):
        return False  # 公式データ（チェーン公式）の営業時間を優先する
    if not fac["hours"] and not fac["note"]:
        return False
    try:
        tags = json.loads(rec.get("tags_json") or "{}")
    except ValueError:
        tags = {}
    rec["opening_hours"] = fac["hours"]
    tags["opening_hours"] = fac["hours"]
    if not fac["hours"]:
        tags.pop("opening_hours", None)
    if fac["note"]:
        tags["opening_hours:note"] = fac["note"]
    else:
        tags.pop("opening_hours:note", None)
    tags["opening_hours:source"] = HOURS_SOURCE
    if fac["url"] and not rec.get("website"):
        rec["website"] = fac["url"]
    rec["tags_json"] = json.dumps(tags, ensure_ascii=False, sort_keys=True)
    return True


def merge(records: list[dict], facilities: list[dict]) -> tuple[list[dict], dict]:
    """照合できた行に時間を入れ、照合できなかった施設を足す。"""
    cell = 0.002
    grid: dict[tuple[int, int], list[dict]] = {}
    subs_all = set().union(*(s for _, s in KINDS.values()))
    for r in records:
        if r["category"] == "medical" and r["subcategory"] in subs_all:
            grid.setdefault((int(r["lat"] / cell), int(r["lon"] / cell)), []).append(r)
    pairs = []
    for j, f in enumerate(facilities):
        subs = KINDS[f["kind"]][1]
        ci, cj = int(f["lat"] / cell), int(f["lon"] / cell)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for r in grid.get((ci + di, cj + dj), ()):
                    if r["subcategory"] in subs and (s := _score(r, f)) is not None:
                        # 同じ種類（薬局↔薬局、病院↔病院）を優先する
                        pairs.append((s + (0.5 if r["subcategory"] == KINDS[f["kind"]][0] else 0), id(r), j, r))
    used_r, used_f = set(), set()
    st = {k: dict(total=0, matched=0, hours=0, kept_official=0, added=0, recategorized=0) for k in KINDS}
    for f in facilities:
        st[f["kind"]]["total"] += 1
    for s, rid, j, r in sorted(pairs, key=lambda x: -x[0]):
        if rid in used_r or j in used_f:
            continue
        used_r.add(rid)
        used_f.add(j)
        f = facilities[j]
        st[f["kind"]]["matched"] += 1
        if r["subcategory"] == "social_facility" or (
                f["kind"] == "dental" and r["subcategory"] != "dentist"):
            # 医療情報ネットに診療所・病院・歯科診療所として載っているので、その分類にする
            r["subcategory"] = KINDS[f["kind"]][0]
            st[f["kind"]]["recategorized"] += 1
        if _set_hours(r, f):
            st[f["kind"]]["hours"] += 1
        elif r.get("osm_type") in ("atp", OFFICIAL_TYPE) and r.get("opening_hours"):
            st[f["kind"]]["kept_official"] += 1
    matched_to = {rid: facilities[j]["name"] for _, rid, j, _ in pairs if rid in used_r and j in used_f}
    added = []
    near_same = []
    for j, f in enumerate(facilities):
        if j not in used_f:
            added.append(_record(f))
            st[f["kind"]]["added"] += 1
            # 確認用: 足した施設の近くに同じ名前の行がある（照合が一対一で別の施設に取られたなど）
            ci, cj = int(f["lat"] / cell), int(f["lon"] / cell)
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    for r in grid.get((ci + di, cj + dj), ()):
                        if _norm(r["name_ja"]) == _norm(f["name"]) and \
                                _dist_m(r["lat"], r["lon"], f["lat"], f["lon"]) <= SAME_FAC_M:
                            near_same.append((f["name"], f["id"], r["subcategory"],
                                              matched_to.get(id(r), "（照合なし）")))
    st["_near_same"] = near_same
    st["_unmatched_osm"] = unmatched_osm(records, used_r, facilities)
    return records + added, st


# 照合できなかった OSM の医療施設の分け方（試算用。2026-12-25 時点では消さずに一覧を出すだけ）
# 名前が医療機関・薬局のものは、医療情報ネット（全国の届出）に無い = 閉業・重複の疑いとして「消す候補」
_MEDICAL_NAME = re.compile(r"医院|クリニック|診療所|歯科|病院|薬局|調剤|ファーマシー|pharmacy|clinic|hospital|dental|"
                           r"内科|外科|眼科|皮膚科|皮フ科|耳鼻|小児科|婦人科|産科|整形|泌尿器|精神科|心療内科|"
                           r"循環器|消化器|胃腸科|肛門|形成|美容外科", re.I)
# 医療情報ネットに載らない種類（残す）。理由の名前つき
_KEEP_NAME = [
    ("ドラッグストア", re.compile(r"ドラッグ|drug|薬店|くすり|クスリ|コスメ|化粧品", re.I)),
    ("施術所", re.compile(r"整骨|接骨|鍼|灸|はり|整体|マッサージ|カイロ|治療院|療術|リラク|あんま")),
    ("介護・福祉", re.compile(r"介護|老人|デイ|ケアセンター|ケアハウス|グループホーム|福祉|障害|特養|リハビリ(?!テーション科)")),
    ("保健・検査", re.compile(r"保健所|保健センター|保健福祉|検査|健診|検診|人間ドック|献血|血液センター|衛生")),
    ("歯科技工", re.compile(r"技工")),
    ("動物", re.compile(r"動物|ペット|アニマル|獣医")),
]
_DRUG_BRANDS = {"ドラッグユタカ", "ココカラファイン", "ダックス", "キリン堂", "サンドラッグ", "マツモトキヨシ", "スギ薬局",
                "ジャパン", "クスリのアオキ", "ウエルシア薬局", "ツルハドラッグ", "コクミン", "ダイコクドラッグ",
                "ケアーズドラッグ", "コスモス", "ライフォート", "セガミ", "ドラッグセイムス", "オーエスドラッグ"}


def unmatched_osm(records: list[dict], used_ids: set[int], facilities: list[dict]) -> list[dict]:
    """医療情報ネットと照合できなかった OSM の医療施設（KINDS の細分類）を「消す候補」と「残す」に分ける。
    返す行: {decision: drop / keep, reason, sub, name, osm, nearest（同じ種類の医療情報ネットの最寄り）, dist_m}"""
    subs_all = set().union(*(sb for _, sb in KINDS.values()))
    cell = 0.003
    fgrid: dict[tuple[int, int], list[dict]] = {}
    for f in facilities:
        fgrid.setdefault((int(f["lat"] / cell), int(f["lon"] / cell)), []).append(f)
    out = []
    for r in records:
        if r["category"] != "medical" or r["subcategory"] not in subs_all or id(r) in used_ids \
                or r.get("osm_type") not in ("node", "way", "relation"):
            continue
        name = r.get("name_ja") or r.get("name_en") or ""
        text = f"{name} {r.get('name_en') or ''}"
        reason = next((k for k, rx in _KEEP_NAME if rx.search(text)), "")
        if not reason and (r.get("brand") or "") in _DRUG_BRANDS:
            reason = "ドラッグストア"
        if not reason and r["subcategory"] == "social_facility" and not MEDICAL_WORD.search(name):
            reason = "介護・福祉"
        if not reason and not _MEDICAL_NAME.search(text):
            reason = "名前が医療機関でない・無い"
        best = (None, 1e9)
        ci, cj = int(r["lat"] / cell), int(r["lon"] / cell)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for f in fgrid.get((ci + di, cj + dj), ()):
                    if r["subcategory"] in KINDS[f["kind"]][1]:
                        d = _dist_m(r["lat"], r["lon"], f["lat"], f["lon"])
                        if d < best[1]:
                            best = (f, d)
        code = {"node": "node", "way": "way", "relation": "relation"}[r["osm_type"]]
        out.append(dict(decision="keep" if reason else "drop", reason=reason, sub=r["subcategory"], name=name,
                        url=f"https://www.openstreetmap.org/{code}/{r['osm_id']}",
                        nearest=best[0]["name"] if best[0] else "", dist_m=round(best[1]) if best[0] else None))
    return out


def latest_dir() -> str | None:
    import opendata_http
    return opendata_http.latest_dir(os.path.join(opendata_http.DEFAULT_ROOT, "mhlw"))


if __name__ == "__main__":  # 自己テスト
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import places_bin
    cases = [
        ([[(540, 1080)]] * 5 + [[(540, 780)]] + [[]], "Mo-Fr 09:00-18:00; Sa 09:00-13:00; Su off"),
        ([[(540, 720), (960, 1140)]] * 3 + [[]] + [[(540, 720), (960, 1140)]] * 2 + [[]],
         "Mo-We,Fr,Sa 09:00-12:00,16:00-19:00; Th,Su off"),
        ([[(0, 1440)]] * 7, "Mo-Su 00:00-24:00"),
        ([[(540, 1080)]] * 6 + [None], ""),
        ([[]] * 7, ""),
    ]
    for week, want in cases:
        got = osm_hours(week)
        assert got == want, (got, want)
        if got:
            parsed = places_bin.parse_hours(got)
            assert parsed == [d for d in week], (got, parsed)
    assert _span("9:00", "18:00") == (540, 1080)
    assert _span("18:00", "00:00") == (1080, 1440)
    assert _union([(540, 720), (600, 780), (900, 960)]) == [(540, 780), (900, 960)]
    assert closed_note([True] * 6 + [False], {5: [2, 4]}, True, "年末年始（改行）お盆") == \
        "第2・4土曜休み。祝日休み。その他の休み: 年末年始 お盆"
    for src, want in [
        ("医療法人社団 山田会　山田内科クリニック", "山田内科クリニック"),
        ("医療法人社団山田会 山田内科", "山田内科"),
        ("株式会社 京都薬局", "京都薬局"),
        ("株式会社京都薬局", "株式会社京都薬局"),
        ("有限会社ABC薬局 御所西", "ABC薬局 御所西"),
        ("公益社団法人信和会川端診療所", "川端診療所"),
        ("社団法人京都保健会九条診療所", "九条診療所"),
        ("社会福祉法人長生園診療所", "長生園診療所"),
        ("一般社団法人視力愛護協会富井眼科診療所", "富井眼科診療所"),
        ("医療法人財団康生会武田病院", "武田病院"),
        ("梅ヶ丘薬局", "梅ヶ丘薬局"),
    ]:
        assert clean_name(src) == want, (src, clean_name(src), want)
    assert _core("梅ヶ丘薬局") == _core("梅ケ丘薬局")
    print("OK: 時間・補足文・名前の変換")
