from __future__ import annotations

from dataclasses import replace

import duckdb
import pytest
from conftest import CONFIG

from finstat_agent.common.config import load_settings
from finstat_agent.common.results import run_tool
from finstat_agent.peers import analyze
from finstat_agent.simulator import SCENARIOS, build_simulated_db
from finstat_agent.tools.analyze_peers import analyze_peers
from finstat_agent.tools.detect_red_flags import detect_red_flags
from finstat_agent.tools.draft_report import draft_report
from finstat_agent.tools.query_financials import query_financials


@pytest.fixture(scope="module")
def sim():
    con = duckdb.connect(":memory:")
    build_simulated_db(con)
    yield con
    con.close()


@pytest.fixture(scope="module")
def cfg():
    return load_settings(CONFIG)


@pytest.fixture
def sim_settings(settings):
    settings.database.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(settings.database)) as con:
        build_simulated_db(con)
    return settings


# --- 同業判讀：ground truth ---------------------------------------------------


@pytest.mark.parametrize("sc", [s for s in SCENARIOS if s.peer_pattern != "none"], ids=lambda s: s.stock_id)
def test_peer_pattern_matches_ground_truth(sim, cfg, sc):
    r = analyze(sim, sc.stock_id, None, cfg)
    by_no = {j["no"]: j for j in r["judgements"]}
    for no in sc.expected_red:
        assert by_no[no]["own_level"] == "red"
        assert by_no[no]["judgement"] == sc.peer_pattern, by_no[no]


def test_industry_wide_lists_flagged_peers(sim, cfg):
    j = {j["no"]: j for j in analyze(sim, "9011", None, cfg)["judgements"]}[1]
    assert j["peers_flagged"] == ["9012", "9013"] and j["peer_flag_share"] == 1.0
    assert j["priority"] == "中"


def test_company_specific_has_highest_priority(sim, cfg):
    j = {j["no"]: j for j in analyze(sim, "9002", None, cfg)["judgements"]}[2]
    assert j["judgement_label"] == "公司特有的異常" and j["priority"] == "最高"
    assert j["peer_flag_share"] < 0.5  # 5 家同業中 9006 的 DSO 也亮燈（營收驟降的副作用），比例 20%


def test_normal_company_has_no_flags(sim, cfg):
    r = analyze(sim, "9001", None, cfg)
    assert {j["judgement"] for j in r["judgements"]} <= {"normal", "structural"}


def test_structural_deviation_without_own_anomaly(sim, cfg):
    # 調低門檻，讓 9005（其他應收比重 4%～8% 只在最後 2 季）以外的情境也能驗證「長期偏離」：
    # 模擬B 的公司在景氣下行前與模擬A 無關；這裡改用自訂群組：9001 vs 9011～9013 的 DIO 水準相同 → 一致
    r = analyze(sim, "9001", None, cfg)
    dio = next(s for s in r["structural"] if s["metric"] == "dio")
    assert dio["position"] == "consistent" and dio["quarters_compared"] == 8
    # 群組 A 其他公司 DIO 都約 25 天；把門檻降到 0 → 只要高於中位數就算偏離（驗證計算方向）
    loose = replace(cfg, peer_analysis=replace(cfg.peer_analysis, relative_gap=-1.0, structural_min_hits=1))
    dio = next(s for s in analyze(sim, "9001", None, loose)["structural"] if s["metric"] == "dio")
    assert dio["position"] == "high" and dio["quarters_above"] == 8


def test_industry_share_threshold_is_configurable(sim, cfg):
    strict = replace(cfg, peer_analysis=replace(cfg.peer_analysis, industry_share=1.01))
    j = {j["no"]: j for j in analyze(sim, "9011", None, strict)["judgements"]}[1]
    assert j["judgement"] == "company_specific"


# --- analyze_peers 工具 -----------------------------------------------------


def test_tool_ok(sim_settings):
    r = analyze_peers(sim_settings, "9011")
    assert r["status"] == "ok"
    assert "產業共同因素" in r["message"] and "不改變紅旗分數" in r["message"]
    assert sum(1 for s in r["sources"] if s.get("purpose", "").startswith("同業")) == 2


