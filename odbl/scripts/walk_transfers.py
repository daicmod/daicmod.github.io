#!/usr/bin/env python3
"""停留所間の徒歩距離を、徒歩グラフ（KWG2 / KWG1）の道なり距離で事前計算する。標準ライブラリのみ。

build_timetable.py の徒歩乗換（XOFF/XDST/XSEC）の計算に使う。
各停留所を最寄りの道（辺）に寄せ（アプリの walk_graph.dart の snap と同じ考え方）、寄せた点から
距離上限つきの Dijkstra を回して、上限以内に届く停留所までの距離
（寄せた距離 + 道なり距離 + 寄せた距離）を求める。ノードではなく辺に寄せるので、
徒歩グラフのノードの間引き（osm_csr.py の simplify_chains）で距離が変わらない。

単体で試す:
    python scripts/walk_transfers.py assets/map/kyoto_walk_graph.bin 35.0109 135.7605
"""

from __future__ import annotations

import heapq
import math
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import walk_format  # noqa: E402
from geo import METERS_PER_DEG, planar_m  # noqa: E402,F401  planar_m は build_timetable も使う

GRID_CELL_M = 200.0
# 辺に寄せるとき、最寄りノードの距離にこれを足した範囲のノードの辺を調べる（walk_graph.dart と同じ）
SNAP_EXTRA_M = 120.0


class WalkGraph:
    """KWG2 / KWG1 の読み込み（仕様は UPDATE_DATA.md C-4・walk_format.py、Dart 側は walk_graph.dart）。"""

    def __init__(self, data: bytes):
        g = walk_format.decode(data)
        n = self.n = g["n"]
        self.lat, self.lon = g["lat"], g["lon"]
        self.off, self.adj, self.w = g["off"], g["adj"], g["w"]

        # 最寄りノード探索用のグリッド（ファイルのグリッドは使わず作り直す）
        mid = (min(self.lat) + max(self.lat)) / 2 if n else 35.0
        self._dlat = GRID_CELL_M / METERS_PER_DEG
        self._dlon = GRID_CELL_M / (METERS_PER_DEG * math.cos(math.radians(mid)))
        self._grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        for i in range(n):
            self._grid[self._cell(self.lat[i], self.lon[i])].append(i)
        self._reach: dict[int, float] = {}  # snap の枝刈り用（_edge_reach。使うノードだけ求める）

    def _edge_reach(self, u: int) -> float:
        """u から出る辺の、u から最も遠い端までの直線距離(m)の上限（平面近似の緯度差の誤差の余裕込み）。"""
        far = 0.0
        lat_u, lon_u = self.lat[u], self.lon[u]
        for k in range(self.off[u], self.off[u + 1]):
            v = self.adj[k]
            far = max(far, planar_m(lat_u, lon_u, self.lat[v], self.lon[v]))
        return far * 1.001 + 1.0

    @classmethod
    def load(cls, path: str) -> "WalkGraph":
        with open(path, "rb") as f:
            return cls(f.read())

    def _cell(self, lat, lon):
        return int(lat // self._dlat), int(lon // self._dlon)

    def nearest(self, lat: float, lon: float, max_m: float):
        """(ノード番号, 距離m)。max_m 以内に無ければ (None, inf)。"""
        cy, cx = self._cell(lat, lon)
        r = int(math.ceil(max_m / GRID_CELL_M))
        best, best_d = None, math.inf
        for yy in range(cy - r, cy + r + 1):
            for xx in range(cx - r, cx + r + 1):
                for i in self._grid.get((yy, xx), ()):
                    d = planar_m(lat, lon, self.lat[i], self.lon[i])
                    if d < best_d:
                        best, best_d = i, d
        return (best, best_d) if best_d <= max_m else (None, math.inf)

    def nodes_within(self, lat: float, lon: float, max_m: float):
        """(lat, lon) から max_m 以内にあるかもしれないノード（セル単位で拾うので少し遠いものも混ざる）。"""
        cy, cx = self._cell(lat, lon)
        r = int(math.ceil(max_m / GRID_CELL_M))
        for yy in range(cy - r, cy + r + 1):
            for xx in range(cx - r, cx + r + 1):
                yield from self._grid.get((yy, xx), ())

    def snap(self, lat: float, lon: float, max_m: float):
        """最寄りの道（辺 u–v）への垂線の足。(寄せた距離, {端のノード: 寄せた点からの道のり}, 辺)。
        max_m 以内にノードが無ければ None。辺の無い点に寄せたときの辺は (u, -1)。"""
        n0, d0 = self.nearest(lat, lon, max_m)
        if n0 is None:
            return None
        kx = METERS_PER_DEG * math.cos(lat * math.pi / 180)
        ky = METERS_PER_DEG
        best = (d0, {n0: 0.0}, (n0, -1))
        reach = self._reach
        for u in self.nodes_within(lat, lon, d0 + SNAP_EXTRA_M):
            ux, uy = (self.lon[u] - lon) * kx, (self.lat[u] - lat) * ky
            # u から出る辺上の点は u から reach(u) 以内。それでも今の最良より遠いなら辺を調べない
            # （結果は全部調べたときと同じ。余裕を持たせて枝刈りしすぎないようにしている）
            r_u = reach.get(u)
            if r_u is None:
                r_u = reach[u] = self._edge_reach(u)
            lim = best[0] + r_u
            if ux * ux + uy * uy > lim * lim:
                continue
            for k in range(self.off[u], self.off[u + 1]):
                v = self.adj[k]
                vx, vy = (self.lon[v] - lon) * kx, (self.lat[v] - lat) * ky
                dx, dy = vx - ux, vy - uy
                l2 = dx * dx + dy * dy
                t = 0.0 if l2 == 0 else max(0.0, min(1.0, -(ux * dx + uy * dy) / l2))
                px, py = ux + dx * t, uy + dy * t
                d = math.hypot(px, py)
                if d < best[0] - 1e-9:
                    wk = self.w[k]
                    seeds = {u: wk * t}
                    if v != u:
                        seeds[v] = min(seeds.get(v, math.inf), wk * (1 - t))
                    best = (d, seeds, (u, v))
        return best

    def dijkstra_from(self, seeds: dict[int, float], limit_m: float) -> dict[int, float]:
        """複数の始点（ノード → 初期距離）から limit_m 以内に届くノード → 道なり距離。"""
        dist: dict[int, float] = {}
        heap = []
        for u, d in seeds.items():
            if d <= limit_m and d < dist.get(u, math.inf):
                dist[u] = d
                heap.append((d, u))
        heapq.heapify(heap)
        off, adj, w = self.off, self.adj, self.w
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for k in range(off[u], off[u + 1]):
                nd = d + w[k]
                if nd > limit_m:
                    continue
                v = adj[k]
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, v))
        return dist

    def dijkstra(self, source: int, limit_m: float) -> dict[int, float]:
        """source から limit_m 以内に届くノード → 道なり距離。"""
        dist = {source: 0.0}
        heap = [(0.0, source)]
        off, adj, w = self.off, self.adj, self.w
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for k in range(off[u], off[u + 1]):
                nd = d + w[k]
                if nd > limit_m:
                    continue
                v = adj[k]
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, v))
        return dist


