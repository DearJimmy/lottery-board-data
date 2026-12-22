# DEPLOY_LOG — 台彩開獎看板更新紀錄

## 2026.12.20-r06（大樂透 1 億、威力彩 2 億官方保底自動套用）

- **單一規則來源（`rules.json`）**：新增 `jackpot_guarantee_floor`（威力彩 `200,000,000` 元、大樂透 `100,000,000` 元）。
- **同步邏輯升級（`sync_lottery.py`）**：新增 `apply_guarantee_floor()`，前台 `jackpots` 自動取 `max(官方回傳金額, 保底金額)` 顯示（`02 億 00000000`／`01 億 00000000`），避免剛派彩或累積不足時拉低門市買氣；`jackpot_alerts` 完整保留官方原始金額與 `display_amount`／`floor_amount`／`floor_applied` 供後台稽核與店長判讀，且手動覆蓋（`admin.html`）維持最高優先權。
- **即時生效與防護測試**：已將目前 `lottery.json` 套用保底計算（保留原始金額於 `jackpot_alerts`），並於 `tests/test_suite.py` 新增 `test_guarantee_floor_applied`。

## 2026.12.20-r05（主題徽章移至右下角）

- **修正 `index.html` `.theme-badge` 位置**：將「金羊獻瑞 · 賀歲版」徽章由右上角（`top: 18px; right: 28px;`）移至右下角（`bottom: 16px; right: 28px;`），字級微調為 `24px`（內距 `6px 18px`），避免遮擋右側金羊羊角與燈籠。

## 2026.12.20-r04（方案 A：金羊招財像素鎖定版底圖）

- **像素鎖定合成底圖 `bg_ram_cny_locked.png`（`2618 × 1472`）**：嚴格以經典版 `bg.png` 為母版，僅於左上與右上安全外圍區域合成透明 PNG 祥羊（`ram_left.png`、`ram_right.png`），並硬裁切陰影邊界於 `y < 314`；逐像素比對驗證跑馬燈內區（`480..2138, 108..226`）、20 格頭獎機與 5 張彩種卡區（`90..2525, 325..1405`）及整個下半畫布（`y >= 318`）差異皆為 `0`。
- **主題與版型解耦（`themes.json`、`index.html`）**：將 `ram_cny`、`ram_spring` 切換為 `layout: "classic"` 並改用 `bg_ram_cny_locked.png`；所有版型專屬 CSS 選擇器改綁 `.stage.layout-ram`，確保使用經典版型的金羊主題不疊加重複的 `.ram-overlay` 標籤／「億」字，完整保留原版球體、星星、Logo 與頭獎視窗尺寸，同時維持節日金色光暈與右上角「金羊獻瑞 · 賀歲版」徽章。
- **自動化防護（`rules.json`、`tests/test_suite.py`）**：將 `bg_ram_cny_locked.png` 納入 `package_files` 打包清單，並新增 `test_locked_theme_png_dimensions` 驗證 `bg.png` 與 `bg_ram_cny_locked.png` 皆鎖定為 `2618 × 1472` PNG。

## 2026.12.20-r03（Playwright 冒煙全綠、手機後台與跨語言 parity 補強）

- **瀏覽器自動冒煙（`scripts/smoke_e2e.py`）**：於專案虛擬環境 `.venv-qa` 實跑 Playwright Chromium，三項皆通過：`desktop_classic.png`（20 格、無溢出）、`desktop_ram_cny.png`（20 格、無溢出）、`mobile_admin.png`（`390×844` 無水平溢出）。
- **手機版後台修正（`admin.html`）**：
  - 依實機截圖抓到的水平溢出問題，補上 `min-width: 0`、`minmax(0, 1fr)`、跑馬燈列自動換行、輸入框 `100%` 寬度與手機版統一 `16px` 字級（防止 iOS 自動放大）。
  - 明確處理 `HTTP 429` 節流鎖定與剩餘秒數提示，錯誤 `toast` 顯示時間延長至 5.2 秒。
- **跨語言規則 parity（`tests/test_suite.py`）**：新增 `TestCrossLanguageParity`，透過 Node 實際比對 JS 與 Python（`rules.json`）的 26 字上限截斷與週日～週六開獎彩種規則一致（16 / 16 測試通過）。
- **文件與目錄整理**：新增 `docs/標準對照與優化報告-2026-12-20.md`、`docs/人工QA與覆盤檢核表.md`，並將 6 個歷史 `.bak*` 檔安全歸檔至 `_archive_bak/`；`scripts/package.py` 預設不再寫入受保護的 `Downloads` 資料夾。

## 2026.12.20-r02（已完成三批次標準補強）

對照《技術團隊系統開發標準與品質把關 v1.0》完成第二輪剩餘缺口補強：