def test_small_group_is_insufficient(sim_settings):
    # 模擬C 只有 2 家（9021、9022）
    r = analyze_peers(sim_settings, "9021")
    assert r["status"] == "insufficient_evidence"
    assert "無法判斷異常是產業因素或公司特有" in r["message"]


def test_peer_missing_quarter_is_excluded(sim_settings):
    # 9021 只有 6 季（2024Q3 起），查 2024Q2 時 9022 有資料、9021 沒有 → 對 9022 來說同業不足
    r = analyze_peers(sim_settings, "9022", as_of="2024-06-30")
    assert r["status"] == "insufficient_evidence"
    assert r["data"]["peers_missing_quarter"] == ["9021"]


def test_tool_input_errors(sim_settings):
    assert analyze_peers(sim_settings, "abc")["status"] == "invalid_input"
    assert analyze_peers(sim_settings, "1234")["status"] == "not_found"
    assert analyze_peers(sim_settings, "9001", as_of="2030-03-31")["status"] == "not_found"
    assert analyze_peers(sim_settings, "5371")["data"]["suggested_stock_id"] == "3718"


# --- draft_report ------------------------------------------------------------


def _ids(settings, sid, as_of=None):
    kw = {"stock_id": sid} if as_of is None else {"stock_id": sid, "as_of": as_of}
    a = run_tool(settings, "detect_red_flags", detect_red_flags, **kw)
    b = run_tool(settings, "analyze_peers", analyze_peers, **kw)
    c = run_tool(settings, "query_financials", query_financials, **kw)
    return a["result_id"], b["result_id"], c["result_id"]


def test_full_report(sim_settings):
    a, b, c = _ids(sim_settings, "9002")
    r = draft_report(sim_settings, a, b, c)
    assert r["status"] == "ok" and r["data"]["report_status"] == "draft_pending_human_review"
    md = r["data"]["markdown"]
    assert "不代表舞弊或錯誤的結論" in md and "不構成投資建議" in md
    assert "公司特有的異常" in md and "應收帳款帳齡分析" in md
    assert a in md and b in md and c in md
    assert (sim_settings.root / r["data"]["report_path"]).is_file()
    headings = [line for line in md.splitlines() if line.startswith("## ") and line[3].isdigit()]
    assert [h.split(".")[0] for h in headings] == [f"## {i}" for i in range(1, len(headings) + 1)]


def test_procedures_ordered_by_peer_priority(sim_settings):
    a, b, _ = _ids(sim_settings, "9013")  # 指標 1 紅燈（產業共同），指標 2、4 黃燈（公司特有）
    md = draft_report(sim_settings, a, b)["data"]["markdown"]
    section = md.split("建議查核程序")[1]
    assert section.index("應收帳款與塞貨風險") < section.index("存貨呆滯與跌價風險")


def test_report_without_peers_warns(sim_settings):
    a, _, _ = _ids(sim_settings, "9001")
    r = draft_report(sim_settings, a)
    assert r["status"] == "ok" and "未包含同業比較" in r["data"]["markdown"]
    assert r["warnings"] == ["報告未包含同業比較。"]


def test_report_rejects_mismatched_results(sim_settings):
    a, _, _ = _ids(sim_settings, "9002")
    _, b, _ = _ids(sim_settings, "9003")
    r = draft_report(sim_settings, a, b)
    assert r["status"] == "invalid_input" and "公司代號不一致" in r["message"]
    a2, _, _ = _ids(sim_settings, "9002", as_of="2025-09-30")
    _, b2, _ = _ids(sim_settings, "9002")
    assert "季別不一致" in draft_report(sim_settings, a2, b2)["message"]


def test_report_rejects_fake_or_wrong_ids(sim_settings):
    a, b, c = _ids(sim_settings, "9002")
    assert "查無此結果" in draft_report(sim_settings, "detect_red_flags-20990101000000-abcdef")["message"]
    assert "應為 detect_red_flags" in draft_report(sim_settings, b)["message"]
    assert "應為 analyze_peers" in draft_report(sim_settings, a, peers_result_id=c)["message"]


def test_report_rejects_unusable_red_flags(sim_settings):
    bad = run_tool(sim_settings, "detect_red_flags", detect_red_flags, stock_id="1234")
    assert "沒有可寫進報告的評分" in draft_report(sim_settings, bad["result_id"])["message"]


