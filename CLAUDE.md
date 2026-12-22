# CLAUDE.md — 台彩開獎看板專案守則

依據《技術團隊系統開發標準與品質把關 v1.0》訂定，所有後續改版與新功能開發皆須遵守。

## 1. 統一用語
- **版號格式**：`yyyy.mm.dd-rNN`（台北時間 UTC+8，每天從 `r01` 起算），唯一來源為 `rules.json`。
- **彩種鍵名**：`power`（威力彩）、`lotto`（大樂透）、`star3`（3星彩）、`star4`（4星彩）、`daily539`（今彩539）。
- **主題鍵名**：`classic`（平日經典版）、`ram_cny`（金羊獻瑞・賀歲）、`ram_spring`（金羊獻瑞・開春）。
- **時區**：一律使用台北時間（UTC+8），禁止依賴電腦本地 `new Date().getDay()` 或 naive datetime。

## 2. 單一來源清單
- 規則與打包清單：`rules.json`
- 主題與版型座標：`themes.json`
- 同步程式與伺服器：`sync_lottery.py`、`server.py`
- 版本備份：`releases/LotteryBoard-v<version>.zip`（保留最近 5 版）
- 更新紀錄：`DEPLOY_LOG.md`；操作稽核：`audit.log`；同步狀態：`sync_status.json`

## 3. 改版與發版 SOP
1. 先讀 `docs/區塊路線圖.md` 與 `DEPLOY_LOG.md`，確認目前版號與現況。
2. 規則類或防呆類改動先補 `tests/test_suite.py` 測試案例，再改程式。
3. 改版後執行 `python3 scripts/bump_version.py` 遞增版號並同步 `?v=` 破快取參數。
4. 執行 `bash scripts/test.sh`，必須全綠（Python 編譯、內嵌 JS `node --check`、單元測試、HTTP 路由測試、防機密外流測試）。
5. 取得明確「打包／發版」指示後，執行 `python3 scripts/package.py`（禁止同版號靜默覆蓋；自動同步 iCloud、更新 Downloads 攜帶包、保留最近 5 版於 `releases/` 並做 `/api/state` 健康檢查）。
6. 若後端 `server.py` 有改動，重啟本機 `8088` 埠行程並打 `/api/health` 確認版號一致。

## 4. 安全邊界（不可協商）
- `admin_pin` 一律以 `pbkdf2_sha256` 雜湊保存於 `config.json`；禁止將明文密碼、token、個資寫入程式、文件或匯出備份檔。
- 後端驗證失敗連續達 5 次自動觸發 429 節流鎖定（預設 300 秒）。
- `config.json` 若毀損一律回傳 HTTP 500，嚴禁靜默覆蓋原檔。
- 不認得的主題值保留原值並於前後台顯示警示，嚴禁靜默改回預設值。
