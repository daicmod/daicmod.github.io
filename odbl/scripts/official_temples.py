#!/usr/bin/env python3
"""施設DBの寺・神社に、各寺社の公式サイトの拝観時間・参拝時間（temple_spider.py が取得したもの）を入れる
（osm_sqlite.py から使う）。標準ライブラリのみ。

方針（2026-12-25 に決定）:
  - temple_spider.py の出力（data/master/temples/<日付>/temple_hours.json）の最新を使う。
  - 照合: まず osm（施設DBのマスターの osm 列。OSM の要素の種類と ID）が同じ行、無ければ名前が同じ
    （空白・記号を除いて比べる）寺・神社の行のうち MATCH_M 以内でいちばん近いもの。行を足すことはしない
    （寺社は OSM にあるので、照合できないのは名前・位置が変わったとき。次の取得で直る）。
  - 照合できた行の opening_hours を公式サイトの時間に置き換える（OSM の営業時間は使わない）。
    季節で変わる時間（アプリの書式で表せない）は opening_hours を空にし、opening_hours:note に
    「3月〜11月 8:30〜17:00、12月〜2月 8:30〜16:30」のような文を入れる。
  - attrs の opening_hours:source に temple_site、opening_hours:url に時間を読んだページの URL を入れる
    （places_bin.py は opening_hours:source が公式の出どころの行の営業時間・補足文をアプリに入れる）。
  - 公式データの行（ATP・チェーン公式）で営業時間のあるものは変えない（寺社には無いはず）。
"""
from __future__ import annotations

import json
import os
import re
import unicodedata

MATCH_M = 300.0             # 名前で照合するときの距離の上限（寺社の境内は広い）
HOURS_SOURCE = "temple_site"  # attrs の opening_hours:source
TARGET_SUBS = {"temple", "shrine"}
OSM_TYPE_CODE = {"node": 0, "way": 1, "relation": 2}   # osm_sqlite.OSM_TYPE_CODE と同じ
DEFAULT_ROOT = os.path.join("data", "master", "temples")


def _key(s: str) -> str:
    return re.sub(r"[\s・･()（）]+", "", unicodedata.normalize("NFKC", s or "")).lower()


def _dist_m(la1: float, lo1: float, la2: float, lo2: float) -> float:
    import math
    k = 111_320.0
    return math.hypot((la1 - la2) * k, (lo1 - lo2) * k * math.cos(math.radians((la1 + la2) / 2)))


def latest_dir(root: str = DEFAULT_ROOT) -> str | None:
    """取得済みの最新の日付のフォルダ（temple_hours.json のあるもの）。無ければ None。"""
    if not os.path.isdir(root):
        return None
    dirs = sorted(d for d in os.listdir(root)
                  if os.path.isfile(os.path.join(root, d, "temple_hours.json")))
    return os.path.join(root, dirs[-1]) if dirs else None


def load(path: str) -> list[dict]:
    """path はフォルダか temple_hours.json。"""
    if os.path.isdir(path):
        path = os.path.join(path, "temple_hours.json")
    with open(path, encoding="utf-8") as fp:
        return json.load(fp)["items"]


def _osm_key(r: dict) -> int | None:
    code = OSM_TYPE_CODE.get(r.get("osm_type"))
    if code is None or not isinstance(r.get("osm_id"), int):
        return None
    return r["osm_id"] * 4 + code


def merge(records: list[dict], items: list[dict]) -> dict:
    """照合できた行に時間を入れる（records をその場で書き換える）。戻り値は件数の集計。"""
    targets = [r for r in records if r["category"] == "tourism" and r["subcategory"] in TARGET_SUBS]
    by_osm = {k: r for r in targets if (k := _osm_key(r)) is not None}
    by_name: dict[str, list[dict]] = {}
    for r in targets:
        if r["name_ja"]:
            by_name.setdefault(_key(r["name_ja"]), []).append(r)
    st = dict(total=len(items), by_osm=0, by_name=0, unmatched=0, hours=0, note=0, kept_official=0)
    unmatched = []
    done: set[int] = set()
    for it in items:
        r = by_osm.get(it.get("osm"))
        how = "by_osm"
        if r is None:
            cands = [(d, c) for c in by_name.get(_key(it["name"]), [])
                     if (d := _dist_m(c["lat"], c["lon"], it["lat"], it["lon"])) <= MATCH_M]
            r = min(cands, key=lambda x: x[0])[1] if cands else None
            how = "by_name"
        if r is None or id(r) in done:
            st["unmatched"] += 1
            unmatched.append(it["name"])
            continue
        done.add(id(r))
        st[how] += 1
        if r.get("osm_type") in ("atp", "official") and r.get("opening_hours"):
            st["kept_official"] += 1
            continue
        oh, note = it.get("opening_hours", ""), it.get("note", "")
        r["opening_hours"] = oh
        tj = json.loads(r.get("tags_json") or "{}")
        tj["opening_hours"] = oh
        if not oh:
            tj.pop("opening_hours", None)
        tj["opening_hours:source"] = HOURS_SOURCE
        if note:
            tj["opening_hours:note"] = note
        else:
            tj.pop("opening_hours:note", None)
        if it.get("page"):
            tj["opening_hours:url"] = it["page"]
        r["tags_json"] = json.dumps(tj, ensure_ascii=False, sort_keys=True)
        st["hours" if oh else "note"] += 1
    st["_unmatched"] = unmatched
    return st


if __name__ == "__main__":  # 自己テスト
    recs = [
        dict(osm_type="way", osm_id=10, name_ja="清水寺", category="tourism", subcategory="temple",
             lat=34.9949, lon=135.7850, opening_hours="06:00-18:00", tags_json="{}"),
        dict(osm_type="node", osm_id=11, name_ja="八坂神社", category="tourism", subcategory="shrine",
             lat=35.0037, lon=135.7785, opening_hours="", tags_json='{"wikidata": "Q1"}'),
        dict(osm_type="node", osm_id=12, name_ja="八坂神社", category="tourism", subcategory="shrine",
             lat=35.1037, lon=135.7785, opening_hours="", tags_json="{}"),
    ]
    st = merge(recs, [
        dict(name="清水寺", lat=34.995, lon=135.785, osm=10 * 4 + 1, page="https://a/",
             opening_hours="", note="3月〜11月 6:00〜18:00、12月〜2月 6:00〜17:30"),
        dict(name="八坂神社", lat=35.0036, lon=135.7786, osm=999, page="https://b/",
             opening_hours="24/7", note=""),
        dict(name="無い寺", lat=35.0, lon=135.7, osm=1, page="", opening_hours="09:00-17:00", note=""),
    ])
    assert recs[0]["opening_hours"] == "" and "opening_hours" not in json.loads(recs[0]["tags_json"])
    assert json.loads(recs[0]["tags_json"])["opening_hours:note"].startswith("3月")
    assert recs[1]["opening_hours"] == "24/7"
    assert json.loads(recs[1]["tags_json"])["opening_hours:source"] == HOURS_SOURCE
    assert recs[2]["opening_hours"] == ""  # 遠い同名の行には付けない
    assert (st["by_osm"], st["by_name"], st["unmatched"], st["hours"], st["note"]) == (1, 1, 1, 1, 1), st
    print("selftest ok")
