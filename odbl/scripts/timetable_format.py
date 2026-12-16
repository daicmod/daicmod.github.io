#!/usr/bin/env python3
"""timetable.bin（KTT1）のコンテナ形式。書き出しと検証用の読み出し。標準ライブラリのみ。

ファイル構造（すべてリトルエンディアン）:
    0   magic   b"KTT1"
    4   version u32
    8   n_sec   u32
    12  reserved u32
    16  セクション表 n_sec × 16 byte: tag(4 ASCII) / offset u32 / length u32 / count u32
    以降 各セクションの本体（先頭は8バイト境界に揃える）

8バイト境界に揃えているので、Dart では ByteBuffer.asUint32List(offset, count) などで
コピーなしに型付き配列ビューとして参照できる。
"""

from __future__ import annotations

import struct
import sys
from array import array

MAGIC = b"KTT1"
VERSION = 1
ALIGN = 8
NONE_U32 = 0xFFFFFFFF
NONE_U16 = 0xFFFF

_LITTLE = sys.byteorder == "little"


def _align(n: int) -> int:
    return (n + ALIGN - 1) // ALIGN * ALIGN


def typed(code: str, values) -> array:
    """array を作る。code: 'B' u8 / 'H' u16 / 'I' u32 / 'i' i32。"""
    a = array(code, values)
    expected = {"B": 1, "H": 2, "I": 4, "i": 4}[code]
    if a.itemsize != expected:  # 念のため（通常の環境では一致する）
        raise RuntimeError(f"array('{code}') の要素サイズが {a.itemsize} です")
    return a


class StringTable:
    """重複排除した UTF-8 文字列表。index 0 は空文字列。"""

    def __init__(self) -> None:
        self._index: dict[str, int] = {"": 0}
        self._items: list[str] = [""]

    def add(self, s: str | None) -> int:
        s = s or ""
        i = self._index.get(s)
        if i is None:
            i = len(self._items)
            self._index[s] = i
            self._items.append(s)
        return i

    def __len__(self) -> int:
        return len(self._items)

    def encode(self) -> tuple[bytes, array]:
        blob = bytearray()
        offsets = typed("I", [0])
        for s in self._items:
            blob += s.encode("utf-8")
            offsets.append(len(blob))
        return bytes(blob), offsets


class BinWriter:
    def __init__(self, magic: bytes = MAGIC, version: int = VERSION) -> None:
        self.magic = magic
        self.version = version
        self.sections: list[tuple[str, bytes, int]] = []

    def add(self, tag: str, data, count: int | None = None) -> None:
        if len(tag) != 4:
            raise ValueError(f"tag は4文字: {tag!r}")
        if any(t == tag for t, _, _ in self.sections):
            raise ValueError(f"tag が重複しています: {tag}")
        if isinstance(data, array):
            n = len(data)
            if not _LITTLE and data.itemsize > 1:
                data = array(data.typecode, data)
                data.byteswap()
            raw = data.tobytes()
        else:
            raw = bytes(data)
            n = len(raw)
        self.sections.append((tag, raw, n if count is None else count))

    def add_strings(self, prefix: str, table: StringTable) -> None:
        """prefix は2文字。<prefix>SB に本体、<prefix>SO にオフセット(u32, 個数+1)。"""
        blob, offsets = table.encode()
        self.add(prefix + "SB", blob)
        self.add(prefix + "SO", offsets, len(table))

    def to_bytes(self) -> bytes:
        n = len(self.sections)
        pos = _align(16 + 16 * n)
        table = bytearray()
        body = bytearray()
        for tag, raw, count in self.sections:
            table += struct.pack("<4sIII", tag.encode("ascii"), pos, len(raw), count)
            body += raw
            pad = _align(len(raw)) - len(raw)
            body += b"\0" * pad
            pos += len(raw) + pad
        head = struct.pack("<4sIII", self.magic, self.version, n, 0) + table
        head += b"\0" * (_align(len(head)) - len(head))
        return bytes(head) + bytes(body)

    def write(self, path: str) -> int:
        data = self.to_bytes()
        with open(path, "wb") as f:
            f.write(data)
        return len(data)

    def size_report(self) -> list[tuple[str, int]]:
        return sorted(((t, len(r)) for t, r, _ in self.sections), key=lambda x: -x[1])


class BinReader:
    """検証スクリプト用の読み出し。"""

    def __init__(self, path_or_bytes, magic: bytes = MAGIC) -> None:
        if isinstance(path_or_bytes, (bytes, bytearray)):
            self.data = bytes(path_or_bytes)
        else:
            with open(path_or_bytes, "rb") as f:
                self.data = f.read()
        m, self.version, n, _ = struct.unpack_from("<4sIII", self.data, 0)
        if m != magic:
            raise ValueError(f"magic が違います: {m!r}")
        self.sections: dict[str, tuple[int, int, int]] = {}
        for i in range(n):
            tag, off, length, count = struct.unpack_from("<4sIII", self.data, 16 + 16 * i)
            self.sections[tag.decode("ascii")] = (off, length, count)
        self._str_cache: dict[str, list[str]] = {}

    def has(self, tag: str) -> bool:
        return tag in self.sections

    def raw(self, tag: str) -> bytes:
        off, length, _ = self.sections[tag]
        return self.data[off:off + length]

    def arr(self, tag: str, code: str) -> array:
        a = array(code)
        a.frombytes(self.raw(tag))
        if not _LITTLE and a.itemsize > 1:
            a.byteswap()
        return a

    def count(self, tag: str) -> int:
        return self.sections[tag][2]

    def strings(self, prefix: str = "ST") -> list[str]:
        if prefix not in self._str_cache:
            blob = self.raw(prefix + "SB")
            offs = self.arr(prefix + "SO", "I")
            self._str_cache[prefix] = [
                blob[offs[i]:offs[i + 1]].decode("utf-8") for i in range(len(offs) - 1)
            ]
        return self._str_cache[prefix]