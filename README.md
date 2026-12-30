# 財報異常分析 Agent（MCP 工具）

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)

> 給查核人員的 AI 查核規劃助理：一句話，整理 8 季財報、計算 6 項紅旗指標、區分「產業共同因素」與「公司特有異常」，產出可追溯的查核規劃備忘錄草稿。
> **數字全部由程式計算，LLM 只能引用伺服器端存檔的結果；資料不足時會說「無法判斷」，不硬給結論。**

> 「幫我看 6176 最近 8 季的財報有沒有異常，列出要優先查核的科目並出報告。」

**先看成果（不用安裝）**：三份以真實公開財報產生的範例報告

- [群創 3481](docs/examples/report-3481.md)：存貨紅燈，但同業也一起偏高 → 判為產業共同因素；應收黃燈 → 公司特有
- [達運 6120](docs/examples/report-6120.md)：存貨紅燈＋應收公司特有異常
- [瑞儀 6176](docs/examples/report-6176.md)：分數低，但其他應收與預付比重長期高於同業 → 列入人工確認

## 30 秒看懂

| | |
|---|---|
| **問題** | 查核規劃的分析性程序要人工整理 8 季財報、算比率、找同業對照，耗時且容易漏看；只看自身歷史，景氣下行時又會大量誤報 |
| **使用者** | 會計師事務所查核團隊、企業內部稽核、財務主管、授信審查 |
| **做法** | 4 個 MCP 工具（tools）：財報查詢、紅旗評分、同業比較、報告草稿。確定性的計算交給程式，LLM 只負責理解意圖與彙整 |
| **產出** | 高風險科目、同業判讀、建議查核程序、需人工補充的資訊的 Markdown 草稿；每個數字都有來源與 `result_id` |
| **驗證** | 229 項自動化測試（覆蓋率 94%）；模擬資料 30 組亂數種子 × 11 種情境；真實資料 9 家 × 32 季 ＝ 288 個公司季回測 |
| **不做** | 投資建議、選股、舞弊判斷。分數代表查核優先順序，報告固定為草稿，須經人員確認 |

## 為什麼這樣設計

| 原則 | 做法 |
|---|---|
| 用 MCP 工具，不用 Agent Skill | Agent Skill 是給 LLM 的文字指引，LLM 照著做仍可能算錯或跳步，無法保證數字正確。MCP 工具是程式：輸入輸出有固定結構、數字確定性算出、可寫自動化測試，每次結果存檔並指派 `result_id`。呼叫順序與用語限制等流程規範，放在 MCP Server 的 instructions |
| 確定性的工作交給程式 | 財報查詢、比率、紅旗評分、同業比較都由程式計算，同樣輸入得到同樣結果 |
| LLM 只做不確定性的工作 | 理解使用者意圖、決定呼叫順序、彙整說明 |
| 結論必須可溯源 | `draft_report` 只接受前面工具的 `result_id`，數字取自伺服器端存檔；LLM 的補充說明會標示「未經驗證」 |
| 證據不足就說不足 | 缺值不當成 0 分（三值邏輯：符合／不符合／無法判斷）；歷史不足或同業不足時回報 `needs_review`／`insufficient_evidence` |
| 區分產業與個別公司 | 亮燈的指標用同一套規則對同業重算：同業也亮燈 → 產業共同因素；只有這家 → 公司特有，查核優先順序最高 |
| 人做最後決定 | 報告固定為草稿；系統沒有寄送功能，也不提供投資建議 |

## 架構

```mermaid
flowchart LR
    U["查核人員<br/>自然語言提問"] --> A["Agent（LLM）<br/>例如 Claude Desktop"]
    A <-->|MCP stdio| S
    subgraph S["finstat-agent MCP Server（Python）"]
        S1["query_financials"]
        S2["detect_red_flags"]
        S3["analyze_peers"]
        S4["draft_report"]
    end
    S1 & S2 & S3 --> D[("DuckDB<br/>FinMind 公開財報")]
    S1 & S2 & S3 --> R[("工具結果存檔<br/>result_id")]
    R --> S4
    S4 --> O["查核規劃備忘錄草稿<br/>Markdown"]
```

標準流程：`detect_red_flags` → `analyze_peers` →（選用）`query_financials` → `draft_report`。4 個工具都只讀本機資料庫，在本機合計數秒內完成（不含 LLM 對話時間）。

