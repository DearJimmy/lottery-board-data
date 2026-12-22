#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "=== [1/3] Python 語法編譯檢查 ==="
python3 -m py_compile server.py sync_lottery.py scripts/package.py scripts/bump_version.py

echo "=== [2/3] HTML 內嵌 JS 語法檢查（node --check） ==="
if ! command -v node >/dev/null 2>&1; then
  echo "❌ 找不到 node，無法執行內嵌 JS 語法檢查（macOS 可執行：brew install node）" >&2
  exit 1
fi
python3 - <<'PY'
import os, re, subprocess, sys, tempfile
for html_name in ("index.html", "admin.html"):
    with open(html_name, "r", encoding="utf-8") as f:
        text = f.read()
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", text, flags=re.S | re.I)
    if not scripts:
        print(f"❌ {html_name} 未找到 <script> 區塊", file=sys.stderr)
        sys.exit(1)
    for idx, code in enumerate(scripts, 1):
        fd, tmp = tempfile.mkstemp(prefix=f"{html_name}_{idx}_", suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(code)
            res = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
            if res.returncode != 0:
                print(f"❌ {html_name} script #{idx} JS 語法錯誤:\n{res.stderr}", file=sys.stderr)
                sys.exit(res.returncode)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    print(f"  OK {html_name} ({len(scripts)} script block)")
PY

echo "=== [3/3] 執行自動化單元、HTTP 路由與防機密測試 ==="
python3 -m unittest discover -s tests -p "test_*.py" -v

echo "=== 全部關卡通過 ✅ ==="
