#!/usr/bin/env python3
"""公的なオープンデータの取得に共通する部分（opendata_mhlw.py / opendata_kyoto_city.py から使う）。
標準ライブラリのみ。

  - robots.txt を確認し、禁止されているパスは取らない
  - 同じホストへは前の取得から REQUEST_INTERVAL_S 秒あける
  - 出力フォルダに meta.json（取得元・ライセンス・出典の表記・取得日時・件数）を書く
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.parse
import urllib.request
import urllib.robotparser

USER_AGENT = "Mozilla/5.0 (compatible; zerogiga-map-kyoto-data-script/1.0; offline transit app)"
ROBOTS_AGENT = "zerogiga-map-kyoto-data-script"
REQUEST_INTERVAL_S = 2.0
DEFAULT_ROOT = os.path.join("data", "master", "opendata")


class Fetcher:
    """ホストごとに robots.txt を1回だけ読み、取得の間隔をあける。"""

    def __init__(self, interval: float = REQUEST_INTERVAL_S, log=print):
        self.interval = interval
        self.log = log
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._last: dict[str, float] = {}

    def _wait(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            rest = self.interval - (time.monotonic() - last)
            if rest > 0:
                time.sleep(rest)

    def _raw(self, url: str, data: bytes | None = None, headers: dict | None = None,
             timeout: float = 300.0) -> bytes:
        host = urllib.parse.urlsplit(url).netloc
        self._wait(host)
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return res.read()
        finally:
            self._last[host] = time.monotonic()

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        host = f"{parts.scheme}://{parts.netloc}"
        rp = self._robots.get(host)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            try:
                rp.parse(self._raw(host + "/robots.txt", timeout=60).decode("utf-8", "replace").splitlines())
            except Exception:  # robots.txt が無い（404 など）なら制限なし
                rp.parse([])
            self._robots[host] = rp
        return rp.can_fetch(ROBOTS_AGENT, url)

    def get(self, url: str, form: dict[str, str] | None = None, referer: str | None = None) -> bytes:
        """GET（form を渡すと POST。application/x-www-form-urlencoded、UTF-8）。"""
        if not self.allowed(url):
            raise PermissionError(f"robots.txt で禁止: {url}")
        data = urllib.parse.urlencode(form, encoding="utf-8").encode("ascii") if form is not None else None
        headers = {"Referer": referer} if referer else None
        self.log(f"  取得: {url}" + ("（POST）" if form is not None else ""))
        return self._raw(url, data=data, headers=headers)


def write_meta(out_dir: str, meta: dict) -> str:
    """out_dir/meta.json を書く（fetched_at を足す）。"""
    os.makedirs(out_dir, exist_ok=True)
    meta = {**meta, "fetched_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    path = os.path.join(out_dir, "meta.json")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return path


def latest_dir(root: str) -> str | None:
    """root の下の最新（名前順で最後）のフォルダ。無ければ None。読む側（施設DBの生成など）が使う。"""
    if not os.path.isdir(root):
        return None
    dirs = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    return os.path.join(root, dirs[-1]) if dirs else None