## 四個 MCP 工具

| 工具 | 功能 | 主要防呆 |
|---|---|---|
| `query_financials` | 主要科目（千元）、財務比率（DIO、DSO、毛利率、應計比率、其他應收與預付比重、自由現金流、市值），以及最新一季相對自身近 8 季的 z 值 | 核心科目缺值或歷史不足 8 季 → `needs_review`；查舊代號（如 5371）會提示改查新代號 |
| `detect_red_flags` | 光電業 6 項指標加權評分（存貨 25、應收 20、應計 20、其他應收與預付 15、毛利率背離 10、Beneish M／Altman Z 10），回傳總分、風險等級、各條件的數值與是否成立，以及對應的查核程序 | 資料不足的指標不計分；可計算權重低於 70 時不給等級 |
| `analyze_peers` | 亮燈指標是「產業共同因素」還是「公司特有的異常」；DIO、DSO、其他應收比重、毛利率是否長期高於同業。只加判讀標註，不改分數 | 同業群組（含本公司）不足 3 家 → `insufficient_evidence` |
| `draft_report` | 用前面各工具的 `result_id` 產生查核規劃備忘錄草稿；建議查核程序依同業判讀排序 | 只接受 `result_id`；各結果必須是同一家公司、同一季 |

## 驗證結果

詳見 [docs/validation.md](docs/validation.md)（由 `scripts/validate_flags.py` 產生）。

| 項目 | 結果 |
|---|---|
| 自動化測試 | 229 項通過，覆蓋率 94%（含 MCP Server、端到端與追溯重編修正測試） |
| 模擬資料：埋入異常的偵測率（30 組種子） | 8 種異常情境中 7 種 100%；毛利率背離 87%（埋入幅度只比門檻高 1 個百分點，未達紅燈的 4 組降為黃燈，沒有漏報） |
| 模擬資料：正常公司誤報 | 任一紅燈 3%（30 次中 1 次）、任一黃燈 7% |
| 模擬資料：同業判讀正確率 | 100%（個別公司異常判為公司特有；景氣下行判為產業共同） |
| 模擬資料：資料不足情境 | 短歷史、缺值情境在 30 組種子中都沒有亮紅燈；缺值的指標不計分，不會因資料不足而給出紅燈結論 |
| 真實資料回測 | 9 家公司 2018Q4～2026Q3 每季重算，共 288 個公司季；各指標觸發比例與 Beneish／Altman 分布見 validation.md |
| 資料抽樣核對 | 第一批（第 4 季推算、中光電投控接續資料）與觀測站一致；第二批（瑞儀 11 項）10 項一致，抓到 1 項追溯重編造成的第 4 季失真，已加入修正機制；第 16～18 項市值已補上證交所收盤價與公開資訊觀測站股本核對（2026/12/30 以公開資訊觀測站 API 重新覆核一致，見 [docs/data-check.md](docs/data-check.md)） |

### 真實資料 vs 模擬資料

| 資料 | 來源 | 用途 | 限制 |
|---|---|---|---|
| 真實財報 | FinMind（整理自公開資訊觀測站） | 範例報告、歷史回測、結果合理性檢查 | 沒有 ground truth，不能直接算偵測率 |
| 模擬財報 | `simulator.py`（埋入已知異常） | 量測偵測率、誤報率、同業判讀正確率 | 不是真實公司，不能當成市場結論 |

真實資料用來看結果合不合理；模擬資料用來量測偵測率與誤報率。兩者用途不同，不能互相取代。

## 快速開始

