"""MCP Server 進入點：以 MCP 工具（tools）提供給 Agent（Claude Desktop 等）。

數字由程式確定性計算、可測試，每次結果存檔並指派 result_id；流程與用語規範放在 instructions。

啟動：uv run finstat-agent-server（stdio）
提供：query_financials、detect_red_flags、analyze_peers、draft_report。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .common.config import Settings, load_settings
from .common.results import run_tool
from .tools import analyze_peers as _analyze_peers
from .tools import detect_red_flags as _detect_red_flags
from .tools import draft_report as _draft_report
from .tools import query_financials as _query_financials


@lru_cache(maxsize=1)
def settings() -> Settings:
    return load_settings()


def _instructions(s: Settings) -> str:
    groups = "；".join(f"{name}：{', '.join(members)}" for name, members in s.peers.groups.items())
    return f"""你是查核規劃的財報分析助理，協助內部稽核與會計師找出值得優先查核的科目。

標準流程（依使用者需求調整）：
1. detect_red_flags：依光電業 6 項指標計算紅旗分數、風險等級，列出建議查核程序
2. analyze_peers：同業比較，判斷亮燈指標是產業共同因素還是公司特有，並找出長期高於同業的科目
3. query_financials（選用）：查公司財報、財務比率，以及和自身近 8 季歷史的比較
4. draft_report：把前面各步驟回傳的 result_id 交給它，產生查核規劃備忘錄草稿
後續工具的 as_of 一律沿用 detect_red_flags 回傳的 as_of，確保是同一季。
只把可用的 result_id 交給 draft_report：status 為 not_found / invalid_input / error 的結果不要傳入。

規則：
- 數字只能來自工具回傳結果，禁止自行編造、推算或補值。
- status 為 not_found / invalid_input / insufficient_evidence / error 時，如實告知使用者，不要硬給結論。
- status 為 needs_review 時，明確告訴使用者哪些項目需要人工確認。
- 不論 status 為何（包含 ok），只要有 warnings 就要一併告知使用者。
- 紅旗分數代表查核優先順序，不代表舞弊或錯誤；不可說「這家公司作假帳」。
- 數字偏離歷史只代表「值得查」，不代表舞弊或錯誤；描述原因時使用「可能」並引用數據。
- 本系統用於查核規劃，不提供投資建議，不評論股價或買賣時機。
- 報告只是草稿，必須請使用者確認；本系統沒有寄送功能，不要宣稱已寄出。

可分析的同業群組：{groups}
"""


mcp = MCPServer("finstat-agent", instructions=_instructions(settings()), version="0.1.0")

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@mcp.tool(annotations=READ_ONLY)
def query_financials(
    stock_id: Annotated[str, Field(description="台灣上市櫃公司代號，4 位數字，例如 6176")],
    quarters: Annotated[int, Field(description="要列出的季數（4～20），預設 8", ge=4, le=20)] = 8,
    as_of: Annotated[
        str | None, Field(description="分析基準季末日 YYYY-MM-DD，例如 2026-09-30；省略時用最新一季")
    ] = None,
) -> dict[str, Any]:
    """查詢公司財報：主要科目（千元）、財務比率（DIO、DSO、毛利率、應計比率、其他應收與預付比重、自由現金流等），
    以及最新一季相對自身近 8 季歷史的偏離（z 值）。只陳列數字，不做紅旗判定。
    查無資料時回傳 not_found，請如實告知使用者，不可編造。"""
    return run_tool(settings(), "query_financials", _query_financials.query_financials,
                     stock_id=stock_id, quarters=quarters, as_of=as_of)


@mcp.tool(annotations=READ_ONLY)
def detect_red_flags(
    stock_id: Annotated[str, Field(description="台灣上市櫃公司代號，4 位數字，例如 6176")],
    as_of: Annotated[
        str | None, Field(description="分析基準季末日 YYYY-MM-DD，例如 2026-09-30；省略時用最新一季")
    ] = None,
) -> dict[str, Any]:
    """依光電業 6 項指標（存貨 25、應收 20、應計 20、其他應收與預付 15、毛利率背離 10、Beneish M／Altman Z 10）
    計算紅旗總分（0～100）、風險等級、各指標的條件與數值，以及建議查核程序。
    分數代表查核優先順序，不代表舞弊結論。資料不足的指標不計分，並回報可計算權重。"""
    return run_tool(settings(), "detect_red_flags", _detect_red_flags.detect_red_flags,
                     stock_id=stock_id, as_of=as_of)


@mcp.tool(annotations=READ_ONLY)
def analyze_peers(
    stock_id: Annotated[str, Field(description="台灣上市櫃公司代號，4 位數字，例如 2409")],
    as_of: Annotated[
        str | None, Field(description="分析基準季末日 YYYY-MM-DD；省略時用最新一季。請與 detect_red_flags 用同一季")
    ] = None,
) -> dict[str, Any]:
    """同業比較：對本公司亮燈的指標，用同一套規則檢查同業同一季是否也亮燈，判斷「產業共同因素」或「公司特有的異常」；
    並比較最近 8 季的 DIO、DSO、其他應收比重、毛利率是否長期高於同業。只加判讀標註，不改紅旗分數。
    同業群組（含本公司）不足 3 家時回傳 insufficient_evidence。"""
    return run_tool(settings(), "analyze_peers", _analyze_peers.analyze_peers, stock_id=stock_id, as_of=as_of)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
def draft_report(
    red_flags_result_id: Annotated[str, Field(description="detect_red_flags 回傳的 result_id（必填）")],
    peers_result_id: Annotated[str | None, Field(description="analyze_peers 回傳的 result_id")] = None,
    financials_result_id: Annotated[str | None, Field(description="query_financials 回傳的 result_id")] = None,
    analyst_notes: Annotated[
        str | None, Field(description="Agent 的補充說明；會標示為「未經驗證」，不可當作資料來源")
    ] = None,
) -> dict[str, Any]:
    """用前面各工具的 result_id 產生查核規劃備忘錄草稿（Markdown，存在 outputs/reports）。
    數字全部取自伺服器端存檔的結果；各結果必須是同一家公司、同一季，且狀態可用（not_found、invalid_input、error 不可傳入）。報告為草稿，不會自動寄出。"""
    return run_tool(settings(), "draft_report", _draft_report.draft_report,
                     red_flags_result_id=red_flags_result_id, peers_result_id=peers_result_id,
                     financials_result_id=financials_result_id, analyst_notes=analyst_notes)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    mcp.run()


if __name__ == "__main__":
    main()
