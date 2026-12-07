# 分點籌碼分析專案：端到端（E2E）修改與驗收規範

凡涉及報表產出、GitHub Actions 排程、GitHub Pages 網頁或 Email 寄送之修改，必須依序完成以下檢查並實際驗證，不得僅以「本機語法通過」或「已觸發 workflow」代替完成。

## 1. 上下游連動檢查清單
- [ ] **資料來源**：確認 DB / 爬蟲產出的資料日期與目標報表日期一致。
- [ ] **報表產出**：確認檔案路徑、檔名格式（如 `daily_report_*`、`weekly_report_*`、`reports/screener/weekly_screener_*.html`）與下游掃描邏輯相符。
- [ ] **GitHub Actions**：確認 `.github/workflows/daily_chip_report.yml` 的執行順序、`git add` 範圍與環境變數無遺漏。
- [ ] **Email 內容與附件**：執行 `python -m unittest tests/test_mailer_e2e.py` 與 `python src/mailer.py --date <YYYYMMDD> --mode <daily|weekly> --dry-run`，確認信件內文卡片、線上按鈕連結與附件清單全部齊全。
- [ ] **GitHub Pages 線上驗證**：確認線上頁面 URL 回傳 HTTP 200（非 404）。

## 2. 完成定義（Definition of Done）
- 若任務涉及 GitHub Actions 補跑或自動寄信，必須查詢該次 `workflow_runs` 至 `status == "completed"` 且 `conclusion == "success"`，才可向使用者回報已完成。
- 若任務涉及本機與遠端同步，必須明確確認程式碼已推上 `origin/main` 且 Actions 執行的是最新 commit。
