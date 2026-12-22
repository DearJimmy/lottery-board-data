#!/usr/bin/env python3
"""版本號遞增與破快取參數同步腳本

用法：
  python3 scripts/bump_version.py          # 依今日日期自動遞增 yyyy.mm.dd-rNN（新的一天從 r01）
  python3 scripts/bump_version.py --dry-run
  python3 scripts/bump_version.py --set 2026.12.20-r02
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES_PATH = os.path.join(BASE_DIR, "rules.json")
THEMES_PATH = os.path.join(BASE_DIR, "themes.json")
INDEX_PATH = os.path.join(BASE_DIR, "index.html")
README_PATH = os.path.join(BASE_DIR, "README.txt")
PREVIEW_PATH = os.path.join(BASE_DIR, "preview.html")

VER_RE = re.compile(r"^(\d{4}\.\d{2}\.\d{2})-r(\d{2,})$")


def compute_next_version(current: str, tz: timezone, forced: str = "") -> str:
    if forced:
        if not VER_RE.match(forced):
            raise ValueError(f"版號格式必須為 yyyy.mm.dd-rNN，收到：{forced}")
        return forced
    today = datetime.now(tz).strftime("%Y.%m.%d")
    m = VER_RE.match(str(current or "").strip())
    if m and m.group(1) == today:
        next_num = int(m.group(2)) + 1
        return f"{today}-r{next_num:02d}"
    return f"{today}-r01"


def replace_cache_busters(text: str, new_ver: str) -> tuple:
    pattern = re.compile(r"(\.(?:png|jpg|jpeg|webp|json|css|js))\?v=[^\"'\s)&]+")
    return pattern.subn(rf"\1?v={new_ver}", text)


def update_file(path: str, transform, dry_run: bool) -> int:
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8") as f:
        orig = f.read()
    updated, count = transform(orig)
    if count > 0 and updated != orig and not dry_run:
        with open(path, "w", encoding="utf-8") as f:
            f.write(updated)
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description="遞增版號並同步 ?v= 破快取參數")
    parser.add_argument("--dry-run", action="store_true", help="只預覽變更，不寫入檔案")
    parser.add_argument("--set", dest="set_version", default="", help="指定版號 yyyy.mm.dd-rNN")
    args = parser.parse_args()

    with open(RULES_PATH, "r", encoding="utf-8") as f:
        rules = json.load(f)

    tz = timezone(timedelta(hours=int(rules.get("timezone_offset_hours", 8))))
    old_ver = str(rules.get("version") or "")
    new_ver = compute_next_version(old_ver, tz, args.set_version)

    print(f"[bump_version] {old_ver or '(無)'} -> {new_ver}{' (dry-run)' if args.dry_run else ''}")

    # 1. rules.json
    if not args.dry_run:
        rules["version"] = new_ver
        with open(RULES_PATH, "w", encoding="utf-8") as f:
            json.dump(rules, f, ensure_ascii=False, indent=2)
            f.write("\n")

    # 2. themes.json (?v= 破快取參數)
    t_cnt = update_file(THEMES_PATH, lambda s: replace_cache_busters(s, new_ver), args.dry_run)
    print(f"  - themes.json: {t_cnt} 處 ?v= 更新")

    # 3. index.html / preview.html (?v= 破快取參數)
    i_cnt = update_file(INDEX_PATH, lambda s: replace_cache_busters(s, new_ver), args.dry_run)
    print(f"  - index.html: {i_cnt} 處 ?v= 更新")
    p_cnt = update_file(PREVIEW_PATH, lambda s: replace_cache_busters(s, new_ver), args.dry_run)
    if p_cnt:
        print(f"  - preview.html: {p_cnt} 處 ?v= 更新")

    # 4. README.txt 第一行版號
    def _bump_readme(s: str):
        return re.subn(r"\d{4}\.\d{2}\.\d{2}-r\d{2,}", new_ver, s, count=1)

    r_cnt = update_file(README_PATH, _bump_readme, args.dry_run)
    print(f"  - README.txt: {r_cnt} 處版號更新")

    if not args.dry_run:
        print(f"[bump_version] 完成 ✅ 目前版號：{new_ver}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
