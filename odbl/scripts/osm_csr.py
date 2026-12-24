#!/usr/bin/env python3
"""
OSM(.pbf) → 徒歩グラフ <都市>_walk_graph.bin（KWG2 形式。--format kwg1 で旧形式）
既定の入出力・範囲は都市の設定（scripts/cities/<city>.json。--city か ZEROGIGA_CITY）から取る。

旧形式からの変更点
- 座標 f64×2 → i32×2（マイクロ度、約0.1m精度）。経度・緯度は別配列（SoA）。
- 辺の長さ f64 → u16（既定 0.1m 単位。最大辺が収まらなければ単位を自動拡大）。
- ノードを空間グリッドのセル順に並べ替え、セル→ノード範囲の索引を同梱。
  最寄りノード探索が全件走査から「周辺セルだけ」になる。メモリ局所性も向上。
- networkx を使わず numpy/scipy で処理（数十万ノードでも高速・省メモリ）。
- 範囲は GTFS の停留所範囲＋余白から自動決定できる（--stops）。
- pbf は実行のたびに最新を取得する（--no-download で手元のファイルを再利用）。

KWG2（既定）の形式は walk_format.py と UPDATE_DATA.md C-4。KWG1 からの変更点:
- 無向辺を 1 回だけ持つ（逆向きはアプリが読み込み時に作る）。
- 座標はグリッドのセル内の相対値 u16（セルの原点はヘッダーとセル番号から決まる）。
- 分岐の無い道の途中のノードを、形が 2 m 以上変わらない範囲で間引く（--simplify-m、simplify_chains）。
  道のり（辺の長さの合計）は変わらない。
KWG1 と合わせて、ファイルは約 6 割小さく、ノードは約 4 割少なくなる（A* も速くなる）。

KWG1（旧。--format kwg1）の形式（リトルエンディアン、各配列は8バイト境界から開始）:
    header 64 byte:
        magic "KWG1", version u32, N u32, E u32,
        lat0 i32, lon0 i32, cell_lat i32, cell_lon i32,   (マイクロ度。グリッド原点とセル寸法)
        cols u32, rows u32, weight_unit_mm u32, reserved u32, (残りは0埋め)
    lat     i32[N]
    lon     i32[N]
    cell    u32[cols*rows + 1]   セル c のノードは [cell[c], cell[c+1])、c = row*cols + col
    off     u32[N + 1]           CSR
    adj     u32[E]
    w       u16[E]               長さ(m) = w * weight_unit_mm / 1000
無向グラフで、各辺は両方向に1本ずつ格納（E = 無向辺数 × 2）。

使い方:
    python scripts/osm_csr.py --stops data/Kyoto_City_Bus_GTFS-YYYYMMDD
    python scripts/osm_csr.py --bbox 135.70 34.95 135.80 35.05
    python scripts/osm_csr.py --no-download     # 手元の pbf を使う（取得しない）
"""

from __future__ import annotations

import argparse
import csv
import glob
import math
import os
import struct
import sys
from urllib.request import urlretrieve

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import city_config  # noqa: E402
import walk_format  # noqa: E402
from geo import METERS_PER_DEG  # noqa: E402  Dart 側 (walk_graph.dart) と同じ

city_config.pre_parse_city()
CITY = city_config.load_city()
URL = CITY["osm_pbf_url"]
PBF = "./" + CITY["osm_pbf"]
OUT = "./" + city_config.asset("walk_graph", CITY)
DEFAULT_BBOX = tuple(CITY["walk_bbox_fallback"])
SCALE = 1_000_000
MAGIC = b"KWG1"
VERSION = 1
# 分岐の無い道の途中のノードを間引く許容誤差(m)と、間引いたあとの辺の長さの上限(m)（simplify_chains）
SIMPLIFY_M = 2.0
MAX_EDGE_M = 100.0


def _align8(n: int) -> int:
    return (n + 7) // 8 * 8


def bbox_from_stops(path: str, margin_m: float):
    """GTFS フォルダ（または stops.txt）から停留所の範囲＋余白を求める。"""
    if os.path.isdir(path):
        path = os.path.join(path, "stops.txt")
    lats, lons = [], []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("location_type") or "0") in ("", "0"):
                lats.append(float(row["stop_lat"]))
                lons.append(float(row["stop_lon"]))
    mid = (min(lats) + max(lats)) / 2
    dlat = margin_m / METERS_PER_DEG
    dlon = margin_m / (METERS_PER_DEG * math.cos(math.radians(mid)))
    return (min(lons) - dlon, min(lats) - dlat, max(lons) + dlon, max(lats) + dlat)


