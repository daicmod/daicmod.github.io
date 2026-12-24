#!/usr/bin/env python3
"""都市ごとのデータ設定（scripts/cities/<id>.json）の読み込み。標準ライブラリのみ。

アプリは共通で、データ（時刻表・地図・歩行グラフ・地名DB）だけを都市ごとに作り分ける。
各スクリプトの既定値（フィードの取得元・範囲・出力先など）はここから取る。

都市の選び方: 各スクリプトの --city > 環境変数 ZEROGIGA_CITY > "kyoto"。
アプリ側の対応する設定は lib/core/city_config.dart（アセット名を揃えること）。

設定の項目:
  id / label            都市のID（ファイル名と同じ）と表示名
  feeds                 GTFS フィードの一覧（先頭が feed_info の代表）。各要素:
                          key        meta.json の feeds のキー・--feed-dir 等で使う名前
                          label      表示名
                          kind       "bus" か "rail"。rail のフィードの停留所が bus のフィードと
                                     同名なら、マージ時に「駅」を付けて区別する
                          url        取得元（ODPT のファイル API。API キーは ACL_CONSUMERKEY）
                          dir_prefix 展開先 data/<dir_prefix>-YYYYMMDD
                          id_prefix  マージ時に ID へ付ける接頭辞（フィード間の衝突を避ける）
                          optional   true なら update_data.py --with KEY のときだけ取り込む
                                     （--check は常に確認。地図側は同梱済みのフィードだけ見る）
                          catalog    データカタログのページ（参考。find_feeds.py が照合に使う）
                          alternatives 同じデータの別版の URL（参考。find_feeds.py が「別版」と表示する）
                          route_name_prefix 系統名に付ける事業者名 {"ja": "京都バス", "en": "Kyoto Bus"}
                                     （「京都バス１７」・英語「17 Kyoto Bus」。京都市バスの「市バス１７」に揃える）
  osm_pbf / osm_pbf_url OSM の pbf（歩行グラフ・地名DBの元）と取得元
  places_bbox           地名DBの範囲 [lon_min, lat_min, lon_max, lat_max]
  map_bbox              地図タイルの範囲（同上）
  walk_bbox_fallback    歩行グラフの範囲（GTFS が無いときだけ使う。普段は停留所の範囲＋余白）
  assets                アプリ同梱先 pmtiles / walk_graph / places（施設バイナリ KPL1）
  master_pmtiles        地図タイルのマスター（data/master/ 配下）
  master_places_db      施設DB（SQLite）のマスター（data/master/ 配下。アプリには places_bin.py で
                        KPL1 にしたものだけを入れる）
  rail_operators        OSM の駅を「GTFS の鉄道駅と重複」とみなす operator の部分文字列
  chain_spiders         chain_spiders.py（チェーン店の公式一覧。都道府県ごとの URL を持つ）を使うか
  opendata_portal       opendata_kyoto_city.py が取る自治体のオープンデータ（無ければ取らない）:
                          key        出力先 data/master/opendata/<key>/
                          url        ポータルの URL（データセットのページにダウンロードのフォームがある形）
                          attribution 出典の表記
                          datasets   {key: {id: データセット番号, format: xlsx か csv,
                                     header_has: xlsx の表の見出しに含まれる語, title_re: リソース名の絞り込み,
                                     operator: 施設DBに入れるときの管理者名}}。toilets は osm_sqlite.py が
                                     公式のトイレとして取り込む（official_toilets.py）
  stop_group_max_m      同名の停留所を 1 つのグループにまとめる距離（これより離れた塊は別グループ）
  stop_name_overrides   別グループに分かれた停留所の名前 {stop_id: {"ja":..., "ja-Hrkt":..., "en":...}}
"""

from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
CITY_DIR = os.path.join(HERE, "cities")
ENV = "ZEROGIGA_CITY"
DEFAULT_CITY = "kyoto"

_cache: dict[str, dict] = {}


def city_id(explicit: str | None = None) -> str:
    return explicit or os.environ.get(ENV, "").strip() or DEFAULT_CITY


def load_city(explicit: str | None = None) -> dict:
    """都市の設定（dict）。見つからなければ RuntimeError。"""
    cid = city_id(explicit)
    if cid not in _cache:
        path = os.path.join(CITY_DIR, f"{cid}.json")
        if not os.path.isfile(path):
            known = sorted(f[:-5] for f in os.listdir(CITY_DIR) if f.endswith(".json"))
            raise RuntimeError(f"都市の設定がありません: {path}（あるもの: {', '.join(known)}）")
        with open(path, encoding="utf-8") as f:
            _cache[cid] = json.load(f)
    return _cache[cid]


