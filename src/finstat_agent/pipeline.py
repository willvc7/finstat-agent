"""標準流程：不經 LLM，依 MCP Server instructions 的順序串接 4 個工具。

用途：離線 Demo（scripts/run_demo.py）與端到端測試。Agent 在對話中走的也是同一個順序：
detect_red_flags → analyze_peers → query_financials → draft_report。
每一步都經過 run_tool，所以結果同樣會存檔、指派 result_id、寫進稽核日誌。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .common.config import Settings
from .common.results import run_tool
from .tools import analyze_peers, detect_red_flags, draft_report, query_financials

# draft_report 可以引用的狀態：結果有內容，但 needs_review / insufficient_evidence 會在報告中如實註明
USABLE = ("ok", "needs_review", "insufficient_evidence")


@dataclass
class PipelineRun:
    stock_id: str
    steps: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def report(self) -> dict[str, Any] | None:
        return next((r for name, r in self.steps if name == "draft_report"), None)

    @property
    def ok(self) -> bool:
        """報告是否成功產生。"""
        return self.report is not None and self.report["status"] == "ok"


def run_pipeline(settings: Settings, stock_id: str, as_of: str | None = None) -> PipelineRun:
    """跑完整流程；紅旗評分無法使用時停止，不硬產報告。"""
    run = PipelineRun(stock_id)

    flags = run_tool(settings, "detect_red_flags", detect_red_flags.detect_red_flags, stock_id=stock_id, as_of=as_of)
    run.steps.append(("detect_red_flags", flags))
    if flags["status"] not in ("ok", "needs_review"):
        return run
    # 後續步驟固定用紅旗評分實際採用的季別，確保報告引用的是同一季
    as_of = (flags.get("data") or {}).get("as_of") or as_of

    peers = run_tool(settings, "analyze_peers", analyze_peers.analyze_peers, stock_id=stock_id, as_of=as_of)
    run.steps.append(("analyze_peers", peers))
    fin = run_tool(settings, "query_financials", query_financials.query_financials,
                   stock_id=stock_id, quarters=8, as_of=as_of)
    run.steps.append(("query_financials", fin))

    report = run_tool(
        settings, "draft_report", draft_report.draft_report,
        red_flags_result_id=flags["result_id"],
        peers_result_id=peers["result_id"] if peers["status"] in USABLE else None,
        financials_result_id=fin["result_id"] if fin["status"] in USABLE else None,
    )
    run.steps.append(("draft_report", report))
    return run
