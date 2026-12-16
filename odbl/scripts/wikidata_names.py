#!/usr/bin/env python3
"""Wikidata の英語名・中国語名で、施設DBの観光地の name_en / name_zh の空欄を埋める（osm_sqlite.py --wikidata が import）。

照合は 2 通り:
  1. OSM に wikidata タグ（Q 番号）がある施設: その項目のラベルを使う。
  2. タグが無い施設: 範囲内の座標（P625）を持つ Wikidata 項目のうち、日本語ラベルか日本語の別名が
     name_ja と一致し、MATCH_M 以内にある最も近い項目のラベルを使う。

- 埋めるのは空欄だけ（OSM の値が先、翻訳表 place_names_i18n.tsv はさらに後から上書きする）。
- 英語名は、ラベルにかな・漢字が入っていれば使わない（日本語のまま英語欄に入っている項目がある）。
- 中国語名は zh-hans → zh-cn → zh-sg → zh の順。zh は繁体字のこともある（変換はしない）。
  かなが入っているラベルは中国語ではないので使わない。
- 対象は観光地（TARGET）だけ。
- 取得結果は cache_dir（既定 data/master/wikidata/）に JSON でキャッシュする。offline=True ならキャッシュだけ使う。
  Wikidata のデータは CC0。

単体実行: python scripts/wikidata_names.py [--refresh]  … キャッシュを作り直す（範囲は osm_sqlite.DEFAULT_BBOX）
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

USER_AGENT = "zerogiga-map-kyoto-data-script/1.0 (offline transit app; wikidata labels)"
API = "https://www.wikidata.org/w/api.php"
SPARQL = "https://query.wikidata.org/sparql"

# 観光地として扱う施設: tourism はすべて、leisure は訪れる場所になるものだけ
TARGET_LEISURE = {"park", "garden", "theme_park", "aquarium", "zoo", "water_park", "nature_reserve"}
MATCH_M = 400.0          # 名前で照合するときの距離の上限（寺社の境内は広いので広めに）
TILES = 4                # 範囲検索を何×何に分けるか（SPARQL のタイムアウト対策）
ZH_LANGS = ("zh-hans", "zh-cn", "zh-sg", "zh")

_KANA = re.compile(r"[぀-ヿ]")
_CJK_OR_KANA = re.compile(r"[぀-ヿ㐀-鿿]")


def is_target(r: dict) -> bool:
    return r["category"] == "tourism" or (r["category"] == "leisure" and r["subcategory"] in TARGET_LEISURE)


def _key(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or "")).lower()


def _http_json(url: str, data: bytes | None = None, timeout: int = 120, tries: int = 4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={
                "User-Agent": USER_AGENT, "Accept": "application/sparql-results+json, application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.load(res)
        except Exception as e:  # 429・タイムアウトなどは待って取り直す
            if i == tries - 1:
                raise
            wait = 5 * (i + 1)
            print(f"  wikidata: {e} → {wait}秒後に再試行", file=sys.stderr)
            time.sleep(wait)


def _pick_labels(labels: dict[str, str]) -> tuple[str, str]:
    """{lang: text} → (en, zh)。使えないラベルは空文字。"""
    en = (labels.get("en") or "").strip()
    if _CJK_OR_KANA.search(en):
        en = ""
    zh = ""
    for lang in ZH_LANGS:
        v = (labels.get(lang) or "").strip()
        if v and not _KANA.search(v):
            zh = v
            break
    return en, zh


# ------------------------------------------------------------
# 取得（キャッシュつき）
# ------------------------------------------------------------

def fetch_by_ids(qids: list[str], cache_path: str, offline: bool) -> dict[str, dict[str, str]]:
    """Q 番号 → {lang: label}。キャッシュに無いものだけ wbgetentities で取る（50 件ずつ）。"""
    cache: dict[str, dict[str, str]] = {}
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    todo = sorted({q for q in qids if q not in cache})
    if todo and not offline:
        print(f"  wikidata: ラベルを取得 {len(todo)}件 ...", flush=True)
        langs = "|".join(("ja", "en") + ZH_LANGS)
        for i in range(0, len(todo), 50):
            part = todo[i:i + 50]
            q = urllib.parse.urlencode({"action": "wbgetentities", "ids": "|".join(part),
                                        "props": "labels", "languages": langs, "format": "json"})
            res = _http_json(f"{API}?{q}")
            for qid, ent in (res.get("entities") or {}).items():
                cache[qid] = {k: v["value"] for k, v in (ent.get("labels") or {}).items()}
            for qid in part:  # 削除・統合された項目も「無い」として覚える
                cache.setdefault(qid, {})
            time.sleep(1)
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, sort_keys=True, indent=0)
    return cache


_AREA_QUERY = """
SELECT ?item ?coord ?ja (GROUP_CONCAT(DISTINCT ?alias; separator="|") AS ?aliases)
       (SAMPLE(?en_) AS ?en) (SAMPLE(?zhhans_) AS ?zhhans) (SAMPLE(?zhcn_) AS ?zhcn)
       (SAMPLE(?zhsg_) AS ?zhsg) (SAMPLE(?zh_) AS ?zh)
