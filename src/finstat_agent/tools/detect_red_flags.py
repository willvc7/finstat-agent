"""MCP 工具：detect_red_flags — 依光電業 6 項指標計算紅旗分數、風險等級與建議查核程序。

防呆：
- 指標無法計算時不計分，也不算進可計算權重；可計算權重 ＜ 70 時不給風險等級（needs_review）
- 市值用到假設面額、或股數與股本不一致時 needs_review
- 同業比較只用在指標 1 的黃燈條件；「產業共同 vs 公司特有」的判讀交給 analyze_peers
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..common.config import Settings
from ..common.db import connect
from ..common.results import make_result
from ..red_flags import assess, load_company, load_peers
from ._shared import (
    check_stock_id,
    company_info,
    company_not_found,
    parse_as_of,
    period_not_found,
    sources_for,
)

TOOL = "detect_red_flags"


def _summary(name: str, stock_id: str, r: dict[str, Any]) -> str:
    reds = [f"{i['no']}. {i['name']}" for i in r["indicators"] if i["level"] == "red"]
    yellows = [f"{i['no']}. {i['name']}" for i in r["indicators"] if i["level"] == "yellow"]
    missing = [f"{i['no']}. {i['name']}" for i in r["indicators"] if i["level"] == "insufficient"]
    level = r["risk_level"]["label"] if r["risk_level"] else "不評等級（資料不足）"
    parts = [
        f"{name}（{stock_id}）{r['as_of']} 紅旗總分 {r['total_score']:g}／100"
        f"（可計算權重 {r['computable_weight']:g}），風險等級：{level}。"
    ]
    if r["risk_level"]:
        for key in ("adjusted_reason", "note"):
            if r["risk_level"].get(key):
                parts.append(r["risk_level"][key])
        parts.append(f"建議：{r['risk_level']['advice']}。")
    parts.append(f"紅燈：{'；'.join(reds)}。" if reds else "無紅燈。")
    if yellows:
        parts.append(f"黃燈：{'；'.join(yellows)}。")
    if missing:
        parts.append(f"資料不足未計分：{'；'.join(missing)}。")
    parts.append(r["disclaimer"])
    return "".join(parts)


def detect_red_flags(settings: Settings, stock_id: str, as_of: str | None = None) -> dict[str, Any]:
    stock_id = (stock_id or "").strip()
    if (error := check_stock_id(settings, TOOL, stock_id)) is not None:
        return error
    as_of_date, error = parse_as_of(TOOL, as_of)
    if error is not None:
        return error

    with connect(settings) as con:
        company = load_company(con, stock_id)
        if company is None:
            return company_not_found(con, TOOL, stock_id)
        at = company.wide.index.max() if as_of_date is None else pd.Timestamp(as_of_date)
        if at not in company.wide.index:
            idx = company.wide.index
            return period_not_found(TOOL, stock_id, str(as_of), str(idx.min().date()), str(idx.max().date()))
        group, peers = load_peers(con, stock_id, settings.peers.min_peer_count)
        info = company_info(con, settings, stock_id)
        sources = sources_for(con, stock_id, f"~{at.date()}")
        for sid in peers:
            sources.append({"type": "database", "table": "analysis_items", "key": sid, "purpose": f"同業 DIO（{group}）"})

    r = assess(company, at, settings, peers, group)
    warnings = list(r["needs_review"])
    if "lineage" in info:
        lin = info["lineage"]
        warnings.append(f"本公司於 {lin['effective_date']} 由 {lin['predecessor_id']} 改組而來，之前的數字取自 {lin['predecessor_id']}。")
    if r["computable_weight"] == 0:
        status = "insufficient_evidence"
    elif r["needs_review"]:
        status = "needs_review"
    else:
        status = "ok"

    summary = _summary(company.name, stock_id, r)
    agent_message = (
        summary
        + " 向使用者說明時：逐項引用 indicators 的條件與數值，查核程序引用 audit_focus；"
        "原因只能用「可能」描述；若要判斷是產業共同因素還是公司特有，請說明需要同業比較（analyze_peers）。"
    )
    return make_result(
        TOOL,
        status,
        agent_message,
        data={"company": info, "peer_group_used": group if peers else None, **r},
        sources=sources,
        warnings=warnings,
        report_message=summary,
    )
