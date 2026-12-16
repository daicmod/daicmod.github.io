#!/usr/bin/env python3
"""地図タイル（pmtiles）から、アプリのスタイルが使わないデータを取り除いて軽くする。

使い方:
    python scripts/optimize_tiles.py <入力.pmtiles> <出力.pmtiles> [--styles assets/map/style*.json]

make_pmtiles.py の --install が、マスター（data/master/<都市>.pmtiles）からアプリ同梱版を作るときに呼ぶ。
マスターはそのまま残る（スタイルを変えて新しい項目を使うようになったら、マスターから作り直せばよい）。

取り除くもの（見た目は変わらない）:
- レイヤー: どのスタイルの source-layer にも出てこないもの（Protomaps の transit など）
- 属性: どのスタイルの layers にも文字列として出てこないキー（name:fr などの各国語名、
  wikidata、pgf:name:xx など）。式の中の文字列をすべて「使われうるキー」とみなすので、
  ["get", ...] / ["has", ...] / 旧形式のフィルタ / "{name}" のどれで参照していても残る。
  キーを式で組み立てる（["get", ["concat", ...]]）スタイルには使えないので、その場合は中止する。
- 地物の id（MapLibre は feature-state・promoteId を使うときだけ読む。アプリは使っていない）
- 使われなくなった値（values 表）

図形（geometry）のバイト列には手を触れないので、描画結果は変わらない。
タイルは gzip（最大圧縮）で書き直し、同じ内容のタイルは 1 つにまとめる。
標準ライブラリと pmtiles（pip install pmtiles）だけを使う。
"""
from __future__ import annotations

import argparse
import glob
import gzip
import hashlib
import json
import os
import sys

from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

# ---- protobuf（MVT に要る分だけ） -------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if b < 0x80:
            return result, i
        shift += 7


