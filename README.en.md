# AI Agent for Audit Planning, with Every Number Computed by Code

[中文](README.md)

Audit planning means going through several quarters of financial statements, computing ratios and comparing peers before deciding which accounts to examine first. This project packages those calculations as 4 MCP tools. An AI agent calls them to answer a question and produces a draft audit-planning memo for an auditor to confirm.

The data are public filings of 9 listed opto-electronics companies in Taiwan; simulated companies are used to test detection. Scores rank audit priority. They are not fraud conclusions or investment advice.

Sample reports from real filings (in Chinese):

- [Innolux 3481](docs/examples/report-3481.md): red flag on inventory, but 1 of 2 peers is flagged too, so it is judged industry-wide; yellow flag on receivables, judged company-specific
- [Darwin 6120](docs/examples/report-6120.md): red flag on inventory, judged industry-wide; yellow flag on receivables, judged company-specific
- [Radiant 6176](docs/examples/report-6176.md): low score, but other receivables and prepayments have long been a larger share than at peers, so they are listed for manual review

## Summary

| Item | Description |
| --- | --- |
| Main finding | Compared only with its own history, a whole industry lights up together when the cycle turns; adding peers is what separates industry-wide movements from company-specific anomalies |
| Stack | Python 3.11+, MCP Python SDK, DuckDB, pandas, pytest, uv, GitHub Actions |
| My part | Defined the problem and use case; chose the scope and peer groups; set thresholds and calculation rules for the 6 indicators; spot-checked figures against the official filings (MOPS); judged whether results for real companies make sense |

## Architecture

```mermaid
flowchart LR
    U["Auditor"] <--> A["AI agent<br/>(MCP client)"]
    A <-->|"MCP (stdio)"| S
    subgraph S["finstat-agent MCP server"]
        T1["query_financials"]
        T2["detect_red_flags"]
        T3["analyze_peers"]
        T4["draft_report"]
    end
    F["FinMind<br/>MOPS"] -->|"fetch_data.py<br/>run beforehand"| D[("Local DuckDB")]
    D --> T1 & T2 & T3
    T1 & T2 & T3 --> R[("Stored results<br/>result_id")]
    R --> T4 --> O["Draft report"] --> H{"Human review"}
```

The usual order is red-flag scoring → peer comparison → financial query (optional) → draft report. The tools read only the local database; nothing is fetched while answering a question.

| Tool | Purpose |
| --- | --- |
| `query_financials` | Key accounts and ratios, compared with the company's own last 8 quarters |
| `detect_red_flags` | Red-flag score (0–100) and risk level from 6 indicators, with suggested audit procedures |
| `analyze_peers` | Judges whether a flag is industry-wide or company-specific; adds a note, never changes the score |
| `draft_report` | Builds a Markdown draft from the earlier results |

Indicators and weights: inventory 25, receivables 20, accruals 20, other receivables and prepayments 15, gross-margin divergence 10, Beneish M-Score / Altman Z-Score 10. A red flag scores the full weight, a yellow flag half. Formulas and thresholds are in [`docs/design.md`](docs/design.md) (in Chinese).

| Score | Risk level | Suggested response |
| --- | --- | --- |
| 0–25 | Normal | Routine audit procedures |
| 26–50 | Watch | Confirm with investor-conference or peer information |
| 51–75 | High alert | Treat as an audit focus and extend substantive procedures |
| 76–100 | Very high | Examine first and assess the going-concern assumption |

Any red flag raises the level to at least "watch". Beneish M-Score / Altman Z-Score is the exception, because panel makers have long had low Altman Z-Scores.

Tool messages and reports are in Traditional Chinese only.

These are MCP tools rather than an Agent Skill because a skill is text guidance, and a model following it can still miscalculate. A tool is code: the same input gives the same number, and it can be tested.

## Safeguards

| Check | How |
| --- | --- |
| Source of numbers | Every tool result is stored under a `result_id`; `draft_report` accepts only `result_id`s and reads numbers from storage; the agent's own notes are marked "unverified" |
| Report consistency | All cited results must be for the same company and quarter |
| Missing data | Indicators with missing values are not scored, and the computable weight is shown; no risk level if less than 70 points of weight can be computed; under 8 quarters of history is marked for manual review |
| Too few peers | With fewer than 3 companies in the group (including the company itself), the answer is "cannot judge" |
| Human review | Reports are always drafts; the system cannot send them |

