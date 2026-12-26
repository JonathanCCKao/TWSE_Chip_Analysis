# 台股籌碼戰情報告 — 雲端自動化系統成果總覽

> **最後更新日期**：2026-12-26  
> **GitHub 倉儲**：https://github.com/JonathanCCKao/TWSE_Chip_Analysis  
> **線上戰報網頁 (GitHub Pages)**：https://jonathancckao.github.io/TWSE_Chip_Analysis/  
> **系統總覽入口**：[README.md](../README.md)

---

## 1. 核心架構與自動化排程

系統已全面遷移至 **GitHub Actions 雲端自動化執行**（免開電腦），並由 **Google Apps Script 雲端定時器**準時觸發 `workflow_dispatch`（避免免費版原生 `cron` 延遲或漏跑），所有時間皆為台北時間（UTC+8）：

| 任務類型 | 執行時間 (台北時間) | Workflow / 模式 | 執行內容與通知 |
| :--- | :--- | :--- | :--- |
| **盤前戰情通報** | 週一至週五 `08:30` | `intraday_line_alert.yml`（`slot=premarket`） | 美股隔夜／新聞重點推播至 LINE Flex |
| **盤中整點戰情** | 週一至週五 `09:30~12:30` | `intraday_line_alert.yml`（`slot=intraday`） | 3 層即時報價（MIS → 鉅亨網 → 委託簿）與持倉損益 LINE Flex |
| **收盤即時結算** | 週一至週五 `13:32` | `intraday_line_alert.yml`（`slot=postclose`） | 收盤漲跌、量比與明日觀察點 LINE Flex |
| **每日盤後戰報＋策略三＋4 區段盤後雷達** | 週一至週五 `21:45` | `daily_chip_report.yml`（`mode=daily`） | 先執行 `trade_mail_sync` 同步當日富邦成交 → 先跑策略三神算日報 → 以最新 **4 區段自動化清單**（庫存 → 重點關注 → 神算2檔 → 週報2檔）跑策略一日報、月度校準檢查、重建 `index.html`、寄送 `--mode elite` 與 `--mode daily` 兩封專信、推播 `run_postmarket_radar.py` 統一 4 區段夜盤雷達 LINE Flex 雙卡 |
| **每週潛力股掃描週報（方案 A 整併）** | **每週六 `10:00`** | `daily_chip_report.yml`（`mode=weekly`） | 待集保結算所釋出最新週資料後執行 `run_screener.py` 產出 **17 檔 ETF** 潛力股週報與月度校準檢查，寄送 `--mode screener` 專信（不再重複產寄自選股週報） |
| **每月全專案健檢** | 每月 `1～7 日` 首次排程自動執行一次 | `daily_chip_report.yml`（`--monthly-auto` / `mode=health`） | 自動執行全部單元測試（含文件設定一致性守門）、CB／`0050`／`chips.db` 新鮮度檢查、策略三 50% 隨機真實數據抽檢、**GitHub 開源工具生態巡檢（追蹤 7 個口碑專案新版＋探索高星量化工具）**、產出 `reports/health/health_YYYYMM.html` 並寄送健檢摘要信（紅燈標警） |
| **手動觸發 / 單股補跑 / 校準** | 隨時 | `daily_chip_report.yml`（`daily` / `weekly` / `both` / `calibrate` / `health`） | 可指定 `--stock` 補跑單股日報／週報，或獨立執行神算月度校準與全專案健檢 |

---

## 2. 四大整合功能與防線

