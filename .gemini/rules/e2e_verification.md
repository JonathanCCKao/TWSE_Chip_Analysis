# 分點籌碼分析專案：端到端（E2E）修改與驗收規範

凡涉及報表產出、GitHub Actions 排程、GitHub Pages 網頁或 Email 寄送之修改，必須依序完成以下檢查並實際驗證，不得僅以「本機語法通過」或「已觸發 workflow」代替完成。

## 1. 上下游連動檢查清單
- [ ] **冷啟動與交接檔檢查（Cold-Start Check）**：凡新增「上游產出給下游讀取」的檔案或欄位（如 `latest_screener_picks.json`），推送前必須確認遠端 `origin/main` 是否已存在初始檔，且下游必須具備對既有產物（如 `weekly_screener_*.html`）的 Fallback 解析能力，不可因交接檔尚未生成而靜默漏寄。
- [ ] **資料來源與 `[DATA_GATE]`**：確認 DB／爬蟲／官方 `MI_INDEX`／`STOCK_DAY` 產出的資料日期與目標報表日期一致；策略三須檢查 `[DATA_GATE] PASS`（若降級或暫缺須明確揭露，禁止靜默偽裝成 `無CB` 或舊價）。
- [ ] **報表產出**：確認檔案路徑、檔名格式（`daily_report_*`、`reports/screener/weekly_screener_*.html`、`reports/elite_radar/elite_broker_daily_*.html`）與下游掃描邏輯相符。
- [ ] **GitHub Actions**：確認 `.github/workflows/daily_chip_report.yml` 的執行順序、`git add` 範圍（含 `data/cb_active_cache.json`、`index.html`）與環境變數無遺漏；並測試腳本直接執行（如 `python src/mailer.py` 不依賴 `PYTHONPATH`）。
- [ ] **真實狀態 Dry-Run 與自動化測試**：執行 `python -m unittest discover -s tests -v`（涵蓋 `test_mailer_e2e.py` 與 `test_elite_calibration.py`）以及 `python src/mailer.py --date <YYYYMMDD> --mode <elite|daily|screener> --dry-run`，核對主旨、Part 1 / Part 2 個股數量與附件清單完全符合預期。
- [ ] **GitHub Pages 線上驗證**：確認線上頁面 URL 回傳 HTTP 200（非 404）。

## 2. 完成定義（Definition of Done）
- 若任務涉及 GitHub Actions 補跑或自動寄信，必須查詢該次 `workflow_runs` 至 `status == "completed"` 且 `conclusion == "success"`，**並實際讀取寄信步驟的 Log 確認寄出的信件主旨與附件清單無誤**，才可向使用者回報已完成。
- 若任務涉及本機與遠端同步，必須明確確認程式碼已推上 `origin/main` 且 Actions 執行的是最新 commit。

## 3. 自選股追蹤預設規範（方案 A 整併後）
- **新增／調整標的預設放入 `[全部]` 區塊**：平日 `21:45` 會自動執行 `[全部]` + `[日報]`（週五日報已內含最新集保趨勢）；週六 `10:00` 固定只跑 `run_screener.py` 潛力股掃描週報，不再重複寄送自選股週報。若僅需每日短線戰報（如 `6670 復盛應用`）則置於 `[日報]` 區塊；單股週報僅在手動 `--mode weekly --stock <代碼>` 時產出。

## 4. 定期文件與設定同步紀律（免提醒自動執行）
- **單一事實來源同步**：凡新增／移除自選股、變更雲端排程、增減策略／核心模組、調整篩選門檻或新增資料品質防線，**必須在同一次任務主動同步更新** `README.md`、`config.json`、`docs/CLOUD_AUTOMATION_SUMMARY.md`、`docs/SYSTEM_ARCHITECTURE.md`、`docs/architecture.html`、`src/portal_builder.py` 與 `twse-chip-forensics/references/playbook_and_apis.md`，不得等到使用者提醒。
- **自動化守門驗證**：每次異動後必跑 `python -m unittest discover -s tests -v`，其中的 `test_project_docs_and_configs_stay_consistent` 會自動偵測 `watchlist.txt`、`config.json`、workflow 模型名、Portal 預設名稱、架構圖連結、關鍵 JSON 與文件是否產生矛盾。