## Getting started

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/). Start with simulated data; once packages are installed, no network, token or AI model is needed:

```powershell
git clone https://github.com/willvc7/finstat-agent.git
cd finstat-agent
uv sync
uv run python scripts/run_demo.py
```

Draft reports are saved in `outputs/reports/`, tool results in `outputs/results/` and call logs in `outputs/logs/`.

| Command | Purpose | Needs network |
| --- | --- | --- |
| `uv run python scripts/run_demo.py --stock 9011` | Simulated downturn, judged industry-wide | No |
| `uv run python scripts/run_demo.py --stock 9021` | Simulated short history and too few peers, answers "cannot judge" | No |
| `uv run python scripts/fetch_data.py` | Fetches real filings and corrects restatements | Yes |
| `uv run python scripts/run_demo.py --stock 6176 --source real` | Report from real filings (fetch first) | No |
| `uv run python scripts/validate_flags.py` | Reruns validation and updates `docs/validation.md` (fetch first) | No |
| `uv run pytest` | Runs the tests (263) | No |

Set the environment variable `FINMIND_TOKEN` to raise the request quota when fetching; it is optional.

### Connecting an AI client

Any client that supports local MCP servers (stdio) works, such as Claude Desktop, Claude Code, Cursor or VS Code. Any vendor's model will do, as long as it can call tools. The repo does not include real filings, so fetch them once into a local database before connecting:

```powershell
uv run python scripts/fetch_data.py
```

