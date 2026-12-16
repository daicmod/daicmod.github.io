#!/usr/bin/env python3
"""都市の範囲とズームを絞った軽量 pmtiles を生成するスクリプト (Windows対応)

標準ライブラリのみ。pmtiles CLI (go-pmtiles) が無ければ GitHub から
自動でダウンロードして同じフォルダに置きます。

既定の範囲・出力先は都市の設定（scripts/cities/<city>.json の map_bbox / master_pmtiles /
assets.pmtiles。--city か ZEROGIGA_CITY で選ぶ）から取る。
この出力（京都なら data/master/kyoto.pmtiles）を地図タイルのマスターデータとして扱う。
- 横に <出力>.json（取得元・ビルド日・範囲・ズーム・sha256）を書く。
- 生成は一時ファイルに行い、成功してから置き換える（失敗してもマスターは壊れない）。
- アプリ同梱版は --install でマスターから assets/map/<都市>.pmtiles へコピーする。
- extract はタイル単位で切り出すため、低ズームのタイル（z0 は1枚で全世界）には範囲外の
  陸地・海岸線もそのまま残る（bbox で図形が切り取られるわけではない）。
  ヘッダの bounds には --bbox / --region の範囲が入り、アプリ（lib/core/basemap.dart）は
  それを読んでカメラを範囲内に制限し、最小ズームも制限して世界が見えないようにしている。
- 範囲やズームを絞った別版が欲しいときは、マスターを --src にして再抽出できる
  （Protomaps から取り直さなくてよい）。

使い方:
  python make_pmtiles.py --maxzoom 13 --install
  python make_pmtiles.py --city kyoto --maxzoom 13 --minzoom 8 --install
  python make_pmtiles.py --build 20261210
  python make_pmtiles.py --src kansai.pmtiles
  python make_pmtiles.py --region kyoto.geojson
  python make_pmtiles.py --bbox 134.85,34.70,136.06,35.80   # 京都府全域
  python make_pmtiles.py --src data/master/kyoto.pmtiles --maxzoom 12 --out data/master/kyoto_z12.pmtiles
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

BUILD_BASE = "https://build.protomaps.com"
RELEASE_API = "https://api.github.com/repos/protomaps/go-pmtiles/releases/latest"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import city_config  # noqa: E402

city_config.pre_parse_city()
CITY = city_config.load_city()
# 都市の設定の地図の範囲: 西,南,東,北 (経度,緯度)
DEFAULT_BBOX = ",".join(str(v) for v in CITY["map_bbox"])

EXE_NAME = "pmtiles.exe" if sys.platform == "win32" else "pmtiles"
DEFAULT_OUT = CITY["master_pmtiles"]                    # マスター（アプリには入れない）
DEFAULT_INSTALL = city_config.asset("pmtiles", CITY)   # アプリ同梱先


def ensure_pmtiles() -> str:
    """PATH → スクリプトと同じフォルダ → 自動ダウンロード の順で pmtiles を探す"""
    found = shutil.which("pmtiles")
    if found:
        return found
    local = HERE / EXE_NAME
    if local.exists():
        return str(local)

    print("pmtiles CLI が見つからないためダウンロードします...")
    with urllib.request.urlopen(RELEASE_API, timeout=30) as r:
        release = json.load(r)

    sysname = {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x86_64"

    asset = None
    for a in release["assets"]:
        n = a["name"].lower()
        if sysname in n and arch in n and n.endswith((".zip", ".tar.gz")):
            asset = a
            break
    if asset is None:
        sys.exit("対応するpmtilesバイナリが見つかりません。手動で導入してください: "
                 "https://github.com/protomaps/go-pmtiles/releases")

    archive = HERE / Path(asset["name"]).name  # 名前にパスが混じっていても HERE の外に置かない
    urllib.request.urlretrieve(asset["browser_download_url"], archive)
    try:
        _verify_release_checksum(release, asset["name"], archive)
        # 実行ファイル1つだけを取り出す（extractall はアーカイブ内の ../ や絶対パスで
        # HERE の外に書き出しうる。Python 3.10 の tarfile には filter が無い）
        data = None
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as z:
                for info in z.infolist():
                    if not info.is_dir() and Path(info.filename.replace("\\", "/")).name == EXE_NAME:
                        data = z.read(info)
                        break
        else:
            import tarfile
            with tarfile.open(archive) as t:
                for m in t.getmembers():
                    if m.isfile() and Path(m.name).name == EXE_NAME:
                        f = t.extractfile(m)
                        data = f.read() if f else None
                        break
    finally:
        archive.unlink(missing_ok=True)
    if data is None:
        sys.exit("ダウンロードしたアーカイブに pmtiles が含まれていませんでした")
    local.write_bytes(data)
    if sys.platform != "win32":
        local.chmod(0o755)
    return str(local)


def _verify_release_checksum(release: dict, asset_name: str, archive: Path) -> None:
    """リリースに checksums ファイルがあれば、ダウンロードしたアーカイブの SHA-256 を照合する。

    一致しなければ（改ざん・破損）実行ファイルを置かずに終了する。
    """
    sums = next((a for a in release.get("assets", [])
                 if "checksums" in a.get("name", "").lower()), None)
    if sums is None:
        print("  警告: リリースに checksums ファイルが無いため、ハッシュを照合できません")
        return
    with urllib.request.urlopen(sums["browser_download_url"], timeout=30) as r:
        text = r.read().decode("utf-8", errors="replace")
    expected = None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset_name:
            expected = parts[0].lower()
            break
    if expected is None:
        archive.unlink(missing_ok=True)
        sys.exit(f"checksums に {asset_name} の行がありません。手動で導入してください")
    actual = sha256_of(archive)
    if actual != expected:
        archive.unlink(missing_ok=True)
        sys.exit(f"pmtiles のハッシュが一致しません（期待 {expected}, 実際 {actual}）")
    print("  SHA-256 を照合しました")


def build_exists(exe: str, url: str) -> bool:
    """pmtiles CLI 自身でヘッダを読めるかを確認 (HEAD等がブロックされる問題を回避)"""
    try:
        r = subprocess.run([exe, "show", url], capture_output=True, timeout=90)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def find_latest_build(exe: str, days: int = 10) -> str:
    """Protomaps の日次ビルド(世界)から最新のものを探す"""
    today = dt.datetime.now(dt.timezone.utc).date()
    for i in range(days + 1):
        day = today - dt.timedelta(days=i)
        url = f"{BUILD_BASE}/{day:%Y%m%d}.pmtiles"
        print(f"  確認中: {day:%Y%m%d} ...", end=" ", flush=True)
        if build_exists(exe, url):
            print("OK")
            return url
        print("なし")
    sys.exit("最新ビルドが見つかりませんでした。--build YYYYMMDD か --src で指定してください\n"
             "(ビルド一覧: https://maps.protomaps.com/builds)")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_manifest(out: Path, src: str, a: argparse.Namespace) -> Path:
    """マスターの素性を <out>.json に残す（どのビルドから、どの範囲・ズームで作ったか）。"""
    m = re.search(r"(\d{8})\.pmtiles$", src)
    manifest = {
        "file": out.name,
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": src,
        "source_build_date": m.group(1) if m else None,  # Protomaps 日次ビルドの日付（ローカル --src では不明）
        "bbox": None if a.region else a.bbox,
        "region": a.region or None,
        "minzoom": a.minzoom,
        "maxzoom": a.maxzoom,
        "size_bytes": out.stat().st_size,
        "sha256": sha256_of(out),
    }
    path = out.with_name(out.name + ".json")
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    p = argparse.ArgumentParser(description=f"{CITY['label']}の軽量pmtilesを生成（マスターデータ）")
    city_config.add_city_argument(p)
    p.add_argument("--out", default=DEFAULT_OUT, help=f"出力ファイル（マスター。既定 {DEFAULT_OUT}）")
    p.add_argument("--install", nargs="?", const=DEFAULT_INSTALL, default=None, metavar="PATH",
                   help=f"生成したマスターをアプリ同梱先へコピー（PATH省略時 {DEFAULT_INSTALL}）")
    p.add_argument("--src", default="", help="入力pmtiles(URLまたはパス)。未指定ならProtomaps最新ビルド")
    p.add_argument("--build", default="", help="Protomapsのビルド日 YYYYMMDD (例: 20261210)。未指定なら最新を自動探索")
    p.add_argument("--bbox", default=DEFAULT_BBOX, help="西,南,東,北")
    p.add_argument("--region", default="", help="府境GeoJSON(指定時はbboxの代わりに使用)")
    p.add_argument("--minzoom", type=int, default=0)
    p.add_argument("--maxzoom", type=int, default=14)
    p.add_argument("--no-optimize", action="store_true",
                   help="--install でマスターをそのままコピーする（既定は optimize_tiles.py で軽くする）")
    a = p.parse_args()

    exe = ensure_pmtiles()
    if a.src:
        src = a.src
    elif a.build:
        src = f"{BUILD_BASE}/{a.build}.pmtiles"
    else:
        print("最新の Protomaps ビルドを探索中...")
        src = find_latest_build(exe)
    print(f"入力: {src}")
    print(f"ズーム: z{a.minzoom}-z{a.maxzoom}")

    cmd = [exe, "extract", src, a.out,
           f"--minzoom={a.minzoom}", f"--maxzoom={a.maxzoom}"]
    if a.region:
        cmd.append(f"--region={a.region}")
        print(f"範囲: {a.region} (ポリゴン)")
    else:
        cmd.append(f"--bbox={a.bbox}")
        print(f"範囲: bbox {a.bbox}")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 一時ファイルに作り、成功してから置き換える（途中で失敗しても既存マスターを残す）
    tmp = out.with_name(out.stem + ".new" + out.suffix)
    if tmp.exists():
        tmp.unlink()
    cmd[3] = str(tmp)
    try:
        subprocess.run(cmd, check=True)
        print()
        subprocess.run([exe, "show", str(tmp)], check=True)
        os.replace(tmp, out)
    finally:
        if tmp.exists():
            tmp.unlink()

    manifest = write_manifest(out, src, a)
    print(f"\n出力: {out.resolve()} ({out.stat().st_size / 1024 / 1024:.1f} MB)")
    print(f"マニフェスト: {manifest}")

    if a.install:
        dest = Path(a.install)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if a.no_optimize:
            shutil.copy2(out, dest)
        else:
            # スタイル（assets/map/style*.json）が使わないレイヤー・属性・地物 id を除いて同梱する。
            # マスターは全部入りのまま残す（スタイルを変えたらマスターから作り直す）
            from optimize_tiles import optimize, default_styles
            optimize(str(out), str(dest), default_styles())
        print(f"アプリ同梱先へ書き出し: {dest} ({dest.stat().st_size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    main()