#!/usr/bin/env python3
"""徒歩グラフのバイナリ（KWG1 / KWG2）の書き出しと読み込み。標準ライブラリ（＋書き出しは numpy）。

仕様は UPDATE_DATA.md C-4。アプリ側の読み込みは lib/engine/walk_graph.dart。
osm_csr.py が KWG2 を書き、walk_transfers.py（build_timetable.py の徒歩乗換）が読む。

KWG2（現行。リトルエンディアン、各配列は 8 バイト境界から開始）:
    header 64 byte: magic "KWG2", version u32 (2), N u32, M u32（無向辺の数）,
                    lat0 i32, lon0 i32, cell_lat i32, cell_lon i32,
                    cols u32, rows u32, weight_unit_mm u32, reserved u32（残りは 0 埋め）
    cell  u32[cols*rows + 1]   セル c のノードは [cell[c], cell[c+1])。c = row*cols + col
    dlat  u16[N]               緯度 = lat0 + row*cell_lat + dlat（マイクロ度。row はノードのセルの行）
    dlon  u16[N]               経度 = lon0 + col*cell_lon + dlon
    off   u32[N + 1]           ノード i の「番号の大きい隣」は adj[off[i] .. off[i+1])
    adj   u32[M]               隣のノード番号（> i、昇順）
    w     u16[M]               辺の長さ。メートル = w * weight_unit_mm / 1000
  無向辺を 1 回だけ持つ（逆向きは読み込み時に作る）。座標はセル内の相対値なので 2 byte。
  KWG1 より約 4 割小さい。

KWG1（旧）: 座標 i32 × 2、両向きの辺を CSR（off u32[N+1] / adj u32[E] / w u16[E]）で持つ。
"""
from __future__ import annotations

import struct
import sys
from array import array

HEADER = 64


def _align8(n: int) -> int:
    return (n + 7) // 8 * 8


def _array(code: str, data: bytes, at: int, count: int) -> array:
    a = array(code)
    a.frombytes(data[at:at + count * a.itemsize])
    if len(a) != count:
        raise ValueError("徒歩グラフのファイルが途中で切れています")
    if sys.byteorder != "little":
        a.byteswap()
    return a


def encode_kwg2(lat_i, lon_i, cell, cell_off, grid, a, b, wq, unit_mm: int) -> bytes:
    """numpy 配列から KWG2 を作る。

    lat_i / lon_i / cell: ノードの座標（マイクロ度）とセル番号（セル順に並んでいること）。
    cell_off: u32[cols*rows+1]。grid: (lat0, lon0, cell_lat, cell_lon, cols, rows)。
    a < b の無向辺（a 昇順・同じ a では b 昇順）と、量子化済みの長さ wq（u16）。
    """
    import numpy as np
    lat0, lon0, cell_lat, cell_lon, cols, rows = grid
    n, m = len(lat_i), len(a)
    row, col = cell // cols, cell % cols
    dlat = lat_i - (lat0 + row * cell_lat)
    dlon = lon_i - (lon0 + col * cell_lon)
    if n and (dlat.min() < 0 or dlon.min() < 0 or dlat.max() > 0xFFFF or dlon.max() > 0xFFFF):
        raise ValueError("セルが大きすぎて座標が u16 に収まりません（--cell-m を小さく）")
    if m and (np.any(a >= b) or np.any(np.diff(a) < 0)):
        raise ValueError("辺は a < b で a の昇順に並べてください")
    off = np.zeros(n + 1, dtype=np.int64)
    np.cumsum(np.bincount(a, minlength=n), out=off[1:])
    header = struct.pack("<4sIIIiiiiIIII", b"KWG2", 2, n, m, lat0, lon0, cell_lat, cell_lon,
                         cols, rows, unit_mm, 0)
    parts = [header + b"\0" * (HEADER - len(header))]
    for arr in (cell_off.astype("<u4"), dlat.astype("<u2"), dlon.astype("<u2"), off.astype("<u4"),
                b.astype("<u4"), wq.astype("<u2")):
        raw = arr.tobytes()
        parts.append(raw + b"\0" * (_align8(len(raw)) - len(raw)))
    return b"".join(parts)


