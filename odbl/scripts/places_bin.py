#!/usr/bin/env python3
"""施設DB（SQLite。osm_sqlite.py が作るマスター）→ アプリ同梱用の施設バイナリ（KPL1）。

    python scripts/places_bin.py                     # 都市の設定のマスター → assets（既定）
    python scripts/places_bin.py <in.db> <out.bin>
    python scripts/places_bin.py --selftest          # 検索キーの正規化が Dart と同じかを確かめる

osm_sqlite.py は DB を書いたあとこれを呼ぶので、普段は単体で実行しなくてよい。

アプリ（lib/engine/place_db.dart）が読むものだけを、読み込み時に加工しないで済む形で持つ。
- 列はアプリが使う 名前（日本語・英語・読み・別名）・分類・座標・id と、付近タブに出す補足情報
  （X* セクション。飲食店のジャンル・トイレの設備・公式データの営業時間）だけ。電話・URL・
  ブランド・元タグ・osm などはマスターの SQLite にだけ残る。
- 営業時間は公式データ（osm の型 3: ATP・チェーン公式・京都市のオープンデータ）と、
  attrs の opening_hours:source が公式の出どころ（mhlw = 医療情報ネット。official_medical.py、
  temple_site = 寺社の公式サイト。official_temples.py、kyoto_city_opendata = 自治体の施設情報一覧。
  official_facilities.py）のものだけ入れる。
  OSM の営業時間は古いことが多いので入れない。アプリが読める書式（parse_hours）でないものも入れない。
- アプリが読み飛ばす行（座標なし・範囲外、名前の無い一般の施設）は入れない。
- 検索キー（名前・英語名・読み・別名を normalize_search_text で正規化したもの）を作っておく。
  アプリは読み込み時に正規化せず、検索は 1 本の文字列の indexOf で済む。
- SQLite を使わないので、アプリは sqlite3 のネイティブライブラリも、端末への展開（コピー）も要らない。

形式（timetable.bin と同じコンテナ。timetable_format.BinWriter に magic "KPL1"）:
    INFO u32 × 4      件数 N / 分類数 C / 座標の倍率 / 検索キーの正規化の版（NORM_VERSION）
    PIDS u32 × N      施設 id（SQLite の places.id。昇順。お気に入りに保存される）
    PLAT / PLON i32 × N   緯度・経度（度 × 座標の倍率）
    PCAT u16 × N      分類番号（CCAT / CSUB の添字）
    PNJA / PNEN / PNKA u32 × N   日本語名 / 英語名 / 読み（文字列番号。0 は空）
    PAOF u32 × N+1, PALT u32     別名（施設 i の別名は PALT[PAOF[i]..PAOF[i+1]) の文字列番号）
    CCAT / CSUB u32 × C          大分類 / 細分類（文字列番号）
    STSB / STSO                   文字列表（UTF-8 本体 / 各文字列の開始位置 × 文字列数+1）
    -- 以下は任意（無ければ補足情報なし）。補足情報のある施設だけを持つ（M 件）
    XIDX u32 × M      施設の添字（昇順）
    XFLG u16 × M      フラグ（INFO_FLAGS のビット。mhlw は時間が医療情報ネットのもの）
    XCUI u32 × M      飲食店のジャンル（OSM の cuisine を小文字にして ';' でつないだもの。文字列番号）
    XHRS u32 × M      営業時間（公式データのみ。parse_hours が読める opening_hours の書式。文字列番号）
    XHNT u32 × M      営業時間の補足（公式データの元の文。例: 京都市のトイレの開放時間。文字列番号）
    KEYS u8                       検索キー。施設ごとに "\\x01" + キーを "\\n" でつないだもの（施設の順。
                                  名前の無い施設は "\\x01" だけ）。正規化後のキーには空白（\\n を含む）は
                                  残らず、\\x01 は除く
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import city_config  # noqa: E402
from timetable_format import BinWriter, StringTable, typed  # noqa: E402

MAGIC = b"KPL1"
VERSION = 1
# 検索キーの正規化の版。normalize_search_text（= Dart の normalizeSearchText）を変えたら上げる。
# アプリは版が違えば読み込み時にキーを作り直す。
NORM_VERSION = 1
KEY_SEP = "\n"     # 1 施設の中のキーの区切り
ENTRY_SEP = "\x01"  # 施設の区切り（先頭に置く）

# 補足情報のフラグ（lib/engine/place_db.dart の PlaceInfo と同じビット）
INFO_FLAGS = {
    "official": 1 << 0,         # 公式データ（ATP・チェーン公式・自治体のオープンデータ）
    "public": 1 << 1,           # 自治体のオープンデータの施設（公共トイレなど）
    "wheelchair_yes": 1 << 2,
    "wheelchair_limited": 1 << 3,
    "wheelchair_no": 1 << 4,
    "changing_table": 1 << 5,   # おむつ交換台
    "ostomate": 1 << 6,         # オストメイト対応
    "fee_yes": 1 << 7,
    "fee_no": 1 << 8,
    "mhlw": 1 << 9,             # 営業時間・診療時間が厚生労働省「医療情報ネット」のもの
}
OSM_TYPE_OFFICIAL = 3        # places.osm の型（osm % 4）。3 は公式データ（osm_sqlite.py の write_db）
PUBLIC_SOURCES = {"kyoto_city_opendata"}  # attrs.source がこれなら public
# attrs.opening_hours:source がこれなら、OSM の行でも営業時間を入れる（公式の出どころ）
OFFICIAL_HOURS_SOURCES = {"mhlw", "temple_site", "kyoto_city_opendata"}
# ジャンルを入れる大分類
CUISINE_CATEGORIES = {"food"}
# ジャンルの表記ゆれ・日本語の値 → アプリが表示名を持つ値（lib/l10n/l10n.dart の cuisineLabel）
CUISINE_ALIASES = {
    "noodles": "noodle", "noolde": "noodle", "ラーメン": "ramen", "たこ焼き": "takoyaki",
    "お好み焼き": "okonomiyaki", "savory_pancakes": "okonomiyaki", "焼肉": "barbecue",
    "yakiniku": "barbecue", "餃子": "gyoza", "やきとり": "yakitori", "curry rice": "curry",
    "coffee": "coffee_shop", "cafe": "coffee_shop", "italian_pizza": "pizza",
    "steak": "steak_house", "fried_food": "friture", "local": "regional", "串かつ": "kushikatsu",
}
# 設備（車椅子・おむつ交換台・オストメイト・有料無料）を入れる細分類
FACILITY_SUBS = {"toilet"}

# 名前が無くても読み込む細分類（place_db.dart の unnamedPlaceSubcategories と同じ）
UNNAMED_OK = {"toilet", "atm"}

# Dart の String.trim() が除く文字（Unicode White_Space と BOM）
_DART_WS = {0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680, 0x2028, 0x2029, 0x202F,
            0x205F, 0x3000, 0xFEFF, *range(0x2000, 0x200B)}
# Dart の normalizeSearchText が除く空白（stop_name_search.dart の _isSpace）
_NORM_WS = {0x20, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0xA0, 0x1680, 0x2028, 0x2029, 0x202F, 0x205F,
            0x3000, 0xFEFF, *range(0x2000, 0x200B)}


def dart_trim(s: str | None) -> str:
    if not s:
        return ""
    i, j = 0, len(s)
    while i < j and ord(s[i]) in _DART_WS:
        i += 1
    while j > i and ord(s[j - 1]) in _DART_WS:
        j -= 1
    return s[i:j]


def normalize_search_text(s: str) -> str:
    """lib/engine/stop_name_search.dart の normalizeSearchText と同じ変換（必ず揃える）。
    全角ASCII→半角、- _ ・ ー と空白を除く、ASCII大文字→小文字、カタカナ→ひらがな。"""
    out = []
    for ch in s:
        r = ord(ch)
        if 0xFF01 <= r <= 0xFF5E:
            r -= 0xFEE0
        if r in (0x2D, 0x5F, 0x30FB, 0x30FC):
            continue
        if r in _NORM_WS:
            continue
        if 0x41 <= r <= 0x5A:
            r += 32
        elif 0x30A1 <= r <= 0x30F6:
            r -= 0x60
        out.append(chr(r))
    return "".join(out)


_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


def parse_hours(s: str) -> list[list[tuple[int, int]]] | None:
    """opening_hours のうちアプリ（lib/engine/opening_hours.dart の parseOpeningHours）が読める
    書式だけを読み、月〜日の 7 日分の [(開始分, 終了分)] を返す。読めなければ None。
    書式: "24/7"、または "; " 区切りの規則。規則は「曜日 時間」か「時間」（毎日）。
    曜日は Mo..Su を ',' と '-' でつないだもの、時間は HH:MM-HH:MM を ',' でつないだものか off / closed。
    後の規則が前の規則の曜日を上書きする（OSM と同じ）。終了が開始以前なら翌日にまたがる（+24h）。
    祝日（PH）は読み飛ばす（"Sa-Su,PH 10:00-21:00" は土日、"PH off" の規則は無視）。
    全曜日が休み・不明なら None。"""
    s = (s or "").strip()
    if not s:
        return None
    if s == "24/7":
        return [[(0, 1440)] for _ in range(7)]
    week: list[list[tuple[int, int]] | None] = [None] * 7
    for rule in s.split(";"):
        rule = rule.strip()
        if not rule:
            return None
        parts = rule.split(" ")
        if len(parts) == 1:
            days, times = list(range(7)), parts[0]
        elif len(parts) == 2:
            days = []
            sel = [d for d in parts[0].split(",") if d != "PH"]
            if not sel:
                continue  # 祝日だけの規則
            for d in sel:
                ab = d.split("-")
                if len(ab) > 2 or any(x not in _DAYS for x in ab):
                    return None
                a, b = _DAYS.index(ab[0]), _DAYS.index(ab[-1])
                days += [(a + k) % 7 for k in range((b - a) % 7 + 1)]
            times = parts[1]
        else:
            return None
        if times in ("off", "closed"):
            spans = []
        else:
            spans = []
            for t in times.split(","):
                m = _TIME_RE.match(t)
                if not m:
                    return None
                h1, m1, h2, m2 = map(int, m.groups())
                if h1 > 24 or h2 > 48 or m1 > 59 or m2 > 59:
                    return None
                a, b = h1 * 60 + m1, h2 * 60 + m2
                if b <= a:
                    b += 1440
                if b - a > 1440 or a >= 1440:
                    return None
                spans.append((a, b))
        for d in days:
            week[d] = spans
    if all(not w for w in week):
        return None
    return [w if w is not None else [] for w in week]


def info_of(osm, hours: str, attrs_json: str, cat: str, sub: str) -> tuple[int, str, str, str]:
    """補足情報（フラグ, ジャンル, 営業時間, 営業時間の補足）。無ければ (0, '', '', '')。"""
    try:
        attrs = json.loads(attrs_json) if attrs_json else {}
    except ValueError:
        attrs = {}
    official = isinstance(osm, int) and osm % 4 == OSM_TYPE_OFFICIAL
    flags = 0
    if official:
        flags |= INFO_FLAGS["official"]
        if attrs.get("source") in PUBLIC_SOURCES:
            flags |= INFO_FLAGS["public"]
    if sub in FACILITY_SUBS:
        w = attrs.get("wheelchair", "")
        if w in ("yes", "limited", "no"):
            flags |= INFO_FLAGS[f"wheelchair_{w}"]
        if attrs.get("changing_table") == "yes":
            flags |= INFO_FLAGS["changing_table"]
        if attrs.get("ostomate") == "yes":
            flags |= INFO_FLAGS["ostomate"]
        fee = attrs.get("fee", "")
        if fee in ("yes", "no"):
            flags |= INFO_FLAGS[f"fee_{fee}"]
    cuisine = ""
    if cat in CUISINE_CATEGORIES:
        vals = [v.strip().lower() for v in (attrs.get("cuisine") or "").split(";")]
        vals = [CUISINE_ALIASES.get(v, v) for v in vals]
        cuisine = ";".join(dict.fromkeys(v for v in vals if v))
    oh = note = ""
    hours_src = attrs.get("opening_hours:source", "")
    if hours_src == "mhlw":
        flags |= INFO_FLAGS["mhlw"]
    if official or hours_src in OFFICIAL_HOURS_SOURCES:
        oh = (hours or "").strip()
        if parse_hours(oh) is None:
            oh = ""
        note = dart_trim(attrs.get("opening_hours:note", ""))
    if not (oh or note or cuisine or flags & ~INFO_FLAGS["official"]):
        flags = 0  # 公式というだけの行は持たない（付近タブに出すものが無い）
    return flags, cuisine, oh, note


HOURS_SELFTEST = [
    ("24/7", [[(0, 1440)]] * 7),
    ("09:00-17:00", [[(540, 1020)]] * 7),
    ("Mo-Fr 10:00-20:00; Sa,Su 10:00-21:00",
     [[(600, 1200)]] * 5 + [[(600, 1260)]] * 2),
    ("Mo-Su 07:00-11:00,17:00-02:00; We off",
     [[(420, 660), (1020, 1560)]] * 2 + [[]] + [[(420, 660), (1020, 1560)]] * 4),
    ("Sa-Mo 10:00-18:00", [[(600, 1080)]] + [[]] * 4 + [[(600, 1080)]] * 2),
    ("Mo-Fr 11:00-23:00; Sa-Su,PH 10:30-23:00", [[(660, 1380)]] * 5 + [[(630, 1380)]] * 2),
    ("Mo-Sa 07:00-20:00; Su closed; PH off", [[(420, 1200)]] * 6 + [[]]),
    ("Mo-Su closed", None),
    ("Mo-Fr 09:00-17:00; SH off", None),
    ("sunrise-sunset", None),
    ("", None),
]


# test/engine/place_db_test.dart の「正規化（Python 版と同じ）」と同じ表。片方を変えたらもう片方も。
SELFTEST = [
    ("キヨミズデラ", "きよみずでら"),
    ("Kyoto Station", "kyotostation"),
    ("ＡＢＣ　１２３", "abc123"),
    ("セブン-イレブン", "せぶんいれぶん"),
    ("ラーメン・ギョーザ", "らめんぎょざ"),
    ("snake_case", "snakecase"),
    ("ヴ ヵ ヶ", "ゔゕゖ"),
    ("京都駅", "京都駅"),
]


def selftest() -> None:
    for src, want in SELFTEST:
        got = normalize_search_text(src)
        if got != want:
            sys.exit(f"正規化が違います: {src!r} → {got!r}（期待 {want!r}）")
    for src, want in HOURS_SELFTEST:
        got = parse_hours(src)
        if got != want:
            sys.exit(f"営業時間の読み取りが違います: {src!r} → {got!r}（期待 {want!r}）")
    print(f"OK: 正規化 {len(SELFTEST)} 件、営業時間 {len(HOURS_SELFTEST)} 件")


def read_places(db_path: str):
    """SQLite（スキーマ v4）から、アプリが読む行だけを id 順に返す。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        scale = int(meta.get("coord_scale") or 1_000_000)
        rows = conn.execute(
            "SELECT p.id, p.lat, p.lon, p.name_ja, p.name_en, p.name_kana, p.name_alt, "
            "c.category, c.subcategory, p.osm, p.opening_hours, p.attrs "
            "FROM places p LEFT JOIN categories c ON c.id = p.cat "
            "ORDER BY p.id").fetchall()
    finally:
        conn.close()
    out = []
    skipped = 0
    for pid, lat, lon, ja, en, kana, alt, cat, sub, osm, hours, attrs in rows:
        if not isinstance(lat, int) or not isinstance(lon, int):
            skipped += 1
            continue
        if not (-90 * scale <= lat <= 90 * scale and -180 * scale <= lon <= 180 * scale):
            skipped += 1
            continue
        ja, en, kana = dart_trim(ja), dart_trim(en), dart_trim(kana)
        sub = dart_trim(sub)
        cat = dart_trim(cat)
        if not ja and not en and sub not in UNNAMED_OK:
            skipped += 1
            continue
        alts = [a for a in (dart_trim(x) for x in (alt or "").split(";")) if a]
        info = info_of(osm, hours, attrs, cat, sub)
        out.append((pid, lat, lon, ja, en, kana, alts, cat, sub, info))
    return scale, out, skipped


