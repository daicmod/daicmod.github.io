#!/usr/bin/env python3
"""地図データ（B-1〜B-3）をまとめて作り直す。プロジェクトのルートで実行する（Windows / macOS / Linux）。

    python scripts/osm_update.py                 # 全部（pbf は取り直す）
    python scripts/osm_update.py --no-download   # 手元の pbf を使う
    python scripts/osm_update.py --only places   # 施設DBだけ（walk / tiles / spiders / opendata / mhlw / places から選ぶ）
    python scripts/osm_update.py --serial        # 1 つずつ順に実行する（ログを読みやすくしたいとき）
    python scripts/osm_update.py --only sprites  # スプライト（既定では動かさない。めったに変わらない）

都市は --city か環境変数 ZEROGIGA_CITY（既定 kyoto）。範囲・入出力は scripts/cities/<city>.json から取る。

手順（互いに関係の無いものは同時に動かす）:
    tiles   : make_pmtiles.py --maxzoom 13 --minzoom 8 --install
              → マスター（data/master/<city>.pmtiles）と、スタイルが使わない属性を落とした assets.pmtiles
    spiders : chain_spiders.py → data/master/spiders/<日付>/（ATP に無いチェーン。chain_spiders が true の都市だけ）
    opendata: opendata_kyoto_city.py → data/master/opendata/<key>/（自治体の公式のトイレ一覧など。
              都市の設定に opendata_portal がある都市だけ。同じ更新日のものは取り直さない）
    mhlw    : opendata_mhlw.py → data/master/opendata/mhlw/<時点>/（医療情報ネットの薬局・病院・診療所・歯科。
              年2回の公表。同じ時点で取得済みの種類は取り直さない）
    walk    : osm_csr.py → assets.walk_graph（pbf を取り直す。--no-download で手元の pbf）
    places  : osm_sqlite.py --atp --wikidata → マスターの施設DB と assets.places（KPL1）
              walk の pbf と spiders・opendata・mhlw の出力を読むので、それらが終わってから動く
    tiles・spiders・opendata・mhlw・walk は同時に動く（ネットワーク待ちと CPU を重ねる）。places は最後。
    sprites : fetch_map_sprites.py → assets/map/local/sprites/v4/（--only sprites のときだけ。git が要る）

決まり:
  - 先に GTFS の更新（update_data.py）を済ませる。walk の範囲は最新の GTFS フォルダから決まる。
    walk を作り直したら update_data.py をもう一度実行する（徒歩乗換は徒歩グラフから計算する）。
  - グリフ（gen_glyphs.py / subset_glyphs.py）は施設DBと時刻表の文字を拾うので、このあとに手で実行する
    （UPDATE_DATA.md B-4）。
  - タイルを更新したら lib/core/city_config.dart の pmtilesLocalName、グリフを更新したら
    lib/core/basemap.dart の _localDirName を上げる（スプライトも）。施設バイナリはアセットから直接読むので不要。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

SCRIPTS = os.path.dirname(os.path.abspath(__file__))

# 名前 → (スクリプトと引数, 先に終わっている必要のある手順)
STEPS: dict[str, tuple[list[str], tuple[str, ...]]] = {
    "tiles": (["make_pmtiles.py", "--maxzoom", "13", "--minzoom", "8", "--install"], ()),
    "spiders": (["chain_spiders.py"], ()),
    "opendata": (["opendata_kyoto_city.py"], ()),
    "mhlw": (["opendata_mhlw.py"], ()),
    "walk": (["osm_csr.py"], ()),
    "places": (["osm_sqlite.py", "--atp", "--wikidata"], ("walk", "spiders", "opendata", "mhlw")),
    "sprites": (["fetch_map_sprites.py"], ()),
}
# 既定では動かさない手順（--only で指定したときだけ）
OPTIONAL = {"sprites"}

_print_lock = threading.Lock()


def _say(name: str, line: str) -> None:
    with _print_lock:
        print(f"[{name:<7}] {line}", flush=True)


def run_step(name: str, args: list[str], env: dict) -> tuple[int, float]:
    """手順 1 つを子プロセスで動かし、出力の各行に [名前] を付けて流す。(終了コード, 秒)。"""
    t0 = time.monotonic()
    _say(name, "開始: python " + " ".join(args))
    proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS, args[0]), *args[1:]],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            encoding="utf-8", errors="replace", bufsize=1)
    assert proc.stdout is not None
    for raw in proc.stdout:
        # 進捗表示の \r 区切りは最後の表示だけ残す
        line = raw.rstrip("\r\n").rsplit("\r", 1)[-1]
        if line.strip():
            _say(name, line)
    code = proc.wait()
    sec = time.monotonic() - t0
    _say(name, f"{'完了' if code == 0 else f'失敗（終了コード {code}）'} {sec:.0f} 秒")
    return code, sec


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="地図データ（タイル・徒歩グラフ・施設DB）をまとめて作り直す",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--city", help="都市（scripts/cities/<id>.json。既定は環境変数 ZEROGIGA_CITY か kyoto）")
    ap.add_argument("--only", nargs="+", choices=list(STEPS), metavar="STEP",
                    help=f"この手順だけ動かす（{' / '.join(STEPS)}。sprites はこのときだけ）。依存する手順は動かさない")
    ap.add_argument("--skip", nargs="+", choices=list(STEPS), default=[], metavar="STEP",
                    help="この手順を飛ばす")
    ap.add_argument("--no-download", action="store_true", help="pbf を取り直さず手元のファイルを使う（walk）")
    ap.add_argument("--offline", action="store_true",
                    help="ネットワークを使わない: pbf を取り直さず、tiles・spiders・opendata・mhlw を飛ばし、"
                         "施設DBは ATP・Wikidata のキャッシュだけで作る")
    ap.add_argument("--serial", action="store_true", help="手順を同時に動かさず、1 つずつ順に実行する")
    a = ap.parse_args()

    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if a.city:
        env["ZEROGIGA_CITY"] = a.city
    steps = {k: (list(v[0]), v[1]) for k, v in STEPS.items()}
    skip = set(a.skip)
    if a.offline:
        skip |= {"tiles", "spiders", "opendata", "mhlw"}
        steps["places"][0].extend(["--atp-offline", "--wikidata-offline"])
    if a.no_download or a.offline:
        steps["walk"][0].append("--no-download")
    todo = [k for k in steps if (k in a.only if a.only else k not in OPTIONAL) and k not in skip]
    if not todo:
        print("動かす手順がありません", file=sys.stderr)
        return 1

    results: dict[str, int] = {}
    times: dict[str, float] = {}
    events = {k: threading.Event() for k in todo}

    def task(name: str) -> None:
        args, deps = steps[name]
        for d in deps:
            if d in events:
                events[d].wait()
        if any(results.get(d, 0) != 0 for d in deps):
            _say(name, "前の手順が失敗したので動かしません")
            results[name] = -1
        else:
            results[name], times[name] = run_step(name, args, env)
        events[name].set()

    t0 = time.monotonic()
    if a.serial:
        for name in todo:
            task(name)
            if results[name] != 0:
                break
    else:
        with ThreadPoolExecutor(max_workers=len(todo)) as pool:
            list(pool.map(task, todo))
    total = time.monotonic() - t0

    print("\n結果:")
    for name in todo:
        code = results.get(name)
        status = "未実行" if code is None else "ok" if code == 0 else "前の手順の失敗で中止" if code < 0 else "失敗"
        sec = f"{times[name]:.0f} 秒" if name in times else ""
        print(f"  {name:<8} {status:<6} {sec}")
    print(f"  合計 {total:.0f} 秒")
    if all(results.get(k) == 0 for k in todo):
        print("\n次: グリフ（UPDATE_DATA.md B-4）と、変えたアセットのキャッシュ名（pmtilesLocalName / _localDirName）。"
              "\n徒歩グラフを作り直したら update_data.py をもう一度実行して徒歩乗換を計算し直す。")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