def _along_same_edge(a, b):
    """2 つの寄せ点が同じ辺の上なら、辺に沿った道のり。違う辺なら None（walk_graph.dart と同じ）。"""
    (ua, va), (ub, vb) = a[2], b[2]
    if va < 0 or vb < 0:
        return 0.0 if va < 0 and vb < 0 and ua == ub else None
    if (ua, va) == (ub, vb):
        return abs(a[1][ua] - b[1][ub])
    if (ua, va) == (vb, ub):
        return abs(a[1][ua] - b[1][ua])
    return None


def road_distances(points, graph: WalkGraph, max_m: float, snap_max_m: float):
    """points: [(lat, lon), ...] → (dists, unsnapped)。

    dists[i] = {j: 道なり距離m}（max_m 以内、i 自身は含まない）。
    距離 = i を道に寄せた距離 + 寄せた点どうしの道なり距離 + j を道に寄せた距離。
    unsnapped = snap_max_m 以内にノードが無かった点の番号（呼び出し側で直線距離に切り替える）。
    """
    snaps = [graph.snap(lat, lon, snap_max_m) for lat, lon in points]
    # ノード → そこから寄せ点へ入る点 j と、その道のり
    entry: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for j, s in enumerate(snaps):
        if s is not None:
            for node, extra in s[1].items():
                entry[node].append((j, extra))

    dists: list[dict[int, float]] = [dict() for _ in points]
    # 同じ寄せ方（同じ辺の同じ位置）の点は 1 回の探索で済ませる
    groups: dict[tuple, list[int]] = defaultdict(list)
    for i, s in enumerate(snaps):
        if s is not None:
            groups[tuple(sorted((n, round(d, 3)) for n, d in s[1].items()))].append(i)
    for members in groups.values():
        s_i = snaps[members[0]]
        reach = graph.dijkstra_from(s_i[1], max_m)
        best: dict[int, float] = {}
        for node, dn in reach.items():
            for j, extra in entry.get(node, ()):
                along = dn + extra
                if along < best.get(j, math.inf):
                    best[j] = along
        for i in members:
            off_i = snaps[i][0]
            for j, along in best.items():
                if j == i:
                    continue
                same = _along_same_edge(snaps[i], snaps[j])
                if same is not None:
                    along = min(along, same)
                total = off_i + along + snaps[j][0]
                if total <= max_m and total < dists[i].get(j, math.inf):
                    dists[i][j] = total
    unsnapped = {i for i, s in enumerate(snaps) if s is None}
    return dists, unsnapped


if __name__ == "__main__":
    g = WalkGraph.load(sys.argv[1])
    lat, lon = float(sys.argv[2]), float(sys.argv[3])
    node, d = g.nearest(lat, lon, 500)
    print(f"ノード {g.n} / 最寄り {node}（{d:.1f} m）")
    s = g.snap(lat, lon, 500)
    if s is not None:
        print(f"道に寄せた距離 {s[0]:.1f} m（辺 {s[2]}）")
        print(f"400 m 以内に届くノード: {len(g.dijkstra_from(s[1], 400))}")