def build(db_path: str) -> tuple[bytes, dict]:
    scale, places, skipped = read_places(db_path)
    n = len(places)
    strings = StringTable()
    cats: dict[tuple[str, str], int] = {}
    ids, lats, lons, pcat = [], [], [], []
    nja, nen, nka, aoff, alt = [], [], [], [0], []
    keys: list[str] = []
    xidx, xflg, xcui, xhrs, xhnt = [], [], [], [], []
    prev = -1
    for i, (pid, lat, lon, ja, en, kana, alts, cat, sub, info) in enumerate(places):
        if not (0 <= pid <= 0xFFFFFFFF) or pid <= prev:
            raise RuntimeError(f"id が u32 の昇順になっていません: {pid}")
        prev = pid
        ids.append(pid)
        lats.append(lat)
        lons.append(lon)
        pcat.append(cats.setdefault((cat, sub), len(cats)))
        nja.append(strings.add(ja))
        nen.append(strings.add(en))
        nka.append(strings.add(kana))
        alt += [strings.add(a) for a in alts]
        aoff.append(len(alt))
        ks = [normalize_search_text(s) for s in [ja, en, kana, *alts] if s]
        ks = [k.replace(ENTRY_SEP, "") for k in ks]
        keys.append(ENTRY_SEP + KEY_SEP.join(ks))
        flags, cuisine, hours, note = info
        if flags or cuisine or hours or note:
            xidx.append(i)
            xflg.append(flags)
            xcui.append(strings.add(cuisine))
            xhrs.append(strings.add(hours))
            xhnt.append(strings.add(note))
    if len(cats) > 0xFFFF:
        raise RuntimeError("分類が多すぎます")

    w = BinWriter(MAGIC, VERSION)
    w.add("INFO", typed("I", [n, len(cats), scale, NORM_VERSION]))
    w.add("PIDS", typed("I", ids))
    w.add("PLAT", typed("i", lats))
    w.add("PLON", typed("i", lons))
    w.add("PCAT", typed("H", pcat))
    w.add("PNJA", typed("I", nja))
    w.add("PNEN", typed("I", nen))
    w.add("PNKA", typed("I", nka))
    w.add("PAOF", typed("I", aoff))
    w.add("PALT", typed("I", alt))
    order = sorted(cats.items(), key=lambda kv: kv[1])
    w.add("CCAT", typed("I", [strings.add(c) for (c, _), _ in order]))
    w.add("CSUB", typed("I", [strings.add(s) for (_, s), _ in order]))
    w.add("XIDX", typed("I", xidx))
    w.add("XFLG", typed("H", xflg))
    w.add("XCUI", typed("I", xcui))
    w.add("XHRS", typed("I", xhrs))
    w.add("XHNT", typed("I", xhnt))
    w.add_strings("ST", strings)
    w.add("KEYS", "".join(keys).encode("utf-8"))
    data = w.to_bytes()
    report = {"count": n, "skipped": skipped, "categories": len(cats), "strings": len(strings),
              "info": len(xidx), "cuisine": sum(1 for x in xcui if x),
              "hours": sum(1 for x in xhrs if x), "notes": sum(1 for x in xhnt if x),
              "bytes": len(data), "sections": w.size_report()}
    return data, report