1. **自動化雲端運算與資料持久化**
   - Workflow：`.github/workflows/daily_chip_report.yml` 與 `.github/workflows/intraday_line_alert.yml`
   - 每次盤後／週報完成後，自動提交並推送 `data/chips.db`、`data/cb_active_cache.json`、`data/etf_rebalance_events.json`、`data/spo_events_cache.json`、`brokers/`、`reports/`（含 `reports/latest_daily_radar.json`）與 `index.html` 至 GitHub `main` 分支。
   - **自動 CI 品質閘門**：`.github/workflows/ci_gate.yml` 於每次 `push`/`PR` 執行 `ruff` 靜態致命錯誤掃描、全量單元測試、輕量盤中環境隔離 import 測試與 `scripts/sanity_gate.py` 4 道真實世界關卡。
   - **資料品質防線**：
     - CB 採 3 次重試＋`data/cb_active_cache.json` 快取備援，全失敗改標 `⚠️CB資料暫缺`（絕不偽裝「無CB」）。
     - TWSE `STOCK_DAY_ALL` 落後時自動改用 `MI_INDEX` 補齊當日收盤；`0050` 大盤濾網改以官方 `STOCK_DAY` 為主。
     - TDCC 集保 OpenData 在美國機房不通時，依 `expected_latest_week` 自動改由 `norway.twsthr.info` 回補最新週。
     - 策略三內建 **`[DATA_GATE]` 出貨前資料品質閘門**，發現異常時寫入日誌並在 HTML 頂部掛出警示橫幅。

2. **GitHub Pages 一鍵線上閱讀（電腦 / 手機通用）**
   - 已啟用 GitHub Pages 靜態網頁託管（含 `.nojekyll`），並由 `src/portal_builder.py` 自動重建首頁 `index.html`。
   - 手機或電腦點擊網址即可開啟標準 HTTPS 互動報告（含 ECharts 雙 CDN 備援），免下載附件。

3. **Gmail 分信通知與報告附件**
   - 模組：`src/mailer.py`
   - 平日 `21:45` 寄出 2 封獨立專信：
     - **`--mode elite`**：策略三神算分點反向選股日報（附 HTML 附件與 HiStock 連結）。
     - **`--mode daily`**：自選股每日戰術快報（**4 區段統一清單**：庫存 → 重點關注 → 神算 Top 2 → 週報 Top 2）。
   - 週六 `10:00` 寄出 1 封專信：
     - **`--mode screener`**：17 檔精選 ETF 潛力股掃描週報＋回測（手動指定 `--stock` 時才另外產寄單股 `--mode weekly` 專信）。
   - 每月 1～7 日首次排程自動加寄 1 封健檢專信（紅/黃/綠燈標題）：
     - `run_monthly_health_check.py --send-pending-email`（附 `health_YYYYMM.html` 完整報告與線上按鈕）。

4. **Google Drive 雲端同步備份**
   - 模組：`src/gdrive_sync.py`、`src/trade_mail_sync.py`
   - 採用個人帳號 **OAuth 2.0 Refresh Token**（備援 Service Account），自動同步每日／每週報告與 `chips.db` 至指定 Google Drive 目錄（目錄 ID 存於 GitHub Secret `GDRIVE_FOLDER_ID`）。
   - **私密持倉 Email 自動同步（方案 B）**：平日 `21:45` 盤後與隔早 `08:30` 盤前唯讀掃描富邦 `admin@bhu.fbs.com.tw` 的 `證券成交回報` HTML 信件，依「日期＋委託書編號」去重計算加權成本與清倉轉觀察，寫入私密 Google Drive `_private_portfolio/`（絕不寫入公開 Git repo），有新成交時推播 LINE 確認通知，盤中戰情優先自雲端讀取最新持倉。

---

## 3. 追蹤標的與安全管理

- **重點關注手動清單**：維護於專案根目錄 [watchlist.txt](../watchlist.txt)（區段 2，目前 3 檔；搭配自動庫存、神算 Top 2 與週報 Top 2 組成 4 區段統一清單，LINE 以雙卡左右滑動 Carousel 呈現）。
- **認證神算分點名單**：維護於 `data/elite_brokers_registry.json`（目前 9 家核心分點）。
- **GitHub Repository Secrets（加密管理，絕不寫入程式碼）**：
  - AI / 通知：`GEMINI_API_KEY`、`GMAIL_USER`、`GMAIL_APP_PASSWORD`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID`
  - 持倉與備份：`PORTFOLIO_JSON`、`GDRIVE_REFRESH_TOKEN`、`GDRIVE_CLIENT_ID`、`GDRIVE_CLIENT_SECRET`、`GDRIVE_SERVICE_ACCOUNT_KEY`、`GDRIVE_FOLDER_ID`
- 本機備份憑證存放於工作區外的 `Key_No_Release/` 目錄（已受 `.gitignore` 保護）。