def _enc_varint(v: int) -> bytes:
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _fields(buf: bytes):
    """(フィールド番号, wire type, 値) を順に返す。長さ付きは bytes、varint は int。"""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 2:
            ln, i = _varint(buf, i)
            v = buf[i:i + ln]
            i += ln
        elif wt == 1:
            v = buf[i:i + 8]
            i += 8
        elif wt == 5:
            v = buf[i:i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield num, wt, v


def _len_field(num: int, payload: bytes) -> bytes:
    return _enc_varint(num << 3 | 2) + _enc_varint(len(payload)) + payload


def _varint_field(num: int, v: int) -> bytes:
    return _enc_varint(num << 3) + _enc_varint(v)


def _packed(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


# ---- スタイルから使うものを集める -------------------------------------------------


def _strings(v, out: set[str]) -> None:
    if isinstance(v, str):
        out.add(v)
        # 旧形式のテキスト "{name}" のトークン
        start = v.find("{")
        while start >= 0:
            end = v.find("}", start)
            if end < 0:
                break
            out.add(v[start + 1:end])
            start = v.find("{", end)
    elif isinstance(v, list):
        for x in v:
            _strings(x, out)
    elif isinstance(v, dict):
        for k, x in v.items():
            _strings(x, out)


def _dynamic_get(v) -> bool:
    """["get", <式>] のようにキーを式で作っているか。"""
    if isinstance(v, list):
        if len(v) >= 2 and v[0] in ("get", "has", "!has") and not isinstance(v[1], str):
            return True
        return any(_dynamic_get(x) for x in v)
    if isinstance(v, dict):
        return any(_dynamic_get(x) for x in v.values())
    return False


def style_usage(paths: list[str], source: str) -> tuple[set[str], set[str]]:
    """(使うレイヤー名, 使われうるキー)。"""
    layers: set[str] = set()
    strings: set[str] = set()
    for path in paths:
        with open(path, encoding="utf-8") as f:
            style = json.load(f)
        for layer in style.get("layers", []):
            if layer.get("source") != source:
                continue
            layers.add(layer["source-layer"])
            for key in ("filter", "layout", "paint"):
                if key in layer:
                    if _dynamic_get(layer[key]):
                        sys.exit(f"{path} の {layer['id']} はキーを式で組み立てているので、属性を削れません")
                    _strings(layer[key], strings)
    return layers, strings


# ---- タイルの書き換え ---------------------------------------------------------------


class Stats:
    def __init__(self) -> None:
        self.dropped_layers: dict[str, int] = {}
        self.dropped_keys: dict[str, int] = {}


def _rewrite_layer(buf: bytes, keep_keys: set[str], stats: Stats) -> bytes:
    name = b""
    keys: list[str] = []
    values: list[bytes] = []
    features: list[bytes] = []
    rest: list[bytes] = []  # extent・version など
    for num, wt, v in _fields(buf):
        if num == 1:
            name = v
        elif num == 2:
            features.append(v)
        elif num == 3:
            keys.append(bytes(v).decode("utf-8"))
        elif num == 4:
            values.append(v)
        elif wt == 0:
            rest.append(_varint_field(num, v))
        else:
            raise ValueError(f"unexpected layer field {num}")

    keep = [k in keep_keys for k in keys]
    for k, ok in zip(keys, keep):
        if not ok:
            stats.dropped_keys[k] = stats.dropped_keys.get(k, 0) + 1
    new_key: dict[int, int] = {}
    new_val: dict[int, int] = {}
    out_keys: list[str] = []
    out_vals: list[bytes] = []
    out_feats: list[bytes] = []
    for fbuf in features:
        parts = []
        for num, wt, v in _fields(fbuf):
            if num == 1:
                continue  # id は使わない
            if num == 2:
                tags = _packed(v)
                kept = []
                for t in range(0, len(tags) - 1, 2):
                    k, val = tags[t], tags[t + 1]
                    if not keep[k]:
                        continue
                    if k not in new_key:
                        new_key[k] = len(out_keys)
                        out_keys.append(keys[k])
                    if val not in new_val:
                        new_val[val] = len(out_vals)
                        out_vals.append(values[val])
                    kept += [new_key[k], new_val[val]]
                if kept:
                    parts.append(_len_field(2, b"".join(_enc_varint(x) for x in kept)))
            elif num == 3:
                parts.append(_varint_field(3, v))
            elif num == 4:
                parts.append(_len_field(4, v))
            else:
                raise ValueError(f"unexpected feature field {num}")
        out_feats.append(b"".join(parts))

    out = [_len_field(1, name)]
    out += [_len_field(2, f) for f in out_feats]
    out += [_len_field(3, k.encode("utf-8")) for k in out_keys]
    out += [_len_field(4, v) for v in out_vals]
    out += rest
    return b"".join(out)


def rewrite_tile(mvt: bytes, keep_layers: set[str], keep_keys: set[str], stats: Stats) -> bytes:
    out = []
    for num, wt, v in _fields(mvt):
        if num != 3:
            raise ValueError(f"unexpected tile field {num}")
        name = next((bytes(x).decode("utf-8") for n, _, x in _fields(v) if n == 1), "")
        if name not in keep_layers:
            stats.dropped_layers[name] = stats.dropped_layers.get(name, 0) + 1
            continue
        out.append(_len_field(3, _rewrite_layer(v, keep_keys, stats)))
    return b"".join(out)


def optimize(src: str, dst: str, style_paths: list[str], source: str = "protomaps") -> None:
    keep_layers, keep_keys = style_usage(style_paths, source)
    print(f"スタイル {len(style_paths)} 件: レイヤー {sorted(keep_layers)}")
    stats = Stats()
    tmp = dst + ".tmp"
    in_bytes = out_bytes = 0
    with open(src, "rb") as fin:
        get = MmapSource(fin)
        reader = Reader(get)
        header = reader.header()
        metadata = reader.metadata()
        if header["tile_type"] != TileType.MVT:
            sys.exit("ベクタタイル（MVT）ではありません")
        comp = header["tile_compression"]
        if comp not in (Compression.GZIP, Compression.NONE):
            sys.exit(f"未対応のタイル圧縮です: {comp}")
        tiles = sorted(((zxy_to_tileid(*zxy), data) for zxy, data in all_tiles(get)),
                       key=lambda t: t[0])
        cache: dict[bytes, bytes] = {}
        with open(tmp, "wb") as fout:
            writer = Writer(fout)
            for tid, data in tiles:
                h = hashlib.sha1(data).digest()
                new = cache.get(h)
                if new is None:
                    raw = gzip.decompress(data) if comp == Compression.GZIP else data
                    new = gzip.compress(rewrite_tile(raw, keep_layers, keep_keys, stats),
                                        compresslevel=9, mtime=0)
                    cache[h] = new
                    in_bytes += len(data)
                    out_bytes += len(new)
                writer.write_tile(tid, new)
            header["tile_compression"] = Compression.GZIP
            if isinstance(metadata.get("vector_layers"), list):
                metadata["vector_layers"] = [
                    {**vl, "fields": {k: t for k, t in (vl.get("fields") or {}).items() if k in keep_keys}}
                    for vl in metadata["vector_layers"] if vl.get("id") in keep_layers
                ]
            metadata["zerogiga_optimized"] = "unused layers/keys/ids removed by scripts/optimize_tiles.py"
            writer.finalize(header, metadata)
    os.replace(tmp, dst)
    print(f"タイル {len(tiles)} 枚（内容 {len(cache)} 種）: {in_bytes / 1024 / 1024:.2f} MB → "
          f"{out_bytes / 1024 / 1024:.2f} MB")
    print(f"ファイル: {os.path.getsize(src) / 1024 / 1024:.2f} MB → {os.path.getsize(dst) / 1024 / 1024:.2f} MB")
    if stats.dropped_layers:
        print("除いたレイヤー: " + ", ".join(f"{k}({v})" for k, v in sorted(stats.dropped_layers.items())))
    top = sorted(stats.dropped_keys.items(), key=lambda kv: -kv[1])
    print(f"除いた属性キー {len(top)} 種（多い順）: " + ", ".join(k for k, _ in top[:25]) +
          (" …" if len(top) > 25 else ""))


def print_stats(path: str) -> None:
    """ズーム別・レイヤー別の大きさ（展開後のバイト数）を表示する。"""
    from collections import defaultdict
    from pmtiles.tile import tileid_to_zxy
    by_zoom: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])  # 枚数, 圧縮後, 展開後
    by_layer: dict[str, int] = defaultdict(int)
    by_layer_zoom: dict[tuple[str, int], int] = defaultdict(int)
    with open(path, "rb") as f:
        get = MmapSource(f)
        comp = Reader(get).header()["tile_compression"]
        for (z, x, y), data in all_tiles(get):
            raw = gzip.decompress(data) if comp == Compression.GZIP else data
            s = by_zoom[z]
            s[0] += 1
            s[1] += len(data)
            s[2] += len(raw)
            for num, _, v in _fields(raw):
                name = next((bytes(t).decode() for n, _, t in _fields(v) if n == 1), "")
                by_layer[name] += len(v)
                by_layer_zoom[(name, z)] += len(v)
    total = sum(s[2] for s in by_zoom.values()) or 1
    print("ズーム  枚数  圧縮後KB  展開後KB")
    for z in sorted(by_zoom):
        n, c, r = by_zoom[z]
        print(f"  z{z:<3} {n:5d} {c / 1024:9.0f} {r / 1024:9.0f}")
    zooms = sorted(by_zoom)
    print("レイヤー（展開後の割合）  " + " ".join(f"z{z:<5}" for z in zooms))
    for name, b in sorted(by_layer.items(), key=lambda kv: -kv[1]):
        row = " ".join(f"{by_layer_zoom[(name, z)] / 1024:6.0f}" for z in zooms)
        print(f"  {name:12s} {b / total * 100:5.1f}%  {row}")


def default_styles() -> list[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    return sorted(glob.glob(os.path.join(here, "..", "assets", "map", "style*.json")))


def main() -> int:
    ap = argparse.ArgumentParser(description="pmtiles からスタイルが使わないレイヤー・属性を除く")
    ap.add_argument("src")
    ap.add_argument("dst", nargs="?")
    ap.add_argument("--styles", nargs="+", default=None,
                    help="使うスタイル（既定 assets/map/style*.json。全部の和集合を残す）")
    ap.add_argument("--source", default="protomaps", help="スタイル内のベクタソース名")
    ap.add_argument("--stats", action="store_true", help="src のズーム別・レイヤー別の大きさを表示して終わる")
    a = ap.parse_args()
    if a.stats:
        print_stats(a.src)
        return 0
    if not a.dst:
        ap.error("dst が必要です")
    if os.path.abspath(a.src) == os.path.abspath(a.dst):
        sys.exit("入力と出力に同じファイルは指定できません")
    optimize(a.src, a.dst, a.styles or default_styles(), a.source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
