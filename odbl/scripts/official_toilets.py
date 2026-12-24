#!/usr/bin/env python3
"""施設DBのトイレを、自治体の公式データ（opendata_kyoto_city.py の toilets.csv）を優先して作る
（osm_sqlite.py から使う）。標準ライブラリのみ。

方針（2026-12-23 に決定）:
  1. OSM のトイレのうち、使えないとはっきりしているものを除く（drop_nonpublic）:
     access=customers（店・施設の客だけ）/ private / no、名前が「職員用」「従業員」「関係者」などのもの。
     access の無いものは残す（OSM のトイレの 6 割強は access が無く、公園・駅・寺社の使えるトイレが多い）。
  2. 公式のトイレを入れる（merge）: 名前・開放時間・設備（車いす・ベビーチェア・オストメイト・洋式）・
     市のページの URL。公式のトイレから MATCH_M 以内の OSM のトイレは同じものとして除く
     （男女別に 2 点ある OSM のトイレもまとめて消える）。
  公式のデータは京都市の環境政策局が管理する公衆トイレと観光トイレ（約 140 件）だけで、公園（建設局）・
  駅・寺社のトイレや市外は入っていないので、それ以外は OSM のまま残す。

公式のトイレの施設DBでの表し方:
  osm 列の型は 3（OSM 以外の公式データ。ATP と同じ）、osm_id は「データセット + 施設名」の SHA-1 の先頭 60 bit。
  operator は設定の operator（京都市）。opening_hours は開放時間を OSM の書式に直せたときだけ
  （「終日」→ 24/7、「午前9時から午後5時まで」→ 09:00-17:00）。元の文は attrs の opening_hours:note に残す。
  設備は attrs の wheelchair / changing_table / ostomate / toilets:position（yes / no、seated）。
  attrs の source に kyoto_city_opendata を入れる（OSM 由来と見分けるため）。
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import unicodedata

MATCH_M = 50.0           # 公式のトイレからこの距離以内の OSM のトイレは同じものとみなす
NONPUBLIC_ACCESS = {"customers", "private", "no"}
_STAFF_RE = re.compile(r"職員|従業員|関係者|スタッフ|staff", re.IGNORECASE)
SOURCE_TAG = "kyoto_city_opendata"
OFFICIAL_TYPE = "official"   # 施設DBの osm_type（write_db で型コード 3 になる）

# toilets.csv の列名（京都市の xlsx の見出し）
COL = dict(name="施設名", kana="施設名よみがな", lat="緯度", lon="経度", url="ＨＰ（ＵＲＬ）",
           hours="開放時間", baby="ベビー対応", ostomate="オストメイト対応", wheelchair="車いす対応",
           western="洋式化対応")

_TIME = r"(午前|午後)?\s*(\d{1,2})\s*時\s*(?:(\d{1,2})\s*分)?\s*頃?"
_RANGE_RE = re.compile(rf"^{_TIME}\s*(?:から|～|〜|~|-|－)\s*{_TIME}\s*(?:まで)?$")


def _hm(ampm: str | None, h: str, m: str | None) -> str | None:
    hh, mm = int(h), int(m or 0)
    if ampm == "午後" and hh < 12:
        hh += 12
    if ampm == "午前" and hh == 12:
        hh = 0
    return f"{hh:02d}:{mm:02d}" if 0 <= hh <= 24 and 0 <= mm < 60 else None


def opening_hours_of(text: str) -> str:
    """京都市のトイレの開放時間（自由記述）→ OSM の opening_hours。直せなければ ''。
    季節で変わるもの（「（7月、8月は午後6時30分）」など）は直さない。"""
    t = unicodedata.normalize("NFKC", text or "").replace(" / ", "").strip()
    t = re.sub(r"\s+", "", t)
    if not t:
        return ""
    if t in ("終日", "終日開放", "24時間", "24時間開放"):
        return "24/7"
    m = _RANGE_RE.match(t)
    if not m:
        return ""
    a, b = _hm(m.group(1), m.group(2), m.group(3)), _hm(m.group(4) or m.group(1), m.group(5), m.group(6))
    if b == "00:00":
        b = "24:00"  # 「午前0時まで」は OSM の書式では 24:00
    return f"{a}-{b}" if a and b and a != b else ""


def _yes_no(v: str) -> str:
    v = (v or "").strip()
    return "yes" if v in ("○", "〇", "◯", "有", "あり") else "no" if v in ("×", "✕", "無", "なし") else ""


def _key(dataset: str, name: str) -> int:
    return int(hashlib.sha1(f"{dataset}:{name}".encode("utf-8")).hexdigest()[:15], 16)


def _dist_m(la1: float, lo1: float, la2: float, lo2: float) -> float:
    dy = (la1 - la2) * 111320.0
    dx = (lo1 - lo2) * 111320.0 * math.cos(math.radians(la1))
    return math.hypot(dx, dy)


def is_osm_toilet(r: dict) -> bool:
    return r["subcategory"] == "toilet" and r["osm_type"] in ("node", "way", "relation")


def drop_nonpublic(records: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """OSM のトイレのうち、使えないとはっきりしているもの（客専用・私有・職員用）を除く。"""
    out, st = [], {"access": 0, "staff": 0}
    for r in records:
        if is_osm_toilet(r):
            try:
                access = (json.loads(r["tags_json"]).get("access") or "").strip().lower()
            except ValueError:
                access = ""
            if access in NONPUBLIC_ACCESS:
                st["access"] += 1
                continue
            if _STAFF_RE.search(r["name_ja"] or r["name_en"] or ""):
                st["staff"] += 1
                continue
        out.append(r)
    return out, st


def load(path: str, bbox, dataset: str, operator: str) -> tuple[list[dict], int]:
    """toilets.csv → 施設DBのレコード（座標が範囲外・無い行は除く）。(レコード, 除いた行数)。"""
    lon0, lat0, lon1, lat1 = bbox
    out, skipped, seen = [], 0, set()
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            raw = (row.get(COL["name"]) or "").strip()
            try:
                lat, lon = float(row[COL["lat"]]), float(row[COL["lon"]])
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            if not raw or not (lat0 <= lat <= lat1 and lon0 <= lon <= lon1):
                skipped += 1
                continue
            # セル内の改行（「 / 」）の後ろは別名（「清水坂観光駐車場東公衆トイレ / （蛇口屋稼業因東司）」）
            parts = [p.strip() for p in raw.split(" / ") if p.strip()]
            name = parts[0]
            alt = ";".join(re.sub(r"^[（(](.*)[）)]$", r"\1", p) for p in parts[1:])
            if name in seen:
                skipped += 1
                continue
            seen.add(name)
            hours_text = (row.get(COL["hours"]) or "").replace(" / ", " ").strip()
            tags = {"amenity": "toilets", "access": "yes", "source": SOURCE_TAG}
            for key, col in (("wheelchair", "wheelchair"), ("changing_table", "baby"), ("ostomate", "ostomate")):
                v = _yes_no(row.get(COL[col], ""))
                if v:
                    tags[key] = v
            if _yes_no(row.get(COL["western"], "")) == "yes":
                tags["toilets:position"] = "seated"
            if hours_text:
                tags["opening_hours:note"] = hours_text
            hours = opening_hours_of(row.get(COL["hours"], ""))
            if hours:
                tags["opening_hours"] = hours
            url = (row.get(COL["url"]) or "").strip()
            if url:
                tags["website"] = url
            if operator:
                tags["operator"] = operator
            out.append(dict(
                osm_type=OFFICIAL_TYPE, osm_id=_key(dataset, name),
                name_ja=name, name_en="", name_kana=(row.get(COL["kana"]) or "").strip(), name_alt=alt,
                name_zh="", category="daily_life", subcategory="toilet",
                lat=lat, lon=lon, brand="", operator=operator,
                opening_hours=hours, phone="", website=url,
                tags_json=json.dumps(tags, ensure_ascii=False, sort_keys=True),
                extent_m=0.0,
            ))
    return out, skipped


def merge(records: list[dict], official: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """公式のトイレを足し、その MATCH_M 以内の OSM のトイレを除く。除いた OSM のトイレに英語名が
    あれば、公式のトイレの空欄に使う。"""
    cell = 0.001
    grid: dict[tuple[int, int], list[dict]] = {}
    for o in official:
        grid.setdefault((int(o["lat"] / cell), int(o["lon"] / cell)), []).append(o)
    out, replaced = [], 0
    matched: set[int] = set()
    for r in records:
        if is_osm_toilet(r):
            ci, cj = int(r["lat"] / cell), int(r["lon"] / cell)
            hit = next((o for di in (-1, 0, 1) for dj in (-1, 0, 1)
                        for o in grid.get((ci + di, cj + dj), ())
                        if _dist_m(r["lat"], r["lon"], o["lat"], o["lon"]) <= MATCH_M), None)
            if hit is not None:
                replaced += 1
                matched.add(id(hit))
                if r.get("name_en") and not hit["name_en"]:
                    hit["name_en"] = r["name_en"]
                continue
        out.append(r)
    return out + official, {"official": len(official), "replaced_osm": replaced,
                            "new": sum(1 for o in official if id(o) not in matched)}


if __name__ == "__main__":  # 開放時間の変換の確認
    for s, want in [("終日", "24/7"), ("午前9時から 午後5時まで", "09:00-17:00"),
                    ("午前6時30分頃～午後9時30分頃", "06:30-21:30"), ("午前8時30分から午後4時30分まで", "08:30-16:30"),
                    ("午前6時から / 午後6時まで / （7月、8月は / 午後6時30分）", ""),
                    ("午前10時から 午後8時まで", "10:00-20:00"), ("午前8時から午前0時まで", "08:00-24:00"),
                    ("", "")]:
        got = opening_hours_of(s)
        assert got == want, (s, got, want)
    print("OK: 開放時間の変換")
