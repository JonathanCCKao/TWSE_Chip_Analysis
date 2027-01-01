# 分點籌碼分析專案：端到端（E2E）修改與驗收規範

凡涉及報表產出、GitHub Actions 排程、GitHub Pages 網頁或 Email 寄送之修改，必須依序完成以下檢查並實際驗證，不得僅以「本機語法通過」或「已觸發 workflow」代替完成。

## 1. 上下游連動檢查清單
- [ ] **冷啟動與交接檔檢查（Cold-Start Check）**：凡新增「上游產出給下游讀取」的檔案或欄位（如 `latest_screener_picks.json`），推送前必須確認遠端 `origin/main` 是否已存在初始檔，且下游必須具備對既有產物（如 `weekly_screener_*.html`）的 Fallback 解析能力，不可因交接檔尚未生成而靜默漏寄。
- [ ] **資料來源與 `[DATA_GATE]`**：確認 DB／爬蟲／官方 `MI_INDEX`／`STOCK_DAY` 產出的資料日期與目標報表日期一致；策略三須檢查 `[DATA_GATE] PASS`（若降級或暫缺須明確揭露，禁止靜默偽裝成 `無CB` 或舊價）。
- [ ] **報表產出**：確認檔案路徑、檔名格式（`daily_report_*`、`reports/screener/weekly_screener_*.html`、`reports/elite_radar/elite_broker_daily_*.html`）與下游掃描邏輯相符。
- [ ] **GitHub Actions**：確認 `.github/workflows/daily_chip_report.yml` 的執行順序、`git add` 範圍（含 `data/cb_active_cache.json`、`index.html`）與環境變數無遺漏；並測試腳本直接執行（如 `python src/mailer.py` 不依賴 `PYTHONPATH`）。
- [ ] **架構圖同步（必要檢查）**：凡新增／移除／調整 `.github/workflows/*.yml`、策略引擎、外部資料源、核心模組（`run_*.py` / `src/*.py` / `scripts/*.py`）、交接檔或品質防線，必須於同一次任務同步更新 `docs/architecture.html` 與 `docs/SYSTEM_ARCHITECTURE.md`，並將兩者之 `最後更新：YYYY-MM-DD HH:MM (UTC+8)` 推進為一致的精確年月日時分；未同步禁止宣告完成或推送。
- [ ] **真實狀態 Dry-Run 與自動化測試**：執行 `python -m unittest discover -s tests -v`（涵蓋 `test_mailer_e2e.py` 與 `test_elite_calibration.py`）以及 `python src/mailer.py --date <YYYYMMDD> --mode <elite|daily|screener> --dry-run`，核對主旨、Part 1 / Part 2 個股數量與附件清單完全符合預期。
- [ ] **GitHub Pages 線上驗證**：確認線上頁面 URL 回傳 HTTP 200（非 404）。

## 2. 完成定義（Definition of Done）
- 若任務涉及 GitHub Actions 補跑或自動寄信，必須查詢該次 `workflow_runs` 至 `status == "completed"` 且 `conclusion == "success"`，**並實際讀取寄信步驟的 Log 確認寄出的信件主旨與附件清單無誤**，才可向使用者回報已完成。
- 若任務涉及本機與遠端同步，必須明確確認程式碼已推上 `origin/main` 且 Actions 執行的是最新 commit。

## 3. 自選股追蹤預設規範（方案 A 整併後）
- **新增／調整標的預設放入 `[全部]` 區塊**：平日 `21:45` 會自動執行 `[全部]` + `[日報]`（週五日報已內含最新集保趨勢）；週六 `10:00` 固定只跑 `run_screener.py` 潛力股掃描週報，不再重複寄送自選股週報。若僅需每日短線戰報（如 `6670 復盛應用`）則置於 `[日報]` 區塊；單股週報僅在手動 `--mode weekly --stock <代碼>` 時產出。