def verify(data: bytes, db_path: str) -> None:
    """書いたバイト列を読み戻して、件数・id・名前が元の DB と一致するかを確かめる。"""
    from timetable_format import BinReader
    r = BinReader(data, magic=MAGIC)
    n, ncat, scale, norm = r.arr("INFO", "I")
    s = r.strings()
    _, places, _ = read_places(db_path)
    ids = r.arr("PIDS", "I")
    ja = r.arr("PNJA", "I")
    if n != len(places) or len(ids) != n:
        raise RuntimeError("件数が一致しません")
    for i, p in enumerate(places):
        if ids[i] != p[0] or s[ja[i]] != p[3]:
            raise RuntimeError(f"{i} 件目が一致しません: {p[0]} {p[3]}")
    keys = r.raw("KEYS").decode("utf-8")
    if keys.count(ENTRY_SEP) != n:
        raise RuntimeError("検索キーの件数が一致しません")


def info_stats(db_path: str, top: int) -> None:
    """補足情報の内訳: 公式データの営業時間のうち読めなかった書式、ジャンルの値の件数。"""
    from collections import Counter
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT p.osm, p.opening_hours, p.attrs, c.category FROM places p "
                            "LEFT JOIN categories c ON c.id = p.cat").fetchall()
    finally:
        conn.close()
    bad, ok, cuis = Counter(), 0, Counter()
    for osm, hours, attrs, cat in rows:
        if isinstance(osm, int) and osm % 4 == OSM_TYPE_OFFICIAL and (hours or "").strip():
            if parse_hours(hours) is None:
                bad[hours.strip()] += 1
            else:
                ok += 1
        if cat in CUISINE_CATEGORIES and attrs:
            for v in (json.loads(attrs).get("cuisine") or "").split(";"):
                if v.strip():
                    cuis[v.strip().lower()] += 1
    print(f"公式データの営業時間: 読める {ok}、読めない {sum(bad.values())}")
    for h, c in bad.most_common(top):
        print(f"  {c:5d}  {h}")
    print(f"ジャンル: {len(cuis)} 種類")
    for v, c in cuis.most_common(top):
        print(f"  {c:5d}  {v}")


