# 分點籌碼分析專案：端到端（E2E）修改與驗收規範

凡涉及報表產出、GitHub Actions 排程、GitHub Pages 網頁或 Email 寄送之修改，必須依序完成以下檢查並實際驗證，不得僅以「本機語法通過」或「已觸發 workflow」代替完成。

## 1. 上下游連動檢查清單
- [ ] **冷啟動與交接檔檢查（Cold-Start Check）**：凡新增「上游產出給下游讀取」的檔案或欄位（如 `latest_screener_picks.json`），推送前必須確認遠端 `origin/main` 是否已存在初始檔，且下游必須具備對既有產物（如 `weekly_screener_*.html`）的 Fallback 解析能力，不可因交接檔尚未生成而靜默漏寄。
- [ ] **資料來源**：確認 DB / 爬蟲產出的資料日期與目標報表日期一致。
- [ ] **報表產出**：確認檔案路徑、檔名格式（如 `daily_report_*`、`weekly_report_*`、`reports/screener/weekly_screener_*.html`）與下游掃描邏輯相符。
- [ ] **GitHub Actions**：確認 `.github/workflows/daily_chip_report.yml` 的執行順序、`git add` 範圍與環境變數無遺漏；並測試腳本直接執行（如 `python src/mailer.py` 不依賴 `PYTHONPATH`）。
- [ ] **真實狀態 Dry-Run 與自動化測試**：執行 `python -m unittest tests/test_mailer_e2e.py` 與 `python src/mailer.py --date <YYYYMMDD> --mode <daily|weekly> --dry-run`，核對實際組出的主旨、Part 1 / Part 2 個股數量與附件清單完全符合預期。
- [ ] **GitHub Pages 線上驗證**：確認線上頁面 URL 回傳 HTTP 200（非 404）。

## 2. 完成定義（Definition of Done）
- 若任務涉及 GitHub Actions 補跑或自動寄信，必須查詢該次 `workflow_runs` 至 `status == "completed"` 且 `conclusion == "success"`，**並實際讀取寄信步驟的 Log 確認寄出的信件主旨與附件清單無誤**，才可向使用者回報已完成。
- 若任務涉及本機與遠端同步，必須明確確認程式碼已推上 `origin/main` 且 Actions 執行的是最新 commit。

## 3. 自選股追蹤預設規範
- **日報與週報標的預設一致**：除非使用者明確指定「只看日報」或「只看週報」，否則新增、刪除或調整 `watchlist.txt` 追蹤標的時，一律預設放入 `[全部]` 區塊，確保每日日報與每週集保週報追蹤完全相同的個股清單。
