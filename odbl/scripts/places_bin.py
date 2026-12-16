#!/usr/bin/env python3
"""施設DB（SQLite。osm_sqlite.py が作るマスター）→ アプリ同梱用の施設バイナリ（KPL1）。

    python scripts/places_bin.py                     # 都市の設定のマスター → assets（既定）
    python scripts/places_bin.py <in.db> <out.bin>
    python scripts/places_bin.py --selftest          # 検索キーの正規化が Dart と同じかを確かめる

osm_sqlite.py は DB を書いたあとこれを呼ぶので、普段は単体で実行しなくてよい。

アプリ（lib/engine/place_db.dart）が読むものだけを、読み込み時に加工しないで済む形で持つ。
- 列はアプリが使う 名前（日本語・英語・読み・別名）・分類・座標・id だけ。営業時間・電話・URL・
  ブランド・元タグ・osm などはマスターの SQLite にだけ残る。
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
    KEYS u8                       検索キー。施設ごとに "\\x01" + キーを "\\n" でつないだもの（施設の順。
                                  名前の無い施設は "\\x01" だけ）。正規化後のキーには空白（\\n を含む）は
                                  残らず、\\x01 は除く
"""
from __future__ import annotations

import argparse
import os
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
    print(f"OK: 正規化 {len(SELFTEST)} 件")


def read_places(db_path: str):
    """SQLite（スキーマ v4）から、アプリが読む行だけを id 順に返す。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        scale = int(meta.get("coord_scale") or 1_000_000)
        rows = conn.execute(
            "SELECT p.id, p.lat, p.lon, p.name_ja, p.name_en, p.name_kana, p.name_alt, "
            "c.category, c.subcategory FROM places p LEFT JOIN categories c ON c.id = p.cat "
            "ORDER BY p.id").fetchall()
    finally:
        conn.close()
    out = []
    skipped = 0
    for pid, lat, lon, ja, en, kana, alt, cat, sub in rows:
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
        out.append((pid, lat, lon, ja, en, kana, alts, cat, sub))
    return scale, out, skipped


def build(db_path: str) -> tuple[bytes, dict]:
    scale, places, skipped = read_places(db_path)
    n = len(places)
    strings = StringTable()
    cats: dict[tuple[str, str], int] = {}
    ids, lats, lons, pcat = [], [], [], []
    nja, nen, nka, aoff, alt = [], [], [], [0], []
    keys: list[str] = []
    prev = -1
    for pid, lat, lon, ja, en, kana, alts, cat, sub in places:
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
    w.add_strings("ST", strings)
    w.add("KEYS", "".join(keys).encode("utf-8"))
    data = w.to_bytes()
    report = {"count": n, "skipped": skipped, "categories": len(cats), "strings": len(strings),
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
    a = ap.parse_args()
    selftest()
    if a.selftest:
        return 0
    if not os.path.exists(a.db):
        print(f"見つかりません: {a.db}（osm_sqlite.py で作る）", file=sys.stderr)
        return 1
    rep = install(a.db, a.out)
    print(f"{a.out}: {rep['count']} 件（読み飛ばし {rep['skipped']}）、分類 {rep['categories']}、"
          f"文字列 {rep['strings']}、{rep['bytes'] / 1024:.0f} KB")
    print("  " + ", ".join(f"{t} {b / 1024:.0f}KB" for t, b in rep["sections"][:8]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
