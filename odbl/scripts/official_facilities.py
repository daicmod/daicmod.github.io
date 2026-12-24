#!/usr/bin/env python3
"""施設DBに、自治体の施設情報一覧（京都市オープンデータ 00003。opendata_kyoto_city.py の facilities.csv）の
開館時間・休館日を入れ、OSM に無い施設を足す（osm_sqlite.py から使う）。標準ライブラリのみ。

方針（2026-12-25 に決定）:
  - 一覧のカテゴリ（cate_id。番号だけで名前は無いので、施設名から読み取った。check_opendata.py --by）ごとに
    RULES で扱いを決める。一般の利用者が行き先にする施設だけを使い、学校・保育所・児童館・市営住宅・
    営業所・消防などは使わない。トイレ（137）は official_toilets.py、病院・急病診療所（118・119）は
    医療情報ネット（official_medical.py）が受け持つので使わない。
  - 施設DBの行と、RULES の細分類の行のうち MATCH_M 以内で名前の近いもの（業種の一般語・「京都市」を
    除いた名前の 2-gram の Dice 係数が DICE_OK 以上か、片方がもう片方に含まれる）を照合する。
    点数の高い組から一対一に決める。照合できた行は名前・座標・分類をそのままにし、開館時間を入れる
    （OSM の営業時間は使わない）。ただし公式データ（ATP・チェーン公式・医療情報ネット）の時間がある行はそのまま。
  - 照合できなかった施設は、RULES に足す分類があるものだけ公式データの行として足す（osm 列の型 3）。
    ただし SAME_NAME_M 以内に同じ名前の行が分類を問わずあれば足さない（京都アクアリーナが OSM では park など）。
  - 開館時間（optime）・休館日（holiday）は自由記述。「9:00〜17:00」「終日」「午前9時から午後5時まで」の
    ような 1 つの時間帯で、休館日が「なし」か曜日（と祝日・年末年始・日付）だけのときに opening_hours にする。
    曜日で時間が違う・第N週の休みがあるなどはそのまま文で残す（attrs の opening_hours:note。開館時間と
    休館日を「 / 休館日: 」でつなぐ）。休館日が空のとき（不明）は、「終日」のほかは opening_hours にしない。
  - attrs の source と opening_hours:source に kyoto_city_opendata を入れる（places_bin.py はこの出どころの
    営業時間をアプリに入れる。足した行は公共の施設のフラグも付く）。
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import unicodedata

import official_medical as med
import official_toilets

SOURCE_TAG = official_toilets.SOURCE_TAG   # kyoto_city_opendata
OFFICIAL_TYPE = "official"
MATCH_M = 250.0       # 施設の敷地は広い（運動公園・文化会館）。名前の近さも見るので広めでよい
SAME_NAME_M = 200.0   # 足す前に、分類を問わずこの距離以内に同じ名前の行があれば足さない（OSM で別の分類の施設）
DICE_OK = 0.5
NOTE_MAX = 160        # 補足文の長さの上限（アプリは 3 行まで出す）

# 列名（京都市の施設情報一覧の CSV の見出し）
COL = dict(id="ID番号（id)", name="公共施設の名称(name)", kana="よみがな（kana）", lat="緯度(lat)",
           lon="経度(lng)", cate="カテゴリ(cate_id)", url="ＨＰリンク(url)", tel="電話番号(tel)",
           hours="開館時間（利用時間）(optime)", holiday="休館日(holiday)", subject="運営主体(subject)")


def _add(cat: str, sub: str, when: str = "", unless: str = ""):
    """足すときの分類。when（正規表現）に名前が合うときだけ、unless に合うときは足さない。"""
    return (cat, sub, re.compile(when) if when else None, re.compile(unless) if unless else None)


_CENTRE = {"community_centre", "public_building", "townhall", "government", "arts_centre"}
# cate_id → (照合する施設DBの細分類, 足すときの分類の候補〔先に合ったもの〕。空なら足さない)
RULES: dict[str, tuple[set[str], list]] = {
    "125": ({"library"}, [_add("public", "library")]),                                # 図書館
    "131": ({"museum", "gallery", "theatre", "arts_centre", "community_centre", "castle", "attraction",
             "garden", "public_building"},                                           # 文化施設
            [_add("tourism", "museum", r"美術館|資料館|博物館|ミュージアム|ギャラリー"),
             _add("leisure", "theatre", r"ホール|シアター|音楽堂"),
             _add("leisure", "arts_centre", r"文化会館|文化センター|芸術センター|ふれあいセンター|交流会館")]),
    "132": ({"sports_centre", "swimming_pool", "stadium", "pitch", "fitness_centre"},  # スポーツ施設
            [_add("leisure", "swimming_pool", r"プール|アクアリーナ"),
             _add("leisure", "sports_centre", r"体育館|武道|スポーツ|トレーニング", r"公園$")]),
    "102": (_CENTRE, [_add("public", "community_centre")]),   # 市民活動センター
    "112": (_CENTRE, [_add("public", "community_centre")]),   # 青少年活動センター
    "126": (_CENTRE | {"museum"}, [_add("tourism", "museum", r"博物館"),
                                   _add("public", "community_centre")]),  # 生涯学習
    "111": (_CENTRE | {"museum"}, [_add("public", "community_centre", r"センター")]),  # 男女共同参画・人権
    "110": (_CENTRE, [_add("public", "community_centre")]),   # 国際交流会館
    "109": (_CENTRE, [_add("public", "community_centre")]),   # 福祉ボランティアセンター
    "133": (_CENTRE | {"museum"}, [_add("public", "community_centre", r"センター")]),  # 景観・まちづくり
    "101": ({"townhall", "government", "public_building", "community_centre"},     # 市役所・区役所・出張所
            [_add("public", "townhall", r"(?:市役所|区役所|支所|出張所)(?:（.*）)?$", r"土木|交通局")]),
    "107": ({"government", "townhall", "public_building"},                         # 証明書発行コーナー
            [_add("public", "government", r"証明書発行コーナー")]),
    "104": ({"information"}, [_add("tourism", "information", r"案内所$")]),        # 交通局の案内所だけ
    "108": ({"zoo"}, [_add("leisure", "zoo", r"^動物園$")]),                        # 動物園
    "135": ({"bicycle_parking"},                                                    # 市営の自転車駐車場
            [_add("transport", "bicycle_parking", r"自転車(?:等)?駐車場")]),
    # 照合だけ（OSM にある行に時間を入れる）
    "117": ({"community_centre", "social_facility"}, []),   # 老人福祉センター
    "128": ({"park", "garden", "hostel"}, []),               # 公園・野外活動施設・ユースホステル
    "129": ({"museum", "exhibition_centre", "marketplace"}, []),  # 勧業館・伝統産業ミュージアムなど
}
# 名前の比較で除く語（自治体名と施設の種類の一般語）
_DROP = re.compile(r"京都市立|京都市|市立|市営|京都|自転車等?駐車場|駐輪場|図書館|センター|会館|体育館|"
                   r"美術館|博物館|資料館|ミュージアム|museum|library|center|centre|hall")
_PAREN = re.compile(r"[（(][^）)]*[）)]")


# ============================================================
# 開館時間
# ============================================================

_DASH = re.compile(r"[〜～~\-－‐―]")
_ALWAYS = {"終日", "24時間", "24時間開放", "終日開放", "0:00-24:00", "00:00-24:00", "常時"}
# 時刻の後ろの補足（入館・受付は〜まで）は時間帯には入れない
_TAIL = re.compile(r"(?:[（(][^）)]*(?:入館|入場|受付|最終|まで)[^）)]*[）)]|※.*)$")
_RANGE = re.compile(r"^(\d{1,2}):(\d{2})-(翌)?(\d{1,2}):(\d{2})$")
_NONE_HOLIDAY = {"なし", "無し", "無", "無休", "年中無休", "休館日なし", "なし(年中無休)", "-"}
_DAY = "月火水木金土日"
# 休館日の文から曜日を除いたあとに、これだけが残っていれば曜日以外の休みは祝日・年末年始・日付だけ
_HOLIDAY_REST = re.compile(r"^(?:年末年始|祝日|祝|休日|国民の祝日|振替休日|及び|および|・|、|,|/|\d{1,2}/\d{1,2}|"
                           r"\d{1,2}月\d{1,2}日|-|と|の|は|曜日|曜|休館|休み|\s)*$")


def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\s+", "", _DASH.sub("-", s))


def _range(text: str) -> tuple[int, int] | None:
    """「9:00-17:00」「5:00-翌1:00」「午前9時から午後5時まで」→ (開始分, 終了分)。読めなければ None。"""
    t = _TAIL.sub("", text).strip()
    m = _RANGE.match(t)
    if m:
        a = int(m.group(1)) * 60 + int(m.group(2))
        b = int(m.group(4)) * 60 + int(m.group(5)) + (1440 if m.group(3) else 0)
        if b <= a and not m.group(3):
            b += 1440
        return (a, b) if a < 1440 and b - a <= 1440 and int(m.group(2)) < 60 and int(m.group(5)) < 60 else None
    oh = official_toilets.opening_hours_of(text)
    if oh and oh != "24/7":
        return med._span(*oh.split("-"))
    return None


def off_days(holiday: str) -> set[int] | None:
    """休館日の文 → 毎週休みの曜日（0 = 月）。曜日・祝日・年末年始・日付のほかを含む（第N週・不定期・
    ホームページを見て、など）・空なら None（毎週の休みが分からない）。"""
    t = _PAREN.sub("", _norm_text(holiday))
    if not t:
        return None
    if t in _NONE_HOLIDAY:
        return set()
    if re.search(r"第[0-9一二三四五]", t):
        return None
    days: set[int] = set()
    # 「月曜日」「火曜」と「土・日・祝」の並び
    for m in re.finditer(r"([月火水木金土日])曜", t):
        days.add(_DAY.index(m.group(1)))
    for m in re.finditer(r"(?<![0-9\u4e00-\u9fff])([月火水木金土日](?:・[月火水木金土日祝])+)", t):
        days |= {_DAY.index(c) for c in m.group(1) if c in _DAY}
    rest = re.sub(r"[月火水木金土日](?:曜日?)", "", t)
    rest = re.sub(r"(?<![0-9\u4e00-\u9fff])[月火水木金土日](?=・)|(?<=・)[月火水木金土日]", "", rest)
    if not _HOLIDAY_REST.match(rest):
        return None
    return days


def hours_of(optime: str, holiday: str) -> str:
    """開館時間・休館日（自由記述）→ opening_hours（places_bin.parse_hours が読む書式）。直せなければ ''。"""
    t = _norm_text(optime)
    if not t:
        return ""
    off = off_days(holiday)
    if t in _ALWAYS:
        return "24/7" if not off else med.osm_hours([[] if d in off else [(0, 1440)] for d in range(7)])
    span = _range(t)
    if span is None or off is None:
        return ""
    return med.osm_hours([[] if d in off else [span] for d in range(7)])


def note_of(optime: str, holiday: str) -> str:
    """補足文（元の文。開館時間と休館日）。中身の無い案内（「ホームページを御覧ください」だけ）は除く。"""
    def clean(s: str) -> str:
        s = re.sub(r"\s+", " ", (s or "").replace("\n", " ")).strip()
        return "" if s in ("-", "－") or (re.search(r"ホームページ|HP", s) and not re.search(r"\d", s)) else s
    o, h = clean(optime), clean(holiday)
    out = " / ".join(x for x in (o, f"休館日: {h}" if h else "") if x)
    return out if len(out) <= NOTE_MAX else out[:NOTE_MAX - 1] + "…"


# ============================================================
# 読み込み・照合
# ============================================================

def _key(dataset: str, fid: str) -> int:
    return int(hashlib.sha1(f"{dataset}:{fid}".encode("utf-8")).hexdigest()[:15], 16)


def _core(s: str) -> str:
    """比べる名前。括弧書きと一般語を除く。一般語を除くと 2 文字未満になる名前（「京都市体育館」）は、
    自治体名だけを除いたもの。"""
    n = med._norm(_PAREN.sub("", unicodedata.normalize("NFKC", s or "")))
    core = _DROP.sub("", n)
    return core if len(core) >= 2 else re.sub(r"^(?:京都市立|京都市|市立)", "", n)


def _names(s: str) -> list[str]:
    """名前と、その括弧書きの中身（「ハンナリーズアリーナ（京都市体育館）」→ 京都市体育館 も）。"""
    s = unicodedata.normalize("NFKC", s or "")
    return [s, *re.findall(r"\(([^)]+)\)", s)]


def load(path: str, bbox, dataset: str) -> tuple[list[dict], int]:
    """facilities.csv → RULES にあるカテゴリの施設。(施設, 範囲外・座標なしで除いた数)。"""
    lon0, lat0, lon1, lat1 = bbox
    out, skipped = [], 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if rows and any(c not in rows[0] for c in (COL["name"], COL["lat"], COL["cate"])):
        raise RuntimeError(f"{path}: 列が見つかりません（あるのは {list(rows[0])[:20]} …）")
    for row in rows:
        cate = (row.get(COL["cate"]) or "").strip()
        if cate not in RULES:
            continue
        name = unicodedata.normalize("NFKC", (row.get(COL["name"]) or "").strip()).replace("　", " ")
        try:
            lat, lon = float(row[COL["lat"]]), float(row[COL["lon"]])
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        if not name or not (lat0 <= lat <= lat1 and lon0 <= lon <= lon1):
            skipped += 1
            continue
        optime, holiday = row.get(COL["hours"], ""), row.get(COL["holiday"], "")
        url = (row.get(COL["url"]) or "").strip()
        tel = (row.get(COL["tel"]) or "").strip()
        out.append(dict(
            id=(row.get(COL["id"]) or name).strip(), dataset=dataset, cate=cate, name=name,
            kana=(row.get(COL["kana"]) or "").strip(), lat=lat, lon=lon,
            url=url if url.startswith("http") else "",
            tel=tel if re.fullmatch(r"[0-9\-()（）]+", tel) else "",
            hours=hours_of(optime, holiday), note=note_of(optime, holiday),
            operator=(row.get(COL["subject"]) or "").strip() or "京都市"))
    return out, skipped


def _score(rec: dict, fac: dict) -> float | None:
    d = med._dist_m(rec["lat"], rec["lon"], fac["lat"], fac["lon"])
    if d > MATCH_M:
        return None
    b = _core(fac["name"])
    best = 0.0
    for n in [x for raw in (rec["name_ja"], rec["name_en"], *(rec.get("name_alt") or "").split(";"))
              for x in _names(raw)]:
        a = _core(n)
        if not a or not b:
            continue
        sim = med._dice(a, b)
        if sim >= DICE_OK or (min(len(a), len(b)) >= 2 and (a in b or b in a)):
            best = max(best, 1 + sim)
    return best - d / 1000 if best else None


def _set_hours(rec: dict, fac: dict) -> bool:
    try:
        tags = json.loads(rec.get("tags_json") or "{}")
    except ValueError:
        tags = {}
    official = rec.get("osm_type") in ("atp", OFFICIAL_TYPE) or tags.get("opening_hours:source")
    if (official and rec.get("opening_hours")) or not (fac["hours"] or fac["note"]):
        return False
    rec["opening_hours"] = fac["hours"]
    if fac["hours"]:
        tags["opening_hours"] = fac["hours"]
    else:
        tags.pop("opening_hours", None)
    if fac["note"]:
        tags["opening_hours:note"] = fac["note"]
    else:
        tags.pop("opening_hours:note", None)
    tags["opening_hours:source"] = SOURCE_TAG
    if fac["url"] and not rec.get("website"):
        rec["website"] = fac["url"]
    rec["tags_json"] = json.dumps(tags, ensure_ascii=False, sort_keys=True)
    return True


def _add_class(fac: dict) -> tuple[str, str] | None:
    for cat, sub, when, unless in RULES[fac["cate"]][1]:
        if (when is None or when.search(fac["name"])) and not (unless and unless.search(fac["name"])):
            return cat, sub
    return None


def _record(fac: dict, cat: str, sub: str) -> dict:
    tags = {"source": SOURCE_TAG, "opening_hours:source": SOURCE_TAG, "operator": fac["operator"]}
    if fac["hours"]:
        tags["opening_hours"] = fac["hours"]
    if fac["note"]:
        tags["opening_hours:note"] = fac["note"]
    if fac["url"]:
        tags["website"] = fac["url"]
    return dict(
        osm_type=OFFICIAL_TYPE, osm_id=_key(fac["dataset"], fac["id"]),
        name_ja=fac["name"], name_en="", name_kana=fac["kana"], name_alt="", name_zh="",
        category=cat, subcategory=sub, lat=fac["lat"], lon=fac["lon"], brand="", operator=fac["operator"],
        opening_hours=fac["hours"], phone=fac["tel"], website=fac["url"],
        tags_json=json.dumps(tags, ensure_ascii=False, sort_keys=True), extent_m=0.0)


def merge(records: list[dict], facilities: list[dict]) -> tuple[list[dict], dict]:
    """照合できた行に開館時間を入れ、照合できなかった施設のうち足す分類のあるものを足す。"""
    cell = 0.003
    subs_all = set().union(*(s for s, _ in RULES.values()))
    grid: dict[tuple[int, int], list[dict]] = {}
    for r in records:
        if r["subcategory"] in subs_all:
            grid.setdefault((int(r["lat"] / cell), int(r["lon"] / cell)), []).append(r)
    pairs = []
    for j, f in enumerate(facilities):
        subs = RULES[f["cate"]][0]
        ci, cj = int(f["lat"] / cell), int(f["lon"] / cell)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for r in grid.get((ci + di, cj + dj), ()):
                    if r["subcategory"] in subs and (s := _score(r, f)) is not None:
                        pairs.append((s, id(r), j, r))
    used_r, used_f = set(), set()
    st = dict(total=len(facilities), matched=0, hours=0, kept_official=0, added=0, with_hours=0, with_note=0,
              skipped=0, examples=[])
    for s, rid, j, r in sorted(pairs, key=lambda x: -x[0]):
        if rid in used_r or j in used_f:
            continue
        used_r.add(rid)
        used_f.add(j)
        st["matched"] += 1
        if _set_hours(r, facilities[j]):
            st["hours"] += 1
        elif r.get("opening_hours"):
            st["kept_official"] += 1
    by_name: dict[str, list[dict]] = {}
    for r in records:
        for n in (r["name_ja"], *(r.get("name_alt") or "").split(";")):
            if n:
                by_name.setdefault(med._norm(n), []).append(r)
    added = []
    st["same_name"] = 0
    for j, f in enumerate(facilities):
        if j in used_f:
            continue
        cls = _add_class(f)
        if cls is None:
            st["skipped"] += 1
            continue
        if any(med._dist_m(r["lat"], r["lon"], f["lat"], f["lon"]) <= SAME_NAME_M
               for r in by_name.get(med._norm(f["name"]), ())):
            st["same_name"] += 1
            continue
        added.append(_record(f, *cls))
        st["added"] += 1
        if len(st["examples"]) < 10:
            st["examples"].append(f"{f['name']}[{cls[1]}]")
    for f in facilities:
        st["with_hours"] += bool(f["hours"])
        st["with_note"] += bool(f["note"])
    return records + added, st


if __name__ == "__main__":  # 開館時間・休館日の変換の確認
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import places_bin
    for opt, hol, want in [
        ("9:00〜17:00", "なし", "Mo-Su 09:00-17:00"),
        ("９：００〜１７：００", "月曜日（祝日の場合はその翌平日）、年末年始", "Tu-Su 09:00-17:00; Mo off"),
        ("9:00〜17:00（入館は16:30まで）", "日曜日、祝日、年末年始（12/29〜1/3）", "Mo-Sa 09:00-17:00; Su off"),
        ("10:00〜18:00※ただし、入場は17:30まで", "火曜日", "Mo,We-Su 10:00-18:00; Tu off"),
        ("5:00〜翌1:00", "なし", "Mo-Su 05:00-25:00"),
        ("終日", "", "24/7"),
        ("午前9時から午後5時まで", "12/29〜1/3", "Mo-Su 09:00-17:00"),
        ("9:00〜17:00", "土・日・祝日、年末年始", "Mo-Fr 09:00-17:00; Sa,Su off"),
        ("9:00〜17:00", "第3火曜日", ""),
        ("9:00〜17:00", "", ""),
        ("9:00〜17:00", "詳細はホームページを御覧ください。", ""),
        ("月〜土：10:00〜21:00日・祝：10:00〜18:00", "なし", ""),
        ("9:30〜19:00 (土日祝・12/28  9:30〜17:00)", "月曜日", ""),
    ]:
        got = hours_of(opt, hol)
        assert got == want, (opt, hol, got, want)
        if got:
            assert places_bin.parse_hours(got) is not None, got
    assert note_of("詳細はホームページを御覧ください。", "なし") == "休館日: なし"
    assert note_of("9:00〜17:00", "月曜日") == "9:00〜17:00 / 休館日: 月曜日"
    assert _core("京都市右京中央図書館") == _core("右京中央図書館")
    assert _core("京都市体育館") == "体育館" and "京都市体育館" in _names("ハンナリーズアリーナ（京都市体育館）")
    rec = dict(name_ja="ハンナリーズアリーナ（京都市体育館）", name_en="", lat=35.0, lon=135.7)
    assert _score(rec, dict(name="京都市体育館", lat=35.0, lon=135.7)) is not None
    print("OK: 開館時間・休館日の変換")