def set_city(explicit: str | None) -> dict:
    """--city の値を環境変数にも入れて、同じプロセスから呼ぶ他モジュールにも効かせる。"""
    if explicit:
        os.environ[ENV] = explicit
    return load_city(explicit)


def feed_keys(city: dict | None = None) -> list[str]:
    return [f["key"] for f in (city or load_city())["feeds"]]


def feeds_by_key(city: dict | None = None) -> dict[str, dict]:
    return {f["key"]: f for f in (city or load_city())["feeds"]}


def default_feed_keys(city: dict | None = None) -> list[str]:
    """update_data.py が既定で取り込むフィード（optional でないもの）。"""
    return [f["key"] for f in (city or load_city())["feeds"] if not f.get("optional")]


GTFS_META = "assets/gtfs/meta.json"


def shipped_feeds(city: dict | None = None) -> list[dict]:
    """アプリ同梱の時刻表に入っているフィード（assets/gtfs/meta.json の feeds の順ではなく設定の順）。

    地図側（osm_csr.py の範囲・osm_sqlite.py の停留所の重複除去）は、取得しただけで
    時刻表に入れていない任意フィード（optional）の停留所を見ないようにこれを使う。
    meta.json が無い・feeds を持たないときは既定のフィード。
    """
    city = city or load_city()
    keys = None
    try:
        with open(GTFS_META, encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("city", city["id"]) == city["id"] and meta.get("feeds"):
            keys = set(meta["feeds"])
    except (OSError, ValueError):
        pass
    if keys is None:
        keys = set(default_feed_keys(city))
    return [f for f in city["feeds"] if f["key"] in keys]


def latest_feed_dir(dir_prefix: str) -> str | None:
    """data/<dir_prefix>-YYYYMMDD のうち最新のフィードのフォルダ（stops.txt のある場所。
    ZIP の展開でフォルダが一段深くなっていてもよい）。無ければ None。"""
    import glob
    found = sorted(glob.glob(f"data/{dir_prefix}-*/**/stops.txt", recursive=True))
    return os.path.dirname(found[-1]) if found else None


def latest_feed_dirs(city: dict | None = None) -> list[str]:
    """各フィードの最新フォルダ（見つかったものだけ。フィードの並び順）。"""
    out = []
    for f in shipped_feeds(city):
        d = latest_feed_dir(f["dir_prefix"])
        if d:
            out.append(d)
    return out


def asset(key: str, city: dict | None = None) -> str:
    return (city or load_city())["assets"][key]


# 駅（鉄道の停留所）の名前がバス停と同じときに付ける接尾辞。言語ごと（ja-Hrkt は読み、
# roma / english は translations.txt の en "Roma(English)" の各部分）。
STATION_SUFFIX = {"ja": "駅", "ja-Hrkt": "えき", "roma": " Sta.", "english": " Station"}
# 既に「駅」で終わる・付けてもバス停と同名になる場合の接尾辞（都市の設定 station_fallback_suffix で変える）。
_STATION_FALLBACK = {"ja": "（鉄道）", "ja-Hrkt": "（てつどう）", "roma": " (Rail)", "english": " (Rail)"}


def station_fallback_suffix(city: dict | None = None) -> dict:
    return (city or load_city()).get("station_fallback_suffix") or _STATION_FALLBACK


# GTFS の route_type のうち「バス」とするもの（それ以外は鉄道＝駅として扱う。路面電車・ケーブルカー・
# 船なども鉄道側）。アプリ側 lib/engine/timetable_lookup.dart の isBusRouteType と揃えること。
def is_bus_route_type(route_type: str | int | None) -> bool:
    try:
        t = int(route_type)
    except (TypeError, ValueError):
        return True  # 不明はバス扱い（従来どおり）
    return t in (3, 11, 800) or 200 <= t < 300 or 700 <= t < 800


def add_city_argument(ap) -> None:
    """argparse に --city を足す（値は set_city で反映する）。"""
    ap.add_argument("--city", help=f"都市（scripts/cities/<id>.json。既定は環境変数 {ENV} か {DEFAULT_CITY}）")


def pre_parse_city(argv: list[str] | None = None) -> None:
    """モジュールの既定値を決める前に --city だけ先に読む（argparse の既定値に都市の値を使うため）。"""
    import sys
    args = sys.argv[1:] if argv is None else argv
    for i, a in enumerate(args):
        if a == "--city" and i + 1 < len(args):
            set_city(args[i + 1])
        elif a.startswith("--city="):
            set_city(a.split("=", 1)[1])
