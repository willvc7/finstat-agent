"""同業比較：回答「這個變化是整個產業一起，還是只有這家？」以及「水準是否長期偏離同業？」。

設計文件 5.6 的兩層分工：分數只由 detect_red_flags 依自身歷史計算；本模組只加判讀標註，不改分數。

- 變化層：本公司亮燈（黃燈以上）的指標，用同一套規則對同業在同一季重算；
  同業中至少 industry_share 比例也亮燈 → 產業共同因素，否則 → 公司特有的異常。
- 水準層：最近 structural_window 季中，至少 structural_min_hits 季偏離同業中位數 → 結構性差異
  （自身歷史抓不到「長期就偏高、但一直很穩定」的情況）。
"""

from __future__ import annotations

from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .common.config import Settings
from .red_flags import CompanyData, assess, load_company

# 指標 → 水準層比較的財務比率（指標 3、6 沒有適合比較水準的單一比率）
# 只有「長期高於同業」才列為結構性差異：週轉天數、其他應收比重偏低不是查核風險；
# 毛利率偏低是競爭力問題，偏高才需要確認成本歸屬。偏低的方向仍列在 structural 供參考。
STRUCTURAL_METRICS: dict[str, dict[str, Any]] = {
    "dio": {"label": "存貨週轉天數 DIO", "indicator": 1, "mode": "relative", "unit": "天"},
    "dso": {"label": "應收帳款週轉天數 DSO", "indicator": 2, "mode": "relative", "unit": "天"},
    "other_assets_ratio": {"label": "其他應收款＋預付款項＋其他流動資產占總資產比重", "indicator": 4,
                           "mode": "relative", "unit": "%"},
    # 毛利率水準和指標 5（毛利率與營收「背離」）不是同一件事，獨立列出、不對應指標
    "gross_margin": {"label": "毛利率", "indicator": None, "mode": "pp", "unit": "%"},
}

JUDGEMENTS = {  # 設計文件 5.6 判讀表
    "company_specific": ("公司特有的異常", "最高", "自身歷史異常，同業沒有一起變化"),
    "industry_wide": ("產業共同因素", "中", "自身歷史異常，同業也一起變化；請確認是否符合產業趨勢"),
    "structural": ("結構性差異", "中", "自身歷史正常，但水準長期偏離同業；列入人工確認"),
    "normal": ("正常", "例行", "自身歷史正常，水準與同業一致"),
    "undetermined": ("無法判斷", "人工確認", "同業在本季資料不足，無法區分產業或公司因素"),
}


def group_members(con: duckdb.DuckDBPyConnection, stock_id: str) -> list[tuple[str, list[str]]]:
    return [(g, list(m)) for g, m in con.execute(
        "SELECT g.group_name, list(g.stock_id ORDER BY g.stock_id) FROM peer_groups g "
        "WHERE g.group_name IN (SELECT group_name FROM peer_groups WHERE stock_id = ?) GROUP BY 1 ORDER BY 1",
        [stock_id],
    ).fetchall()]


def _num(v: Any) -> float | None:
    if v is None:
        return None
    v = float(v)
    return None if np.isnan(v) or np.isinf(v) else v


def _assess_all(data: dict[str, CompanyData], at: pd.Timestamp, settings: Settings, group: str) -> dict[str, dict]:
    """群組內每家公司在 at 這一季的紅旗結果（每家的同業＝群組其他公司）。"""
    out = {}
    for sid, c in data.items():
        if at not in c.wide.index:
            continue
        others = {k: v for k, v in data.items() if k != sid}
        out[sid] = assess(c, at, settings, others, group)
    return out