## 4. 定期文件與設定同步紀律（免提醒自動執行）
- **單一事實來源同步**：凡新增／移除自選股、變更雲端排程、增減策略／核心模組、調整篩選門檻或新增資料品質防線，**必須在同一次任務主動同步更新** `README.md`、`config.json`、`docs/CLOUD_AUTOMATION_SUMMARY.md`、`docs/SYSTEM_ARCHITECTURE.md`、`docs/architecture.html`（**並將 `最後更新：YYYY-MM-DD HH:MM (UTC+8)` 同步推進至精確年月日時分**）、`src/portal_builder.py` 與 `twse-chip-forensics/references/playbook_and_apis.md`，不得等到使用者提醒。
- **自動化守門驗證**：每次異動後必跑 `python -m unittest discover -s tests -v`，其中的 `test_project_docs_and_configs_stay_consistent` 會自動偵測 `watchlist.txt`、`config.json`、workflow 模型名、Portal 預設名稱、架構圖連結、關鍵 JSON 與文件是否產生矛盾。

## 5. 真實世界驗收 6 道強制關卡（Real-World Sanity Gate）
凡涉及**資料擷取、事件偵測、快取比對、選股護欄、雲端同步或架構異動**，僅靠 Mock 單元測試全綠**不得宣告完成或提議推送**；必須實際通過並如實回報以下 6 道關卡：

- [ ] **關卡 1｜數量級與分布合理性檢查（反確認偏誤）**：不得只看單一目標案例是否亮燈；必須印出全體命中總數、各類別分布（如各 ETF `added / removed / exiting` 筆數）與抽樣清單。凡出現違反市場常識之異常數量（如 5 進 5 出卻跑出十幾筆新增、刪除筆數為 0、或應抓公告卻回傳 0 筆），必須立即停機追根因，嚴禁帶過。
- [ ] **關卡 2｜核心 6 檔「雙向外部事實對帳」（反假陽性＋反漏抓）**：針對 **Tier 1 庫存股 ＋ Tier 2 重點關注股（目前 6 檔）** 全數印出真實輸出，逐檔與外部公開事實核對 **「該亮的有沒有亮（Recall）」＋「不該亮的有沒有誤報（Precision）」**。
- [ ] **關卡 3｜本機 vs 雲端環境契約對照（反雙資料夾分裂）**：凡涉及環境變數、Google Drive 路徑、交接 JSON 或排程，必須實查「本機預設環境」與「GitHub Actions Secrets 環境」讀寫的**實際路徑／資料夾 ID 與 `git add` 範圍**是否 100% 一致。
- [ ] **關卡 4｜舊快取／歷史髒資料體檢（反歷史污染）**：凡在新功能中讀取既有 `data/chips.db` 或快取 JSON，必須先檢查舊資料筆數、欄位完整性與解析器版本（如檔數合理性、不含自身代碼），設好防呆門檻並先清理髒資料，才允許執行比對或上線。
- [ ] **關卡 5｜架構圖同步與精確時間戳記守門（強制必要檢查）**：動態盤點所有 `.github/workflows/*.yml` 與啟用中之 `run_*.py` 必須同時涵蓋於 `docs/architecture.html` 與 `docs/SYSTEM_ARCHITECTURE.md`，兩者之 `最後更新：YYYY-MM-DD HH:MM` 必須完全一致；並透過 `--check-arch-diff` 強制阻斷「架構／流程異動卻未同步更新兩份架構文件」。
- [ ] **關卡 6｜輸出語意 × 事實一致性守門（Semantic-Truth Gate）**：每次產出 LINE 與 HTML 文案前／CI 檢查時，強制回頭對帳底層布林與數值事實：賣方分點不得出現 `+` 號、無現增不得提「現增／撥券」、無 CB 不得提「CB／券償」、`repay_today < 100` 不得喊「待單日<100張」、紅燈風險下 HTML Hero 不得喊「可持續偏多」、禁止 `+-` 雙重符號與 `close >= ma20` 喊「於月線下方」、`t13sa710` 市值誤差 ≤15%、過期 ETF `transition_end` 不得再掛換股期、`broker_tags.json` 外資與代操互斥、新聞標題不含雜訊／亂碼，並對 100% AI 備援降級明確告警。

### 自動化程式阻斷指令（推送前必跑）
```powershell
ruff check --select F821,F811,F822,F823,E9 .
python -m unittest discover -s tests -v
python scripts/sanity_gate.py --check-arch-diff
```
並由 `.github/workflows/ci_gate.yml` 於每次 `push` / `PR` 自動執行全量測試與 `intraday_line_alert.yml` 輕量環境隔離冒煙測試。

