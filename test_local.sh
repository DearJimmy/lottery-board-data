#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"
PORT=8088
VENV_DIR=".venv"

echo "=== 1. 準備 Python 虛擬環境與套件 (requests) ==="
if [ ! -d "$VENV_DIR" ]; then
  python3 -m venv "$VENV_DIR"
fi
PYTHON_BIN="$VENV_DIR/bin/python3"

if ! "$PYTHON_BIN" -c "import requests" 2>/dev/null; then
  echo "正在虛擬環境安裝 requests..."
  "$VENV_DIR/bin/pip" install -q requests
fi

echo "=== 2. 執行 fetch_lottery.py 抓取台彩最新開獎 ==="
if "$PYTHON_BIN" fetch_lottery.py; then
  echo "✅ 抓取成功！目前 lottery.json 摘要："
  "$PYTHON_BIN" -c '
import json
with open("lottery.json", encoding="utf-8") as f:
    d = json.load(f)
print("  狀態:", d.get("meta", {}).get("source_status"))
print("  更新時間:", d.get("meta", {}).get("generated_at"))
for k, g in d.get("games", {}).items():
    sp = f" + {g[\"special_label\"]}:{g[\"special\"]}" if g.get("special") else ""
    print(f"  - {g[\"name\"]} (第 {g[\"period\"]} 期): {\", \".join(g[\"numbers\"])}{sp}")
'
else
  echo "⚠️ 抓取失敗，將使用現有本機 lottery.json 進行畫面測試（確認黃燈/紅燈降級邏輯）。"
fi

echo "=== 3. 檢查並釋放埠號 ${PORT} ==="
OLD_PID=$(lsof -ti tcp:${PORT} || true)
if [ -n "$OLD_PID" ]; then
  echo "偵測到埠號 ${PORT} 被 PID ${OLD_PID} 佔用，正在關閉..."
  kill -9 $OLD_PID 2>/dev/null || true
  sleep 1
fi

echo "=== 4. 啟動本機測試伺服器並開啟瀏覽器 ==="
echo "伺服器位址：http://localhost:${PORT}"
echo "按 Ctrl + C 即可停止伺服器"

(sleep 1 && open "http://localhost:${PORT}") &

"$PYTHON_BIN" -m http.server ${PORT} --bind 127.0.0.1
