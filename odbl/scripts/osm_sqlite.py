#!/usr/bin/env python3
"""
OSM(.pbf) → <都市>_places.db（ナビアプリの施設(POI)DB）
既定の出力先・範囲・重複を除く GTFS は都市の設定（scripts/cities/<city>.json。--city か
ZEROGIGA_CITY）から取る。

地名（city/town/suburb 等の place=*）は取得しない。コンビニ・スーパー・飲食店・
銀行/ATM・郵便局・行政施設・医療・寺社・駅・公園・トイレなど「目的地になる施設」を、
OSMタグからアプリ独自の category / subcategory に変換して格納する。

category（大分類）:
    shopping / food / finance / public / medical / tourism /
    transport / leisure / daily_life

テーブル（SCHEMA_VERSION 4。サイズと読み出し速度を優先した形）:
    meta(key, value)                       グリッド定義など
    categories(id, category, subcategory)  分類の文字列は一度だけ持つ
    places(id, cat, lat, lon, name_ja, name_en, name_kana, name_alt,
           brand, operator, opening_hours, phone, website, attrs, search, osm, name_zh)
        id     = (セル番号 << 16) | セル内連番。セル番号 = row * cols + col
                 → 周辺検索は rowid の範囲指定だけで済む（R*Tree・索引・JOIN 不要）。
                   同じセルの行はディスク上でも連続するので読み出しも速い。
        cat    = categories.id
        lat/lon= マイクロ度の整数（REAL 8byte → 多くは4byte）
        attrs  = 有用な元タグ（cuisine, wheelchair, religion 等）の JSON。無ければ NULL
        search = 名前・読み・別名・ブランドを NFKC/小文字/ひらがな化して連結した検索用文字列
        osm    = osm_id * 4 + 型（0=node, 1=way, 2=relation, 3=AllThePlaces）。データ更新をまたぐ安定キー
                 型 3 の osm_id は ATP の feature id のハッシュ（60bit。atp_places.atp_key）
        name_zh= --zh のときだけ作る列。中国語名（簡体字を優先）。翻訳表 place_names_i18n.tsv・OSM の name:zh・
                 Wikidata（--wikidata）から。アプリは中国語非対応なので、出荷する DB には入れない
                 v4 の末尾に足した列なので、無い DB も v4 として読める
    英語名・中国語名は翻訳表（scripts/place_names_i18n.tsv）の値を OSM より優先する。
    それでも空の名前は、語句の翻訳表（scripts/place_terms_i18n.tsv、place_terms.py）で組み立てられれば入れる。
    places_fts（--fts 指定時のみ）: search の trigram 全文索引（contentless, rowid = places.id）
    空文字列は NULL で格納する。

方針:
- 名前必須: 店舗・観光施設などは名前なしを捨てる。公共設備（トイレ・ベンチ・ATM・
  ポスト・駐輪場など）は名前なしでも登録する（アプリ側でカテゴリ名を表示する想定）。
- 代表座標: node はそのまま、面(way/relation)は shapely の representative_point()
  （必ず図形の内側に入る点）。バウンディングボックス中心は使わない。
- 重複排除: (osm_type, osm_id) を一意キーとする。同名でも別の場所の店舗は必ず残す。
  統合するのは「同名・同カテゴリの node と面(way/relation)が同一施設と判断できる場合」のみ。
- OSMの元タグのうち有用なもの（cuisine, wheelchair, fee, religion 等）は tags_json に保持。
- GTFS と重複する交通施設は入れない: バス停（highway=bus_stop。--include-bus-stops で入れる）、
  GTFS の停留所・駅と同じ名前で GTFS_DUP_M 以内にあるバスターミナルと地下鉄の駅
  （駅は station=subway などの地下鉄のタグがあるものだけ。JR・私鉄の駅は GTFS に無いので残す）。
  地下鉄の出入口（subway_entrance）は GTFS に無いので残す。
- 自動販売機・駐車場（DEFAULT_EXCLUDE_SUB）は入れない。入れ替わりが多く、閉業・撤去を追えないため。
  シェアサイクルのポート（ドコモ・バイクシェア / HELLO CYCLING。DEFAULT_EXCLUDE_CHAINS）も入れない。
- チェーン店（--atp 指定時）: AllThePlaces（各チェーンの公式店舗検索を巡回した CC0 データ）か、
  ATP に無いチェーンは自前のスパイダー（chain_spiders.py の出力）で取れるチェーンは、OSM の行を
  捨てて公式の店舗に置き換える（atp_places.py。取り込むのは店名・座標・営業時間などの事実だけ）。
  公式データの取得が壊れているチェーンは OSM のまま。

使い方:
    pip install pyrosm
    python scripts/osm_sqlite.py data/kansai-latest.osm.pbf -o kyoto_places.db
    python scripts/osm_sqlite.py data/kansai-latest.osm.pbf -o kyoto_places.db --atp
    python scripts/osm_sqlite.py data/kansai-latest.osm.pbf --gtfs data/Kyoto_City_Bus_GTFS-YYYYMMDD \
        data/Kyoto_City_Subway_GTFS-YYYYMMDD
    python scripts/osm_sqlite.py data/kansai-latest.osm.pbf --include-bus-stops \
        --check 京都駅 清水寺 セブン \
        --near 34.9858 135.7588 --radius 500 --subcategory convenience_store
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import re
import sqlite3
import sys
import unicodedata
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # --atp で atp_places を読むため
import city_config  # noqa: E402
from geo import planar_m  # noqa: E402

city_config.pre_parse_city()
CITY = city_config.load_city()

# 施設DBの範囲（lon_min, lat_min, lon_max, lat_max）。都市の設定 places_bbox（京都なら京都市とその周辺）
DEFAULT_BBOX = tuple(CITY["places_bbox"])

SCHEMA_VERSION = 4
GRID_CELL_M = 250.0      # 周辺検索グリッドのセル寸法
SEQ_BITS = 16            # id の下位ビット（セル内連番）
COORD_SCALE = 1_000_000

# places.attrs に残す元タグ（分類用のタグは cat に入っているので持たない）
ATTRS_KEYS = [
    "religion", "denomination", "cuisine", "wheelchair", "access", "fee",
    "indoor", "level", "takeaway", "drive_through", "capacity", "sport",
    # 公式のトイレ（official_toilets.py）の設備・開放時間の元の文・出どころ
    "changing_table", "ostomate", "toilets:position", "opening_hours:note", "source",
    # 営業時間の出どころ（official_medical.py の mhlw = 医療情報ネット、official_temples.py の
    # temple_site = 寺社の公式サイト）と、時間を読んだページ（寺社の公式サイト。マスターにだけ残る）
    "opening_hours:source", "opening_hours:url",
]
OSM_TYPE_CODE = {"node": 0, "way": 1, "relation": 2}

Rule = tuple[str, str]  # (category, subcategory)

# ============================================================
# 分類テーブル（OSMタグ → アプリのカテゴリ）
# ============================================================

# amenity=*（place_of_worship は classify() で religion を見て別処理）
AMENITY_RULES: dict[str, Rule] = {
    # food
    "restaurant": ("food", "restaurant"),
    "cafe": ("food", "cafe"),
    "fast_food": ("food", "fast_food"),
    "bar": ("food", "bar"),
    "pub": ("food", "pub"),
    "food_court": ("food", "food_court"),
    "ice_cream": ("food", "ice_cream"),
    "biergarten": ("food", "biergarten"),
    # finance / 郵便 / 生活インフラ
    "bank": ("finance", "bank"),
    "atm": ("finance", "atm"),
    "post_office": ("finance", "post_office"),
    "post_box": ("finance", "post_box"),
    "telephone": ("finance", "telephone"),
    "money_transfer": ("finance", "money_transfer"),
    "bureau_de_change": ("finance", "bureau_de_change"),
    # public
    "townhall": ("public", "townhall"),
    "community_centre": ("public", "community_centre"),
    "library": ("public", "library"),
    "police": ("public", "police"),
    "fire_station": ("public", "fire_station"),
    "courthouse": ("public", "courthouse"),
    "embassy": ("public", "embassy"),
    "university": ("public", "university"),
    "college": ("public", "college"),
    "school": ("public", "school"),
    "kindergarten": ("public", "kindergarten"),
    # medical
    "hospital": ("medical", "hospital"),
    "clinic": ("medical", "clinic"),
    "doctors": ("medical", "doctors"),
    "dentist": ("medical", "dentist"),
    "pharmacy": ("medical", "pharmacy"),
    "veterinary": ("medical", "veterinary"),
    "nursing_home": ("medical", "nursing_home"),
    "social_facility": ("medical", "social_facility"),
    # transport
    "bus_station": ("transport", "bus_station"),
    "taxi": ("transport", "taxi"),
    "parking": ("transport", "parking"),
    "bicycle_parking": ("transport", "bicycle_parking"),
    "bicycle_rental": ("transport", "bicycle_rental"),
    "ferry_terminal": ("transport", "ferry_terminal"),
    # leisure
    "theatre": ("leisure", "theatre"),
    "cinema": ("leisure", "cinema"),
    "arts_centre": ("leisure", "arts_centre"),
    "public_bath": ("leisure", "public_bath"),
    # shopping
    "marketplace": ("shopping", "marketplace"),
    # daily_life
    "toilets": ("daily_life", "toilet"),
    "drinking_water": ("daily_life", "drinking_water"),
    "bench": ("daily_life", "bench"),
    "shelter": ("daily_life", "shelter"),
    "vending_machine": ("daily_life", "vending_machine"),
    "recycling": ("daily_life", "recycling"),
    "waste_basket": ("daily_life", "waste_basket"),
    "charging_station": ("daily_life", "charging_station"),
    "laundry": ("daily_life", "laundry"),
    "car_wash": ("daily_life", "car_wash"),
    "fuel": ("daily_life", "fuel"),
}

# shop=*: 個別指定のもの以外は ("shopping", <shop値>) として全取得する
SHOP_RULES: dict[str, Rule] = {
    "convenience": ("shopping", "convenience_store"),
    "supermarket": ("shopping", "supermarket"),
    "department_store": ("shopping", "department_store"),
    "mall": ("shopping", "mall"),
    "greengrocer": ("shopping", "grocery"),
    "grocery": ("shopping", "grocery"),
    "bakery": ("shopping", "bakery"),
    "chemist": ("medical", "pharmacy"),  # ドラッグストア・薬局（amenity=pharmacy と同じ扱い）
    "books": ("shopping", "bookstore"),
    "laundry": ("daily_life", "laundry"),
}
SHOP_IGNORE = {"vacant", "no", "yes_no"}  # 空き店舗など

TOURISM_RULES: dict[str, Rule] = {
    "attraction": ("tourism", "attraction"),
    "museum": ("tourism", "museum"),
    "gallery": ("tourism", "gallery"),
    "viewpoint": ("tourism", "viewpoint"),
    "information": ("tourism", "information"),
    "zoo": ("leisure", "zoo"),
    "aquarium": ("leisure", "aquarium"),
    "theme_park": ("leisure", "theme_park"),
    "hotel": ("daily_life", "hotel"),
    "guest_house": ("daily_life", "guest_house"),
    "hostel": ("daily_life", "hostel"),
    "motel": ("daily_life", "motel"),
}
# tourism=information のうち案内板などは除く
INFORMATION_IGNORE = {"board", "map", "guidepost", "route_marker"}

HISTORIC_RULES: dict[str, Rule] = {
    "castle": ("tourism", "castle"),
    "monument": ("tourism", "monument"),
    "memorial": ("tourism", "memorial"),
    "archaeological_site": ("tourism", "archaeological_site"),
    "ruins": ("tourism", "ruins"),
}

LEISURE_RULES: dict[str, Rule] = {
    "park": ("leisure", "park"),
    "garden": ("leisure", "garden"),
    "playground": ("leisure", "playground"),
    "sports_centre": ("leisure", "sports_centre"),
    "stadium": ("leisure", "stadium"),
    "pitch": ("leisure", "pitch"),
    "golf_course": ("leisure", "golf_course"),
    "fitness_centre": ("leisure", "fitness_centre"),
    "water_park": ("leisure", "swimming_pool"),
}

RAILWAY_RULES: dict[str, Rule] = {
    "station": ("transport", "station"),
    "halt": ("transport", "station"),
    "tram_stop": ("transport", "tram_stop"),
    "subway_entrance": ("transport", "subway_entrance"),
}

# healthcare=*（amenity=* で分類できなかったときの補完）
HEALTHCARE_RULES: dict[str, Rule] = {
    "hospital": ("medical", "hospital"),
    "clinic": ("medical", "clinic"),
    "doctor": ("medical", "doctors"),
    "dentist": ("medical", "dentist"),
    "pharmacy": ("medical", "pharmacy"),
}

# building=*: 一般住宅や倉庫は入れず、公共の建物だけ
BUILDING_RULES: dict[str, Rule] = {
    "public": ("public", "public_building"),
    "government": ("public", "public_building"),
}

# ============================================================
# GTFS と重複する交通施設
# ============================================================

GTFS_DUP_M = 300.0                      # 同じ名前の GTFS の停留所・駅がこの距離以内なら重複とみなす
GTFS_DUP_SUBS = {"station", "bus_station"}
# GTFS の鉄道駅と重複する OSM の駅の operator（都市の設定 rail_operators）
SUBWAY_OPERATORS = tuple(o.lower() for o in CITY.get("rail_operators") or [])


def _stop_key(name: str) -> str:
    """停留所名の比較用。括弧書き（'（地下鉄）' など）・空白・末尾の '駅' を除く。"""
    t = unicodedata.normalize("NFKC", name or "").lower()
    t = re.sub(r"\([^()]*\)", "", t)
    t = re.sub(r"\s+", "", t)
    return t[:-1] if t.endswith("駅") and len(t) > 1 else t


def default_gtfs() -> list[str]:
    """時刻表に入れたフィードの最新フォルダ（取得しただけの任意フィードの停留所は地名DBから除かない）。"""
    return city_config.latest_feed_dirs(CITY)


def load_gtfs_stops(paths: list[str]) -> dict[str, list[tuple[float, float]]]:
    """GTFS フォルダ（または stops.txt）→ {停留所名キー: [(lat, lon), ...]}。"""
    index: dict[str, list[tuple[float, float]]] = {}
    for path in paths:
        stops = os.path.join(path, "stops.txt") if os.path.isdir(path) else path
        if not os.path.exists(stops):
            stops = next(iter(glob.glob(os.path.join(path, "**", "stops.txt"), recursive=True)), stops)
        with open(stops, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    pt = (float(row["stop_lat"]), float(row["stop_lon"]))
                except (KeyError, ValueError):
                    continue
                index.setdefault(_stop_key(row.get("stop_name", "")), []).append(pt)
    index.pop("", None)
    return index


def is_subway(tags: dict[str, str]) -> bool:
    if tags.get("station") == "subway" or tags.get("subway") == "yes":
        return True
    ops = " ".join(tags.get(k, "") for k in ("operator", "operator:ja", "network")).lower()
    return any(o in ops for o in SUBWAY_OPERATORS)


def gtfs_duplicate(sub: str, tags: dict[str, str], names: list[str], lat: float, lon: float,
                   gtfs: dict[str, list[tuple[float, float]]]) -> bool:
    """OSM のバスターミナル・地下鉄駅が GTFS の停留所・駅と重複するか。"""
    if sub not in GTFS_DUP_SUBS or (sub == "station" and not is_subway(tags)):
        return False
    cos = math.cos(math.radians(lat))
    for n in names:
        for la, lo in gtfs.get(_stop_key(n), ()):
            if math.hypot((la - lat) * 111320.0, (lo - lon) * 111320.0 * cos) <= GTFS_DUP_M:
                return True
    return False


# 既定で施設DBに入れない subcategory（入れ替わりが多く閉業・撤去を追えない。目的地にもなりにくい）
DEFAULT_EXCLUDE_SUB = {"vending_machine", "parking"}
# 既定で施設DBに入れないチェーン（place_scope.CHAINS の key）。シェアサイクルのポートは載せない
DEFAULT_EXCLUDE_CHAINS = {"docomo_bikeshare", "hello_cycling"}

# 名前がなくても登録する subcategory。名前の無い施設は名前検索に出ないので、アプリの付近タブ
# （lib/state/nearby_providers.dart の nearbyCategories）で使うものだけにする。
# ベンチ・ポスト・駐輪場などの名前の無い設備はどこからも使われず、DB と読み込みを重くするだけなので入れない
# （名前のあるものは名前検索のために入る）。付近タブに設備のカテゴリを足すときはここにも足す。
UNNAMED_OK = {"toilet", "atm"}

# 「同一施設の node と面」とみなす距離の下限（m）。面が大きい場合は面の広さを優先する
DEFAULT_MERGE_METERS = 30.0
MERGE_METERS: dict[str, float] = {
    "station": 150.0, "bus_station": 100.0, "airport": 500.0,
    "temple": 100.0, "shrine": 100.0, "place_of_worship": 100.0,
    "park": 100.0, "garden": 100.0, "university": 150.0, "college": 100.0,
    "hospital": 100.0, "mall": 80.0, "department_store": 60.0,
    "stadium": 100.0, "castle": 100.0, "zoo": 150.0, "theme_park": 200.0,
}

# ============================================================
# pyrosm に渡すフィルタ（上の分類テーブルから自動生成）
# ============================================================

def build_filter(include_bus_stops: bool) -> dict:
    """pyrosm の custom_filter。highway/building は値を絞る（全道路・全建物を読まないため）。"""
    f: dict = {
        "amenity": sorted(set(AMENITY_RULES) | {"place_of_worship"}),
        "shop": True,
        "tourism": sorted(TOURISM_RULES),
        "historic": sorted(HISTORIC_RULES),
        "leisure": sorted(LEISURE_RULES),
        "railway": sorted(RAILWAY_RULES),
        "aeroway": ["aerodrome"],
        "office": ["government"],
        "healthcare": sorted(HEALTHCARE_RULES),
        "building": sorted(BUILDING_RULES),
        "place": ["square"],
    }
    if include_bus_stops:
        f["highway"] = ["bus_stop"]
    return f


# 名前・属性まわりの追加タグ（列として取得する）
NAME_TAGS = [
    "name:ja", "name:en", "int_name", "name:ja_rm", "name:ja-Latn",
    "name:ja-Hira", "name:ja_kana", "name:ja-Kana",
    "alt_name", "alt_name:ja", "short_name", "short_name:ja", "old_name",
    "name:zh", "name:zh-Hans", "name:zh-CN",
]
ATTR_TAGS = [
    "brand", "brand:ja", "brand:en", "operator", "operator:ja",
    "opening_hours", "phone", "contact:phone", "website", "contact:website", "url",
    "religion", "denomination", "cuisine", "wheelchair", "access", "fee",
    "indoor", "level", "wikidata", "takeaway", "drive_through", "capacity",
    "network", "ref", "sport", "information", "station", "healthcare",
]
EXTRA_ATTRIBUTES = NAME_TAGS + ATTR_TAGS

# tags_json に残すキー（分類に使ったキー＋有用な属性）
TAGS_JSON_KEYS = [
    "amenity", "shop", "tourism", "historic", "leisure", "railway", "aeroway",
    "office", "healthcare", "building", "highway", "place",
] + ATTR_TAGS

# pyrosm が付ける OSMタグ以外の列
META_COLS = {
    "geometry", "tags", "id", "osm_type", "version", "timestamp", "changeset",
    "visible", "lat", "lon", "length", "u", "v", "nodes", "members",
}


# ============================================================
# 分類・名前
# ============================================================

def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", s.lower()).strip("_") or "other"


def classify(tags: dict[str, str], include_bus_stops: bool) -> Rule | None:
    """OSMタグ → (category, subcategory)。対象外なら None。
    1つの要素は1カテゴリだけ。元タグは tags_json に残るので、必要なら後から再解釈できる。"""
    get = tags.get

    a = get("amenity")
    if a == "place_of_worship":
        religion = get("religion")
        if religion == "buddhist":
            return ("tourism", "temple")
        if religion == "shinto":
            return ("tourism", "shrine")
        return ("tourism", "place_of_worship")
    if a in AMENITY_RULES:
        return AMENITY_RULES[a]

    s = get("shop")
    if s and s not in SHOP_IGNORE:
        if s in SHOP_RULES:
            return SHOP_RULES[s]
        return ("shopping", "other" if s == "yes" else _slug(s))

    r = get("railway")
    if r in RAILWAY_RULES:
        return RAILWAY_RULES[r]
    if get("aeroway") == "aerodrome":
        return ("transport", "airport")

    lz = get("leisure")
    if lz == "sports_centre" and "swimming" in (get("sport") or ""):
        return ("leisure", "swimming_pool")
    if lz in LEISURE_RULES:
        return LEISURE_RULES[lz]

    t = get("tourism")
    if t == "information" and get("information") in INFORMATION_IGNORE:
        t = None
    if t in TOURISM_RULES:
        return TOURISM_RULES[t]

    h = get("historic")
    if h in HISTORIC_RULES:
        return HISTORIC_RULES[h]

    if include_bus_stops and get("highway") == "bus_stop":
        return ("transport", "bus_stop")

    if get("office") == "government":
        return ("public", "government")

    hc = get("healthcare")
    if hc in HEALTHCARE_RULES:
        return HEALTHCARE_RULES[hc]

    b = get("building")
    if b in BUILDING_RULES:
        return BUILDING_RULES[b]

    if get("place") == "square":
        return ("leisure", "square")  # 広場は地名ではなく訪れる場所として扱う
    return None


def pick_names(tags: dict[str, str]) -> tuple[str, str, str, str]:
    """(name_ja, name_en, name_kana, name_alt)。"""
    get = tags.get
    ja = (get("name:ja") or get("name") or "").strip()
    en = (get("name:en") or get("int_name") or "").strip()
    if not en:
        en = (get("name:ja_rm") or get("name:ja-Latn") or "").strip()
    kana = (get("name:ja-Hira") or get("name:ja_kana") or get("name:ja-Kana") or "").strip()

    alts: list[str] = []
    for key in ("alt_name", "alt_name:ja", "short_name", "short_name:ja", "old_name"):
        v = get(key)
        if v:
            alts.extend(s.strip() for s in v.split(";") if s.strip())
    seen = {ja, en}
    uniq = []
    for x in alts:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return ja, en, kana, ";".join(uniq)


def pick_zh(tags: dict[str, str]) -> str:
    """中国語名（簡体字を優先）。OSM の name:zh は簡体・繁体が混ざるが、無いよりよい。"""
    get = tags.get
    return (get("name:zh-Hans") or get("name:zh-CN") or get("name:zh") or "").strip()


# ============================================================
# 名前の翻訳表（place_names_i18n.tsv）
# ============================================================

I18N_NAMES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "place_names_i18n.tsv")


def load_i18n_names(path: str) -> dict[str, list[tuple[str, str, str]]]:
    """name_ja → [(subcategory, name_en, name_zh)]。subcategory が空なら分類を問わない。
    ファイルは TSV（UTF-8）。'#' で始まる行と空行は無視する。列: name_ja, subcategory, name_en, name_zh"""
    table: dict[str, list[tuple[str, str, str]]] = {}
    if not os.path.exists(path):
        return table
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\r\n")
            if not line.strip() or line.startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) != 4 or not cols[0].strip():
                raise ValueError(f"{path}:{n}: 列は name_ja, subcategory, name_en, name_zh の 4 つ")
            ja, sub, en, zh = (c.strip() for c in cols)
            table.setdefault(unicodedata.normalize("NFKC", ja), []).append((sub, en, zh))
    return table


def apply_i18n_names(records: list[dict], table: dict) -> tuple[int, list[str]]:
    """翻訳表の英語名・中国語名を、name_ja が一致する施設に入れる（OSM の値より優先）。
    戻り値: (更新した件数, どの施設にも当たらなかった name_ja)"""
    used: set[tuple[str, str]] = set()
    hit = 0
    for r in records:
        ja = unicodedata.normalize("NFKC", r["name_ja"] or "").strip()
        entries = table.get(ja)
        if not entries:
            continue
        # 分類つきの行を、分類なしの行より優先する
        for sub, en, zh in sorted(entries, key=lambda e: not e[0]):
            if sub and sub != r["subcategory"]:
                continue
            if en:
                r["name_en"] = en
            if zh:
                r["name_zh"] = zh
            used.add((ja, sub))
            hit += 1
            break
    unused = [f"{ja}[{sub}]" if sub else ja
              for ja, es in table.items() for sub, _, _ in es if (ja, sub) not in used]
    return hit, unused


def normalize_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"\s+", "", text)


# ============================================================
# 収集
# ============================================================

def _records(df):
    """df.to_dict("records") と同じ行の dict（値は Python の型）を 1 行ずつ作る。
    列ごとに tolist() してから組むので、値を 1 つずつ変換する to_dict より数倍速い。"""
    cols = list(df.columns)
    values = [df.iloc[:, i].tolist() for i in range(len(cols))]
    for vals in zip(*values):
        yield dict(zip(cols, vals))


def row_to_tags(row: dict) -> dict[str, str]:
    """pyrosm の1行 → OSMタグ辞書（文字列だけ）。'tags' 列（残りのタグ）も取り込む。"""
    tags = {k: v for k, v in row.items()
            if k not in META_COLS and isinstance(v, str) and v}
    extra = row.get("tags")
    if isinstance(extra, str) and extra:
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = None
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(v, str) and v and k not in tags:
                tags[k] = v
    return tags


def _first(tags: dict[str, str], *keys: str) -> str:
    for k in keys:
        v = tags.get(k)
        if v:
            return v.strip()
    return ""


def _extent_m(geom) -> float:
    """面の広さの目安（bbox の対角線の半分, m）。点は 0。"""
    minx, miny, maxx, maxy = geom.bounds
    dy = (maxy - miny) * 111320.0
    dx = (maxx - minx) * 111320.0 * math.cos(math.radians((miny + maxy) / 2))
    return math.hypot(dx, dy) / 2


def collect(pbf: str, bbox, include_bus_stops: bool, exclude_sub: set[str],
            drop_unnamed: bool, gtfs: dict | None = None) -> tuple[list[dict], dict]:
    from pyrosm import OSM  # 書き出し・検証だけなら pyrosm 不要
    osm = OSM(pbf, bounding_box=list(bbox), workers="auto")  # pbf のデコードを並列にする
    custom_filter = build_filter(include_bus_stops)
    df = osm.get_data_by_custom_criteria(
        custom_filter=custom_filter,
        osm_keys_to_keep=list(custom_filter.keys()),
        filter_type="keep",
        keep_nodes=True,
        keep_ways=True,
        keep_relations=True,
        extra_attributes=EXTRA_ATTRIBUTES,
    )
    stats = {"rows": 0, "outside": 0, "unclassified": 0, "unnamed": 0,
             "excluded": 0, "dup_id": 0, "errors": 0, "gtfs_dup": 0, "gtfs_dup_names": []}
    records: list[dict] = []
    if df is None or len(df) == 0:
        return records, stats

    lo0, la0, lo1, la1 = bbox
    seen_ids: set[tuple[str, int]] = set()

    for row in _records(df):
        stats["rows"] += 1
        try:
            tags = row_to_tags(row)
            cls = classify(tags, include_bus_stops)
            if cls is None:
                stats["unclassified"] += 1
                continue
            category, sub = cls
            if sub in exclude_sub:
                stats["excluded"] += 1
                continue

            ja, en, kana, alt = pick_names(tags)
            brand = _first(tags, "brand:ja", "brand")
            if not (ja or en):
                if sub in UNNAMED_OK and not drop_unnamed:
                    pass  # 名前なし公共設備はそのまま登録
                elif brand and category in ("shopping", "food"):
                    ja = brand  # 名前がなくチェーン名だけある店舗はチェーン名で代用
                else:
                    stats["unnamed"] += 1
                    continue

            geom = row.get("geometry")
            if geom is None or geom.is_empty:
                continue
            osm_type = str(row.get("osm_type") or "node")
            osm_id = int(row["id"])
            if (osm_type, osm_id) in seen_ids:
                stats["dup_id"] += 1
                continue

            pt = geom if geom.geom_type == "Point" else geom.representative_point()
            lon, lat = pt.x, pt.y
            if not (lo0 <= lon <= lo1 and la0 <= lat <= la1):
                stats["outside"] += 1
                continue
            seen_ids.add((osm_type, osm_id))
            if gtfs and gtfs_duplicate(sub, tags, [x for x in (ja, en, *alt.split(";")) if x],
                                       lat, lon, gtfs):
                stats["gtfs_dup"] += 1
                stats["gtfs_dup_names"].append(f"{ja or en}[{sub}]")
                continue

            tj = {k: tags[k] for k in TAGS_JSON_KEYS if k in tags}
            records.append(dict(
                osm_type=osm_type, osm_id=osm_id,
                name_ja=ja, name_en=en, name_kana=kana, name_alt=alt,
                name_zh=pick_zh(tags),
                category=category, subcategory=sub,
                lat=lat, lon=lon,
                brand=brand,
                operator=_first(tags, "operator:ja", "operator"),
                opening_hours=_first(tags, "opening_hours"),
                phone=_first(tags, "phone", "contact:phone"),
                website=_first(tags, "website", "contact:website", "url"),
                tags_json=json.dumps(tj, ensure_ascii=False, sort_keys=True),
                extent_m=0.0 if geom.geom_type == "Point" else _extent_m(geom),
            ))
        except Exception:
            stats["errors"] += 1
    return records, stats


# ============================================================
# 重複の統合（node と面が同一施設のときだけ）
# ============================================================

def _dist_m(a: dict, b: dict) -> float:
    return planar_m(a["lat"], a["lon"], b["lat"], b["lon"])


def _merge(keep: dict, other: dict) -> None:
    """keep の空欄を other で埋め、別名を和集合にする。"""
    for k in ("name_en", "name_kana", "name_zh", "brand", "operator", "opening_hours", "phone",
              "website"):
        if not keep.get(k) and other.get(k):
            keep[k] = other[k]
    alts = [s for s in keep["name_alt"].split(";") if s]
    for s in other["name_alt"].split(";"):
        if s and s not in alts and s != keep["name_ja"]:
            alts.append(s)
    keep["name_alt"] = ";".join(alts)
    try:
        a, b = json.loads(keep["tags_json"]), json.loads(other["tags_json"])
        for k, v in b.items():
            a.setdefault(k, v)
        keep["tags_json"] = json.dumps(a, ensure_ascii=False, sort_keys=True)
    except ValueError:
        pass


def dedupe(records: list[dict]) -> tuple[list[dict], int]:
    """(osm_type, osm_id) の一意性は collect() で保証済み。ここでは
    「名前・category・subcategory が同じ node と面が近接している」場合だけ統合する。
    node 同士・面同士・名前なしは絶対に統合しない（同じ通りのコンビニ等を潰さないため）。
    統合時は node の座標を残し、面の情報で空欄を埋める。"""
    nodes: dict[tuple[str, str, str], list[dict]] = {}
    out: list[dict] = []
    areas: list[dict] = []
    for r in records:
        if r["osm_type"] == "node":
            out.append(r)
            if r["name_ja"] or r["name_en"]:
                key = (normalize_key(r["name_ja"] or r["name_en"]), r["category"], r["subcategory"])
                nodes.setdefault(key, []).append(r)
        else:
            areas.append(r)

    merged = 0
    for r in areas:
        hit = None
        if r["name_ja"] or r["name_en"]:
            key = (normalize_key(r["name_ja"] or r["name_en"]), r["category"], r["subcategory"])
            limit = max(MERGE_METERS.get(r["subcategory"], DEFAULT_MERGE_METERS), r["extent_m"])
            for n in nodes.get(key, ()):
                if _dist_m(n, r) <= limit:
                    hit = n
                    break
        if hit is None:
            out.append(r)
        else:
            _merge(hit, r)
            merged += 1
    return out, merged


# ============================================================
# DB
# ============================================================

def search_text(*parts: str) -> str:
    """検索用文字列。NFKC → 小文字 → カタカナをひらがなに → 空白除去。区切りは '|'。
    アプリ側でも検索語を同じ規則で正規化してから LIKE / MATCH する。"""
    out = []
    for p in parts:
        for s in (p or "").split(";"):
            t = unicodedata.normalize("NFKC", s).lower()
            t = "".join(chr(ord(c) - 0x60) if 0x30A1 <= ord(c) <= 0x30F6 else c for c in t)
            t = re.sub(r"\s+", "", t)
            if t and t not in out:
                out.append(t)
    return "|".join(out)


class Grid:
    def __init__(self, bbox, cell_m: float = GRID_CELL_M):
        lo0, la0, lo1, la1 = bbox
        mid = (la0 + la1) / 2
        self.lat0 = math.floor(la0 * COORD_SCALE)
        self.lon0 = math.floor(lo0 * COORD_SCALE)
        self.cell_lat = max(1, round(cell_m / 111320.0 * COORD_SCALE))
        self.cell_lon = max(1, round(cell_m / (111320.0 * math.cos(math.radians(mid))) * COORD_SCALE))
        self.cols = (math.ceil(lo1 * COORD_SCALE) - self.lon0) // self.cell_lon + 1
        self.rows = (math.ceil(la1 * COORD_SCALE) - self.lat0) // self.cell_lat + 1

    @classmethod
    def from_meta(cls, meta: dict) -> "Grid":
        g = cls.__new__(cls)
        for k in ("lat0", "lon0", "cell_lat", "cell_lon", "cols", "rows"):
            setattr(g, k, int(meta["grid_" + k]))
        return g

    def cell_xy(self, lat_i: int, lon_i: int) -> tuple[int, int]:
        cx = min(max((lon_i - self.lon0) // self.cell_lon, 0), self.cols - 1)
        cy = min(max((lat_i - self.lat0) // self.cell_lat, 0), self.rows - 1)
        return cx, cy

    def id_ranges(self, lat: float, lon: float, radius_m: float) -> list[tuple[int, int]]:
        """半径を覆うセルを、行ごとに連続する rowid 範囲 [lo, hi] のリストで返す。"""
        dlat = radius_m / 111320.0 * COORD_SCALE
        dlon = radius_m / (111320.0 * math.cos(math.radians(lat))) * COORD_SCALE
        la, lo = lat * COORD_SCALE, lon * COORD_SCALE
        x0, y0 = self.cell_xy(int(la - dlat), int(lo - dlon))
        x1, y1 = self.cell_xy(int(la + dlat), int(lo + dlon))
        out = []
        for cy in range(y0, y1 + 1):
            c0, c1 = cy * self.cols + x0, cy * self.cols + x1
            out.append((c0 << SEQ_BITS, ((c1 + 1) << SEQ_BITS) - 1))
        return out


def write_db(path: str, records: list[dict], bbox, fts: bool = False,
             cell_m: float = GRID_CELL_M, zh: bool = False) -> None:
    if os.path.exists(path):
        os.remove(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    grid = Grid(bbox, cell_m)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value) WITHOUT ROWID")
        conn.execute("CREATE TABLE categories(id INTEGER PRIMARY KEY, category TEXT NOT NULL, "
                     "subcategory TEXT NOT NULL)")
        # よく読む列を前に置く（SQLite は行を先頭から順にデコードするため）
        zh_col = ",\n                name_zh       TEXT" if zh else ""
        conn.execute(
            f"""
            CREATE TABLE places(
                id            INTEGER PRIMARY KEY,
                cat           INTEGER NOT NULL,
                lat           INTEGER NOT NULL,
                lon           INTEGER NOT NULL,
                name_ja       TEXT,
                name_en       TEXT,
                name_kana     TEXT,
                name_alt      TEXT,
                brand         TEXT,
                operator      TEXT,
                opening_hours TEXT,
                phone         TEXT,
                website       TEXT,
                attrs         TEXT,
                search        TEXT,
                osm           INTEGER{zh_col}
            )
            """
        )

        cats = sorted({(r["category"], r["subcategory"]) for r in records})
        cat_id = {c: i for i, c in enumerate(cats, start=1)}
        conn.executemany("INSERT INTO categories VALUES(?,?,?)",
                         [(i, c, s) for (c, s), i in cat_id.items()])

        keyed = []
        for r in records:
            lat_i, lon_i = round(r["lat"] * COORD_SCALE), round(r["lon"] * COORD_SCALE)
            cx, cy = grid.cell_xy(lat_i, lon_i)
            keyed.append((cy * grid.cols + cx, lat_i, lon_i, r))
        keyed.sort(key=lambda k: (k[0], cat_id[(k[3]["category"], k[3]["subcategory"])],
                                  k[3]["name_ja"], k[3]["osm_type"], k[3]["osm_id"]))

        rows, seq, prev = [], 0, -1
        for cell, lat_i, lon_i, r in keyed:
            seq = seq + 1 if cell == prev else 0
            prev = cell
            if seq >= (1 << SEQ_BITS):
                raise RuntimeError("1セルの件数が上限を超えました。--cell-m を小さくしてください")
            try:
                tj = json.loads(r["tags_json"])
            except ValueError:
                tj = {}
            attrs = {k: tj[k] for k in ATTRS_KEYS if tj.get(k)}
            nz = lambda s: s or None
            name_zh = r.get("name_zh", "") if zh else ""
            rows.append((
                (cell << SEQ_BITS) | seq, cat_id[(r["category"], r["subcategory"])], lat_i, lon_i,
                nz(r["name_ja"]), nz(r["name_en"]), nz(r["name_kana"]), nz(r["name_alt"]),
                nz(r["brand"]), nz(r["operator"]), nz(r["opening_hours"]), nz(r["phone"]),
                nz(r["website"]),
                json.dumps(attrs, ensure_ascii=False, separators=(",", ":")) if attrs else None,
                nz(search_text(r["name_ja"], r["name_en"], r["name_kana"], r["name_alt"], r["brand"],
                               name_zh)),
                r["osm_id"] * 4 + OSM_TYPE_CODE.get(r["osm_type"], 3),
            ) + ((nz(name_zh),) if zh else ()))
        ncols = 17 if zh else 16
        conn.executemany(f"INSERT INTO places VALUES({','.join('?' * ncols)})", rows)

        if fts:
            conn.execute("CREATE VIRTUAL TABLE places_fts USING fts5(search, content='', "
                         "tokenize='trigram', detail='none')")
            conn.execute("INSERT INTO places_fts(rowid, search) "
                         "SELECT id, search FROM places WHERE search IS NOT NULL")
            conn.execute("INSERT INTO places_fts(places_fts) VALUES('optimize')")

        meta = {
            "schema_version": SCHEMA_VERSION, "coord_scale": COORD_SCALE, "seq_bits": SEQ_BITS,
            "grid_lat0": grid.lat0, "grid_lon0": grid.lon0,
            "grid_cell_lat": grid.cell_lat, "grid_cell_lon": grid.cell_lon,
            "grid_cols": grid.cols, "grid_rows": grid.rows, "has_fts": int(fts),
            "count": len(rows),
        }
        conn.executemany("INSERT INTO meta VALUES(?,?)", list(meta.items()))
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()


# ============================================================
# 検証
# ============================================================

def load_meta(conn) -> dict:
    return dict(conn.execute("SELECT key, value FROM meta"))


def check(path: str, queries: list[str]) -> None:
    conn = sqlite3.connect(path)
    try:
        has_fts = int(load_meta(conn).get("has_fts", 0))
        for q in queries:
            key = search_text(q)
            if has_fts and len(key) >= 3:
                sql = """SELECT p.name_ja, p.name_en, c.category, c.subcategory, p.lat, p.lon
                         FROM places_fts f JOIN places p ON p.id = f.rowid
                         JOIN categories c ON c.id = p.cat
                         WHERE places_fts MATCH ?1 LIMIT 5"""
                arg = '"' + key.replace('"', '""') + '"'
            else:
                sql = """SELECT p.name_ja, p.name_en, c.category, c.subcategory, p.lat, p.lon
                         FROM places p JOIN categories c ON c.id = p.cat
                         WHERE p.search LIKE ?1 LIMIT 5"""
                arg = f"%{key}%"
            rows = conn.execute(sql, (arg,)).fetchall()
            print(f"  「{q}」 → {len(rows)}件" + (" (先頭5件まで)" if len(rows) == 5 else ""))
            for r in rows:
                print("     ", r[:4], (r[4] / COORD_SCALE, r[5] / COORD_SCALE))
    finally:
        conn.close()


def check_near(path: str, lat: float, lon: float, radius: float,
               category: str | None, subcategory: str | None, limit: int = 10) -> None:
    """rowid 範囲（グリッド）で候補を絞り → 実距離で絞り込み → 距離順。アプリ側の検索と同じ流れ。"""
    conn = sqlite3.connect(path)
    try:
        grid = Grid.from_meta(load_meta(conn))
        cat_ids = [i for i, c, s in conn.execute("SELECT id, category, subcategory FROM categories")
                   if (not category or c == category) and (not subcategory or s == subcategory)]
        cat_names = {i: (c, s) for i, c, s in conn.execute("SELECT * FROM categories")}
        cat_filter = f" AND cat IN ({','.join(map(str, cat_ids))})" if (category or subcategory) else ""
        ranges = grid.id_ranges(lat, lon, radius)
        dlat = radius / 111320.0
        dlon = radius / (111320.0 * math.cos(math.radians(lat)))
        box = [round((lat - dlat) * COORD_SCALE), round((lat + dlat) * COORD_SCALE),
               round((lon - dlon) * COORD_SCALE), round((lon + dlon) * COORD_SCALE)]
        sql = " UNION ALL ".join(
            "SELECT name_ja, cat, lat, lon FROM places WHERE id BETWEEN ? AND ?"
            f" AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?{cat_filter}"
            for _ in ranges)
        params = [x for r in ranges for x in (*r, *box)]
        found = []
        cos = math.cos(math.radians(lat))
        for name, cat, la_i, lo_i in conn.execute(sql, params):
            la, lo = la_i / COORD_SCALE, lo_i / COORD_SCALE
            d = math.hypot((la - lat) * 111320.0, (lo - lon) * 111320.0 * cos)
            if d <= radius:
                c, s = cat_names[cat]
                found.append((d, name or f"(名前なし:{s})", c, s))
        found.sort()
        print(f"  ({lat}, {lon}) から {radius:.0f}m 以内: {len(found)}件（rowid範囲 {len(ranges)}本）")
        for d, name, cat, sub in found[:limit]:
            print(f"     {d:6.0f}m  {name}  [{cat}/{sub}]")
    finally:
        conn.close()


# ============================================================
# ビルド
# ============================================================

def build(pbf: str, out: str, bbox, include_bus_stops: bool,
          exclude_sub: set[str], drop_unnamed: bool, fts: bool = False,
          cell_m: float = GRID_CELL_M, atp: dict | None = None,
          gtfs_paths: list[str] | None = None,
          exclude_chains: set[str] | None = None,
          wikidata: dict | None = None, zh: bool = False,
          toilets: dict | None = None, mhlw_dir: str | None = None,
          temples_dir: str | None = None, facilities: dict | None = None,
          medical_report: str | None = None) -> list[dict]:
    gtfs = None
    if gtfs_paths:
        gtfs = load_gtfs_stops(gtfs_paths)
        print(f"GTFS        : {', '.join(gtfs_paths)}（停留所名 {len(gtfs)}）")
    else:
        print("警告: GTFS が見つからないので、GTFS と重複するバスターミナル・地下鉄駅を除けません",
              file=sys.stderr)
    print(f"reading {pbf} (bbox={tuple(bbox)}) ...", flush=True)
    records, st = collect(pbf, bbox, include_bus_stops, exclude_sub, drop_unnamed, gtfs)
    print(f"collected   : {len(records)}  (読込 {st['rows']}行 / 対象外 {st['unclassified']} / "
          f"名前なし除外 {st['unnamed']} / 指定除外 {st['excluded']} / 範囲外 {st['outside']} / "
          f"ID重複 {st['dup_id']} / GTFSと重複 {st['gtfs_dup']} / エラー {st['errors']})")
    if st["gtfs_dup_names"]:
        print("GTFSと重複  : " + " ".join(sorted(st["gtfs_dup_names"])))
    merged_records, merged = dedupe(records)
    print(f"after dedupe: {len(merged_records)}  (node と面の統合 {merged}件)")
    if exclude_chains:
        import place_scope
        before = len(merged_records)
        merged_records = [r for r in merged_records if not (
            (c := place_scope.match_chain(r["name_ja"] or r["name_en"], r["brand"], r["subcategory"]))
            and c.key in exclude_chains)]
        print(f"除外チェーン: {before - len(merged_records)}件（{' '.join(sorted(exclude_chains))}）")
    if atp is not None:
        import atp_places  # --atp のときだけ（chain_sources / place_scope を読む）

        def classify_atp(tags: dict[str, str]) -> Rule | None:
            cls = classify(tags, include_bus_stops)
            return None if cls is None or cls[1] in exclude_sub else cls

        merged_records, summary = atp_places.merge(merged_records, bbox, classify_atp, **atp)
        atp_places.print_summary(summary)
        print(f"after ATP   : {len(merged_records)}")
    # トイレ: OSM の使えないトイレを除き、公式のトイレを優先する（official_toilets.py）
    import official_toilets
    merged_records, ts = official_toilets.drop_nonpublic(merged_records)
    print(f"トイレ      : 使えない OSM のトイレ {ts['access'] + ts['staff']}件を除外"
          f"（access=customers/private/no {ts['access']} / 職員用など {ts['staff']}）")
    if toilets:
        official, skipped = official_toilets.load(toilets["path"], bbox, toilets["dataset"], toilets["operator"])
        merged_records, ms = official_toilets.merge(merged_records, official)
        print(f"公式のトイレ: {ms['official']}件（{toilets['path']}。範囲外・座標なし {skipped}）。"
              f"{official_toilets.MATCH_M:.0f} m 以内の OSM のトイレ {ms['replaced_osm']}件を置き換え、"
              f"OSM に無かったもの {ms['new']}件")
    else:
        print("公式のトイレ: なし（OSM のトイレだけ）")
    # 薬局・病院・診療所: 医療情報ネットの営業時間・診療時間（official_medical.py）
    if mhlw_dir:
        import official_medical
        facs = official_medical.load_all(mhlw_dir, bbox)
        merged_records, ms = official_medical.merge(merged_records, facs)
        print(f"医療情報ネット: {mhlw_dir}")
        near_same = ms.pop("_near_same", [])
        unmatched = ms.pop("_unmatched_osm", [])
        for kind, v in ms.items():
            print(f"  {kind:<9}: {v['total']}件 / 照合 {v['matched']}（時間を入れた {v['hours']}、"
                  f"チェーン公式の営業時間のまま {v['kept_official']}、福祉施設から分類を直した {v['recategorized']}）"
                  f" / 追加 {v['added']}")
        if near_same:
            print(f"  足した施設の 50 m 以内に同じ名前の行: {len(near_same)}件（例: "
                  + "、".join(f"{n}[{i}] ⇔ {sub}（{m} と照合済み）" for n, i, sub, m in near_same[:12]) + "）")
        if unmatched:
            from collections import Counter
            drop = [u for u in unmatched if u["decision"] == "drop"]
            keep = Counter(u["reason"] for u in unmatched if u["decision"] == "keep")
            print(f"  照合できなかった OSM の医療施設 {len(unmatched)}件: 名前が医療機関・薬局（医療情報ネットに無い）"
                  f" {len(drop)}件 / 残す種類 " + "、".join(f"{k} {v}" for k, v in keep.most_common()))
            if medical_report:
                import csv as _csv
                with open(medical_report, "w", encoding="utf-8-sig", newline="") as f:
                    w = _csv.writer(f, delimiter="\t")
                    w.writerow(["decision", "reason", "sub", "name", "nearest_mhlw", "dist_m", "osm"])
                    for u in sorted(unmatched, key=lambda u: (u["decision"], u["reason"], u["sub"], u["name"])):
                        w.writerow([u["decision"], u["reason"], u["sub"], u["name"], u["nearest"],
                                    "" if u["dist_m"] is None else u["dist_m"], u["url"]])
                print(f"  一覧: {medical_report}")
    else:
        print("医療情報ネット: なし（python scripts/opendata_mhlw.py で取得）")
    # 寺・神社: 各寺社の公式サイトの拝観時間・参拝時間（temple_spider.py → official_temples.py）
    if temples_dir:
        import official_temples
        ts = official_temples.merge(merged_records, official_temples.load(temples_dir))
        unmatched = ts.pop("_unmatched")
        print(f"寺社の公式サイト: {temples_dir}")
        print(f"  {ts['total']}件 / 照合 osm {ts['by_osm']}・名前 {ts['by_name']}（時間 {ts['hours']}、"
              f"季節で変わる時間の補足文 {ts['note']}、公式データのまま {ts['kept_official']}）"
              f" / 照合できなかった {ts['unmatched']}"
              + (f"（例: {'、'.join(unmatched[:10])}）" if unmatched else ""))
    else:
        print("寺社の公式サイト: なし（python scripts/temple_spider.py で取得）")
    # 図書館・文化施設・区役所など: 自治体の施設情報一覧の開館時間（official_facilities.py）
    if facilities:
        import official_facilities
        facs, skipped = official_facilities.load(facilities["path"], bbox, facilities["dataset"])
        merged_records, fs = official_facilities.merge(merged_records, facs)
        print(f"自治体の施設情報: {fs['total']}件（{facilities['path']}。範囲外・座標なし {skipped}）/ "
              f"開館時間を直せた {fs['with_hours']}・文だけ {fs['with_note'] - fs['with_hours']} / "
              f"照合 {fs['matched']}（時間を入れた {fs['hours']}、公式の時間のまま {fs['kept_official']}）/ "
              f"追加 {fs['added']}・足さない {fs['skipped']}・近くに同じ名前の行 {fs['same_name']}")
        if fs["examples"]:
            print("  追加の例: " + "、".join(fs["examples"]))
    else:
        print("自治体の施設情報: なし（python scripts/opendata_kyoto_city.py facilities で取得）")
    if wikidata is not None:
        import wikidata_names
        ws = wikidata_names.apply(merged_records, bbox, zh=zh, **wikidata)
        print(f"Wikidata    : 観光地 {ws['target']}件のうち {ws['by_tag'] + ws['by_name']}件を補完"
              f"（wikidataタグ {ws['by_tag']} / 名前と距離 {ws['by_name']}）英語名 +{ws['en']}"
              + (f" / 中国語名 +{ws['zh']}" if zh else ""))
    i18n = load_i18n_names(I18N_NAMES_PATH)
    if i18n:
        hit, unused = apply_i18n_names(merged_records, i18n)
        print(f"翻訳表      : {hit}件に適用（{os.path.basename(I18N_NAMES_PATH)} {len(i18n)}名）")
        if unused:
            print("翻訳表の未使用: " + " ".join(unused))
    import place_terms
    # GTFS の停留所名の公式の英語・中国語も固有名として使う（表には写さない。place_terms.py の説明）
    terms = place_terms.Terms(gtfs_dirs=gtfs_paths)
    if zh and place_terms.to_simplified("京") is None:
        print("警告: OpenCC が無いので、中国語名を字の変換で作れません（pip install opencc）", file=sys.stderr)
    if len(terms):
        ts = place_terms.apply(merged_records, terms, zh=zh)
        print(f"語句の翻訳  : 英語名の空欄 {ts['target']}件のうち {ts['en']}件を組み立て"
              + (f" / 中国語名 +{ts['zh']}（うち OpenCC の字の変換 {ts['zh_cc']}）" if zh else "")
              + f"（{os.path.basename(place_terms.TERMS_PATH)} {len(terms) - terms.gtfs_names}語"
              + f" + GTFS の停留所名 {terms.gtfs_names}）")
        if ts["examples"]:
            print("語句の翻訳の例: " + " / ".join(ts["examples"]))
        if ts["zh_examples"]:
            print("字の変換の例: " + " / ".join(ts["zh_examples"]))
    write_db(out, merged_records, bbox, fts=fts, cell_m=cell_m, zh=zh)

    cat = Counter(r["category"] for r in merged_records)
    print("category:", ", ".join(f"{c}={n}" for c, n in cat.most_common()))
    sub = Counter(f"{r['category']}/{r['subcategory']}" for r in merged_records)
    print("top subcategory:", ", ".join(f"{t}={n}" for t, n in sub.most_common(15)))
    unnamed = sum(1 for r in merged_records if not (r["name_ja"] or r["name_en"]))
    have_en = sum(1 for r in merged_records if r["name_en"])
    have_zh = sum(1 for r in merged_records if r.get("name_zh")) if zh else 0
    have_hours = sum(1 for r in merged_records if r["opening_hours"])
    zh_note = f"name_zh あり {have_zh} / " if zh else ""
    print(f"名前なし {unnamed} / name_en あり {have_en} / {zh_note}"
          f"opening_hours あり {have_hours} "
          f"(全 {len(merged_records)})")
    print(f"wrote {out} ({os.path.getsize(out) / 1024:.0f} KB)")
    return merged_records


def mhlw_source(path: str | None) -> str | None:
    """医療情報ネットの取得フォルダ。path が無ければ取得済みの最新、それも無ければ None。"""
    if path:
        return path
    import official_medical
    return official_medical.latest_dir()


def city_facilities_source(path: str | None) -> dict | None:
    """自治体の施設情報一覧の CSV と、その出どころ。都市の設定の opendata_portal の datasets.facilities を見る。
    path が無ければ取得済みの最新を使い、それも無ければ None。"""
    import opendata_http
    conf = CITY.get("opendata_portal") or {}
    spec = (conf.get("datasets") or {}).get("facilities")
    if not spec:
        return None
    if not path:
        latest = opendata_http.latest_dir(os.path.join(opendata_http.DEFAULT_ROOT, conf["key"], "facilities"))
        path = latest and os.path.join(latest, "facilities.csv")
    if not path or not os.path.exists(path):
        print("注意: 施設情報一覧の CSV がありません（python scripts/opendata_kyoto_city.py facilities で取得）",
              file=sys.stderr)
        return None
    return dict(path=path, dataset=f"{conf['key']}/{spec['id']}")


def temples_source(path: str | None) -> str | None:
    """寺社の公式サイトの取得フォルダ。path が無ければ取得済みの最新、それも無ければ None。"""
    if path:
        return path
    import official_temples
    return official_temples.latest_dir()


def official_toilets_source(path: str | None) -> dict | None:
    """公式のトイレの CSV と、その出どころ（データセット・管理者）。都市の設定の opendata_portal の
    datasets.toilets を見る。path が無ければ取得済みの最新を使い、それも無ければ None。"""
    import opendata_http
    conf = CITY.get("opendata_portal") or {}
    spec = (conf.get("datasets") or {}).get("toilets")
    if not spec:
        return None
    if not path:
        latest = opendata_http.latest_dir(os.path.join(opendata_http.DEFAULT_ROOT, conf["key"], "toilets"))
        path = latest and os.path.join(latest, "toilets.csv")
    if not path or not os.path.exists(path):
        print("注意: 公式のトイレの CSV がありません（python scripts/opendata_kyoto_city.py toilets で取得）",
              file=sys.stderr)
        return None
    return dict(path=path, dataset=f"{conf['key']}/{spec['id']}", operator=spec.get("operator", ""))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pbf", nargs="?", default=CITY["osm_pbf"],
                    help=f"入力 .osm.pbf（pyrosm は pbf のみ対応。既定 {CITY['osm_pbf']}）")
    city_config.add_city_argument(ap)
    ap.add_argument("-o", "--out", default=CITY["master_places_db"],
                    help=f"施設DB（SQLite。マスターでアプリには入れない。既定 {CITY['master_places_db']}）")
    ap.add_argument("--install", default=city_config.asset("places", CITY), metavar="PATH",
                    help="DB から作るアプリ同梱の施設バイナリ（KPL1。places_bin.py）の出力先"
                         f"（既定 {city_config.asset('places', CITY)}）")
    ap.add_argument("--no-install", action="store_true", help="施設バイナリを作らない（DB だけ作る）")
    ap.add_argument("--bbox", type=float, nargs=4,
                    metavar=("LON_MIN", "LAT_MIN", "LON_MAX", "LAT_MAX"),
                    default=DEFAULT_BBOX, help=f"対象範囲（既定: 都市の設定 places_bbox {DEFAULT_BBOX}）")
    ap.add_argument("--include-bus-stops", action="store_true",
                    help="OSMのバス停も入れる（既定は入れない。バス停名はGTFS側で解決されるため）")
    ap.add_argument("--exclude-sub", nargs="*", default=sorted(DEFAULT_EXCLUDE_SUB), metavar="SUB",
                    help="除外する subcategory（既定: " + " ".join(sorted(DEFAULT_EXCLUDE_SUB)) +
                         "。指定すると置き換わる。--exclude-sub だけ書くと何も除外しない）")
    ap.add_argument("--drop-unnamed", action="store_true",
                    help="公共設備も含め、名前のない要素をすべて捨てる")
    ap.add_argument("--fts", action="store_true",
                    help="trigram 全文索引を作る（3文字以上の名前検索が速くなる。DBは大きくなる。"
                         "アプリ側に FTS5 対応の SQLite（sqlite3_flutter_libs 等）が必要）")
    ap.add_argument("--cell-m", type=float, default=GRID_CELL_M, help="周辺検索グリッドのセル寸法(m)")
    ap.add_argument("--exclude-chain", nargs="*", default=sorted(DEFAULT_EXCLUDE_CHAINS), metavar="KEY",
                    help="入れないチェーン（place_scope.CHAINS の key。既定: "
                         + " ".join(sorted(DEFAULT_EXCLUDE_CHAINS)) + "）")
    ap.add_argument("--gtfs", nargs="*", metavar="DIR",
                    help="重複を除く GTFS（フォルダか stops.txt）。既定: 時刻表に入れた "
                         "各フィードの最新フォルダ（data/<dir_prefix>-YYYYMMDD）。--gtfs だけ書くと重複を除かない")
    ap.add_argument("--atp", action="store_true",
                    help="AllThePlaces で取れるチェーン店を、OSM ではなく ATP の公式店舗データにする")
    ap.add_argument("--atp-run", default="latest", help="ATP の実行ID（既定: 最新）")
    ap.add_argument("--atp-cache", default=os.path.join("data", "master", "atp"),
                    help="ATP のキャッシュ置き場（実行IDごとのフォルダ）")
    ap.add_argument("--atp-offline", action="store_true", help="ATP をダウンロードせずキャッシュだけ使う")
    ap.add_argument("--spiders", default=os.path.join("data", "master", "spiders"),
                    help="自前のスパイダー（chain_spiders.py）の出力先。新しい日付のフォルダから使う")
    ap.add_argument("--wikidata", action="store_true",
                    help="観光地の英語名・中国語名の空欄を Wikidata のラベルで埋める（wikidata_names.py）")
    ap.add_argument("--wikidata-cache", default=os.path.join("data", "master", "wikidata"),
                    help="Wikidata のキャッシュ置き場")
    ap.add_argument("--wikidata-offline", action="store_true",
                    help="Wikidata を取りに行かずキャッシュだけ使う")
    ap.add_argument("--zh", action="store_true",
                    help="中国語名の列 name_zh を作り、検索用文字列にも入れる（既定は入れない。アプリは中国語非対応）")
    ap.add_argument("--official-toilets", metavar="CSV",
                    help="公式のトイレの一覧（opendata_kyoto_city.py の toilets.csv）。既定: "
                         "data/master/opendata/<都市の opendata_portal の key>/toilets/ の最新の日付のもの"
                         "（無ければ OSM のトイレだけ）")
    ap.add_argument("--no-official-toilets", action="store_true", help="公式のトイレを使わない")
    ap.add_argument("--mhlw", metavar="DIR",
                    help="医療情報ネットの取得フォルダ（opendata_mhlw.py の出力）。既定: "
                         "data/master/opendata/mhlw/ の最新の時点（無ければ使わない）")
    ap.add_argument("--no-mhlw", action="store_true", help="医療情報ネットを使わない")
    ap.add_argument("--medical-report", metavar="TSV",
                    help="医療情報ネットと照合できなかった OSM の医療施設の一覧（消す候補・残す種類）を書き出す")
    ap.add_argument("--temples", metavar="DIR",
                    help="寺社の公式サイトの取得フォルダ（temple_spider.py の出力）。既定: "
                         "data/master/temples/ の最新の日付（無ければ使わない）")
    ap.add_argument("--no-temples", action="store_true", help="寺社の公式サイトの拝観時間を使わない")
    ap.add_argument("--city-facilities", metavar="CSV",
                    help="自治体の施設情報一覧（opendata_kyoto_city.py の facilities.csv）。既定: "
                         "data/master/opendata/<都市の opendata_portal の key>/facilities/ の最新の日付のもの")
    ap.add_argument("--no-city-facilities", action="store_true", help="自治体の施設情報一覧を使わない")
    ap.add_argument("--check", nargs="*", default=[], metavar="WORD", help="生成後に名前で引いてみる語")
    ap.add_argument("--near", type=float, nargs=2, metavar=("LAT", "LON"),
                    help="生成後にグリッド(rowid範囲)で周辺検索を試す座標")
    ap.add_argument("--radius", type=float, default=500.0, help="--near の半径(m)")
    ap.add_argument("--category", help="--near の category 絞り込み")
    ap.add_argument("--subcategory", help="--near の subcategory 絞り込み")
    args = ap.parse_args()

    if not os.path.exists(args.pbf):
        print(f"入力が見つかりません: {args.pbf}", file=sys.stderr)
        return 1
    atp = (dict(run=args.atp_run, cache_root=args.atp_cache, offline=args.atp_offline, own_root=args.spiders)
           if args.atp else None)
    records = build(args.pbf, args.out, tuple(args.bbox), args.include_bus_stops,
                    set(args.exclude_sub), args.drop_unnamed, args.fts, args.cell_m, atp,
                    default_gtfs() if args.gtfs is None else args.gtfs, set(args.exclude_chain),
                    dict(cache_dir=args.wikidata_cache, offline=args.wikidata_offline)
                    if args.wikidata else None, args.zh,
                    None if args.no_official_toilets else official_toilets_source(args.official_toilets),
                    None if args.no_mhlw else mhlw_source(args.mhlw),
                    None if args.no_temples else temples_source(args.temples),
                    None if args.no_city_facilities else city_facilities_source(args.city_facilities),
                    args.medical_report)
    if not records:
        print("警告: 1件も採用されませんでした。bbox と入力ファイルを確認してください。", file=sys.stderr)
        return 2
    if args.zh and not args.no_install:
        print("注意: --zh の中国語名はアプリ同梱の施設バイナリには入りません（アプリは中国語非対応）")
    if not args.no_install:
        import places_bin
        rep = places_bin.install(args.out, args.install)
        print(f"施設バイナリ: {args.install} {rep['count']} 件 {rep['bytes'] / 1024:.0f} KB"
              f"（DB {os.path.getsize(args.out) / 1024:.0f} KB）")
    if args.check:
        print("check:")
        check(args.out, args.check)
    if args.near:
        print("near:")
        check_near(args.out, args.near[0], args.near[1], args.radius,
                   args.category, args.subcategory)
    return 0


if __name__ == "__main__":
    sys.exit(main())