No account or token is needed, and the first run takes about 10 minutes for the 9 companies. Questions are then answered from local data; run it again when a new quarter is published. By default it fetches the 9 companies in the settings file; to use others, see [Choosing companies](#choosing-companies). If you ask before fetching, the tools reply that the database was not found.

Check the summary printed at the end. If it says 「保留既有資料」 (existing data kept), FinMind did not return some periods this time and the previously fetched figures were kept; fetch again later. MOPS connections sometimes fail; if you see 「未做重編修正：取得……報表失敗」 (restatement not corrected, failed to get the filing), the data are usable but restatements have not been corrected yet. Run:

```powershell
uv run python scripts/fetch_data.py --restatement-only
```

Then replace the path below with your own.

Claude Desktop (`claude_desktop_config.json`) and Cursor (`.cursor/mcp.json`):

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

VS Code (`.vscode/mcp.json`) takes the same content with the outer `mcpServers` renamed to `servers`. For Claude Code, use a command:

```powershell
claude mcp add --scope user finstat-agent -- uv --directory C:\path\to\finstat-agent run finstat-agent-server
```

If the client cannot find `uv`, set `command` to its full path. Restart the client and ask, for example: "Check the last 8 quarters of 6176 for anomalies, list the accounts to examine first, and write a report."

Web services that only connect to remote MCP servers cannot use it directly. The call order and wording rules are in the server's instructions, and following them depends on the client and model; the safeguards above run in code and are not affected.

### Choosing companies

The company list is `peers.groups` in `config/settings.yaml`. Each line is one peer group, written as "group name: [stock codes]" (the groups below are panels, backlight modules and optical lenses):

```yaml
peers:
  groups:
    面板: ["2409", "3481", "6116"]
    背光模組: ["6176", "3718", "6120"]
    光學鏡頭: ["3008", "3406", "3019"]
```

1. Add stock codes to an existing group, or add a line for your own group. Each group needs at least 3 companies in a similar business; with fewer, peer comparison is not possible.
2. Run `uv run python scripts/fetch_data.py` again. Editing the settings file alone has no effect, because the tools read the fetched database. To fetch only the new companies, add `--stocks` followed by their codes, separated by spaces.

To look at a single company, you can skip the settings file and fetch it with `--stocks`; red-flag scoring still works, but there is no peer comparison, and the inventory indicator loses one yellow condition (20% above the peer median).

Codes must be 4-digit codes of companies listed in Taiwan. The thresholds were set for opto-electronics, so review them before using another industry; they do not suit financial companies.

## Results

Simulated data: 30 random seeds with 11 companies each and known anomalies planted in advance.

| Item | Result |
| --- | --- |
| Planted anomalies detected | 100% in 7 of 8 scenarios; 87% for gross-margin divergence |
| Normal company wrongly flagged red | 1/30 |
| Normal company wrongly flagged yellow | 7% |
| Peer judgment correct | 100% |
| Red flags caused by short history or missing values | 0 |

- **A sharp revenue drop also sets off a false red flag on receivables.** In the gross-margin scenario revenue falls 25% in a quarter, and receivables turned red in all 30 seeds although no receivables anomaly was planted. The cause is that turnover days use average balances; reports remind the reader to compare period-end balances.
- **No gross-margin case was missed.** The planted change is only 1 percentage point above the threshold; the 4 seeds that did not reach red were flagged yellow.
- **Real data checks whether results make sense.** 9 companies were recomputed each quarter from 2018Q4 to 2026Q3, 288 company-quarters in all. Real companies have no ground truth, so no detection rate can be computed. Beneish M-Score / Altman Z-Score was red in 29% of company-quarters, partly reflecting industry structure, so do not read it alone.
- **Spot checks found a data problem.** Radiant's income for the first three quarters of 2025 was later restated, which left Q4 net income in the data source NT$138,763 thousand too low. The code now corrects this from the following year's filings; the result matches the official filings and the red-flag score is unchanged.

Full numbers: [`docs/validation.md`](docs/validation.md). Checks against filings: [`docs/data-check.md`](docs/data-check.md). Both are in Chinese.

## Data handling

Filings come from the Market Observation Post System (MOPS) as compiled by [FinMind](https://finmind.github.io/). The results above use 2016Q1–2026Q3 data fetched on 2026-12-08. Fetching again adds newer quarters, so figures may differ from the sample reports.

| Data | Handling |
| --- | --- |
| Cash flow statement | Source is year-to-date, split into quarters; left empty if the previous quarter is missing |
| Restated income | Corrected from the comparative columns of the next year's Q1–Q3 filings, with a log of changes |
| Share price and share count | Last record on or before quarter end; no assumption of NT$10 par value |
| Changed stock code | Coretronic (5371) became a holding company (3718); the two histories are joined, and the new code's first income statement, a three-quarter total, is split back into a quarter |

## Limitations

- Tool results and reports are traceable, but the AI can still misquote them in conversation; rely on the report.
- Public filings only: no inventory breakdown and no internal accounting data.
- Few peers: 3 groups of 3, so each company has only 2 peers, and one of them being flagged is enough to judge a flag industry-wide.
- Figures were spot-checked for a few items, mainly Radiant and Coretronic, not for every company and quarter.
- The simulated companies are self-designed; detection rates do not represent real-world performance.
- Beneish M-Score uses the 5-variable version because the source lacks selling and administrative expense detail; its thresholds come from a secondary source and have not been checked against the original paper; it cannot be computed when gross margin is negative. Altman Z-Score is the original 1968 version, for manufacturers only.
- Inventory and receivable days use average balances and are overstated when revenue drops sharply, which can cause false red flags.
- Restatement correction covers the income statement only, not earnings per share or the balance sheet; the latest Q4 cannot be verified until the next year's filings are out.
- Not yet used by audit firms or internal auditors.

## Project layout

```
finstat-agent/
├── .github/workflows/        # lint, tests and offline demo
├── config/
│   └── settings.yaml         # data source, peer groups and thresholds
├── src/finstat_agent/
│   ├── server.py             # MCP server
│   ├── tools/                # the 4 MCP tools
│   ├── data_source.py        # fetching, quarterly split and storage
│   ├── restatement.py        # restatement correction
│   ├── metrics.py            # ratios and historical baseline
│   ├── red_flags.py          # red-flag scoring
│   ├── peers.py              # peer comparison
│   ├── simulator.py          # simulated filings
│   ├── pipeline.py           # chains the 4 tools
│   └── common/               # settings, database and stored results
├── scripts/                  # demo, fetching, simulation and validation
├── tests/                    # automated tests
├── data/                     # local databases (not in version control)
└── docs/
    ├── design.md             # design and decision log
    ├── validation.md         # validation results
    ├── data-check.md         # checks against official filings
    └── examples/             # sample reports
```

## License

Code is under [MIT](LICENSE). The filings database is not included; when fetching your own, follow the terms of FinMind and MOPS. See [`data/README.md`](data/README.md) (in Chinese).
