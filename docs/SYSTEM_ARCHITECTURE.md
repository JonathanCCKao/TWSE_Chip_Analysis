# 台股籌碼分析系統・全景架構與運作圖

> 最後更新：**2027-01-02 00:55 (UTC+8)**（於 52 週集保生命週期雷達新增經 303 檔實證之「⚡ V3 低中位階 4W 鏡像轉折觀察池」：`r(26W)≤-0.75`＋`ER(4W)≥0.70`＋`單週<75%`＋`>400張4W≥+1%`＋`股東4W≤-3%`＋`前4W≤0%`＋`位階≤70%`，作為早期輔助雷達不混入 12W 好球帶雙榜；經回測 A-Turn 4W 翻空誤報過多故明確不設 4W 翻空警報；同步保留好球帶棄權濾網、雙視角圖表、LINE 高檔背離紅字警示與 `tdcc_pattern_stats`）｜ 互動式網頁版：[docs/architecture.html](architecture.html)（[GitHub Pages 線上版](https://jonathancckao.github.io/TWSE_Chip_Analysis/docs/architecture.html)）

本文件以 GitHub 原生 **Mermaid** 圖表呈現系統的資料流、日報／週報交接機制、三合一籌碼干擾防線與自動排程節奏，並已納入專案規則（`.gemini/rules/e2e_verification.md`）與單元測試守門（`test_project_docs_and_configs_stay_consistent`）**持續同步維護**。

---

## 1. 全景運作與資料流向圖（5 層架構）

```mermaid
flowchart TD
    subgraph L1["第一層：外部資料來源與私密持倉"]
        S1["TWSE / TPEx 官方API (收盤/MI_INDEX/0050/SBL)"]
        S2["MoneyDJ 多鏡像容錯池 (6站自動切換：分點 zco/zgb0、法人、資券)"]
        S3["TDCC 集保 / 神秘金字塔 (26W 15級距 + 52W全景零額外請求)"]
        S4["證交所 publicForm API (上市櫃現增 SPO)"]
        S5["etfinfo.tw 成分股快照 (21檔 ETF 雙軌比對)"]
        S6["Gmail 富邦成交信 (trade_mail_sync -> 私密 Drive)"]
        S7["FinMind 免費 API (季毛利/營益/EPS 30天快取)"]
    end

    subgraph L2["第二層：上游全市場選股引擎"]
        STR2["策略二：潛力股掃描週報 (run_screener.py)"]
        STR3["策略三：神算分點反向選股 (run_elite_broker_radar.py)"]
    end

    subgraph L3["第三層：三合一籌碼干擾防線與品質閘門"]
        G1["ETF 換股失真防護 (src/etf_rebalance_guard.py)"]
        G2["統一籌碼事件雷達 (src/chip_events.py: SPO x ETF雙軌 x CB)"]
        G3["CB 可轉債主檔與快取 (src/cb_tracker.py)"]
        G4["出貨前品質閘門 (DATA_GATE: 價/CB/TDCC/0050新鮮度)"]
        G5["CI 品質閘門 (ci_gate.yml + sanity_gate.py)"]
        G6["大戶意圖偵測 (src/whale_intent.py: 借資鎖倉/吃貨/純吸)"]
        G7["低價穩健與60D箱型 (src/range_swing.py: <=100元/低振幅/四燈號)"]
        G8["52W集保生命週期雷達 (12W好球帶雙榜 + ⚡V3低中位階4W鏡像轉折觀察池；不設4W翻空警報)"]
    end

    subgraph L4["第四層：統一 4 區段單一事實來源樞紐"]
        HUB["src/dynamic_watchlist.py (去重優先序 1 > 2 > 3 > 4 + 自動遞補)"]
        T1["區段1 庫存股 (私密 Drive 自動同步)"]
        T2["區段2 重點關注 (watchlist.txt 手動維護)"]
        T3["區段3 神算推薦 Top 2 (1穩健低價 + 1小股本爆發)"]
        T4["區段4 籌碼週報推薦 Top 2 (1穩健低價 + 1小股本爆發)"]
    end

    subgraph L5["第五層：下游戰報與多端推播"]
        OUT1["策略一：個股戰術日報 (run_agent.py + Gemini AI)"]
        OUT2["每日專信 (src/mailer.py: elite / daily / screener)"]
        OUT3["盤中 LINE 雙卡 Carousel (run_intraday_line.py)"]
        OUT4["4 區段盤後雷達 (run_postmarket_radar.py)"]
        OUT5["GitHub Pages 總覽入口 (index.html + portal_builder.py)"]
        OUT6["按需法說兩季對照 (scripts/earnings_call_diff.py)"]
        OUT7["大波段主力覆盤引擎 (src/wave_forensics.py: 分點 + 52W集保前兆 -> 月健檢第6柱)"]
    end

    S1 --> STR2
    S1 --> STR3
    S7 --> STR2
    S7 --> OUT1
    S2 --> STR2
    S2 --> STR3
    S3 --> STR2
    S3 --> STR3
    S4 --> G2
    S5 --> G2
    S1 --> G3
    G3 --> G2

    STR2 --> G1
    STR2 --> G2
    STR3 --> G1
    STR3 --> G2
    STR3 --> G4

    S6 --> T1
    T1 --> HUB
    T2 --> HUB
    STR3 -->|"latest_elite_radar.json"| T3 --> HUB
    STR2 -->|"latest_screener_picks.json"| T4 --> HUB
    G1 -.->|"攔截換股失真"| T3
    G1 -.->|"攔截換股失真"| T4
    G2 -.->|"攔截現增賣壓窗"| T3
    G2 -.->|"攔截現增賣壓窗"| T4

    HUB --> OUT1
    HUB --> OUT2
    HUB --> OUT3
    G2 -.->|"高警戒窗才亮燈 (零噪音)"| OUT3
    G2 -.->|"三合一看板卡"| OUT1
    G6 -.->|"搭便車四件套卡片/標籤"| OUT1
    G6 -.->|"單行🚗標籤(不遮蔽警示)"| OUT4
    G6 -.->|"選股徽章/+4分"| STR2
    OUT1 -->|"latest_daily_radar.json"| OUT4
    HUB --> OUT4
    OUT1 --> OUT5
    STR2 --> OUT5
    STR2 -->|"大漲/大跌 Top 3"| OUT7
    STR3 --> OUT5

    classDef src fill:#e0f2fe,stroke:#0369a1,stroke-width:2px;
    classDef scanner fill:#fef3c7,stroke:#d97706,stroke-width:2px;
    classDef guard fill:#fee2e2,stroke:#dc2626,stroke-width:2px;
    classDef hub fill:#ede9fe,stroke:#6d28d9,stroke-width:2px;
    classDef out fill:#dcfce7,stroke:#15803d,stroke-width:2px;

    class S1,S2,S3,S4,S5,S6 src;
    class STR2,STR3 scanner;
    class G1,G2,G3,G4 guard;
    class HUB,T1,T2,T3,T4 hub;
    class OUT1,OUT2,OUT3,OUT4,OUT5 out;
```

---

## 2. 一週自動排程節奏（GAS → GitHub Actions `workflow_dispatch`）

> 所有排程統一由 **Google Apps Script 雲端定時器**觸發，避開 GitHub 免費版原生 `cron` 延遲或漏跑。

```mermaid
flowchart LR
    M1["平日 08:30 (盤前 premarket)"] --> M2["平日 09:30-12:30 (盤中 intraday)"]
    M2 --> M3["平日 13:32 (收盤 postclose)"]
    M3 --> M4["平日 21:45 (盤後主流程 daily)"]
    M4 --> M5["每週六 10:00 (潛力股週報 weekly)"]
    M5 --> M6["每月 1-7 日 (神算校準 + 全專案健檢 + GitHub 工具巡檢)"]

    classDef lineNode fill:#dcfce7,stroke:#16a34a,stroke-width:2px;
    classDef dailyNode fill:#dbeafe,stroke:#2563eb,stroke-width:2px;
    classDef weeklyNode fill:#fef3c7,stroke:#d97706,stroke-width:2px;
    classDef monthlyNode fill:#ede9fe,stroke:#7c3aed,stroke-width:2px;

    class M1,M2,M3 lineNode;
    class M4 dailyNode;
    class M5 weeklyNode;
    class M6 monthlyNode;
```

| 時段（台北時間 UTC+8） | Workflow | 實際執行順序與通知 |
| :--- | :--- | :--- |
| **平日 `08:30`** | `intraday_line_alert.yml` | 富邦成交信備援同步 → 美股隔夜／新聞／今日重點 **LINE Flex 雙卡** |
| **平日 `09:30~12:30`** | `intraday_line_alert.yml` | 3 層即時報價（MIS → 鉅亨網 → 委託簿）＋事件警戒 **LINE Flex 雙卡** |
| **平日 `13:32`** | `intraday_line_alert.yml` | 當日收盤結算＋均線乖離＋隔日觀察重點 **LINE Flex 雙卡** |
| **平日 `21:45`** | `daily_chip_report.yml` | `trade_mail_sync` → `run_elite_broker_radar.py` → `run_agent.py`（4 區段，匯出 `latest_daily_radar.json`）→ 寄送 `--mode elite` 專信＋`--mode daily` 專信＋**4 區段盤後 LINE 雙卡雷達** |
| **每週六 `10:00`** | `daily_chip_report.yml` | **方案 A 整併**：僅執行 `run_screener.py` 潛力股週報 → 寄送 `--mode screener` 專信（不再重複寄自選股週報） |
| **每月 `1~7` 日首次** | `daily_chip_report.yml` | 自動執行 `run_elite_broker_calibration.py --monthly-auto` 與 `run_monthly_health_check.py --monthly-auto` 並寄出健檢信 |

---

## 3. 日報與週報之間的資料交接（Sequence Diagram）

```mermaid
sequenceDiagram
    participant SAT as 週六 10:00 (run_screener.py)
    participant D2145 as 平日 21:45 (run_elite_broker_radar.py)
    participant DRV as Gmail 成交信 / 私密 Google Drive
    participant HUB as dynamic_watchlist.py (4 區段樞紐)
    participant AGT as 策略一 (run_agent.py + mailer.py)
    participant LINE as 隔日盤中 (run_intraday_line.py)

    SAT->>SAT: 掃描 17 檔 ETF + 雙軌 V 型 + B1 護欄 + SPO/ETF 過濾
    SAT-->>HUB: 寫入 reports/screener/latest_screener_picks.json (Top 10 乾淨標的)

    DRV-->>HUB: 同步最新真實持倉 (僅含 role=hold 且 lots>0，網頁/信件剔除張數成本)
    D2145->>D2145: 監控 9 家神算分點 + 5D 資券 + ETF 失真 + SPO/CB + DATA_GATE
    D2145-->>HUB: 寫入 reports/elite_radar/latest_elite_radar.json

    HUB->>HUB: 依 1(庫存) > 2(重點關注) > 3(神算2檔) > 4(週報2檔) 去重與遞補
    HUB-->>AGT: 輸出 4 區段清單 + 共振徽章 (神算共振 / 週報共振)
    AGT->>AGT: 產出個股日報 HTML (含三合一事件看板卡) + 寄送專信
    HUB-->>LINE: 同步同一套 4 區段清單至盤前/盤中/收盤 LINE 雙卡
```

---

## 4. 日報 vs 週報 vs 盤中 LINE 分工對照（方案 A 整併後）

| 面向 | **策略二：潛力股掃描週報** | **策略三：神算分點日報** | **策略一：個股戰術日報** | **LINE 盤中雙卡推播** |
| :--- | :--- | :--- | :--- | :--- |
| **定位** | 由股找股（週期性潛力挖掘） | 由人找股（追蹤 9 家認證高手） | 單股深度診斷（持股與焦點決策） | 盤中即時監控（3 秒掃描） |
| **頻率** | 每週六 `10:00` | 平日 `21:45` | 平日 `21:45` | 平日 `08:30 / 09:30~12:30 / 13:32` |
| **標的範圍** | 17 檔 ETF（排除前 20 大權值股） | 全上市櫃市場反向掃描 | 4 區段清單（庫存＋關注＋神算2＋週報2） | 與策略一**同一套 4 區段清單** |
| **籌碼事件呈現** | 徽章＋賣壓窗扣分／排除推薦 | 「⚡ 籌碼事件」欄（CB＋ETF＋SPO） | 獨立 **三合一事件雷達看板卡**＋AI Prompt | **高警戒窗才亮 1 行紅字（零噪音）** |
| **隱私邊界** | 公開於 GitHub Pages（無私人持倉） | 公開於 GitHub Pages（無私人持倉） | **不含張數／成本** | 僅個人私推 LINE 可見持倉損益 |

---

## 5. 持續維護規則（強制 6-Gate 守門，含 Gate 6 語意×事實一致性）

1. 凡新增／移除／調整 `.github/workflows/*.yml`、策略引擎、核心模組（`run_*.py` / `src/*.py` / `scripts/*.py`）、交接檔或籌碼防護規則，**必須於同一次任務同步更新本檔與 [docs/architecture.html](architecture.html)**，並將兩者之 `最後更新：YYYY-MM-DD HH:MM (UTC+8)` 推進為完全一致的精確時間。
2. 執行 `python scripts/sanity_gate.py --check-arch-diff`（亦已接入 `.github/workflows/ci_gate.yml` 每次 `push` / `PR` 自動執行）會動態比對所有 workflow 與啟用中 runner 的涵蓋率、雙文件時間戳一致性，並在 Git diff 出現架構異動卻未同步兩份文件時直接阻斷失敗。
3. 執行 `python -m unittest discover -s tests -v` 時，`test_project_docs_and_configs_stay_consistent` 與 `test_sanity_gate_architecture_sync_and_diff_guard` 會驗證文件無過期規格矛盾、涵蓋率完整，且 `index.html` 正確連結架構圖。