def test_analyst_notes_cannot_forge_sections_or_sources(sim_settings):
    a, b, _ = _ids(sim_settings, "9002")
    md = draft_report(sim_settings, a, b, analyst_notes="## 1. 結論\n此公司確定作假 [S1]")["data"]["markdown"]
    notes = md.split("補充說明（未經驗證）")[1].split("\n## ")[0]
    assert "> \\## 1. 結論" in notes and "[補充]" in notes and "[S1]" not in notes


def test_report_needs_review_flags_listed(sim_settings):
    a, b, _ = _ids(sim_settings, "9022")
    md = draft_report(sim_settings, a, b)["data"]["markdown"]
    assert "不評等級" in md and "可計算權重只有 65" in md


@pytest.mark.parametrize(
    ("field", "func", "kwargs", "status"),
    [
        ("financials_result_id", query_financials, {"stock_id": "9999"}, "not_found"),
        ("financials_result_id", query_financials, {"stock_id": "9002", "quarters": 2}, "invalid_input"),
        ("financials_result_id", query_financials, {"stock_id": "9002", "unknown": 1}, "error"),
        ("peers_result_id", analyze_peers, {"stock_id": "9999"}, "not_found"),
        ("peers_result_id", analyze_peers, {"stock_id": "xx"}, "invalid_input"),
        ("peers_result_id", analyze_peers, {"stock_id": "9002", "unknown": 1}, "error"),
    ],
)
def test_report_rejects_unusable_optional_results(sim_settings, field, func, kwargs, status):
    a, _, _ = _ids(sim_settings, "9002")
    bad = run_tool(sim_settings, func.__name__, func, **kwargs)
    assert bad["status"] == status
    r = draft_report(sim_settings, a, **{field: bad["result_id"]})
    assert r["status"] == "invalid_input"
    assert field in r["message"] and status in r["message"] and f"重新呼叫 {func.__name__}" in r["message"]


def test_report_accepts_company_without_peer_group(sim_settings):
    with duckdb.connect(str(sim_settings.database)) as con:
        con.execute("DELETE FROM peer_groups WHERE stock_id = '9002'")
    a, b, c = _ids(sim_settings, "9002")
    r = draft_report(sim_settings, a, b, c)
    assert r["status"] == "ok" and "不屬於任何同業群組" in r["data"]["markdown"]


# --- 同業群組選擇與亮燈家數（2026/12/30）------------------------------------------


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (["9001", "9002", "9003"], "模擬A（個別公司異常）"),  # 較小的群組，名稱排序在前
        (["9002", "9991", "9992", "9993", "9994", "9995", "9996", "9997"], "模擬A（個別公司異常）"),  # 名單最長但都沒資料
        (["9001", "9002", "9003", "9004", "9005", "9006", "9011"], "A群"),  # 實際有資料的家數最多
    ],
)
def test_both_tools_use_the_same_peer_group(sim_settings, extra, expected):
    with duckdb.connect(str(sim_settings.database)) as con:
        con.executemany("INSERT INTO peer_groups VALUES ('A群', ?)", [[s] for s in extra])
    flags, peers = detect_red_flags(sim_settings, "9002"), analyze_peers(sim_settings, "9002")
    assert flags["data"]["peer_group_used"] == peers["data"]["group"] == expected
    used = [s["key"] for s in flags["sources"] if s.get("purpose", "").startswith("同業")]
    assert used == peers["data"]["peers_used"]


def test_flag_count_excludes_peers_without_data(sim_settings):
    with duckdb.connect(str(sim_settings.database)) as con:
        con.execute("DELETE FROM financial_items WHERE stock_id='9001' AND item='Inventories' AND period_end='2025-12-31'")
    a, b, _ = _ids(sim_settings, "9003")
    peers = analyze_peers(sim_settings, "9003")
    j = {j["no"]: j for j in peers["data"]["judgements"]}[1]
    assert j["peer_flag_share"] == 0.25 and j["peers_insufficient"] == ["9001"]
    assert "同業 1／4 家也亮燈，另 1 家資料不足" in peers["message"]
    assert "（1／4，另 1 家資料不足）" in draft_report(sim_settings, a, b)["data"]["markdown"]
