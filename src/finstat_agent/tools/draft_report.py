"""MCP 工具：draft_report — 查核規劃備忘錄草稿（Markdown）。

防呆（沿用 defect-agent 的設計）：
- 只接受前面工具的 result_id，報告內容由伺服器端存檔的原始結果產生；LLM 無法竄改數字，也無法引用不存在的結果。
- 檢查各結果的狀態可以引用，且為同一家公司、同一季；不符時拒絕產生。
- 每項內容標註來源 [S1]、[S2]…，文末列出 result_id 與原始資料。
- Agent 的補充說明獨立成段，標示「未經驗證」，並中和偽造的標題與來源標記。
- 只產生草稿（待人員確認）；本系統沒有寄送功能。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

from ..common.config import Settings
from ..common.results import ResultStore, make_result
from ..peers import peer_flag_text

TOOL = "draft_report"
HEADING = re.compile(r"^## \d+\. ")
EXPECTED_TOOL = {
    "red_flags_result_id": "detect_red_flags",
    "financials_result_id": "query_financials",
    "peers_result_id": "analyze_peers",
}
USABLE = ("ok", "needs_review")  # 有完整內容，可寫進報告
# 各欄位接受的狀態。同業不足（insufficient_evidence）也可引用：報告會註明無法判斷，但不納入判讀
ACCEPTED = {
    "red_flags_result_id": USABLE,
    "financials_result_id": USABLE,
    "peers_result_id": (*USABLE, "insufficient_evidence"),
}
PRIORITY_ORDER = {"最高": 0, "中": 1, "人工確認": 2, "例行": 3}


class _Sources:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def add(self, result: dict[str, Any]) -> str:
        tag = f"S{len(self.entries) + 1}"
        self.entries.append({"tag": tag, **result})
        return tag


def _sanitize_notes(text: str) -> str:
    lines = []
    for raw in text.strip().splitlines():
        line = re.sub(r"\[S\d+\]", "[補充]", raw)
        line = re.sub(r"^(#{1,6})\s*", lambda m: "\\" + m.group(1) + " ", line)
        lines.append(f"> {line}" if line.strip() else ">")
    return "\n".join(lines)


def _fmt_value(value: Any, unit: str) -> str:
    if value is None:
        return "—"
    if unit == "比率":
        return f"{value:.1%}"
    if unit == "倍數差":
        return f"{value:+.0%}"
    if unit == "元":
        return f"{value / 1e8:,.2f} 億元"
    if unit == "百分點":
        return f"{value:+.1f} 個百分點"
    if unit == "σ":
        return f"z ＝ {value:+.2f}"
    return f"{value:.2f}"


def _amount(v: Any) -> str:
    return "—" if v is None else f"{v / 1e8:,.1f} 億元"


def _company_line(company: dict[str, Any]) -> str:
    name = company.get("stock_name") or company["stock_id"]
    extra = "、".join(x for x in (company.get("market"), "／".join(company.get("peer_groups") or [])) if x)
    return f"{name}（{company['stock_id']}）" + (f"，{extra}" if extra else "")


def _red_flag_sections(r: dict[str, Any], tag: str, peer_map: dict[int, dict[str, Any]]) -> list[str]:
    d = r["data"]
    level = d["risk_level"]
    lines = [
        "## 2. 紅旗評分（與自身歷史比較）",
        "",
        f"- 總分：**{d['total_score']:g}／100**；可計算權重 {d['computable_weight']:g}／100 [{tag}]",
        f"- 風險等級：**{level['label']}** — {level['advice']} [{tag}]" if level else
        f"- 風險等級：不評等級（可計算權重不足 {d.get('computable_weight', 0):g}） [{tag}]",
    ]
    if level and level.get("adjusted_reason"):
        lines.append(f"- {level['adjusted_reason']} [{tag}]")
    if level and level.get("note"):
        lines.append(f"- {level['note']} [{tag}]")
    if d.get("score_is_lower_bound"):
        lines.append(f"- 注意：部分指標資料不足未計分，總分可能低估。 [{tag}]")
    lines += ["", "| # | 指標 | 權重 | 燈號 | 得分 | 同業判讀 |", "|---|---|---|---|---|---|"]
    for i in d["indicators"]:
        pj = peer_map.get(i["no"])
        peer_text = f"{pj['judgement_label']}（{pj['tag']}）" if pj else "—"
        pts = "—" if i["points"] is None else f"{i['points']:g}"
        lines.append(f"| {i['no']} | {i['name']} | {i['weight']:g} | {i['level_label']} | {pts} | {peer_text} |")
    lines += ["", "## 3. 亮燈指標明細", ""]
    flagged = [i for i in d["indicators"] if i["level"] in ("red", "yellow")]
    if not flagged:
        lines += [f"沒有指標亮燈。 [{tag}]", ""]
    for i in flagged:
        lines += [f"### 指標 {i['no']}：{i['name']}（{i['level_label']}）", "", f"判定規則：{i['logic']} [{tag}]", "",
                  "| 條件 | 數值 | 門檻 | 成立 |", "|---|---|---|---|"]
        for c in i["conditions"]:
            met = {True: "成立", False: "—", None: "資料不足"}[c["met"]]
            lines.append(f"| {c['condition']} | {_fmt_value(c['value'], c['unit'])} | {c['threshold']:g} | {met} |")
        lines.append("")
        lines += [f"- {a} [{tag}]" for a in i["annotations"]]
        lines.append("")
    models = d["models"]
    b, z = models["beneish"], models["altman"]
    m_text = f"—（{b['reason']}）" if b["m"] is None else f"{b['m']:.2f}"
    if b.get("components"):
        m_text += "；分項 " + ", ".join(f"{k} {v:.2f}" for k, v in b["components"].items())
    z_text = f"—（{z['reason']}）" if z["z"] is None else f"{z['z']:.2f}"
    if z.get("components"):
        z_text += "；分項 " + ", ".join(f"{k} {v:.3f}" for k, v in z["components"].items())
    if z.get("market_cap"):
        z_text += f"；市值 {_amount(z['market_cap'])}（{z.get('share_source')}）"
    lines += [
        "### 綜合量化模型",
        "",
        f"- Beneish M（5 變數版）：{m_text} [{tag}]",
        f"- Altman Z（1968 製造業版）：{z_text} [{tag}]",
        "",
    ]
    return lines


def _peer_section(r: dict[str, Any], tag: str) -> list[str]:
    lines = ["## 4. 同業比較判讀", ""]
    d = r["data"]
    if r["status"] not in USABLE:
        return lines + [f"> 注意：{r.get('report_message') or r['message']} [{tag}]", ""]
    names = d["names"]
    lines += [f"群組：{d['group']}；同業：{'、'.join(f'{names[s]}（{s}）' for s in d['peers_used'])} [{tag}]", "",
              "| # | 指標 | 本公司 | 同業亮燈 | 判讀 | 查核優先順序 |", "|---|---|---|---|---|---|"]
    for j in d["judgements"]:
        flagged = "、".join(names.get(s, s) for s in j["peers_flagged"]) or "無"
        lines.append(f"| {j['no']} | {j['name']} | {j['own_level_label']} | {flagged}（{peer_flag_text(j, compact=True)}） | "
                     f"{j['judgement_label']} | {j['priority']} |")
    lines += ["", "**水準層（最近 8 季與同業中位數比較）**", "", "| 比率 | 本季 | 同業中位數 | 位置 |", "|---|---|---|---|"]
    pos = {"high": "**長期高於同業**", "low": "長期低於同業", "consistent": "與同業一致", "insufficient": "期數不足"}
    for s in d["structural"]:
        cur = s.get("current") or {}
        pct = s["metric"] in ("other_assets_ratio", "gross_margin")
        f = (lambda v: "—" if v is None else f"{v:.1%}") if pct else (lambda v: "—" if v is None else f"{v:.1f} 天")
        lines.append(f"| {s['label']} | {f(cur.get('value'))} | {f(cur.get('peer_median'))} | "
                     f"{pos[s['position']]}（{max(s['quarters_above'], s['quarters_below'])}／{s['quarters_compared']} 季） |")
    lines += [""] + [f"- 注意：{w} [{tag}]" for w in r.get("warnings", [])] + [""]
    return lines


def _financials_section(r: dict[str, Any], tag: str) -> list[str]:
    d = r["data"]
    periods = d["periods"][-4:]
    keys = ["revenue", "gross_margin", "dio", "dso", "accrual_ratio_ttm", "other_assets_ratio", "fcf_ttm"]
    lines = ["## 6. 主要財務比率（近 4 季）", "", "| 指標 | 單位 | " + " | ".join(periods) + " |",
             "|---|---|" + "---|" * len(periods)]
    for k in keys:
        row = d["ratios"].get(k)
        if not row:
            continue
        fmt = "{:,.0f}" if row["unit"] == "千元" else "{:,.1f}"
        vals = ["—" if row["values"].get(p) is None else fmt.format(row["values"][p]) for p in periods]
        lines.append(f"| {row['label']} | {row['unit']} | " + " | ".join(vals) + " |")
    lines += ["", f"{d['unit_note']} [{tag}]", ""]
    return lines


def _check_consistency(results: dict[str, dict[str, Any]]) -> list[str]:
    problems = []
    ids = {k: r.get("data", {}).get("company", {}).get("stock_id") for k, r in results.items()}
    if len(set(ids.values())) > 1:
        problems.append("各結果的公司代號不一致：" + "、".join(f"{k}={v}" for k, v in ids.items()))
    dates = {k: r.get("data", {}).get("as_of") for k, r in results.items()}
    if len(set(dates.values())) > 1:
        problems.append("各結果的分析季別不一致：" + "、".join(f"{k}={v}" for k, v in dates.items()))
    return problems


def draft_report(
    settings: Settings,
    red_flags_result_id: str,
    peers_result_id: str | None = None,
    financials_result_id: str | None = None,
    analyst_notes: str | None = None,
) -> dict[str, Any]:
    requested = {k: v for k, v in (("red_flags_result_id", red_flags_result_id), ("peers_result_id", peers_result_id),
                                   ("financials_result_id", financials_result_id)) if v}
    if "red_flags_result_id" not in requested:
        return make_result(TOOL, "invalid_input", "必須提供 detect_red_flags 回傳的 result_id（red_flags_result_id）。")

    store = ResultStore(settings.results_dir)
    loaded: dict[str, dict[str, Any]] = {}
    problems = []
    for field, rid in requested.items():
        result = store.load(rid)
        if result is None:
            problems.append(f"{field}={rid}：查無此結果")
        elif result.get("tool") != EXPECTED_TOOL[field]:
            problems.append(f"{field}={rid}：此結果來自 {result.get('tool')}，應為 {EXPECTED_TOOL[field]}")
        elif result.get("status") not in ACCEPTED[field]:
            content = "評分" if field == "red_flags_result_id" else "內容"
            fix = f"請修正參數後重新呼叫 {EXPECTED_TOOL[field]}"
            if field != "red_flags_result_id":
                fix += "，或不提供此欄位"
            problems.append(f"{field}={rid} 的狀態為 {result.get('status')}，沒有可寫進報告的{content}，{fix}")
        else:
            loaded[field] = result
    if problems:
        return make_result(TOOL, "invalid_input",
                           "無法產生報告：" + "；".join(problems) + "。請使用前序工具實際回傳的 result_id，不可自行編造。",
                           data={"problems": problems})
    inconsistent = _check_consistency(loaded)
    if inconsistent:
        return make_result(TOOL, "invalid_input",
                           "無法產生報告：" + "；".join(inconsistent) + "。請對同一家公司、同一季重新執行各工具。",
                           data={"problems": inconsistent})

    sources = _Sources()
    rf = loaded["red_flags_result_id"]
    rf_tag = sources.add(rf)
    peers = loaded.get("peers_result_id")
    peers_tag = sources.add(peers) if peers else None
    fin = loaded.get("financials_result_id")
    fin_tag = sources.add(fin) if fin else None

    d = rf["data"]
    company = d["company"]
    peer_map: dict[int, dict[str, Any]] = {}
    if peers and peers["status"] in USABLE:
        peer_map = {j["no"]: {**j, "tag": peers_tag} for j in peers["data"]["judgements"]}

    now = datetime.now()
    report_id = f"RPT-{now:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
    report_path = settings.reports_dir / f"{report_id}.md"
    name = company.get("stock_name") or company["stock_id"]

    md = [
        f"# 查核規劃備忘錄（草稿）— {name}（{company['stock_id']}）{d['as_of']}",
        "",
        "> **狀態：草稿・待人員確認**　本備忘錄由 Agent 依公開財報自動彙整，用於查核規劃的分析性程序。"
        "分數代表查核優先順序，**不代表舞弊或錯誤的結論**，也**不構成投資建議**。本系統不會自動寄出。",
        "",
        "| 項目 | 內容 |",
        "|---|---|",
        f"| 報告編號 | {report_id} |",
        f"| 受查公司 | {_company_line(company)} |",
        f"| 分析基準季 | {d['as_of']} |",
        f"| 產生時間 | {now:%Y-%m-%d %H:%M:%S} |",
        f"| 產生者 | {settings.report.author_label} |",
        "",
        "## 1. 摘要",
        "",
        f"- {rf.get('report_message')} [{rf_tag}]",
    ]
    if peers:
        md.append(f"- {peers.get('report_message')} [{peers_tag}]")
    else:
        md.append("- 注意：本報告未包含同業比較，無法區分產業共同因素與公司特有的異常。")
    if "lineage" in company:
        lin = company["lineage"]
        md.append(f"- 本公司於 {lin['effective_date']} 由 {lin['predecessor_id']} 改組而來（{lin['note']}），之前的數字取自 {lin['predecessor_id']}。 [{rf_tag}]")
    md.append("")

    md += _red_flag_sections(rf, rf_tag, peer_map)
    if peers:
        md += _peer_section(peers, peers_tag)

    # 建議查核程序：依同業判讀排序（公司特有優先），同等級再依紅燈、權重
    focus = []
    for f in d["audit_focus"]:
        no = int(f["indicator"].split(".")[0])
        pj = peer_map.get(no)
        focus.append((PRIORITY_ORDER.get(pj["priority"], 2) if pj else 2, f, pj))
    focus.sort(key=lambda x: x[0])
    md += ["## 5. 建議查核程序", ""]
    if not focus:
        md += [f"沒有指標亮燈，執行例行查核程序。 [{rf_tag}]", ""]
    for _, f, pj in focus:
        extra = f"；同業判讀：{pj['judgement_label']}（優先順序：{pj['priority']}）[{pj['tag']}]" if pj else ""
        md += [f"### {f['indicator']}（{f['level']}）{extra}", ""] + [f"- [ ] {p} [{rf_tag}]" for p in f["procedures"]] + [""]
    structural = [s for s in (peers["data"].get("structural", []) if peers and peers["status"] in USABLE else [])
                  if s["position"] == "high"]
    if structural:
        md += ["**水準長期高於同業（自身歷史抓不到，列入人工確認）**", ""]
        md += [f"- [ ] {s['label']}：最近 {s['quarters_compared']} 季中有 {s['quarters_above']} 季高於同業中位數，"
               f"了解原因（產品組合、會計政策或科目分類差異） [{peers_tag}]" for s in structural] + [""]

    if fin:
        md += _financials_section(fin, fin_tag)

    liq = d["liquidity"]
    cover = liq.get("cash_to_short_debt")
    md += ["## 7. 現金流與償債（不計分）", "",
           f"- 自由現金流（近 4 季）：{_amount(liq.get('fcf_ttm'))} [{rf_tag}]",
           f"- 現金 ÷ 一年內到期借款：{'—（無一年內到期借款）' if cover is None else f'{cover:.2f} 倍'} [{rf_tag}]",
           ""]

    review = list(d.get("needs_review", [])) + list(rf.get("warnings", []))
    if peers:
        review += peers.get("warnings", [])
    if fin:
        review += fin.get("warnings", [])
    md += ["## 8. 需人工補充的資訊（公開財報無法回答）", ""]
    md += [f"- [ ] {m}" for m in d["manual_checks"]]
    md.append("")
    if review:
        md += ["**資料限制**", ""] + [f"- {w}" for w in dict.fromkeys(review)] + [""]

    if analyst_notes and analyst_notes.strip():
        md += ["## 9. Agent 補充說明（未經驗證）", "",
               "> 以下為 LLM 產生的文字，未經系統資料驗證，僅供參考；不可作為資料來源引用。", "",
               _sanitize_notes(analyst_notes), ""]

    md += [
        "## 資料來源",
        "",
        "| 標記 | 工具 | result_id | 產生時間 | 原始資料 |",
        "|---|---|---|---|---|",
    ]
    for e in sources.entries:
        origin = "；".join(", ".join(f"{k}={v}" for k, v in s.items()) for s in e.get("sources", [])) or "—"
        md.append(f"| {e['tag']} | {e['tool']} | `{e['result_id']}` | {e['created_at']} | {origin} |")
    md.append("")

    counter = 0
    for i, line in enumerate(md):
        if HEADING.match(line):
            counter += 1
            md[i] = HEADING.sub(f"## {counter}. ", line)
    content = "\n".join(md)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    report_path.write_text(content, encoding="utf-8")

    # status 維持 ok 代表「草稿已產生」；內容上的限制用 warnings 提醒 Agent 告知使用者
    warnings = []
    if not peers:
        warnings.append("報告未包含同業比較。")
    elif peers["status"] not in USABLE:
        warnings.append("同業資料不足，報告無法判斷異常是產業因素或公司特有。")
    if review:
        warnings.append("報告的「資料限制」列有需要人工確認的事項，請一併告知使用者。")
    return make_result(
        TOOL, "ok",
        f"已產生查核規劃備忘錄草稿 {settings.relpath(report_path)}（狀態：待人員確認）。請使用者審閱後再使用；本系統不會自動寄出。",
        data={"report_id": report_id, "report_path": settings.relpath(report_path),
              "report_status": "draft_pending_human_review", "stock_id": company["stock_id"], "as_of": d["as_of"],
              "markdown": content},
        sources=[{"tag": e["tag"], "result_id": e["result_id"], "tool": e["tool"]} for e in sources.entries],
        warnings=warnings,
        report_message=f"已產生 {name}（{company['stock_id']}）{d['as_of']} 查核規劃備忘錄草稿。",
    )
