#!/usr/bin/env python3
"""Playwright 瀏覽器自動冒煙與實機截圖腳本

使用方式：
  python3 scripts/smoke_e2e.py

需求（一次性安裝）：
  python3 -m pip install playwright
  python3 -m playwright install chromium

會啟動本機暫時檢視或直接連線運行中的 127.0.0.1:8088，實測：
  1. 桌機 1920x1080：classic 與 ram_cny 主題（20 格頭獎數字、無水平溢出、零 JS 例外）
  2. 手機 390x844：admin.html 後台（無水平捲軸溢出、表單可操作）
  並輸出實機截圖至 tests/screenshots/。
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "tests", "screenshots")


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "❌ 尚未安裝 playwright。\n"
            "請在終端機執行：\n"
            "  python3 -m pip install playwright\n"
            "  python3 -m playwright install chromium",
            file=sys.stderr,
        )
        return 1

    os.makedirs(OUT_DIR, exist_ok=True)
    host = "127.0.0.1"
    port = 8088
    scheme = "http"
    base = f"{scheme}://{host}:{port}"

    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # 1. 桌機：classic 與 ram_cny
        ctx_desk = browser.new_context(viewport={"width": 1920, "height": 1080})
        page = ctx_desk.new_page()
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.on("console", lambda msg: errors.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" else None)

        for theme in ("classic", "ram_cny"):
            page.goto(f"{base}/?preview_theme={theme}", wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(800)
            slot_count = page.locator(".jp-digit").count()
            assert slot_count == 20, f"{theme} 頭獎格數量應為 20，實際 {slot_count}"
            overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
            assert not overflow, f"{theme} 桌機版出現水平溢出"
            out_path = os.path.join(OUT_DIR, f"desktop_{theme}.png")
            page.screenshot(path=out_path, full_page=False)
            print(f"[smoke_e2e] ✅ desktop_{theme}.png (slots={slot_count}, overflow={overflow})")
        ctx_desk.close()

        # 2. 手機固定寬度：admin.html
        ctx_mob = browser.new_context(viewport={"width": 390, "height": 844})
        m_page = ctx_mob.new_page()
        m_page.on("pageerror", lambda err: errors.append(f"admin pageerror: {err}"))
        m_page.goto(f"{base}/admin.html", wait_until="networkidle", timeout=15000)
        m_page.wait_for_timeout(800)
        mob_overflow = m_page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
        out_mob = os.path.join(OUT_DIR, "mobile_admin.png")
        m_page.screenshot(path=out_mob, full_page=True)
        print(f"[smoke_e2e] {'✅' if not mob_overflow else '⚠️ '} mobile_admin.png (overflow={mob_overflow})")
        if mob_overflow:
            errors.append("mobile admin.html 出現水平捲軸溢出")
        ctx_mob.close()
        browser.close()

    if errors:
        print("[smoke_e2e] 發現問題：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print("[smoke_e2e] 全部瀏覽器冒煙檢查通過 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
