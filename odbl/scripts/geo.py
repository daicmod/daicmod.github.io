#!/usr/bin/env python3
"""距離の計算（データ生成スクリプトで共通。標準ライブラリのみ）。

- planar_m   : 平面近似。アプリの metersBetween（lib/engine/geo.dart）・walk_graph.dart と同じ式。
               徒歩グラフ・徒歩乗換・施設の照合など、数 km 以内の距離はこちら。
- haversine_m: 大円距離（地球半径 6371 km）。停留所どうしの直線距離など。
numpy 配列で計算するもの（osm_csr.py の straight_m）は planar_m と同じ式を numpy で書いている。
"""
from __future__ import annotations

import math

METERS_PER_DEG = 111320.0  # Dart 側（geo.dart / walk_graph.dart）と同じ
EARTH_RADIUS_M = 6371000.0


def planar_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Dart の metersBetween と同じ平面近似（m）。"""
    cos_lat = math.cos((lat1 + lat2) / 2 * math.pi / 180)
    dx = (lon1 - lon2) * METERS_PER_DEG * cos_lat
    dy = (lat1 - lat2) * METERS_PER_DEG
    return math.hypot(dx, dy)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """大円距離（m）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1 - a))
