# 台股籌碼分析系統（TWSE Chip Analysis）

全自動化、無伺服器（GitHub Actions + Google Apps Script）的台股籌碼戰報與選股雷達系統，整合**自選股多週期分點診斷**、**ETF 潛力股集保掃描**、**認證神算分點反向選股**與**盤中／盤後 LINE Flex 即時通報**。

- **GitHub 倉儲**：https://github.com/JonathanCCKao/TWSE_Chip_Analysis
- **GitHub Pages 線上戰報入口**：https://jonathancckao.github.io/TWSE_Chip_Analysis/
- **互動式系統運作架構圖**：[docs/architecture.html](docs/architecture.html)（[線上版](https://jonathancckao.github.io/TWSE_Chip_Analysis/docs/architecture.html)）
- **GitHub 原生 Mermaid 流程圖**：[docs/SYSTEM_ARCHITECTURE.md](docs/SYSTEM_ARCHITECTURE.md)
- **雲端架構總覽**：[docs/CLOUD_AUTOMATION_SUMMARY.md](docs/CLOUD_AUTOMATION_SUMMARY.md)
- **策略二規格書**：[docs/潛力股籌碼掃描週報需求企劃書.md](docs/潛力股籌碼掃描週報需求企劃書.md)

---

## 四大核心系統

| 系統 | 主要程式 | 產出與頻率 | 核心功能 |
| :--- | :--- | :--- | :--- |
| **策略一：自選個股盤後戰報** | `run_agent.py` + `src/dynamic_watchlist.py` + `src/reporter.py` | 週一至週五 `21:45`（`--mode daily`） | 採統一 **4 區段自動化清單**（庫存 → 重點關注 → 神算2檔 → 週報2檔，與 LINE 同步），產出多週期分點、法人、資券、SBL 借券、CB、TDCC 集保與 Gemini AI 診斷 |
| **策略二：潛力股籌碼掃描週報** | `run_screener.py` + `src/screener.py` + `src/etf_pool.py` | 每週六 `10:00`（`--mode screener`） | 掃描 17 檔 ETF 成分股（排除前 20 大權值股），B1 方案（雙軌右側＋高息獨有股 26W 鐵板/轉折護欄）＋Stage 2 5D 資券／券資比＋**過熱等拉回清單**＋`T+1 開盤` **T+3 週 (15D)** 回測 |
| **策略三：神算分點反向選股日報** | `run_elite_broker_radar.py` + `run_elite_broker_calibration.py` | 週一至週五 `21:45`（`--mode elite`）＋每月自動校準 | 監控 9 家認證神算分點反向掃描全市場（`zgb0.djhtm`），附 HiStock 連結、4 軸 TDCC 互動圖、**3C 首選 5D 資券標籤**、CB 狀態、`[DATA_GATE]` 與前瞻計分板 |
| **盤中整點 & 盤後 4 區段 LINE 雷達** | `run_intraday_line.py` + `run_postmarket_radar.py` | 平日 `08:30 / 09:30~12:30 / 13:32` ＋ `21:45` | 盤中 3 層即時報價推播雙卡；盤後 `21:45` 直接複用 `latest_daily_radar.json`（含 `9933` 等專屬大戶／CB 券償規則）推播夜間深色 **4 區段籌碼紅綠燈雙卡** |

---

## 雲端自動排程（台北時間 UTC+8）

由 Google Apps Script 定時觸發 GitHub Actions `workflow_dispatch`，避免免費版原生 `cron` 延遲或漏跑：

| 時間 | Workflow | 觸發模式 | 執行內容與通知 |
| :--- | :--- | :--- | :--- |
| **平日 `08:30`** | `intraday_line_alert.yml` | `slot=premarket` | 美股隔夜／新聞／今日操作重點 LINE Flex |
| **平日 `09:30~12:30`** | `intraday_line_alert.yml` | `slot=intraday` | 整點即時報價（3 層備援）與持倉損益 LINE Flex |
| **平日 `13:32`** | `intraday_line_alert.yml` | `slot=postclose` | 當日收盤結算與明日觀察重點 LINE Flex |
| **平日 `21:45`** | `daily_chip_report.yml` | `mode=daily` | 先同步富邦成交信 → 先跑策略三神算日報 → 以最新 **4 區段自動化清單** 跑策略一日報（匯出 `latest_daily_radar.json`）＋月度校準檢查＋**4 區段盤後 LINE 雙卡雷達**；寄送 `--mode elite` 專信與 `--mode daily` 4 區段專信 |
| **每週六 `10:00`** | `daily_chip_report.yml` | `mode=weekly` | **方案 A 整併**：只跑 `run_screener.py` 潛力股週報＋月度校準檢查；寄送 `--mode screener` 專信（不再重複寄送自選股週報） |
| **手動觸發 / 月度健檢** | `daily_chip_report.yml` | `both` / `calibrate` / `health` / `--stock` | 支援單股日報／週報補跑、手動神算校準與全專案健檢（每月 1～7 日首次排程亦自動跑 `run_monthly_health_check.py --monthly-auto` 並寄出健檢信） |

---

## 資料品質防線（Zero Silent Masking）

系統嚴格遵循「異常絕不靜默偽裝成正常」原則：

1. **可轉債 (CB) 韌性與防偽裝**（`src/cb_tracker.py`）：TPEx `bond_ISSBD5_data` 採 3 次重試並落地 `data/cb_active_cache.json`；若即時連線失敗先降級快取並警告，連快取都缺時強制標示 **`⚠️CB資料暫缺`**，絕不顯示「無CB」。
2. **TWSE 官方當日收盤與 `0050` 大盤基準**（`run_elite_broker_radar.py`）：偵測 `STOCK_DAY_ALL` 基準日落後時自動改抓 `MI_INDEX` 補齊當日收盤；`0050` 20MA 大盤濾網與 10D 交易日曆改以官方 `STOCK_DAY` 為主（避免 `yfinance` 延遲）。
3. **TDCC 集保陳舊自動解凍**（`src/screener.py`）：比對應發布週 `expected_latest_week`，當雲端 `smart.tdcc.com.tw` 不通且本地 DB 停在舊週時，自動觸發神秘金字塔 (`norway.twsthr.info`) 回補。
4. **出貨前資料品質閘門 (`[DATA_GATE]`)**：策略三產報前強制檢查收盤價基準日、CB 來源覆蓋、`0050` 基準日與集保週期；異常時寫入日誌並在 HTML 頂部掛出紅／黃警示橫幅。
5. **盤中 3 層即時報價**（`run_intraday_line.py`）：TWSE MIS `z="-"` 時自動切換鉅亨網與委託簿買賣一檔，若即時來源皆失敗則於 LINE 卡片明確標示 `⚠️ 部分報價延遲`。

---

## 目錄與模組對照

```text
├── run_agent.py                     # 策略一：自選個股盤後戰報入口
├── run_screener.py                  # 策略二：潛力股籌碼掃描週報入口
├── run_elite_broker_radar.py        # 策略三：神算分點反向選股日報入口
├── run_elite_broker_calibration.py  # 策略三：神算分點月度校準與前瞻計分板
├── run_intraday_line.py             # 盤前/盤中/收盤 LINE Flex 通報
├── run_postmarket_radar.py          # 21:45 統一 4 區段盤後籌碼紅綠燈雙卡雷達（複用 latest_daily_radar.json）
├── run_ctci_postmarket_radar.py     # 舊版 9933 專屬雷達（保留相容測試）
├── run_monthly_health_check.py      # 每月全專案健檢（測試＋新鮮度＋50% 抽檢＋寄信）
├── config.json                      # 策略一全域參數、模型與新聞來源設定
├── watchlist.txt                    # 區段 2「重點關注」手動清單（與庫存/神算/週報整合為 4 區段）
├── src/
│   ├── collector.py / db.py / quant.py / reporter.py / signals.py
│   ├── cb_tracker.py                # TPEx CB 主檔、快取備援與狀態診斷
│   ├── chip_events.py               # 三合一籌碼干擾事件雷達（ETF 雙軌 × 現增 SPO × CB）
│   ├── etf_rebalance_guard.py       # ETF 被動換股失真防護（單一桶子背離＋土洋極端對作）
│   ├── etf_pool.py / screener.py / stock_detail_page.py
│   ├── tdcc_protection.py           # 4 段等市值動態大戶/散戶趨勢保護分級、15 級距轉換與股本查詢
│   ├── custom_broker_watch.py / geo_broker.py / broker_kb.py
│   ├── stock_resolver.py / portal_builder.py / mailer.py / line_notifier.py / gdrive_sync.py
│   ├── dynamic_watchlist.py         # 4 區段自動化清單引擎（日報・Email・LINE 統一單一事實來源）
│   └── trade_mail_sync.py           # 富邦成交回報 Email 唯讀同步 → 私密 Google Drive 持倉更新
├── data/
│   ├── chips.db                     # SQLite 歷史資料庫
│   ├── cb_active_cache.json         # CB 官方主檔本地快取（每日自動同步）
│   ├── etf_rebalance_events.json    # 巨量被動 ETF 換股公告事件庫（雙軌 Track B，每日自動同步）
│   ├── spo_events_cache.json        # TWSE publicForm 現增上市賣壓快取（每日自動同步）
│   ├── elite_brokers_registry.json  # 9 家認證神算分點名單
│   ├── ctci_9933_key_brokers.json   # 9933 關鍵分點與四人團設定
│   ├── custom_key_brokers.json      # 各股關鍵大戶與買賣警示規則
│   └── broker_tags.json / tw_stock_map.json / company_geo_map.json
├── scripts/
│   ├── sanity_gate.py               # 4 道真實世界驗收關卡（交接檔/分布/文件SSOT/隱私掃描）
│   └── earnings_call_diff.py        # 按需法說會兩季對照工具（markitdown + 籌碼交叉驗證）
├── tests/
│   ├── test_elite_calibration.py    # 策略三、盤中報價、CB/TWSE/TDCC/DATA_GATE 測試
│   └── test_mailer_e2e.py           # Email 專信、篩選、去重與 E2E 測試
└── .github/workflows/
    ├── daily_chip_report.yml
    ├── intraday_line_alert.yml
    └── ci_gate.yml                  # 每次 push/PR 自動執行靜態掃描、全量測試與輕量環境冒煙
```

---

## 本地執行與驗證

```powershell
# 執行全部單元測試與 4 道真實世界驗收關卡（內含 FinMind 季毛利率防雷、多空強制辯論、法說對照與月度 GitHub 巡檢）
python -m unittest discover -s tests -v
python scripts/sanity_gate.py

# 重建 GitHub Pages 總覽首頁
python src/portal_builder.py

# 策略一 / 策略二 / 策略三 單獨執行
python run_agent.py --mode daily --stock 9933
python run_screener.py
python run_elite_broker_radar.py --date 2026-12-22

# 寄信乾跑驗證（不實際寄出）
python src/mailer.py --date 20261222 --mode elite --dry-run
python src/mailer.py --date 20261222 --mode daily --dry-run
python src/mailer.py --date 20261222 --mode screener --dry-run
```

---

## 機密管理

- 雲端金鑰一律存放於 GitHub Repository Secrets：`GEMINI_API_KEY`、`GMAIL_USER`、`GMAIL_APP_PASSWORD`、`GDRIVE_REFRESH_TOKEN`、`GDRIVE_CLIENT_ID`、`GDRIVE_CLIENT_SECRET`、`GDRIVE_SERVICE_ACCOUNT_KEY`、`GDRIVE_FOLDER_ID`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_USER_ID`、`PORTFOLIO_JSON`。
- 本機備份憑證存放於工作區外的 `Key_No_Release/` 目錄，禁止寫入程式碼或提交至 Git。