def resolve_bbox(stops, bbox, margin_m, fallback=DEFAULT_BBOX):
    """範囲の決め方（osm_sqlite.py と共通）: --bbox > --stops > 都市の各フィードの最新 GTFS フォルダ
    （全フィードの停留所を合わせた範囲）> fallback。"""
    if bbox:
        return tuple(bbox)
    if stops:
        return bbox_from_stops(stops, margin_m)
    # 時刻表に入れたフィードのうち walk_bbox_feeds のもの（未指定なら全部）
    keys = CITY.get("walk_bbox_feeds") or city_config.feed_keys(CITY)
    feeds = [f for f in city_config.shipped_feeds(CITY) if f["key"] in keys]
    dirs = [d for d in (city_config.latest_feed_dir(f["dir_prefix"]) for f in feeds) if d]
    boxes = [bbox_from_stops(d, margin_m) for d in dirs]
    if not boxes:
        return fallback
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def download_pbf(path: str) -> None:
    """最新の pbf を取得する。一時ファイルに落としてから置き換える（失敗しても旧ファイルを残す）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".part"
    print(f"Downloading: {URL}")
    try:
        urlretrieve(URL, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def straight_m(lon1, lat1, lon2, lat2):
    """Dart の metersBetween と同じ平面近似（numpy 配列可）。"""
    cos_lat = np.cos((lat1 + lat2) / 2 * np.pi / 180)
    dx = (lon1 - lon2) * METERS_PER_DEG * cos_lat
    dy = (lat1 - lat2) * METERS_PER_DEG
    return np.hypot(dx, dy)


def simplify_chains(lons, lats, keep, a, b, w, tol_m: float, max_edge_m: float):
    """分岐の無い道（次数 2 のノードの列）の途中のノードを、形が tol_m 以上変わらない範囲で間引く。

    - 交差点・行き止まり（次数 2 以外）は必ず残すので、つながり方（どこからどこへ行けるか）は変わらない。
    - 間引いた区間の長さは元の辺の長さの合計にする（道のりは変わらない。直線距離以上も保たれる）。
    - 残した点を結んだ線は、元の道から tol_m 以内（Douglas-Peucker）。地図に描く徒歩経路の形も同じ精度。
    - 1 本の辺は道のりで max_edge_m 以下にする（最寄りノードへの寄せ・アプリの辺への寄せ
      （walk_graph.dart の snap は最寄りノード + 120 m 以内のノードの辺を見る）が遠くならないように）。
    - 輪（行き止まりの無い一周）は 3 点以上を残す（2 点だと同じ 2 点を結ぶ辺が重なるため）。

    a, b は無向辺（a < b、重複なし）、w はその長さ。戻り値 (keep, a, b, w) は同じ形。
    """
    n_all = len(lons)
    mid = float(np.mean(lats[keep])) if keep.any() else 35.0
    kx = METERS_PER_DEG * math.cos(math.radians(mid))
    ky = METERS_PER_DEG
    # CSR（無向）
    src = np.concatenate([a, b])
    dst = np.concatenate([b, a])
    ww = np.concatenate([w, w])
    o = np.argsort(src, kind="stable")
    src, dst, ww = src[o], dst[o], ww[o]
    off = np.zeros(n_all + 1, dtype=np.int64)
    np.cumsum(np.bincount(src, minlength=n_all), out=off[1:])
    deg = np.diff(off)
    dst_l, ww_l, off_l, deg_l = dst.tolist(), ww.tolist(), off.tolist(), deg.tolist()
    lon_l, lat_l = lons.tolist(), lats.tolist()

    def dp(chain, cum):
        """chain のうち残す位置（両端を含む）。"""
        out = [0]

        def rec(i, j):
            if j - i < 2:
                return
            ax, ay = lon_l[chain[i]] * kx, lat_l[chain[i]] * ky
            bx, by = lon_l[chain[j]] * kx, lat_l[chain[j]] * ky
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            best, at = -1.0, -1
            for k in range(i + 1, j):
                px, py = lon_l[chain[k]] * kx - ax, lat_l[chain[k]] * ky - ay
                if l2 > 0:
                    t = max(0.0, min(1.0, (px * dx + py * dy) / l2))
                    ex, ey = px - t * dx, py - t * dy
                else:
                    ex, ey = px, py
                d = ex * ex + ey * ey
                if d > best:
                    best, at = d, k
            too_long = cum[j] - cum[i] > max_edge_m
            if best > tol_m * tol_m or too_long:
                if best <= tol_m * tol_m:
                    # 形は保てているが長すぎる: 道のりの中ほどで切る
                    half = (cum[i] + cum[j]) / 2
                    at = min(range(i + 1, j), key=lambda k: abs(cum[k] - half))
                rec(i, at)
                out.append(at)
                rec(at, j)

        rec(0, len(chain) - 1)
        out.append(len(chain) - 1)
        return sorted(set(out))

    seen_edge = set()  # (min, max) の無向辺
    new_edges: dict[tuple[int, int], float] = {}
    kept = np.zeros(n_all, dtype=bool)

    def walk(start, first_i):
        chain = [start]
        cum = [0.0]
        prev, cur, wsum = start, dst_l[first_i], ww_l[first_i]
        seen_edge.add((min(prev, cur), max(prev, cur)))
        chain.append(cur)
        cum.append(wsum)
        while deg_l[cur] == 2 and cur != start:
            i0 = off_l[cur]
            nxt_i = i0 if dst_l[i0] != prev else i0 + 1
            nxt = dst_l[nxt_i]
            e = (min(cur, nxt), max(cur, nxt))
            if e in seen_edge:
                break
            seen_edge.add(e)
            prev, cur = cur, nxt
            wsum += ww_l[nxt_i]
            chain.append(cur)
            cum.append(wsum)
        idx = dp(chain, cum)
        if chain[0] == chain[-1] and len(idx) < 4 and len(chain) >= 4:
            # 輪: 両端（同じ点）のほかに 2 点を残す
            third = len(chain) // 3
            idx = sorted(set(idx) | {third, 2 * third})
        for x in idx:
            kept[chain[x]] = True
        for x, y in zip(idx, idx[1:]):
            u, v = chain[x], chain[y]
            if u == v:
                continue
            key = (min(u, v), max(u, v))
            d = cum[y] - cum[x]
            if d < new_edges.get(key, float("inf")):
                new_edges[key] = d

    nodes = np.nonzero(keep)[0].tolist()
    # 交差点・行き止まりから道をたどる
    for u in nodes:
        if deg_l[u] == 2:
            continue
        kept[u] = True
        for i in range(off_l[u], off_l[u + 1]):
            v = dst_l[i]
            if (min(u, v), max(u, v)) not in seen_edge:
                walk(u, i)
    # 残り（次数 2 だけでできた輪）
    for u in nodes:
        if deg_l[u] != 2:
            continue
        for i in range(off_l[u], off_l[u + 1]):
            v = dst_l[i]
            if (min(u, v), max(u, v)) not in seen_edge:
                kept[u] = True
                walk(u, i)

    keys = list(new_edges)
    na = np.array([k[0] for k in keys], dtype=np.int64)
    nb = np.array([k[1] for k in keys], dtype=np.int64)
    nw = np.array([new_edges[k] for k in keys], dtype=np.float64)
    o = np.lexsort((nb, na))
    return kept & keep, na[o], nb[o], nw[o]


def build_graph(node_ids, lons, lats, us, vs, lengths, cell_m=200.0, weight_unit_m=0.1,
                simplify_m: float = 0.0, max_edge_m: float = MAX_EDGE_M, fmt: str = "kwg1"):
    """入力配列から徒歩グラフのバイト列を作る（pyrosm に依存しないのでテスト可能）。
    fmt は "kwg2"（現行。walk_format.py）か "kwg1"（旧）。
    simplify_m > 0 なら、分岐の無い道の途中のノードを間引く（simplify_chains）。"""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    node_ids = np.asarray(node_ids, dtype=np.int64)
    lons = np.asarray(lons, dtype=np.float64)
    lats = np.asarray(lats, dtype=np.float64)
    order = np.argsort(node_ids)
    node_ids, lons, lats = node_ids[order], lons[order], lats[order]

    us = np.asarray(us, dtype=np.int64)
    vs = np.asarray(vs, dtype=np.int64)
    lengths = np.asarray(lengths, dtype=np.float64)

    # OSM ID → 行番号（座標が無い端点は捨てる）
    iu = np.searchsorted(node_ids, us).clip(0, len(node_ids) - 1)
    iv = np.searchsorted(node_ids, vs).clip(0, len(node_ids) - 1)
    ok = (node_ids[iu] == us) & (node_ids[iv] == vs) & (iu != iv) & (lengths > 0)  # NaN も False
    iu, iv, lengths = iu[ok], iv[ok], lengths[ok]
    w = np.maximum(lengths, straight_m(lons[iu], lats[iu], lons[iv], lats[iv]))  # 直線距離未満にしない

    # 無向化し、並行辺は最短を残す
    a, b = np.minimum(iu, iv), np.maximum(iu, iv)
    o = np.lexsort((w, b, a))
    a, b, w = a[o], b[o], w[o]
    first = np.ones(len(a), dtype=bool)
    first[1:] = (a[1:] != a[:-1]) | (b[1:] != b[:-1])
    a, b, w = a[first], b[first], w[first]

    # 最大連結成分だけ残す
    n_all = len(node_ids)
    g = coo_matrix((np.ones(len(a)), (a, b)), shape=(n_all, n_all))
    _, labels = connected_components(g, directed=False)
    used = np.zeros(n_all, dtype=bool)
    used[a] = used[b] = True
    counts = np.bincount(labels[used])
    big = int(np.argmax(counts))
    keep = (labels == big) & used
    print(f"components kept: {int(keep.sum())} / {int(used.sum())} nodes")
    sel = keep[a] & keep[b]
    a, b, w = a[sel], b[sel], w[sel]

    if simplify_m > 0:
        n0, e0 = int(keep.sum()), len(a)
        keep, a, b, w = simplify_chains(lons, lats, keep, a, b, w, simplify_m, max_edge_m)
        print(f"simplified (tolerance {simplify_m} m, max edge {max_edge_m:.0f} m): "
              f"{n0} → {int(keep.sum())} nodes, {e0} → {len(a)} edges")

    # 空間グリッド
    kidx = np.nonzero(keep)[0]
    lat_i = np.round(lats[kidx] * SCALE).astype(np.int64)
    lon_i = np.round(lons[kidx] * SCALE).astype(np.int64)
    mid = (lats[kidx].min() + lats[kidx].max()) / 2
    cell_lat = max(1, round(cell_m / METERS_PER_DEG * SCALE))
    cell_lon = max(1, round(cell_m / (METERS_PER_DEG * math.cos(math.radians(mid))) * SCALE))
    lat0, lon0 = int(lat_i.min()), int(lon_i.min())
    cols = int((lon_i.max() - lon0) // cell_lon) + 1
    rows = int((lat_i.max() - lat0) // cell_lat) + 1
    cell = ((lat_i - lat0) // cell_lat) * cols + (lon_i - lon0) // cell_lon

    # セル順（同セル内は緯度・経度順）に並べ替えて新番号を振る
    o = np.lexsort((lon_i, lat_i, cell))
    new_of_old = np.full(n_all, -1, dtype=np.int64)
    new_of_old[kidx[o]] = np.arange(len(o))
    lat_i, lon_i, cell = lat_i[o], lon_i[o], cell[o]
    n = len(o)
    cell_off = np.zeros(cols * rows + 1, dtype=np.int64)
    np.cumsum(np.bincount(cell, minlength=cols * rows), out=cell_off[1:])

    na, nb = new_of_old[a], new_of_old[b]
    if fmt == "kwg2":
        # 無向辺を 1 回だけ（小さい番号 → 大きい番号）。逆向きはアプリが読み込み時に作る
        ua, ub = np.minimum(na, nb), np.maximum(na, nb)
        o = np.lexsort((ub, ua))
        ua, ub, uw = ua[o], ub[o], w[o]
        unit_mm = max(1, round(weight_unit_m * 1000))
        max_w = float(uw.max()) if len(uw) else 0.0
        if max_w * 1000 / unit_mm > 0xFFFF:
            unit_mm = math.ceil(max_w * 1000 / 0xFFFF)
            print(f"  [情報] 最長辺 {max_w:.0f}m のため長さの単位を {unit_mm}mm にしました")
        wq = np.clip(np.round(uw * 1000 / unit_mm), 1, 0xFFFF).astype("<u2")
        data = walk_format.encode_kwg2(lat_i, lon_i, cell, cell_off,
                                       (lat0, lon0, cell_lat, cell_lon, cols, rows),
                                       ua, ub, wq, unit_mm)
        print(f"Graph (KWG2): {n} nodes, {len(ua)} edges, grid {cols}x{rows} ({cell_m:.0f}m), "
              f"{len(data) / 1024:.0f} KB")
        return data

    # KWG1: CSR（両方向）
    src = np.concatenate([na, nb])
    dst = np.concatenate([nb, na])
    ww = np.concatenate([w, w])
    o = np.lexsort((dst, src))
    src, dst, ww = src[o], dst[o], ww[o]
    off = np.zeros(n + 1, dtype=np.int64)
    np.cumsum(np.bincount(src, minlength=n), out=off[1:])
    e = len(dst)

    unit_mm = max(1, round(weight_unit_m * 1000))
    max_w = float(ww.max()) if e else 0.0
    if max_w * 1000 / unit_mm > 0xFFFF:
        unit_mm = math.ceil(max_w * 1000 / 0xFFFF)
        print(f"  [情報] 最長辺 {max_w:.0f}m のため長さの単位を {unit_mm}mm にしました")
    wq = np.clip(np.round(ww * 1000 / unit_mm), 1, 0xFFFF).astype("<u2")

    header = struct.pack("<4sIIIiiiiIIII", MAGIC, VERSION, n, e, lat0, lon0, cell_lat, cell_lon,
                         cols, rows, unit_mm, 0)
    header += b"\0" * (64 - len(header))
    parts = [header]
    for arr in (lat_i.astype("<i4"), lon_i.astype("<i4"), cell_off.astype("<u4"),
                off.astype("<u4"), dst.astype("<u4"), wq):
        raw = arr.tobytes()
        parts.append(raw + b"\0" * (_align8(len(raw)) - len(raw)))
    data = b"".join(parts)
    print(f"Graph: {n} nodes, {e} directed edges, grid {cols}x{rows} ({cell_m:.0f}m), "
          f"{len(data) / 1024:.0f} KB")
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description="OSM → 徒歩グラフ(KWG1)")
    city_config.add_city_argument(ap)
    ap.add_argument("--pbf", default=PBF)
    ap.add_argument("-o", "--out", default=OUT)
    ap.add_argument("--no-download", action="store_true",
                    help="pbf を取得せず手元のファイルを使う（既定は毎回最新を取得）")
    ap.add_argument("--stops", help="GTFS フォルダか stops.txt。停留所範囲から bbox を決める")
    ap.add_argument("--margin-m", type=float, default=1000.0, help="--stops 使用時の余白(m)")
    ap.add_argument("--bbox", type=float, nargs=4, metavar=("LON_MIN", "LAT_MIN", "LON_MAX", "LAT_MAX"))
    ap.add_argument("--cell-m", type=float, default=200.0, help="最寄り探索グリッドのセル寸法(m)")
    ap.add_argument("--simplify-m", type=float, default=SIMPLIFY_M,
                    help="分岐の無い道の途中のノードを、形がこの距離(m)以上変わらない範囲で間引く。0 で間引かない")
    ap.add_argument("--max-edge-m", type=float, default=MAX_EDGE_M,
                    help="間引いたあとの 1 本の辺の道のりの上限(m)")
    ap.add_argument("--format", choices=["kwg2", "kwg1"], default="kwg2",
                    help="出力形式（既定 kwg2。kwg1 は旧形式で約 4 割大きい）")
    args = ap.parse_args()

    if not args.no_download or not os.path.exists(args.pbf):
        download_pbf(args.pbf)

    bbox = resolve_bbox(args.stops, args.bbox, args.margin_m)
    print(f"bbox = {tuple(round(x, 5) for x in bbox)}")

    from pyrosm import OSM
    osm = OSM(args.pbf, bounding_box=list(bbox), workers="auto")  # pbf のデコードを並列にする
    nodes_gdf, edges_gdf = osm.get_network(network_type="walking", nodes=True)
    data = build_graph(nodes_gdf["id"].to_numpy(), nodes_gdf["lon"].to_numpy(),
                       nodes_gdf["lat"].to_numpy(), edges_gdf["u"].to_numpy(),
                       edges_gdf["v"].to_numpy(), edges_gdf["length"].to_numpy(),
                       cell_m=args.cell_m, simplify_m=args.simplify_m,
                       max_edge_m=args.max_edge_m, fmt=args.format)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "wb") as f:
        f.write(data)
    print(f"saved: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())