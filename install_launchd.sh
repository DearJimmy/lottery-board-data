#!/bin/bash
set -e

LABEL="com.lottery.board.sync"
BOARD_DIR="${1:-$HOME/LotteryBoard}"
PLIST_SRC="$(cd "$(dirname "$0")" && pwd)/${LABEL}.plist"
PLIST_DST="$HOME/Library/LaunchAgents/${LABEL}.plist"

mkdir -p "$BOARD_DIR"
mkdir -p "$HOME/Library/LaunchAgents"

# 若同目錄有 sync_lottery.py 且目標資料夾尚無，可一併複製提醒
if [ ! -f "$BOARD_DIR/sync_lottery.py" ] && [ -f "$(cd "$(dirname "$0")" && pwd)/sync_lottery.py" ]; then
  cp "$(cd "$(dirname "$0")" && pwd)/sync_lottery.py" "$BOARD_DIR/sync_lottery.py"
fi

sed "s|__BOARD_DIR__|${BOARD_DIR}|g" "$PLIST_SRC" > "$PLIST_DST"

launchctl bootout "gui/$(id -u)/${LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_DST"
launchctl enable "gui/$(id -u)/${LABEL}"
launchctl kickstart -k "gui/$(id -u)/${LABEL}"

echo "Installed and started ${LABEL}"
echo "Target folder: ${BOARD_DIR}"
echo "Plist: ${PLIST_DST}"
