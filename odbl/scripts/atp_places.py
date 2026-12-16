#!/usr/bin/env python3
"""AllThePlaces（ATP）の公式店舗データを施設DBに取り込む（osm_sqlite.py --atp と chain_check.py から使う）。

ATP は各チェーンの公式店舗検索を週1回巡回し、結果を CC0 で公開している。
chain_sources.py で method="atp" かつ status="ok" のチェーンは、OSM ではなく ATP を正とする:
  - そのチェーンの OSM の行（place_scope.scope_of が chain と判定したもの）は捨てる
  - 代わりに ATP の店舗を入れる（範囲は施設DBと同じ bbox）
  - 看板替え前のブランド（place_scope.DEFUNCT）で、看板替え先が ATP のチェーンなら、その OSM の行も捨てる
取り込むのは事実の項目だけ（店名・ブランド・分類・座標・営業時間・電話・店舗ページURL）。
住所・説明文・画像は入れない。

店舗とは別の設備（SEPARATE_SUBS: 店舗外 ATM など）は、ATP にその分類の店舗があるときだけ置き換える。
例えば銀行の ATP データが支店だけなら、OSM にある同じ銀行の ATM は OSM のまま残る。

OSM 側の行と照合（chain_check と同じ基準）できた ATP の店舗は、ATP に無い項目
（name_en・name_kana・attrs の wheelchair など）を OSM の値で補う。

取得が壊れた週に全店が消えないよう、チェーンごとに健全性を確かめる
（ATP 件数が OSM 件数の MIN_ATP_RATIO 未満、または照合率が MIN_FOUND_RATE 未満なら不合格）。
不合格なら、キャッシュにある古い実行を新しい順に試し、どれも不合格なら OSM のまま残す。

ATP に無いチェーンは、自前のスパイダー（chain_spiders.py）の出力
data/master/spiders/<日付>/<チェーン key>.geojson を同じように取り込む（新しい日付から試す）。

ATP のキャッシュは data/master/atp/<実行ID>/<スパイダー名>.geojson（data/ は公開しない）。
施設DBの osm 列は、ATP の店舗では hash60(ATP の feature id) * 4 + 3（型 3 = ATP）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from typing import Callable, NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chain_sources  # noqa: E402
import place_scope  # noqa: E402

ATP_LATEST = chain_sources.ATP_LATEST
ATP_OUTPUT = "https://alltheplaces-data.openaddresses.io/runs/{run}/output/{spider}.geojson"
USER_AGENT = "zerogiga-map-kyoto-data-script/1.0 (offline transit app)"
DOWNLOAD_INTERVAL_S = 2.0
DEFAULT_CACHE = os.path.join("data", "master", "atp")
DEFAULT_OWN = os.path.join("data", "master", "spiders")   # chain_spiders.py の出力

# 照合半径（m）。大型店・銀行は OSM の代表点（建物の内側の点）と公式の座標がずれやすい
DEFAULT_RADIUS_M = 100.0
RADIUS_BY_KIND = {"super": 200.0, "retail": 200.0, "bank": 150.0, "fuel": 150.0,
                  "hotel": 150.0, "parking": 80.0, "bikeshare": 60.0}
NEAR_M = 300.0         # 半径〜この距離は判定保留（near）。駅・モール内の店は座標がずれやすい
NAME_MATCH_M = 1000.0  # 支店名まで一致すれば、この距離までは同じ店とみなす
MIN_ATP_RATIO = 0.5    # ATP 件数 / OSM 件数 がこれ未満なら取得が壊れているとみなす
MIN_FOUND_RATE = 0.4   # OSM の店のうち found の割合がこれ未満なら座標か絞り込みがおかしい
MIN_OSM_FOR_RATE = 5   # 照合率の判定はこの件数以上のチェーンだけ（少ないと偶然に左右される）
BBOX_MARGIN_DEG = 0.01

ATP_TYPE = "atp"       # 施設DBのレコードの osm_type（write_db で型コード 3 になる）

# ATP の properties から施設DBに入れるもの（事実の項目だけ）
FACT_KEYS = [
    "amenity", "shop", "tourism", "leisure", "healthcare", "office",
    "brand", "brand:ja", "brand:en", "operator", "operator:ja",
    "opening_hours", "phone", "website",
    "cuisine", "wheelchair", "drive_through", "takeaway", "fee", "capacity", "sport",
]


# ============================================================
# 取得
# ============================================================

def http_get(url: str, timeout: float = 300.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


def cached_runs(cache_root: str) -> list[str]:
    """キャッシュにある実行ID（新しい順）。"""
    if not os.path.isdir(cache_root):
        return []
    return sorted((d for d in os.listdir(cache_root)
                   if os.path.isdir(os.path.join(cache_root, d))), reverse=True)


def resolve_run(run: str, cache_root: str, offline: bool) -> str:
    if run != "latest":
        return run
    if offline:
        runs = cached_runs(cache_root)
        if not runs:
            raise SystemExit(f"--offline ですがキャッシュがありません: {cache_root}")
        return runs[0]
    return json.loads(http_get(ATP_LATEST, 60))["run_id"]


def load_spider(spider: str, run: str, cache_root: str, offline: bool) -> list[dict] | None:
    """スパイダーの GeoJSON の features を（キャッシュから）読む。取れなければ None。"""
    cache_dir = os.path.join(cache_root, run)
    path = os.path.join(cache_dir, f"{spider}.geojson")
    if not os.path.exists(path):
        if offline:
            return None
        os.makedirs(cache_dir, exist_ok=True)
        url = ATP_OUTPUT.format(run=run, spider=spider)
        print(f"  取得: {run}/{spider} ... ", end="", flush=True)
        try:
            data = http_get(url)
        except Exception as e:  # noqa: BLE001  取れないスパイダーは健全性で不合格になる
            print(f"失敗 ({e})")
            return None
        tmp = path + ".part"
        with open(tmp, "wb") as fp:
            fp.write(data)
        os.replace(tmp, path)
        print(f"{len(data) / 1024 / 1024:.1f} MiB")
        time.sleep(DOWNLOAD_INTERVAL_S)
    try:
        with open(path, encoding="utf-8") as fp:
            return json.load(fp).get("features", [])
    except ValueError:
        return None


def atp_sources() -> dict[str, "chain_sources.Source"]:
    """ATP を使うチェーン（key → Source）。"""
    return {s.key: s for s in chain_sources.SOURCES if s.method == "atp" and s.status == "ok"}


def brand_matches(props: dict, want: str | None) -> bool:
    if want is None:
        return True
    for k in ("brand", "brand:ja", "brand:en"):
        if props.get(k) == want:
            return True
    name = props.get("name") or props.get("name:ja") or ""
    return name.startswith(want)


def atp_points(features: list[dict], bbox, want_brand: str | None,
               margin: float = BBOX_MARGIN_DEG) -> list[dict]:
    """bbox（＋余白）に入る Point を、照合用の dict にする。元の properties は "props" に残す。"""
    lo0, la0, lo1, la1 = bbox
    out = []
    for f in features:
        g = f.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        lon, lat = g["coordinates"][:2]
        if not (lo0 - margin <= lon <= lo1 + margin and la0 - margin <= lat <= la1 + margin):
            continue
        p = f.get("properties") or {}
        if not brand_matches(p, want_brand):
            continue
        out.append({
            "lat": lat, "lon": lon,
            "name": " ".join(filter(None, (p.get("name") or p.get("name:ja"), p.get("branch")))),
            "addr": p.get("addr:full") or "",
            "ref": p.get("ref") or "", "website": p.get("website") or "",
            "fid": f.get("id") or p.get("@spider", "") + ":" + str(p.get("ref") or ""),
            "props": p,
        })
    return out


def chain_points(raw: dict[str, list[dict] | None], key: str, src, bbox) -> list[dict] | None:
    """チェーン key の ATP 店舗。スパイダーが取れていなければ None。"""
    feats = raw.get(src.atp)
    if feats is None:
        return None
    pts = atp_points(feats, bbox, src.atp_brand)
    # lawson は NATURAL LAWSON も含める（atp_brand で LAWSON だけに絞っているため追加）
    if key == "lawson":
        pts += atp_points(feats, bbox, "NATURAL LAWSON")
    return pts


# ============================================================
# 照合
# ============================================================

def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _nkey(s: str) -> str:
    return re.sub(r"[\s　・\-ー－()（）]", "", unicodedata.normalize("NFKC", s or "").lower())


def branch_of(name: str, chain: "place_scope.Chain") -> str:
    """OSM の名前からチェーン名を除いた支店名（例: 'ファミリーマート 近鉄大久保駅店' → '近鉄大久保駅店'）。"""
    n = _nkey(name)
    for a in sorted((_nkey(x) for x in chain.aliases + (chain.label,)), key=len, reverse=True):
        if a and n.startswith(a):
            return n[len(a):]
    return ""


def name_match(lat: float, lon: float, branch: str, pts: list[dict]) -> tuple[float, dict | None]:
    """支店名が ATP の名前に含まれる店を NAME_MATCH_M 以内で探す（支店名が短すぎるものは使わない）。"""
    if len(branch) < 2:
        return math.inf, None
    best, hit = math.inf, None
    for p in pts:
        if branch in _nkey(p["name"]):
            d = haversine_m(lat, lon, p["lat"], p["lon"])
            if d <= NAME_MATCH_M and d < best:
                best, hit = d, p
    return best, hit


def nearest(lat: float, lon: float, pts: list[dict]) -> tuple[float, dict | None]:
    best, hit = math.inf, None
    # 粗い矩形で絞ってから距離を測る（各チェーン数百件なので索引は不要）
    dlat = 0.02
    dlon = 0.02 / max(0.1, math.cos(math.radians(lat)))
    for p in pts:
        if abs(p["lat"] - lat) > dlat or abs(p["lon"] - lon) > dlon:
            continue
        d = haversine_m(lat, lon, p["lat"], p["lon"])
        if d < best:
            best, hit = d, p
    return best, hit


def radius_of(chain: "place_scope.Chain") -> float:
    return RADIUS_BY_KIND.get(chain.kind, DEFAULT_RADIUS_M)


def judge(lat: float, lon: float, name: str, chain: "place_scope.Chain",
          pts: list[dict]) -> tuple[str, float, dict | None]:
    """OSM の1店を ATP と照合する → (found / near / missing, 距離, 一番近い ATP 店舗)。"""
    d, hit = nearest(lat, lon, pts)
    if d <= radius_of(chain):
        return "found", d, hit
    nd, nhit = name_match(lat, lon, branch_of(name, chain), pts)
    if nhit is not None:
        return "found", nd, nhit
    return ("near" if d <= NEAR_M else "missing"), d, hit


def health(n_osm: int, n_atp: int, n_found: int) -> str:
    """チェーンの ATP データが信用できるか: ok / unreliable。"""
    if n_atp == 0 or n_atp < MIN_ATP_RATIO * n_osm:
        return "unreliable"
    if n_osm >= MIN_OSM_FOR_RATE and n_found / n_osm < MIN_FOUND_RATE:
        return "unreliable"
    return "ok"


# ============================================================
# 施設DBのレコードへの変換
# ============================================================

def atp_key(fid: str) -> int:
    """ATP の feature id → 60bit の安定キー（施設DBの osm 列は これ * 4 + 3）。"""
    return int(hashlib.sha1(fid.encode("utf-8")).hexdigest()[:15], 16)


# 支店名の末尾の注記（例: 'ガスト 宇治槇島店（から好し取扱店）'）
_NOTE_RE = re.compile(r"\s*[（(][^（）()]*取扱[^（）()]*[）)]$")


def _join(base: str, branch: str) -> str:
    """'ファミリーマート' + '近鉄大久保駅店' → 'ファミリーマート 近鉄大久保駅店'。
    支店名がブランド名で始まる（'松のや' + '松のや 京都南インター店'）・ブランド名が支店名を含むときは重ねない。"""
    base, branch = (base or "").strip(), _NOTE_RE.sub("", (branch or "").strip())
    if not branch:
        return base
    if not base:
        return branch
    nb, nr = _nkey(base), _nkey(branch)
    if nr in nb:
        return base
    if nr.startswith(nb):
        return branch
    return f"{base} {branch}"


def brand_keys(p: dict) -> set[str]:
    """ATP の店舗のブランド名（正規化済み）。同じスパイダーに入っている別ブランド
    （ウエルシアの「コクミン」、しまむらの「アベイル」など）を OSM 側から消すのに使う。"""
    keys = ["brand", "brand:ja", "brand:en"]
    if p.get("branch") or p.get("branch:ja"):  # 支店名が別にあるときだけ name はブランド名
        keys += ["name", "name:ja"]
    out = {_nkey(p.get(k) or "") for k in keys}
    return {k for k in out if len(k) >= 3}


def atp_names(p: dict) -> tuple[str, str, str]:
    """(name_ja, name_en, brand)。ATP は店名をブランド名と支店名（branch）に分けて持つことが多い。"""
    brand = (p.get("brand:ja") or p.get("brand") or "").strip()
    base = (p.get("name:ja") or p.get("brand:ja") or p.get("name") or p.get("brand") or "").strip()
    ja = _join(base, p.get("branch:ja") or p.get("branch") or "")
    en_base = (p.get("name:en") or p.get("brand:en") or "").strip()
    en_branch = (p.get("branch:en") or "").strip()
    en = _join(en_base, en_branch) if en_base else ""
    return ja, en, brand


def _tags_of(p: dict) -> dict[str, str]:
    return {k: str(p[k]).strip() for k in FACT_KEYS if p.get(k) not in (None, "")}


def to_record(pt: dict, rule: tuple[str, str]) -> dict:
    p = pt["props"]
    ja, en, brand = atp_names(p)
    tags = _tags_of(p)
    rec = dict(
        osm_type=ATP_TYPE, osm_id=atp_key(pt["fid"]),
        name_ja=ja, name_en=en, name_kana="", name_alt="",
        name_zh=(p.get("name:zh-Hans") or p.get("name:zh") or "").strip(),
        category=rule[0], subcategory=rule[1],
        lat=float(pt["lat"]), lon=float(pt["lon"]),
        brand=brand,
        operator=tags.get("operator:ja") or tags.get("operator", ""),
        opening_hours=tags.get("opening_hours", ""),
        phone=tags.get("phone", ""),
        website=tags.get("website", ""),
        tags_json=json.dumps(tags, ensure_ascii=False, sort_keys=True),
        extent_m=0.0,
    )
    # 英語名がブランド名だけ（'FamilyMart'）なら、照合できた OSM の英語名（支店名入り）を優先する
    rec["_en_weak"] = bool(en) and not (p.get("name:en") or p.get("branch:en"))
    return rec


def _fill_from_osm(rec: dict, osm: dict) -> None:
    """ATP に無い項目だけ OSM の値で補う（店名・座標・営業時間などは ATP のまま）。"""
    for k in ("name_en", "name_kana", "name_zh"):
        if osm.get(k) and (not rec.get(k) or (k == "name_en" and rec.get("_en_weak"))):
            rec[k] = osm[k]
    try:
        a, b = json.loads(rec["tags_json"]), json.loads(osm["tags_json"])
    except ValueError:
        return
    for k, v in b.items():
        if k in FACT_KEYS and k not in a:
            a[k] = v
    rec["tags_json"] = json.dumps(a, ensure_ascii=False, sort_keys=True)


# ============================================================
# OSM のレコードを ATP で置き換える
# ============================================================

def _osm_scope(r: dict):
    return place_scope.scope_of(r["category"], r["subcategory"], r["name_ja"] or r["name_en"],
                                r["brand"])


def replaces(row: dict, subs: set[tuple[str, str]]) -> bool:
    """OSM の行を ATP の店舗で置き換えるか。店舗とは別の設備（銀行の店舗外 ATM など）は、
    ATP にその分類の店舗があるときだけ置き換える。"""
    rule = (row["category"], row["subcategory"])
    return rule in subs or row["subcategory"] not in SEPARATE_SUBS


# 店舗とは別に数える設備（ATP のデータが店舗だけなら OSM のまま残す）
SEPARATE_SUBS = {"atm", "charging_station", "car_wash"}


class Provider(NamedTuple):
    """チェーンの公式データの取得元。ATP（atp_brand で絞る）か自前のスパイダー（chain_spiders.py）。"""
    kind: str            # "atp" / "own"
    spider: str          # GeoJSON のファイル名（拡張子なし）
    atp_brand: str | None
    cache_root: str
    runs: list[str]      # 試す実行（新しい順）
    offline: bool

    @property
    def atp(self) -> str:  # chain_points が Source と同じように読むため
        return self.spider


def _try_run(key: str, prov: Provider, chain, run: str, raw_cache: dict,
             bbox, osm_rows: list[dict], classify: Callable, fallback_rule) -> dict:
    """1つの実行の公式データで、チェーン key を置き換えられるか調べる（"ok" が合否）。"""
    ck = (prov.cache_root, run, prov.spider)
    if ck not in raw_cache:
        raw_cache[ck] = load_spider(prov.spider, run, prov.cache_root, prov.offline)
    pts = chain_points({prov.spider: raw_cache[ck]}, key, prov, bbox)
    if pts is None:
        return {"ok": False, "why": "取得できない", "n_atp": 0}

    # 施設DBの範囲（余白なし）に入るものだけ入れる。照合は余白込みで行う（境界の店のため）
    lo0, la0, lo1, la1 = bbox
    rules = {}
    for p in pts:
        tags = {k: str(v) for k, v in p["props"].items() if isinstance(v, (str, int, float))}
        # 分類タグが無い店だけ OSM の分類で代用する（タグがあって None なのは施設DBから除く分類）
        has_cat = any(k in tags for k in ("amenity", "shop", "tourism", "leisure", "healthcare", "office"))
        rules[id(p)] = classify(tags) or (None if has_cat else fallback_rule)
    subs = {r for r in rules.values() if r}
    if not subs:
        # 施設DBから除く分類だけのチェーン（駐車場など）は置き換えるものが無い
        excluded = all(any(k in p["props"] for k in ("amenity", "shop", "tourism", "leisure")) for p in pts)
        return {"ok": False, "why": "除外する分類" if pts and excluded else "分類できない",
                "n_atp": len(pts)}
    target = [r for r in osm_rows if replaces(r, subs)]
    found = 0
    pairs = []
    for r in target:
        v, d, hit = judge(r["lat"], r["lon"], r["name_ja"] or r["name_en"], chain, pts)
        if v == "found":
            found += 1
            pairs.append((d, r, hit))
    inside = [p for p in pts if rules[id(p)] and lo0 <= p["lon"] <= lo1 and la0 <= p["lat"] <= la1]
    st = health(len(target), len(pts), found)
    return {"ok": st == "ok", "why": st, "run": run, "pts": inside, "rules": rules, "subs": subs,
            "pairs": pairs, "n_osm": len(target), "n_atp": len(pts), "found": found,
            "unclassified": sum(1 for p in pts if not rules[id(p)])}


def providers(run: str, cache_root: str, offline: bool, own_root: str,
              log: Callable[[str], None]) -> dict[str, Provider]:
    """チェーン key → 公式データの取得元。ATP を優先し、ATP に無いものは自前のスパイダーの出力。"""
    run = resolve_run(run, cache_root, offline)
    runs = [run] + [r for r in cached_runs(cache_root) if r < run]
    out = {k: Provider("atp", s.atp, s.atp_brand, cache_root, runs, offline)
           for k, s in atp_sources().items()}
    own_runs = cached_runs(own_root)
    if own_runs:
        import chain_spiders
        for sp in chain_spiders.SPIDERS:
            if sp.key not in out:
                out[sp.key] = Provider("own", sp.key, None, own_root, own_runs, True)
    n_own = sum(1 for p in out.values() if p.kind == "own")
    log(f"公式データ: ATP 実行 {run}（不合格のチェーンは古い実行 {len(runs) - 1} 件を試す）"
        f" {len(out) - n_own} チェーン / 自前のスパイダー {n_own} チェーン"
        + (f"（{own_runs[0]} ほか {len(own_runs) - 1} 回分）" if own_runs else f"（出力なし: {own_root}）"))
    return out


def merge(records: list[dict], bbox, classify: Callable[[dict], tuple[str, str] | None], *,
          run: str = "latest", cache_root: str = DEFAULT_CACHE, offline: bool = False,
          own_root: str = DEFAULT_OWN,
          log: Callable[[str], None] = print) -> tuple[list[dict], list[tuple]]:
    """records（osm_sqlite の dedupe 後）のうち、公式データ（ATP・自前のスパイダー）のあるチェーンを
    公式の店舗に置き換える。classify(tags) は OSM タグ → (category, subcategory)。
    戻り値は (新しい records, チェーンごとの集計)。"""
    sources = providers(run, cache_root, offline, own_root, log)
    chains = {c.key: c for c in place_scope.CHAINS}

    by_chain: dict[str, list[dict]] = defaultdict(list)     # chain key → OSM の行
    defunct_of: dict[str, list[dict]] = defaultdict(list)   # 看板替え先 key → 旧ブランドの OSM の行
    for r in records:
        scope, hit = _osm_scope(r)
        if scope == "chain" and hit.key in sources:
            by_chain[hit.key].append(r)
        elif scope == "defunct" and hit.successor in sources:
            defunct_of[hit.successor].append(r)

    # place_scope のどのチェーンにも当たらない OSM の行（別ブランドの照合用。正規化は1回だけ）
    others = []
    for r in records:
        scope, _ = _osm_scope(r)
        if scope == "other" and r["subcategory"] not in place_scope.ANCILLARY_SUBS:
            others.append((r, _nkey(r["brand"]), _nkey(r["name_ja"] or r["name_en"])))

    raw_cache: dict = {}
    seen: set = set()
    drop: set[int] = set()
    added: list[dict] = []
    summary = []
    for key in sorted(sources, key=lambda k: (chains[k].priority, k)):
        prov, chain, osm_rows = sources[key], chains[key], by_chain.get(key, [])
        # ATP に分類タグが無い店は、OSM で一番多い分類を使う
        common = Counter((r["category"], r["subcategory"]) for r in osm_rows).most_common(1)
        fallback_rule = common[0][0] if common else None
        res = None
        tried = []
        for rn in prov.runs:
            res = _try_run(key, prov, chain, rn, raw_cache, bbox, osm_rows, classify, fallback_rule)
            tried.append(f"{rn}:{res['why']}")
            if res["ok"]:
                break
        if not res or not res["ok"]:
            skipped = res is not None and res["why"] == "除外する分類"
            summary.append((chain, "skip" if skipped else "osm", len(osm_rows),
                            res["n_atp"] if res else 0, 0, 0, 0, prov.kind + " " + " ".join(tried)))
            continue

        subs = res["subs"]
        replaced = [r for r in osm_rows + defunct_of.get(key, []) if replaces(r, subs)]
        # 同じスパイダーに入っている別ブランドの店（OSM では place_scope のチェーンに当たらない）
        known = {_nkey(a) for a in chain.aliases + (chain.label,)}
        brands = set().union(*(brand_keys(p["props"]) for p in res["pts"])) - known if res["pts"] else set()
        cats = {c for c, _ in subs}
        extra = Counter()
        if brands:
            for r, nb, nn in others:
                if r["category"] not in cats or not replaces(r, subs):
                    continue
                b = nb if nb in brands else next((b for b in brands if nn.startswith(b)), None)
                # 'ドラッグストア ダックス' のように途中にブランド名があるものは、ATP の店が近くにあるときだけ
                if not b:
                    b = next((b for b in brands if b in nn), None)
                    if b and nearest(r["lat"], r["lon"], res["pts"])[0] > NEAR_M:
                        b = None
                if b:
                    replaced.append(r)
                    extra[b] += 1
        drop.update(id(r) for r in replaced)

        # 照合できた OSM の行で、ATP に無い項目を補う（1つの ATP 店舗に1つの OSM 行。近い順）
        new = {id(p): to_record(p, res["rules"][id(p)]) for p in res["pts"]}
        used: set[int] = set()
        for d, r, hit in sorted(res["pairs"], key=lambda x: x[0]):
            if id(hit) in new and id(hit) not in used:
                used.add(id(hit))
                _fill_from_osm(new[id(hit)], r)
        # 同じ店が2回出てくるスパイダーへの備え（同じキー or 同じ名前・ほぼ同じ座標。チェーンをまたいで見る）
        kept = []
        for rec in new.values():
            k1 = rec["osm_id"]
            k2 = (rec["name_ja"], round(rec["lat"], 4), round(rec["lon"], 4))
            if k1 in seen or k2 in seen:
                continue
            seen.update((k1, k2))
            rec.pop("_en_weak", None)
            kept.append(rec)
        added += kept
        subs_n = Counter(r["subcategory"] for r in kept)
        note = " ".join(f"{k}={v}" for k, v in subs_n.most_common())
        if kept:
            note += f"  例: {kept[0]['name_ja']}"
        if extra:
            note += "  別ブランド: " + " ".join(f"{b}={n}" for b, n in extra.most_common())
        summary.append((chain, prov.kind if res["run"] == prov.runs[0] else f"{prov.kind}({res['run']})",
                        len(replaced), len(kept), res["found"], res["unclassified"],
                        res["n_osm"], note))

    out = [r for r in records if id(r) not in drop] + added
    return out, summary


def print_summary(summary: list[tuple], log: Callable[[str], None] = print) -> None:
    def pad(s: str, w: int) -> str:
        return s + " " * max(0, w - sum(2 if ord(ch) > 0x2E7F else 1 for ch in s))
    log(f"  {pad('チェーン', 22)} {'採用':<8} {'OSM削除':>7} {'公式追加':>8} {'照合':>5} {'分類不明':>8}"
        "  （採用: atp = AllThePlaces / own = 自前のスパイダー。括弧は古い実行・日付を使ったもの）")
    for chain, used, n_drop, n_add, found, uncls, n_osm, note in summary:
        if used in ("osm", "skip"):
            label = "OSMのまま" if used == "osm" else "対象外"
            log(f"  {pad(chain.label, 22)} {pad(label, 8)} {'':>7} {'':>8} {'':>5} {'':>8}  ({note})")
        else:
            log(f"  {pad(chain.label, 22)} {used:<8} {n_drop:>7} {n_add:>8} {found:>5} {uncls:>8}  {note}")
    rows = [s for s in summary if s[1] not in ("osm", "skip")]
    n_osm = sum(1 for s in summary if s[1] == "osm")
    log(f"  公式データ採用 {len(rows)} チェーン（ATP {sum(1 for s in rows if s[1].startswith('atp'))}"
        f" / 自前 {sum(1 for s in rows if s[1].startswith('own'))}）/ OSM のまま {n_osm} チェーン: "
        f"OSM の行 {sum(s[2] for s in rows):,} 件 → 公式の店舗 {sum(s[3] for s in rows):,} 件")