def master_db(city=None) -> str:
    city = city or city_config.load_city()
    return city["master_places_db"]


def install(db_path: str, out_path: str) -> dict:
    data, report = build(db_path)
    verify(data, db_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, out_path)
    return report


def main() -> int:
    city_config.pre_parse_city()
    city = city_config.load_city()
    ap = argparse.ArgumentParser(description="施設DB（SQLite）→ アプリ同梱の施設バイナリ（KPL1）")
    city_config.add_city_argument(ap)
    ap.add_argument("db", nargs="?", default=master_db(city), help="入力（既定: 都市の設定 master_places_db）")
    ap.add_argument("out", nargs="?", default=city_config.asset("places", city),
                    help="出力（既定: 都市の設定 assets.places）")
    ap.add_argument("--selftest", action="store_true", help="正規化の自己テストだけ行う")
    ap.add_argument("--info-stats", type=int, nargs="?", const=40, metavar="TOP",
                    help="書き出さずに補足情報の内訳（読めない営業時間・ジャンルの値）を出す")
    a = ap.parse_args()
    selftest()
    if a.selftest:
        return 0
    if not os.path.exists(a.db):
        print(f"見つかりません: {a.db}（osm_sqlite.py で作る）", file=sys.stderr)
        return 1
    if a.info_stats:
        info_stats(a.db, a.info_stats)
        return 0
    rep = install(a.db, a.out)
    print(f"{a.out}: {rep['count']} 件（読み飛ばし {rep['skipped']}）、分類 {rep['categories']}、"
          f"文字列 {rep['strings']}、{rep['bytes'] / 1024:.0f} KB")
    print(f"  補足情報 {rep['info']} 件（ジャンル {rep['cuisine']}、営業時間 {rep['hours']}、"
          f"営業時間の補足 {rep['notes']}）")
    print("  " + ", ".join(f"{t} {b / 1024:.0f}KB" for t, b in rep["sections"][:8]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
