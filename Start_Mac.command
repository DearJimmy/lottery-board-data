#!/bin/bash
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -d "$ROOT_DIR/app" ] && [ -f "$ROOT_DIR/app/server.py" ]; then
  APP_DIR="$ROOT_DIR/app"
else
  APP_DIR="$ROOT_DIR"
fi
cd "$APP_DIR" || exit 1
PORT=8088

echo "=========================================="
echo "      台灣彩券開獎看板 正在啟動..."
echo "=========================================="

# 優先使用內建免安裝 Python（不觸發系統下載提示）
PY_BIN=""
if [ -x "$APP_DIR/runtime/python-mac/bin/python3" ]; then
  PY_BIN="$APP_DIR/runtime/python-mac/bin/python3"
elif [ -x "$ROOT_DIR/runtime/python-mac/bin/python3" ]; then
  PY_BIN="$ROOT_DIR/runtime/python-mac/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY_BIN="python3"
fi

if [ -z "$PY_BIN" ]; then
  echo ""
  echo "找不到內建或系統 Python 3，無法啟動看板。"
  echo "請確認資料夾內的 app/runtime/python-mac 是否完整，"
  echo "或聯絡管理員重新取得完整安裝包。"
  echo ""
  read -n 1 -s -r -p "按任意鍵關閉視窗..."
  echo ""
  exit 1
fi

# 若 8088 埠號已在執行，直接開啟瀏覽器
if lsof -nP -iTCP:${PORT} -sTCP:LISTEN >/dev/null 2>&1; then
  echo "偵測到看板伺服器已在執行中，正在開啟瀏覽器..."
  open "http://127.0.0.1:${PORT}/" >/dev/null 2>&1 || true
  echo ""
  echo "前台看板：127.0.0.1:${PORT}"
  echo "管理後台：127.0.0.1:${PORT}/admin.html"
  echo "（此視窗可關閉，原本的伺服器會繼續運作）"
  echo ""
  sleep 2
  exit 0
fi

# 先嘗試同步一次最新資料（失敗不阻擋看板啟動）
"$PY_BIN" "$APP_DIR/sync_lottery.py" || true

echo ""
echo "看板已啟動！請保留此視窗，縮小即可。"
echo "（關閉此視窗或按 Ctrl + C 就會停止看板）"
echo "前台看板：127.0.0.1:${PORT}"
echo "管理後台：127.0.0.1:${PORT}/admin.html"
echo "=========================================="

(sleep 1 && open "http://127.0.0.1:${PORT}/" >/dev/null 2>&1 || true) &

"$PY_BIN" "$APP_DIR/server.py"

echo ""
echo "看板已停止。"
read -n 1 -s -r -p "按任意鍵關閉視窗..."
echo ""