def decode(data: bytes) -> dict:
    """KWG1 / KWG2 → {"n", "lat", "lon"（度の list）, "off", "adj", "w"（m の list。両向きの CSR）}。"""
    magic = data[:4]
    if magic == b"KWG1":
        _magic, _ver, n, e = struct.unpack_from("<4sIII", data, 0)
        cols, rows, unit_mm = struct.unpack_from("<III", data, 32)
        if unit_mm == 0:
            raise ValueError("辺の長さの単位が 0 です")
        lat_at = HEADER
        lon_at = lat_at + _align8(n * 4)
        cell_at = lon_at + _align8(n * 4)
        off_at = cell_at + _align8((cols * rows + 1) * 4)
        adj_at = off_at + _align8((n + 1) * 4)
        w_at = adj_at + _align8(e * 4)
        unit_m = unit_mm / 1000.0
        return {
            "n": n,
            "lat": [x / 1e6 for x in _array("i", data, lat_at, n)],
            "lon": [x / 1e6 for x in _array("i", data, lon_at, n)],
            "off": list(_array("I", data, off_at, n + 1)),
            "adj": list(_array("I", data, adj_at, e)),
            "w": [x * unit_m for x in _array("H", data, w_at, e)],
        }
    if magic != b"KWG2":
        raise ValueError("KWG1 / KWG2 の徒歩グラフではありません")
    _magic, _ver, n, m, lat0, lon0, cell_lat, cell_lon, cols, rows, unit_mm = struct.unpack_from(
        "<4sIIIiiiiIII", data, 0)
    if unit_mm == 0:
        raise ValueError("辺の長さの単位が 0 です")
    cell_at = HEADER
    dlat_at = cell_at + _align8((cols * rows + 1) * 4)
    dlon_at = dlat_at + _align8(n * 2)
    off_at = dlon_at + _align8(n * 2)
    adj_at = off_at + _align8((n + 1) * 4)
    w_at = adj_at + _align8(m * 4)
    cell = _array("I", data, cell_at, cols * rows + 1)
    dlat = _array("H", data, dlat_at, n)
    dlon = _array("H", data, dlon_at, n)
    up_off = _array("I", data, off_at, n + 1)
    up_adj = _array("I", data, adj_at, m)
    unit_m = unit_mm / 1000.0
    up_w = [x * unit_m for x in _array("H", data, w_at, m)]
    lat = [0.0] * n
    lon = [0.0] * n
    for c in range(cols * rows):
        r, k = divmod(c, cols)
        blat, blon = lat0 + r * cell_lat, lon0 + k * cell_lon
        for i in range(cell[c], cell[c + 1]):
            lat[i] = (blat + dlat[i]) / 1e6
            lon[i] = (blon + dlon[i]) / 1e6
    # 両向きの CSR に広げる（各ノードの隣は番号順）
    deg = [0] * n
    for i in range(n):
        deg[i] += up_off[i + 1] - up_off[i]
        for k in range(up_off[i], up_off[i + 1]):
            deg[up_adj[k]] += 1
    off = [0] * (n + 1)
    for i in range(n):
        off[i + 1] = off[i] + deg[i]
    pos = off[:-1]
    adj = [0] * off[n]
    w = [0.0] * off[n]
    for i in range(n):
        for k in range(up_off[i], up_off[i + 1]):
            j, wk = up_adj[k], up_w[k]
            adj[pos[i]] = j
            w[pos[i]] = wk
            pos[i] += 1
            adj[pos[j]] = i
            w[pos[j]] = wk
            pos[j] += 1
    return {"n": n, "lat": lat, "lon": lon, "off": off, "adj": adj, "w": w}
