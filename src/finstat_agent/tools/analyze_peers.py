"""MCP 工具：analyze_peers — 同業比較：區分產業共同因素與公司特有的異常，並找出長期偏離同業的科目。

防呆：
- 同業群組（含本公司）少於 min_peer_count 家 → insufficient_evidence，明示「無法判斷是產業因素或公司特有」
- 同業缺本季財報時排除該公司並列在 warnings；排除後家數不足同樣回傳 insufficient_evidence
- 本工具不改紅旗分數，只加判讀標註（設計文件 5.6）
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..common.config import Settings
from ..common.db import connect
from ..common.results import make_result
from ..peers import analyze
from ._shared import check_stock_id, company_info, company_not_found, parse_as_of, period_not_found, sources_for

TOOL = "analyze_peers"
POSITION_ZH = {"high": "長期高於同業", "low": "長期低於同業", "consistent": "與同業一致", "insufficient": "比較期數不足"}


def analyze_peers(settings: Settings, stock_id: str, as_of: str | None = None) -> dict[str, Any]:
    stock_id = (stock_id or "").strip()
    if (error := check_stock_id(settings, TOOL, stock_id)) is not None:
        return error
    as_of_date, error = parse_as_of(TOOL, as_of)
    if error is not None:
        return error

    with connect(settings) as con:
        exists = con.execute("SELECT count(*) FROM analysis_items WHERE stock_id = ?", [stock_id]).fetchone()[0]
        if not exists:
            return company_not_found(con, TOOL, stock_id)
        info = company_info(con, settings, stock_id)
        at = None
        if as_of_date is not None:
            at = pd.Timestamp(as_of_date)
            periods = [r[0] for r in con.execute(
                "SELECT DISTINCT period_end FROM analysis_items WHERE stock_id = ? ORDER BY 1", [stock_id]).fetchall()]
            if as_of_date not in periods:
                return period_not_found(TOOL, stock_id, as_of, str(periods[0]), str(periods[-1]))
        r = analyze(con, stock_id, at, settings)
        sources = sources_for(con, stock_id, f"~{r['as_of']}")
        for sid in r.get("peers_used", []):
            sources.append({"type": "database", "table": "analysis_items", "key": sid, "purpose": f"同業（{r['group']}）"})

    name = info.get("stock_name") or stock_id
    if r["status"] == "no_group":
        return make_result(
            TOOL, "insufficient_evidence",
            f"{name}（{stock_id}）不屬於任何同業群組，無法做同業比較。請在 config/settings.yaml 的 peers.groups 設定群組。",
            data={"company": info, "as_of": r["as_of"]},
            report_message=f"{name}（{stock_id}）不屬於任何同業群組，無法做同業比較。",
        )
    names = r["names"]
    if r["status"] == "too_few":
        others = "、".join(f"{names.get(s, s)}（{s}）" for s in r["members"] if s != stock_id) or "無"
        msg = (f"{name}（{stock_id}）所屬的「{r['group']}」群組在 {r['as_of']} 可比較的公司（含本公司）"
               f"只有 {len(r['peers_used']) + 1} 家，未達 {settings.peers.min_peer_count} 家，"
               "無法判斷異常是產業因素或公司特有；紅旗分數只反映與自身歷史的比較。")
        return make_result(
            TOOL, "insufficient_evidence", msg + f"同組其他公司：{others}。請如實告知使用者，不要自行推論產業趨勢。",
            data={"company": info, **r}, sources=sources,
            warnings=[f"同業缺 {r['as_of']} 財報：{'、'.join(r['peers_missing_quarter'])}"] if r["peers_missing_quarter"] else [],
            report_message=msg,
        )

    flagged = [j for j in r["judgements"] if j["own_level"] in ("red", "yellow")]
    structural = [s for s in r["structural"] if s["position"] == "high"]
    parts = [f"{name}（{stock_id}）{r['as_of']} 與「{r['group']}」同業 "
             f"{'、'.join(f'{names[s]}（{s}）' for s in r['peers_used'])} 比較。"]
    if flagged:
        parts.append("亮燈指標的判讀：" + "；".join(
            f"指標 {j['no']} {j['name']} → {j['judgement_label']}（同業 {len(j['peers_flagged'])}／{len(j['peer_levels'])} 家也亮燈）"
            for j in flagged) + "。")
    else:
        parts.append("本公司沒有亮燈的指標。")
    if structural:
        parts.append("長期高於同業（列入人工確認）：" + "；".join(
            f"{s['label']}{POSITION_ZH[s['position']]}（{max(s['quarters_above'], s['quarters_below'])}／{s['quarters_compared']} 季）"
            for s in structural) + "。")
    if len(r["peers_used"]) < 3:
        parts.append(f"同業只有 {len(r['peers_used'])} 家，判讀容易受單一公司影響。")
    parts.append("同業比較只加判讀標註，不改變紅旗分數。")
    summary = "".join(parts)

    warnings = []
    if r["peers_missing_quarter"]:
        warnings.append(f"同業缺 {r['as_of']} 財報，已排除：{'、'.join(r['peers_missing_quarter'])}")
    if len(r["peers_used"]) < 3:
        warnings.append(f"同業樣本偏少（{len(r['peers_used'])} 家），產業共同或公司特有的判讀僅供參考。")
    status = "needs_review" if r["peers_missing_quarter"] or any(j["judgement"] == "undetermined" for j in flagged) else "ok"
    return make_result(
        TOOL, status,
        summary + " 向使用者說明時引用 judgements 與 structural 的數字；「產業共同因素」不代表沒有問題，只代表優先順序較低。",
        data={"company": info, **r},
        sources=sources,
        warnings=warnings,
        report_message=summary,
    )