### 批次 A（P0）：發版與破快取防呆
- 新增 `scripts/bump_version.py`：依台北時間自動遞增 `yyyy.mm.dd-rNN`，同步更新 `rules.json`、`themes.json`、`index.html`、`preview.html`（`?v=` 破快取參數）與 `README.txt` 版號。
- 升級 `scripts/package.py`：新增同版號防重發擋板（預設拒絕覆蓋既有 ZIP，需 `--force` 才覆蓋）、ZIP 完整性驗證與本機 `/api/state` 健康檢查。

### 批次 B（P1）：前端語法與 HTTP 路由關卡
- 升級 `scripts/test.sh`：加入 `index.html`／`admin.html` 內嵌 `<script>` 抽離後 `node --check` 語法檢查（並相容 `/opt/homebrew/bin` PATH）。
- 擴充 `tests/test_suite.py`：加入真實 `BoardHandler` HTTP 路由測試（`/api/health` 200、`/api/state` 200 與 `admin_pin` 遮罩、未知端點 404）及 `bump_version.py` 遞增測試。

### 批次 C（P2）：安全強化與專案治理文件
- 升級 `server.py`：`admin_pin` 改以 `pbkdf2_sha256` 加鹽雜湊保存（相容舊明文並於下次儲存自動升級）、新增連續錯誤 5 次觸發 HTTP 429 節流鎖定（300 秒），並新增輕量 `/api/health` 端點。
- `tests/test_suite.py` 新增出貨檔防機密外流掃描（私鑰與常見 API token 樣式）。
- 新增 `CLAUDE.md`（專案用語、單一來源清單、改版／發版 SOP 與安全邊界）與 `docs/區塊路線圖.md`。

## 2026.12.20-r01（已完成自動測試與打包）

對照《技術團隊系統開發標準與品質把關 v1.0》完成三階段（P0／P1／P2）治理與品質升級：

### 第一階段（P0）：防呆、單一來源與版本控管
- **單一規則來源 `rules.json`**：集中管理 `version`、`default_host`/`default_port`、`timezone_offset_hours`（UTC+8）、`max_marquee_chars`（26）、`jackpot_warn_min`、`max_log_lines`/`keep_log_lines`、`games` 與 `package_files`。
- **移除重複定義與時區修正（`index.html`）**：刪除重複的頂層 `JP_SLOTS` 常數；`renderTodayBadges()` 改用台北時間 `getTaipeiNow().getDay()`，不再依賴電腦本地時區。
- **後端防呆與防互蓋（`server.py`）**：
  - `load_config_strict()` 取代靜默吃錯的 `read_json()`，`config.json` 毀損時回傳 HTTP 500 並拒絕覆蓋原檔。
  - `validate_config_payload()` 在後端強制驗證 26 字跑馬燈上限（緊急插播、輪播清單、節日排程連動標語），超長回傳 HTTP 400。
  - `POST /api/config` 支援 `base_updated_at` 樂觀鎖，另一分頁已更新時回傳 HTTP 409 攔截覆蓋。
  - 保留不認得的主題值原值（不靜默改回 `classic`），並於前後台顯示提示。
- **統一 `README.txt` 與補齊本機 `Start_Mac.command`**：解決本機與 iCloud 跨平台目錄內容不同步問題。

### 第二階段（P1）：自動化驗收關卡與版號回滾
- 新增 `tests/test_suite.py` 與 `scripts/test.sh`（純 Python，無須額外套件）：
  - 驗證 `rules.json` / `themes.json` 結構與 20 格頭獎座標完整性。
  - 驗證 `sync_lottery.py` 白話錯誤翻譯與頭獎異常門檻判斷。
  - 驗證 `server.py` 真實 `apply_config_update()`（PIN 403、超 26 字 400、樂觀鎖 409、損毀保護 500、未知主題保留、稽核日誌寫入）。
  - 驗證 Python 語法編譯（`py_compile`）與打包清單檔案齊全性。
- 新增 `scripts/package.py`：打包前強制執行 `scripts/test.sh`，全綠後才同步至 iCloud、產生帶版號 ZIP 與更新 `Downloads/LotteryBoard-v1-portable-mac-win.zip`，並在 `releases/` 保留最近 5 版供回滾。

### 第三階段（P2）：設定化主題與稽核紀錄
- **設定化主題與版型 `themes.json`**：將 `classic`、`ram_cny`、`ram_spring` 主題清單與雙版型座標自 `index.html` 抽離；未來新增底圖或節日主題只需放圖片與更新設定檔。
- **操作稽核日誌 `audit.log`**：記錄設定儲存、PIN 驗證失敗、樂觀鎖衝突、格式驗證失敗、設定檔毀損告警與同步結果，並支援自動輪替。

### 前次版面修正（納入本版）
- 修正 `bg_ram_cny.png`（`2720 × 1530`）後 8 格頭獎數字視窗寬度（`42px` → `58px`，字級 `40px`）、「億」字標籤寬度（`34px`、字級 `28px`）與右下角公告框邊界（`left=1386, top=1156, width=1164, height=224`）。
