#!/usr/bin/env python3
"""版本化打包、防同版號覆蓋、同步與健康檢查腳本（支援 Option A 精簡目錄結構）"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_PATH = os.path.join(BASE_DIR, "rules.json")
ICLOUD_DST = "/Users/jimmy/Library/Mobile Documents/com~apple~CloudDocs/Gemini/台彩開獎看板/lottery-board-complete-suite/lottery-board-crossplatform"
DOWNLOADS_DIR = "/Users/jimmy/Downloads"
RELEASES_DIR = os.path.join(BASE_DIR, "releases")

ROOT_LAUNCHERS = {"Start_Mac.command", "start_win.bat"}
ROOT_README = "README.txt"
ROOT_README_DEST = "使用說明.txt"


def map_arcname(rel: str) -> str:
    """精簡門市目錄結構：根目錄只留啟動檔與使用說明，其餘收進 app/。"""
    if rel in ROOT_LAUNCHERS:
        return rel
    if rel == ROOT_README:
        return ROOT_README_DEST
    return f"app/{rel}"


def collect_runtime_entries() -> list:
    """若專案內已放入免安裝 Python（runtime/），一併打包進 app/runtime/。"""
    entries = []
    runtime_dir = os.path.join(BASE_DIR, "runtime")
    if not os.path.isdir(runtime_dir):
        return entries
    for root, _, filenames in os.walk(runtime_dir):
        for fn in filenames:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, BASE_DIR)
            entries.append((full, f"app/{rel}"))
    return entries


def check_zip_integrity(zip_path: str, expected_arcnames: list) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"ZIP 壓縮檔損毀：{bad}")
        names = set(zf.namelist())
        missing = [f for f in expected_arcnames if f not in names]
        if missing:
            raise RuntimeError(f"ZIP 缺少必要檔案：{missing}")


def check_local_health(host: str, port: int, expected_version: str) -> None:
    url = f"http://{host}:{port}/api/state"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        live_ver = data.get("version")
        if data.get("ok") and live_ver == expected_version:
            print(f"[health] ✅ 本機伺服器 {url} 正常，版號一致（{live_ver}）")
        elif data.get("ok"):
            print(f"[health] ⚠️  本機伺服器版號為 {live_ver}，與打包版號 {expected_version} 不同（請重啟 server.py）")
        else:
            print(f"[health] ⚠️  /api/state 回傳非 ok：{data}")
    except Exception as exc:
        print(f"[health] ℹ️  本機伺服器目前未啟動或無法連線（{exc}），略過線上比對")


def main() -> int:
    parser = argparse.ArgumentParser(description="執行測試關卡並打包版本化 ZIP")
    parser.add_argument("--force", action="store_true", help="允許覆蓋既有同版號 ZIP（預設禁止）")
    parser.add_argument("--skip-sync", action="store_true", help="略過同步至 iCloud")
    parser.add_argument("--copy-downloads", action="store_true", help="額外複製一份攜帶包到 /Users/jimmy/Downloads")
    args = parser.parse_args()

    with open(RULES_PATH, "r", encoding="utf-8") as f:
        rules = json.load(f)
    version = str(rules.get("version") or "dev")
    files = list(rules.get("package_files") or [])
    keep_n = int(rules.get("max_release_backups", 5))
    host = str(rules.get("default_host", "127.0.0.1"))
    port = int(rules.get("default_port", 8088))

    os.makedirs(RELEASES_DIR, exist_ok=True)
    versioned_zip = os.path.join(RELEASES_DIR, f"LotteryBoard-v{version}.zip")

    # 同版號防重發擋板（避免瀏覽器吃舊快取／覆蓋已發布版本）
    if os.path.exists(versioned_zip) and not args.force:
        print(
            f"[package] ❌ 已存在同版號備份：{versioned_zip}\n"
            "  請先執行 `python3 scripts/bump_version.py` 遞增版號，或確認需要覆蓋時加上 `--force`。",
            file=sys.stderr,
        )
        return 2

    print(f"[package] 版號：{version}")
    print("[package] 先執行 scripts/test.sh 關卡...")
    res = subprocess.run(["bash", os.path.join(BASE_DIR, "scripts", "test.sh")], cwd=BASE_DIR)
    if res.returncode != 0:
        print("[package] 測試未通過，已中止打包。", file=sys.stderr)
        return res.returncode

    # 同步單一來源到 iCloud 跨平台資料夾
    if not args.skip_sync and os.path.isdir(ICLOUD_DST):
        for rel in files:
            src = os.path.join(BASE_DIR, rel)
            dst = os.path.join(ICLOUD_DST, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        print(f"[package] 已同步 {len(files)} 個檔案至 iCloud 跨平台資料夾。")

    # 建立精簡目錄版 ZIP（根目錄僅留 Start_Mac.command / start_win.bat / 使用說明.txt / app/）
    runtime_entries = collect_runtime_entries()
    expected_arcnames = [map_arcname(rel) for rel in files]
    with zipfile.ZipFile(versioned_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in files:
            src = os.path.join(BASE_DIR, rel)
            arc = map_arcname(rel)
            info = zipfile.ZipInfo.from_file(src, arcname=arc)
            if rel in ("Start_Mac.command", "start_mac.sh"):
                info.external_attr = 0o100755 << 16
            with open(src, "rb") as rf:
                zf.writestr(info, rf.read(), compress_type=zipfile.ZIP_DEFLATED)
        for full, arc in runtime_entries:
            if os.path.islink(full):
                info = zipfile.ZipInfo(arc)
                info.create_system = 3
                info.external_attr = 0o120777 << 16
                zf.writestr(info, os.readlink(full))
            else:
                info = zipfile.ZipInfo.from_file(full, arcname=arc)
                info.create_system = 3
                st_mode = os.stat(full).st_mode
                info.external_attr = (st_mode & 0xFFFF) << 16
                with open(full, "rb") as rf:
                    zf.writestr(info, rf.read(), compress_type=zipfile.ZIP_DEFLATED)
    check_zip_integrity(versioned_zip, expected_arcnames)
    if runtime_entries:
        print(f"[package] 已內建免安裝 Python runtime 檔案：{len(runtime_entries)} 個")
    else:
        print("[package] ℹ️  尚未偵測到 runtime/（免安裝 Python）；已先完成精簡目錄打包，放入 runtime/python-mac 或 runtime/python-win 後重跑即可內建。")

    # 僅在明確指定 --copy-downloads 時才複製到 Downloads（預設不碰受保護的下載資料夾）
    if args.copy_downloads and not args.skip_sync:
        portable_zip = os.path.join(DOWNLOADS_DIR, "LotteryBoard-v1-portable-mac-win.zip")
        if os.path.isdir(DOWNLOADS_DIR):
            shutil.copy2(versioned_zip, portable_zip)
            print(f"[package] 已更新攜帶包：{portable_zip}")

    # 清理舊備份，保留最近 keep_n 版
    zips = sorted(
        f for f in os.listdir(RELEASES_DIR) if f.startswith("LotteryBoard-v") and f.endswith(".zip")
    )
    while len(zips) > keep_n:
        old = zips.pop(0)
        os.remove(os.path.join(RELEASES_DIR, old))
        print(f"[package] 已清除舊版備份：{old}")

    # 健康檢查
    check_local_health(host, port, version)

    size_mb = os.path.getsize(versioned_zip) / (1024 * 1024)
    print(f"[package] 完成 ✅ {versioned_zip} ({size_mb:.2f} MB, {len(files)} 核心檔案 + {len(runtime_entries)} runtime 檔案)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
