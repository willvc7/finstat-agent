"""MCP 工具：query_financials — 查詢一家公司的財報、財務比率，以及和自身近 8 季歷史的比較。

防呆：
- 公司代號格式不符 → invalid_input（同時阻擋 SQL injection 字串）
- 查無資料 → not_found；若是已改組的舊代號，提示改用新代號
- 最新一季核心科目缺值、或歷史基準不足 8 季 → needs_review，不說「一切正常」
- 本工具只陳列數字與統計偏離，不做紅旗判定（那是 detect_red_flags 的工作）
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..common.config import Settings
from ..common.db import connect
from ..common.results import make_result
from ..metrics import (
    BASELINE_METRICS,
    METRIC_LABELS,
    baseline,
    compute_metrics,
    load_items,
    load_prices,
    missing_core_items,
)
from ._shared import (
    check_stock_id,
    company_info,
    company_not_found,
    parse_as_of,
    period_not_found,
    sources_for,
)

TOOL = "query_financials"
MIN_QUARTERS, MAX_QUARTERS = 4, 20

# 報表上呈現的主要科目（單位：千元）
KEY_ITEMS: dict[str, str] = {
    "Revenue": "營業收入",
    "GrossProfit": "營業毛利",
    "OperatingIncome": "營業利益",
    "IncomeAfterTaxes": "本期淨利",
    "CashFlowsFromOperatingActivities": "營業活動淨現金流",
    "Inventories": "存貨",
    "AccountsReceivableNet": "應收帳款淨額",
    "OtherReceivable": "其他應收款",
    "OtherReceivablesDueFromRelatedParties": "其他應收款－關係人",
    "Prepayments": "預付款項",
    "OtherCurrentAssets": "其他流動資產",
    "CashAndCashEquivalents": "現金及約當現金",
    "TotalAssets": "資產總額",
}

PERCENT_METRICS = {
    "gross_margin",
    "revenue_yoy",
    "inventory_yoy",
    "receivables_yoy",
    "revenue_qoq",
    "accrual_ratio_ttm",
    "other_assets_ratio",
}
AMOUNT_METRICS = {"revenue", "net_income", "cfo", "fcf_ttm", "market_cap"}


def _round(value: Any, digits: int = 2) -> float | None:
    if value is None or pd.isna(value):
        return None
    return round(float(value), digits)


def _fmt_metric(metric: str, value: Any) -> float | None:
    """百分比指標轉成百分數；金額轉成千元。"""
    if value is None or pd.isna(value):
        return None
    if metric in PERCENT_METRICS:
        return round(float(value) * 100, 2)
    if metric in AMOUNT_METRICS:
        return round(float(value) / 1000, 0)
    return round(float(value), 2)


def _unit(metric: str) -> str:
    if metric in PERCENT_METRICS:
        return "%"
    if metric in AMOUNT_METRICS:
        return "千元"
    if metric.endswith("_pp"):
        return "百分點"
    if metric.startswith(("dio", "dso")):
        return "天"
    return "倍"


def query_financials(
    settings: Settings,
    stock_id: str,
    quarters: int = 8,
    as_of: str | None = None,
) -> dict[str, Any]:
    stock_id = (stock_id or "").strip()
    if (error := check_stock_id(settings, TOOL, stock_id)) is not None:
        return error
    if not MIN_QUARTERS <= int(quarters) <= MAX_QUARTERS:
        return make_result(
            TOOL, "invalid_input", f"quarters 需介於 {MIN_QUARTERS} 與 {MAX_QUARTERS} 之間（收到 {quarters}）。"
        )
    as_of_date, error = parse_as_of(TOOL, as_of)
    if error is not None:
        return error

    with connect(settings) as con:
        wide = load_items(con, stock_id)
        if wide.empty:
            return company_not_found(con, TOOL, stock_id)
        prices = load_prices(con, stock_id)
        company = company_info(con, settings, stock_id)
        last = wide.index.max() if as_of_date is None else pd.Timestamp(as_of_date)
        sources = sources_for(con, stock_id, "")

    at = last
    if at not in wide.index:
        return period_not_found(TOOL, stock_id, str(as_of), str(wide.index.min().date()), str(wide.index.max().date()))

    metrics = compute_metrics(wide, prices)
    window = [p for p in wide.index if p <= at][-int(quarters):]
    periods = [str(p.date()) for p in window]

    statements = {
        label: {str(p.date()): _round(wide.at[p, item] / 1000, 0) if item in wide.columns else None for p in window}
        for item, label in KEY_ITEMS.items()
        if item in wide.columns
    }
    ratio_table = {
        metric: {
            "label": METRIC_LABELS[metric],
            "unit": _unit(metric),
            "values": {str(p.date()): _fmt_metric(metric, metrics.at[p, metric]) for p in window},
        }
        for metric in METRIC_LABELS
    }

    baselines = [baseline(metrics[m], at) for m in BASELINE_METRICS]
    baseline_out = []
    for b in baselines:
        d = b.as_dict()
        for k in ("value", "mean", "std"):
            d[k] = _fmt_metric(b.metric, d[k])
        d["z"] = _round(d["z"])
        d["unit"] = _unit(b.metric)
        baseline_out.append(d)

    missing = missing_core_items(wide, at)
    insufficient = [METRIC_LABELS[b.metric] for b in baselines if not b.sufficient]
    warnings: list[str] = []
    if missing:
        warnings.append(f"{at.date()} 核心科目缺值：{', '.join(missing)}；相關比率無法計算，不可視為正常。")
    if insufficient:
        warnings.append(f"以下指標的歷史基準不足 8 季，無法判斷是否偏離自身歷史：{', '.join(insufficient)}。")
    if "lineage" in company:
        lin = company["lineage"]
        warnings.append(
            f"本公司於 {lin['effective_date']} 由 {lin['predecessor_id']} 改組而來，"
            f"{lin['effective_date']} 之前的數字取自 {lin['predecessor_id']}。"
        )
    if metrics["market_cap"].get(at) is None or pd.isna(metrics["market_cap"].get(at)):
        warnings.append(f"{at.date()} 缺少季末股價或已發行股數，無法計算市值（Altman Z-Score 需要）。")

    status = "needs_review" if (missing or insufficient) else "ok"
    name = company.get("stock_name") or stock_id
    outliers = [
        f"{METRIC_LABELS[b.metric]} z={b.z:+.1f}"
        for b in baselines
        if b.sufficient and b.z is not None and abs(b.z) >= 1.5
    ]
    summary = (
        f"{name}（{stock_id}）{periods[0]}～{periods[-1]} 共 {len(periods)} 季財報。"
        + (f"偏離自身近 8 季歷史 1.5σ 以上：{'；'.join(outliers)}。" if outliers else "主要指標未偏離自身近 8 季歷史 1.5σ 以上。")
    )
    if status == "needs_review":
        summary += " 部分資料不足，詳見 warnings。"
    agent_message = summary + " 本結果只陳列數字，是否構成紅旗請呼叫 detect_red_flags；數字只能引用本結果，不可自行推算或補值。"

    sources[0]["periods"] = f"{periods[0]}~{periods[-1]}"
    return make_result(
        TOOL,
        status,
        agent_message,
        data={
            "company": company,
            "as_of": str(at.date()),
            "periods": periods,
            "unit_note": "金額單位：新台幣千元；比率單位見各指標 unit",
            "statements": statements,
            "ratios": ratio_table,
            "baseline_comparison": baseline_out,
            "missing_core_items": missing,
            "baseline_insufficient": insufficient,
        },
        sources=sources,
        warnings=warnings,
        report_message=summary,
    )
