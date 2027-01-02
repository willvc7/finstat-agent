# 以 AI Agent 協助財報查核規劃：數字由程式計算

[English](README.en.md)

查核規劃階段要整理多季財報、計算比率、對照同業，才能決定先查哪些科目。這個專案把這些計算做成 4 個 MCP 工具，AI Agent 依提問呼叫工具，產出查核規劃備忘錄草稿，由查核人員確認。

財報是台灣光電業 9 家上市櫃公司的公開資料，另以模擬公司測試偵測能力。分數代表查核的優先順序，不是舞弊判斷，也不是投資建議。

用真實財報產生的範例報告：

- [群創 3481](docs/examples/report-3481.md)：存貨亮紅燈，但 2 家同業中有 1 家也亮燈，判為產業共同因素；應收亮黃燈，判為公司特有
- [達運 6120](docs/examples/report-6120.md)：存貨亮紅燈，判為產業共同因素；應收亮黃燈，判為公司特有
- [瑞儀 6176](docs/examples/report-6176.md)：分數低，但其他應收與預付的比重長期高於同業，列入人工確認

## 專案摘要

| 項目 | 說明 |
| --- | --- |
| 主要發現 | 只跟公司自己的歷史比，景氣變動時整個產業會一起亮燈；加上同業比較，才能分出產業共同因素與公司特有的異常 |
| 技術 | Python 3.11+、MCP Python SDK、DuckDB、pandas、pytest、uv、GitHub Actions |
| 我做的事 | 定義問題與使用情境；選定分析範圍與同業群組；訂定 6 項指標的門檻與計算口徑；抽樣覆核財報數字與公開資訊觀測站是否一致；判斷真實公司的結果是否合理 |

## 架構

```mermaid
flowchart LR
    U["查核人員"] <--> A["AI Agent<br/>（MCP 用戶端）"]
    A <-->|"MCP（stdio）"| S
    subgraph S["finstat-agent MCP Server"]
        T1["query_financials"]
        T2["detect_red_flags"]
        T3["analyze_peers"]
        T4["draft_report"]
    end
    F["FinMind<br/>公開資訊觀測站"] -->|"fetch_data.py<br/>事先抓取"| D[("本機 DuckDB")]
    D --> T1 & T2 & T3
    T1 & T2 & T3 --> R[("結果存檔<br/>result_id")]
    R --> T4 --> O["報告草稿"] --> H{"人工確認"}
```

一般的呼叫順序是紅旗評分 → 同業比較 → 財報查詢（選用）→ 報告草稿。工具只讀本機資料庫，提問時不會連線抓資料。

| 工具 | 用途 |
| --- | --- |
| `query_financials` | 查詢主要科目與財務比率，並和公司自己近 8 季比較 |
| `detect_red_flags` | 依 6 項指標計算紅旗分數（0～100）與風險等級，列出建議查核程序 |
| `analyze_peers` | 判斷亮燈的指標是產業共同因素或公司特有，只加註、不改分數 |
| `draft_report` | 用前面工具的結果產生 Markdown 草稿 |

6 項指標與權重：存貨 25、應收帳款 20、應計項目 20、其他應收與預付 15、毛利率背離 10、Beneish M-Score／Altman Z-Score 10。紅燈得該項滿分，黃燈得一半。公式與門檻見 [`docs/design.md`](docs/design.md)。

| 總分 | 風險等級 | 查核建議 |
| --- | --- | --- |
| 0～25 | 正常 | 執行例行查核程序 |
| 26～50 | 關注 | 以法說會資訊或同業數據確認 |
| 51～75 | 高警戒 | 列為查核重點，擴大證實程序 |
| 76～100 | 極高風險 | 優先查核，並評估繼續經營假設 |

任一指標亮紅燈時，等級至少為「關注」。Beneish M-Score／Altman Z-Score 例外，因為面板業的 Altman Z-Score 長期偏低。

做成 MCP 工具而不是 Agent Skill，是因為 Skill 是給模型看的文字指引，照著做仍可能算錯；工具是程式，同樣的輸入會得到同樣的數字，也能寫測試。

## 防錯設計

| 檢查 | 做法 |
| --- | --- |
| 數字來源 | 每次工具結果都存檔並給一個 `result_id`；`draft_report` 只接受 `result_id`，數字從存檔讀取，Agent 的補充說明標示為「未經驗證」 |
| 報告一致性 | 引用的結果必須是同一家公司、同一季 |
| 資料不足 | 缺值的指標不計分，並列出可計算的權重；可計算的權重低於 70 就不給風險等級；歷史不足 8 季標示需人工確認 |
| 同業不足 | 同業群組（含本公司）少於 3 家時，回覆無法判斷 |
| 人工確認 | 報告固定為草稿，系統沒有寄送功能 |