## 6. 獨立對抗式稽核制度（Independent Process Auditor）
- **推送前強制獨立審查**：凡修改報表文案、判定邏輯、排程、資料擷取或門檻，在提議推送前**必須**派發未參與寫碼之獨立唯讀審查代理（adversarial reviewer），專門檢查 `git diff` ＋ 最新真實產出（LINE / HTML），以真值表反例專抓文案混寫、正負號錯誤、優先序遮蔽與靜默降級。
- 凡完成跨模組重大改造、新增排程／外部 API 串接，或執行月度全專案健檢時，應啟用**唯讀、對抗式 `process_auditor` 角色**，逐項檢核六大面向：
  1. 本機 vs 雲端環境契約與依賴一致性
  2. 資料完整性、快取衛生、UTC+8 時區與 API 脆性
  3. 策略一／二／三／盤後雷達護欄一致性
  4. 交接 JSON 契約、公開 Repo 隱私防線與 LINE / Email UX
  5. GitHub Actions 併發鎖、失敗隔離與文件／設定單一事實同步（含 `docs/architecture.html` 與 `docs/SYSTEM_ARCHITECTURE.md` 同步與精確時間戳一致檢查）
  6. 單元測試是否出現假綠 Mock，以及靜態掃描／`sanity_gate.py` 是否全數過關
- 所有發現須附精確 `檔案:行號` 與實證，分級為 `P0 / P1 / P2` 回報，嚴禁只憑印象背書。

## 7. 大波段集保前兆覆盤與高預測率模式演化紀律
- **常態化自動覆盤（零未來函數）**：凡資料池（ETF 成分股池 ＋ 台灣 50 前 20 大權值股）出現波段大幅上漲或下跌之標的，一律透過 `src/wave_forensics.py`（`_analyze_pre_wave_tdcc`）嚴格截斷 `week_date <= wave_start_date`，回溯起波前之 52 週集保生命週期（`>400張%` × `總股東人數` × `股價位階`），檢查是否存在高預測率之前兆模式（如 `🐟 潛伏吸籌剪刀差`、`🚨 高檔背離派發` 或 `4W大戶先偷買／先鬆動`）。
- **月度統計與人機審核**：每期週報覆盤快照會匯入月度全專案健檢第 6 柱（`tdcc_pattern_stats`），統計各階段前兆的大漲／大跌命中率與預測精度；惟任何規則門檻調整或新分點收編均採提案審核制，嚴禁未經驗證或未經使用者確認即自動改寫生產策略。

## 8. 使用者核心交易思想與偏離提醒紀律（North Star Guard）
- **核心原則（標竿範例：`9933 中鼎`）**：
  1. **只操作籌碼趨勢清晰的個股**：優先通過「好球帶／籌碼乾淨度濾網」（`ER(12W) ≥ 0.45`、`鏡像 r(26W) ≤ -0.50`、`單週最大變動佔比 < 65%`）；遇到籌碼雜亂、反覆刷洗或單週事件跳階之個股直接棄權放生，不硬做預測。
  2. **由大到小三步操作閉環**：① 先從 **52W／26W 大戶與散戶集保變化** 判讀中長線趨勢 → ② 於趨勢清晰過程中尋找 **高勝率關鍵分點**（先知／波段吸籌／認證賣頂高手）→ ③ 跟著關鍵分點節奏執行 **2～3 週短波段操作**（不追逐隔日沖雜訊、不逆勢硬扛已轉空之集保結構）。
- **主動偏離提醒（強制執行）**：後續無論是選股推薦、新增關注／持股、進出建議或新分析方法設計，只要發現與此中心思想違背（例如：操作雜亂棄權股、逆勢對作 `🚨 高檔背離` 或 `🧊 空頭派發`、缺乏高勝率分點確認卻急於追價、或陷入單日雜訊短進出而非 2～3 週波段），**必須第一時間主動標註提醒並與使用者討論**。
- **逐筆進出覆盤子代理**：凡回報新成交、同步富邦成交信、減碼或結清部位（**不論賺錢或賠錢**），一律派發 `trade_review_coach` 子代理（跨對話技能 `trade-review-coach`）進行四象限歸因與 4 關卡檢核；所有私密損益覆盤日誌僅存於本機 `Key_No_Release\trade_reviews\`，**嚴禁寫入公開 Repo**。