需求：Python 3.11+、[uv](https://docs.astral.sh/uv/)

```powershell
uv sync                                   # 安裝套件
uv run python scripts/run_demo.py         # 離線 Demo：模擬資料跑完 4 個工具並產出報告（免 token、免網路）
uv run pytest                             # 執行測試（不需網路）
uv run ruff check .                       # Lint
uv run python scripts/fetch_data.py       # 抓取真實財報（需網路；token 選填），並用隔年報表修正追溯重編
uv run python scripts/fetch_data.py --restatement-only   # 不重抓 FinMind，只對既有資料庫套用追溯重編修正
uv run python scripts/validate_flags.py   # 重跑驗證，輸出 docs/validation.md
uv run finstat-agent-server               # 啟動 MCP Server（stdio）
```

`run_demo.py` 不經 LLM，依 Agent 的標準流程直接串接 4 個工具，印出每一步的 `status` 與 `result_id`，最後產出報告草稿。常用參數：

```powershell
uv run python scripts/run_demo.py --stock 9011                  # 模擬：景氣下行，判為產業共同因素
uv run python scripts/run_demo.py --stock 9021                  # 模擬：歷史不足＋同業不足，回報需人工確認、無法判斷產業或個別因素
uv run python scripts/run_demo.py --stock 6176 --source real    # 真實資料（需先執行 fetch_data.py）
```

CI（GitHub Actions）在 Python 3.11／3.12／3.13 上執行 lint、測試，並在沒有任何資料庫的乾淨環境跑一次離線 Demo。

FinMind token 為選填（可提高請求額度），請放在環境變數 `FINMIND_TOKEN`，不要寫進設定檔。

### 接上 Claude Desktop

在 `claude_desktop_config.json` 加入（路徑換成你的專案位置），重新啟動 Claude Desktop 後即可用自然語言提問：

```json
{
  "mcpServers": {
    "finstat-agent": {
      "command": "uv",
      "args": ["--directory", "C:\\path\\to\\finstat-agent", "run", "finstat-agent-server"]
    }
  }
}
```

## 資料處理重點

| 報表 | FinMind 原始口徑 | 入庫口徑 |
|---|---|---|
| 綜合損益表 | 單季 | 單季 |
| 資產負債表 | 期末餘額 | 期末餘額（不存 `*_per` 百分比欄位） |
| 現金流量表 | **年度累計** | **拆成單季**（保留原始累計值於 `value_ytd`）；同年度上一季缺資料時記為 NULL，不猜測 |
| 損益表追溯重編 | 前三季是各季公告當時的數字，第 4 季是「全年 − 前三季」推得，公司隔年重編時第 4 季會失真 | 用公開資訊觀測站隔年第 1～3 季報表的前一年比較欄修正；修正前後的數字記在 `restatement_log`，對不上當期數字時不修正（見 [design.md](docs/design.md) 6.4） |
| 股價 | 每日 | 季末當天或之前最後一個交易日的收盤價（Altman Z-Score 用） |
| 已發行股數 | 每日 | 季末當天或之前最後一筆 `NumberOfSharesIssued`，不假設每股面額 10 元 |

另外處理了公司改組換代號：中光電（5371）於 2026-09-03 改組為中光電投控（3718），新代號第一份損益表其實是前三季累計數，系統用舊代號同年度資料拆回單季，避免誤判營收暴增 3 倍（見 [data-check.md](docs/data-check.md)）。

## 限制

- **只用公開財報**：沒有存貨細項（原料、在製品、製成品），也沒有內部帳務資料。
- **分數是查核優先順序，不是舞弊判斷**；報告是草稿，須經人員確認，系統不會寄出。
- **不構成投資建議**。
- **同業樣本小**：目前 3 個同業群組、每組 3 家，也就是本公司加 2 家同業；「1／2 家也亮燈」就會判為產業共同因素，報告會加註。
- **模型口徑有取捨**：Beneish 用 5 變數版（FinMind 沒有推銷、管理費用細項）；其門檻 −2.22／−1.78 的出處來自二手整理，尚未核對原始論文。Altman 用 1968 原始版，只適用於製造業。DIO／DSO 用平均餘額，營收驟降時會高估天數，報告會加註對照期末餘額。
- **追溯重編只修到損益表**：用隔年報表比較欄修正單季損益；資產負債表的重編、每股盈餘不修正；最新一年的第 4 季在隔年報表出來前無法驗證（抓取摘要會提醒）。9 家公司中只有瑞儀 2025 年度需要修正（本期淨利 Q4 少了 138,763 千元，對評分沒有影響）。
- **模擬資料的偵測率不能直接推論到真實世界**。

## 文件

| 文件 | 內容 |
|---|---|
| [docs/design.md](docs/design.md) | 設計說明與決策紀錄：指標公式、門檻、口徑取捨、外部審閱意見的評估 |
| [docs/validation.md](docs/validation.md) | 模擬資料與真實資料的驗證結果 |
| [docs/data-check.md](docs/data-check.md) | 與公開資訊觀測站的抽樣核對紀錄 |
| [data/README.md](data/README.md) | 資料來源、抓取方式與使用限制 |

## 開發方式與分工

- **作者**：問題定義與使用情境、分析範圍與同業群組、6 項指標原始表與門檻、各項口徑決策（見 design.md 第 5、8 節）、與公開資訊觀測站的人工核對、真實公司結果的合理性判斷。
- **AI 協作**：以 Claude Code 協助程式實作、測試與文件初稿；指標口徑另經外部審閱，評估結果記錄於 design.md 5.8。
- **驗證方式**：自動化測試（含端到端與 MCP Server 測試）、ruff lint、CI、具 ground truth 的模擬資料、真實資料回測與人工抽樣核對。

## Roadmap

- [x] 離線一鍵 Demo 腳本（使用模擬資料，不需 token 與網路）
- [x] CI（測試＋lint）與端到端測試
- [x] data-check 第二批抽樣核對（2026/12/30 以官方 API 重新覆核，第 16～18 項補上外部資料）
- [ ] 實務使用者（事務所、內部稽核）回饋與迭代
- [ ] 批次篩選：一次輸入多家公司，依紅旗分數排序
- [ ] Excel 匯出

## English Summary

An audit-planning assistant built as four MCP tools on top of real public financial statements of Taiwanese listed opto-electronics companies.
It separates deterministic calculation from LLM reasoning: ratios, red-flag scores and peer comparisons are computed in Python, and the report tool only accepts stored `result_id`s, so the LLM cannot invent numbers.
These are MCP tools rather than prompt-based agent skills on purpose: text instructions cannot guarantee that numbers are computed deterministically, covered by tests, and traceable to a stored result.
Peer comparison distinguishes industry-wide movements from company-specific anomalies, and the system answers "insufficient evidence" instead of guessing when data is missing.

- 4 MCP tools: financial query, red-flag scoring (6 weighted indicators incl. Beneish M-Score and Altman Z-Score), peer comparison, report drafting.
- Data: FinMind / MOPS public filings, 9 companies in 3 peer groups, 2016Q1–2026Q3.
- Validation: 229 automated tests (94% coverage); simulated companies with planted anomalies (30 seeds × 11 scenarios; 7 of 8 anomaly types detected in 100% of seeds, the 8th in 87%); 288 company-quarter backtest on real data.
- Limitations: public data only; scores rank audit priority and are not fraud conclusions; not investment advice; reports are drafts for human review.

## 專案結構

```
finstat-agent/
├── config/settings.yaml       # 資料來源、同業群組、門檻值（調整口徑只改這裡）
├── src/finstat_agent/
│   ├── common/                # 設定、結構化回應與稽核日誌
│   ├── data_source.py         # FinMind 抓取、累計拆單季、入庫
│   ├── metrics.py             # 財務比率與自身歷史基準
│   ├── red_flags.py           # 紅旗評分引擎（確定性計算，不交給 LLM）
│   ├── peers.py               # 同業比較（產業共同 vs 公司特有、長期偏離）
│   ├── simulator.py           # 模擬財報（埋入已知異常＋ground truth）
│   ├── pipeline.py            # 標準流程：依序串接 4 個工具（Demo 與端到端測試共用）
│   ├── server.py              # MCP Server
│   └── tools/                 # 4 個 MCP 工具的實作
├── scripts/                   # run_demo.py、fetch_data.py、simulate_data.py、validate_flags.py
├── tests/                     # 單元、整合、MCP Server、端到端測試
├── .github/workflows/ci.yml   # CI：lint、測試、離線 Demo
└── docs/                      # 設計、驗證、資料核對、範例報告
```

## 授權、資料來源與免責聲明

- 程式碼：[MIT License](LICENSE)。
- 財報資料來自 [FinMind](https://finmind.github.io/) 整理的公開資訊觀測站資料；本 repo 不散布原始資料庫，請以 `scripts/fetch_data.py` 自行抓取，並遵守 FinMind 與公開資訊觀測站的使用條款。
- 本專案用於查核規劃的研究與作品展示。分析結果只代表查核優先順序，不構成投資建議，也不代表對任何公司舞弊或錯誤的指控。