## 開始使用

需要 Python 3.11 以上與 [uv](https://docs.astral.sh/uv/)。先用模擬資料跑一次，安裝套件後不需要網路、token 或 AI 模型：

```powershell
git clone https://github.com/willvc7/finstat-agent.git
cd finstat-agent
uv sync
uv run python scripts/run_demo.py
```

報告草稿存在 `outputs/reports/`，每次工具結果存在 `outputs/results/`，呼叫紀錄存在 `outputs/logs/`。

| 指令 | 用途 | 需要網路 |
| --- | --- | --- |
| `uv run python scripts/run_demo.py --stock 9011` | 模擬景氣下行，判為產業共同因素 | 否 |
| `uv run python scripts/run_demo.py --stock 9021` | 模擬歷史與同業都不足，回覆無法判斷 | 否 |
| `uv run python scripts/fetch_data.py` | 抓取真實財報並修正追溯重編 | 是 |
| `uv run python scripts/run_demo.py --stock 6176 --source real` | 用真實財報產生報告（需先抓取） | 否 |
| `uv run python scripts/validate_flags.py` | 重跑驗證，更新 `docs/validation.md`（需先抓取） | 否 |
| `uv run pytest` | 執行測試（263 項） | 否 |

抓取財報時可設定環境變數 `FINMIND_TOKEN` 提高請求額度，不設定也能用。

### 接上 AI 用戶端

支援本機 MCP Server（stdio）的用戶端都能使用，例如 Claude Desktop、Claude Code、Cursor、VS Code；模型不限廠牌，但要能呼叫工具。repo 不附真實財報，接上前要先抓取一次，存進本機資料庫：

```powershell
uv run python scripts/fetch_data.py
```

不需要申請帳號或 token，首次抓取 9 家公司約 10 分鐘。之後提問都讀本機資料，有新一季財報時再執行一次即可。預設抓設定檔中的 9 家公司，要換成其他公司見[設定要分析的公司](#設定要分析的公司)。沒有抓取就提問，工具會回覆找不到資料庫。

抓取後請看結尾的摘要。出現「保留既有資料」時，代表 FinMind 這次沒有回傳部分期間，系統沿用先前抓到的數字，請稍後重抓。公開資訊觀測站偶爾會連線失敗，出現「未做重編修正：取得……報表失敗」時，財報仍可使用，但追溯重編尚未修正，請補跑：

```powershell
uv run python scripts/fetch_data.py --restatement-only
```

接著把下面的路徑換成你的專案位置。

Claude Desktop（`claude_desktop_config.json`）與 Cursor（`.cursor/mcp.json`）：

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

VS Code（`.vscode/mcp.json`）的內容相同，但最外層的 `mcpServers` 要改成 `servers`。Claude Code 用指令加入：

```powershell
claude mcp add --scope user finstat-agent -- uv --directory C:\path\to\finstat-agent run finstat-agent-server
```

用戶端若找不到 `uv`，把 `command` 改成 `uv` 的完整路徑。重新啟動用戶端後就能提問，例如：「幫我看 6176 最近 8 季的財報有沒有異常，列出要優先查核的科目並出報告。」

只能連遠端 MCP Server 的網頁版服務無法直接使用。呼叫順序與用語規範寫在 Server 的 instructions，是否遵守取決於用戶端與模型；上面的防錯設計在程式端執行，不受影響。

### 設定要分析的公司

公司名單在 `config/settings.yaml` 的 `peers.groups`，每一行是一個同業群組，格式是「群組名稱: [公司代號]」：

```yaml
peers:
  groups:
    面板: ["2409", "3481", "6116"]
    背光模組: ["6176", "3718", "6120"]
    光學鏡頭: ["3008", "3406", "3019"]
```

1. 把公司代號加進現有群組，或新增一行自己的群組。每組至少 3 家、業務性質相近，少於 3 家就無法做同業比較。
2. 重新執行 `uv run python scripts/fetch_data.py`。只改設定檔不會生效，因為工具讀的是抓取後的資料庫。只想補抓新公司時，可加 `--stocks` 和公司代號，以空格分隔。

只看單一公司時，可以不改設定檔，直接用 `--stocks` 抓取；紅旗評分仍可使用，但沒有同業比較，存貨指標也會少一個黃燈條件（高於同業中位數 20%）。

公司代號限台灣上市櫃的 4 位數代號。指標門檻是依光電業訂的，用在其他產業前需要重新檢視，金融業不適用。

## 測試結果

模擬資料用 30 組亂數種子，每組 11 家公司，事先埋入已知的異常。

| 項目 | 結果 |
| --- | --- |
| 偵測到埋入的異常 | 8 種情境中 7 種為 100%，毛利率背離為 87% |
| 正常公司誤亮紅燈 | 1/30 |
| 正常公司誤亮黃燈 | 7% |
| 同業判讀正確 | 100% |
| 歷史不足或缺值時誤亮紅燈 | 0 |

- **營收驟降時，應收帳款會連帶誤亮紅燈。** 毛利率背離的情境中營收季減 25%，30 組的應收指標全部亮紅燈，但該情境並未埋入應收異常。原因是週轉天數用平均餘額計算，報告會提醒對照期末餘額。
- **毛利率背離沒有漏報。** 埋入的幅度只比門檻高 1 個百分點，未亮紅燈的 4 組都亮了黃燈。
- **真實資料用來檢查結果是否合理。** 9 家公司從 2018Q4 到 2026Q3 逐季重算，共 288 個公司季。真實公司沒有標準答案，不能計算偵測率。其中 Beneish M-Score／Altman Z-Score 有 29% 的季別亮紅燈，部分反映產業結構，不宜單獨解讀。
- **抽樣核對找出一個資料問題。** 瑞儀 2025 年前三季的損益後來追溯重編，資料來源的第 4 季淨利因此少了 138,763 千元。程式現在會用隔年報表修正，修正後與公開資訊觀測站一致，紅旗分數不變。

完整數字見 [`docs/validation.md`](docs/validation.md)，核對紀錄見 [`docs/data-check.md`](docs/data-check.md)。

## 資料處理

財報來自 [FinMind](https://finmind.github.io/) 整理的公開資訊觀測站資料。上述結果使用 2016Q1～2026Q3 的資料，於 2026-12-08 抓取。重新抓取會包含較新的季別，數字可能與範例報告不同。

| 資料 | 處理方式 |
| --- | --- |
| 現金流量表 | 原始資料是年度累計，拆成單季；缺上一季時留空，不推測 |
| 損益表追溯重編 | 用隔年第 1～3 季報表的比較欄修正，並保留修正紀錄 |
| 股價與股數 | 取季末當天或之前最後一筆，不假設每股面額 10 元 |
| 公司換代號 | 中光電（5371）改組為中光電投控（3718），兩個代號的歷史接續；新代號第一份損益表是前三季累計，拆回單季 |

## 限制

- 工具算出的數字與報告內容可以追溯，但 AI 在對話中的轉述仍可能出錯，請以報告為準。
- 只用公開財報，沒有存貨細項，也沒有公司內部帳務資料。
- 同業樣本小：3 個群組各 3 家，也就是每家公司只有 2 家同業，其中 1 家也亮燈就判為產業共同因素。
- 財報數字只抽樣核對瑞儀與中光電投控等項目，沒有逐家逐季核對。
- 模擬公司是自行設計的，偵測率不代表實際環境的表現。
- Beneish M-Score 用 5 變數版，因為資料來源沒有推銷與管理費用細項；門檻出自二手整理，尚未核對原始論文；毛利率為負時無法計算。Altman Z-Score 用 1968 年原始版，只適用於製造業。
- 存貨與應收天數用平均餘額計算，營收驟降時會高估天數，可能誤亮紅燈。
- 追溯重編只修正損益表，不含每股盈餘與資產負債表；最新一年的第 4 季要等隔年報表公布才能驗證。
- 尚未經過事務所或內部稽核人員實際使用。

## 專案結構

```
finstat-agent/
├── .github/workflows/        # 程式碼檢查、測試與離線 Demo
├── config/
│   └── settings.yaml         # 資料來源、同業群組與門檻
├── src/finstat_agent/
│   ├── server.py             # MCP Server
│   ├── tools/                # 4 個 MCP 工具
│   ├── data_source.py        # 抓取財報、拆單季與入庫
│   ├── restatement.py        # 追溯重編修正
│   ├── metrics.py            # 財務比率與歷史基準
│   ├── red_flags.py          # 紅旗評分
│   ├── peers.py              # 同業比較
│   ├── simulator.py          # 模擬財報
│   ├── pipeline.py           # 串接 4 個工具
│   └── common/               # 設定、資料庫與結果存檔
├── scripts/                  # Demo、抓取資料、模擬與驗證
├── tests/                    # 自動化測試
├── data/                     # 本機資料庫（不納入版本控制）
└── docs/
    ├── design.md             # 設計說明與決策紀錄
    ├── validation.md         # 驗證結果
    ├── data-check.md         # 財報數字核對紀錄
    └── examples/             # 範例報告
```

## 授權

程式碼以 [MIT](LICENSE) 授權。本 repo 不包含原始財報資料庫，自行抓取時請遵守 FinMind 與公開資訊觀測站的使用條款，見 [`data/README.md`](data/README.md)。