WHERE {
  SERVICE wikibase:box {
    ?item wdt:P625 ?coord .
    bd:serviceParam wikibase:cornerSouthWest "Point(%(w)f %(s)f)"^^geo:wktLiteral .
    bd:serviceParam wikibase:cornerNorthEast "Point(%(e)f %(n)f)"^^geo:wktLiteral .
  }
  ?item rdfs:label ?ja . FILTER(LANG(?ja) = "ja")
  OPTIONAL { ?item skos:altLabel ?alias . FILTER(LANG(?alias) = "ja") }
  OPTIONAL { ?item rdfs:label ?en_ . FILTER(LANG(?en_) = "en") }
  OPTIONAL { ?item rdfs:label ?zhhans_ . FILTER(LANG(?zhhans_) = "zh-hans") }
  OPTIONAL { ?item rdfs:label ?zhcn_ . FILTER(LANG(?zhcn_) = "zh-cn") }
  OPTIONAL { ?item rdfs:label ?zhsg_ . FILTER(LANG(?zhsg_) = "zh-sg") }
  OPTIONAL { ?item rdfs:label ?zh_ . FILTER(LANG(?zh_) = "zh") }
}
GROUP BY ?item ?coord ?ja
"""

_POINT = re.compile(r"Point\(([-\d.]+) ([-\d.]+)\)")


def fetch_area(bbox, cache_path: str, offline: bool, refresh: bool = False) -> list[dict]:
    """範囲内の座標つき項目: [{qid, lat, lon, ja: [ラベルと別名], labels: {lang: label}}]"""
    if os.path.exists(cache_path) and not refresh:
        with open(cache_path, encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("bbox") == list(bbox):
            return cached["items"]
        if offline:
            print("  wikidata: 範囲のキャッシュが別の bbox のもの。そのまま使う", file=sys.stderr)
            return cached["items"]
    if offline:
        return []
    w, s, e, n = bbox
    items: dict[str, dict] = {}
    for iy in range(TILES):
        for ix in range(TILES):
            tile = dict(w=w + (e - w) * ix / TILES, e=w + (e - w) * (ix + 1) / TILES,
                        s=s + (n - s) * iy / TILES, n=s + (n - s) * (iy + 1) / TILES)
            print(f"  wikidata: 範囲検索 {iy * TILES + ix + 1}/{TILES * TILES} ...", flush=True)
            body = urllib.parse.urlencode({"query": _AREA_QUERY % tile, "format": "json"}).encode()
            res = _http_json(SPARQL, data=body, timeout=180)
            for b in res["results"]["bindings"]:
                qid = b["item"]["value"].rsplit("/", 1)[-1]
                m = _POINT.search(b["coord"]["value"])
                if not m:
                    continue
                it = items.setdefault(qid, {"qid": qid, "lat": float(m.group(2)), "lon": float(m.group(1)),
                                            "ja": [], "labels": {}})
                names = [b["ja"]["value"]] + [a for a in b.get("aliases", {}).get("value", "").split("|") if a]
                it["ja"] = sorted(set(it["ja"]) | set(names))
                for col, lang in (("en", "en"), ("zhhans", "zh-hans"), ("zhcn", "zh-cn"),
                                  ("zhsg", "zh-sg"), ("zh", "zh")):
                    if col in b:
                        it["labels"].setdefault(lang, b[col]["value"])
            time.sleep(2)
    out = sorted(items.values(), key=lambda x: x["qid"])
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump({"bbox": list(bbox), "fetched": time.strftime("%Y-%m-%d"), "items": out},
                  f, ensure_ascii=False, indent=0)
    return out


# ------------------------------------------------------------
# 適用
# ------------------------------------------------------------

def _dist_m(lat1, lon1, lat2, lon2) -> float:
    dy = (lat1 - lat2) * 111320.0
    dx = (lon1 - lon2) * 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, dy)


def _qid_of(r: dict) -> str:
    try:
        v = json.loads(r.get("tags_json") or "{}").get("wikidata", "")
    except ValueError:
        return ""
    v = v.split(";")[0].strip()
    return v if re.fullmatch(r"Q\d+", v) else ""


def apply(records: list[dict], bbox, cache_dir: str, offline: bool = False, zh: bool = False) -> dict:
    """観光地の name_en（zh=True なら name_zh も）の空欄を Wikidata で埋める。戻り値は件数の集計。"""
    targets = [r for r in records if is_target(r) and (not r["name_en"] or (zh and not r.get("name_zh")))]
    st = {"target": len(targets), "by_tag": 0, "by_name": 0, "en": 0, "zh": 0}
    if not targets:
        return st

    by_id = fetch_by_ids([q for r in targets if (q := _qid_of(r))],
                         os.path.join(cache_dir, "labels.json"), offline)
    area = fetch_area(bbox, os.path.join(cache_dir, "area.json"), offline)
    index: dict[str, list[dict]] = {}
    for it in area:
        for name in it["ja"]:
            index.setdefault(_key(name), []).append(it)

    for r in targets:
        labels = None
        qid = _qid_of(r)
        if qid and by_id.get(qid):
            labels, how = by_id[qid], "by_tag"
        elif r["name_ja"]:
            cands = [(d, it) for it in index.get(_key(r["name_ja"]), [])
                     if (d := _dist_m(r["lat"], r["lon"], it["lat"], it["lon"])) <= MATCH_M]
            if cands:
                labels, how = min(cands, key=lambda c: c[0])[1]["labels"], "by_name"
        if not labels:
            continue
        en, zh_name = _pick_labels(labels)
        if not zh:
            zh_name = ""
        hit = False
        if en and not r["name_en"]:
            r["name_en"] = en
            st["en"] += 1
            hit = True
        if zh_name and not r.get("name_zh"):
            r["name_zh"] = zh_name
            st["zh"] += 1
            hit = True
        if hit:
            st[how] += 1
    return st


def main() -> int:
    import argparse
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from osm_sqlite import DEFAULT_BBOX

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", default=os.path.join("data", "master", "wikidata"))
    ap.add_argument("--refresh", action="store_true", help="範囲検索のキャッシュを取り直す")
    args = ap.parse_args()
    items = fetch_area(DEFAULT_BBOX, os.path.join(args.cache, "area.json"), offline=False, refresh=args.refresh)
    n_en = sum(1 for it in items if _pick_labels(it["labels"])[0])
    n_zh = sum(1 for it in items if _pick_labels(it["labels"])[1])
    print(f"範囲内の項目 {len(items)}件（英語名 {n_en} / 中国語名 {n_zh}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