def structural(company: CompanyData, peers: dict[str, CompanyData], at: pd.Timestamp,
               settings: Settings) -> list[dict[str, Any]]:
    pa = settings.peer_analysis
    rf = settings.red_flags
    rows = []
    for metric, spec in STRUCTURAL_METRICS.items():
        col = metric if metric not in ("dio", "dso") or rf.turnover_basis == "average" else f"{metric}_end"
        periods = [p for p in company.metrics.index if p <= at][-pa.structural_window:]
        high = low = compared = 0
        history = []
        for p in periods:
            own = _num(company.metrics[col].get(p))
            vals = [v for d in peers.values() if (v := _num(d.metrics[col].get(p))) is not None]
            if own is None or not vals:
                continue
            median = float(np.median(vals))
            compared += 1
            if spec["mode"] == "relative":
                gap = own / median - 1 if median > 0 else None
                is_high = gap is not None and gap > pa.relative_gap
                is_low = gap is not None and gap < -pa.relative_gap
            else:
                gap = (own - median) * 100
                is_high, is_low = gap > pa.margin_gap_pp, gap < -pa.margin_gap_pp
            high += is_high
            low += is_low
            history.append({"period": str(p.date()), "value": own, "peer_median": median, "gap": gap})
        if high >= pa.structural_min_hits:
            position = "high"
        elif low >= pa.structural_min_hits:
            position = "low"
        elif compared < pa.structural_min_hits:
            position = "insufficient"
        else:
            position = "consistent"
        current = history[-1] if history and history[-1]["period"] == str(at.date()) else None
        rows.append({
            "metric": metric,
            "label": spec["label"],
            "indicator": spec["indicator"],
            "mode": "相對差距（倍數）" if spec["mode"] == "relative" else "差距（百分點）",
            "quarters_compared": compared,
            "quarters_above": high,
            "quarters_below": low,
            "position": position,
            "current": current,
        })
    return rows


def analyze(
    con: duckdb.DuckDBPyConnection, stock_id: str, at: pd.Timestamp | None, settings: Settings
) -> dict[str, Any]:
    """回傳同業比較結果；呼叫端負責輸入檢查與公司存在檢查。"""
    company = load_company(con, stock_id)
    at = company.wide.index.max() if at is None else at
    groups = group_members(con, stock_id)
    if not groups:
        return {"status": "no_group", "as_of": str(at.date())}
    # 優先使用家數足夠的群組
    group, members = max(groups, key=lambda g: len(g[1]))
    data = {sid: d for sid in members if (d := load_company(con, sid)) is not None}
    data[stock_id] = company
    peers_all = [sid for sid in members if sid != stock_id]
    peers = {sid: data[sid] for sid in peers_all if sid in data and at in data[sid].wide.index}
    missing_peers = [sid for sid in peers_all if sid not in peers]
    base = {
        "as_of": str(at.date()),
        "group": group,
        "members": members,
        "peers_used": sorted(peers),
        "peers_missing_quarter": missing_peers,
        "names": {sid: d.name for sid, d in data.items()},
    }
    if len(peers) + 1 < settings.peers.min_peer_count:
        return {**base, "status": "too_few"}

    results = _assess_all({stock_id: company, **peers}, at, settings, group)
    own = results[stock_id]
    pa = settings.peer_analysis
    struct = structural(company, peers, at, settings)
    struct_by_ind = {s["indicator"]: s for s in struct if s["indicator"] is not None}

    rows = []
    for ind in own["indicators"]:
        no, level = ind["no"], ind["level"]
        peer_levels = {sid: next(i["level"] for i in r["indicators"] if i["no"] == no)
                       for sid, r in results.items() if sid != stock_id}
        known = {sid: lv for sid, lv in peer_levels.items() if lv != "insufficient"}
        flagged = sorted(sid for sid, lv in known.items() if lv in ("red", "yellow"))
        share = len(flagged) / len(known) if known else None
        s = struct_by_ind.get(no)
        if level in ("red", "yellow"):
            if share is None:
                key = "undetermined"
            else:
                key = "industry_wide" if share >= pa.industry_share else "company_specific"
        elif s and s["position"] == "high":
            key = "structural"
        elif level == "insufficient":
            key = "undetermined"
        else:
            key = "normal"
        label, priority, meaning = JUDGEMENTS[key]
        rows.append({
            "no": no,
            "name": ind["name"],
            "own_level": level,
            "own_level_label": ind["level_label"],
            "peer_levels": peer_levels,
            "peers_flagged": flagged,
            "peer_flag_share": share,
            "structural_position": s["position"] if s else None,
            "judgement": key,
            "judgement_label": label,
            "priority": priority,
            "meaning": meaning,
        })
    return {
        **base,
        "status": "ok",
        "judgements": rows,
        "structural": struct,
        "peer_scores": {sid: {"total_score": r["total_score"],
                              "risk_level": r["risk_level"]["label"] if r["risk_level"] else None}
                        for sid, r in results.items()},
    }
