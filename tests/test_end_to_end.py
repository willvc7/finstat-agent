"""端到端：模擬資料 → 4 個工具依標準流程串接 → 報告草稿。

驗證 Agent 實際走的流程（finstat_agent.pipeline，與 scripts/run_demo.py 共用）：
報告能產生、每個引用的 result_id 都能在伺服器端存檔中找到、免責聲明與草稿狀態都在，
以及同業判讀的結論與 ground truth 一致。
"""

import json
import re

import duckdb
import pytest

from finstat_agent.common.results import ResultStore
from finstat_agent.pipeline import run_pipeline
from finstat_agent.simulator import build_simulated_db


@pytest.fixture
def sim_settings(settings):
    settings.database.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(settings.database)) as con:
        build_simulated_db(con)
    return settings


def _report_text(settings, run):
    return (settings.root / run.report["data"]["report_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("stock_id", "expected_judgement"),
    [("9002", "公司特有的異常"), ("9011", "產業共同因素")],
    ids=["company-specific", "industry-wide"],
)
def test_pipeline_produces_traceable_draft(sim_settings, stock_id, expected_judgement):
    run = run_pipeline(sim_settings, stock_id)

    assert [name for name, _ in run.steps] == ["detect_red_flags", "analyze_peers", "query_financials", "draft_report"]
    assert all(r["status"] == "ok" for _, r in run.steps), [(n, r["status"], r["message"]) for n, r in run.steps]
    assert run.ok

    md = _report_text(sim_settings, run)
    assert "草稿" in md and "待人員確認" in md
    assert "不代表舞弊或錯誤的結論" in md and "不構成投資建議" in md
    assert expected_judgement in md

    # 報告引用的每個 result_id 都必須是這次流程實際產生、且存在伺服器端的結果
    store = ResultStore(sim_settings.results_dir)
    produced = {r["result_id"] for name, r in run.steps if name != "draft_report"}
    cited = set(re.findall(r"`((?:detect_red_flags|analyze_peers|query_financials)-\d{14}-[0-9a-f]{6})`", md))
    assert cited == produced
    assert all(store.load(rid) is not None for rid in cited)


def test_report_never_makes_fraud_assertions(sim_settings):
    md = _report_text(sim_settings, run_pipeline(sim_settings, "9005"))
    # 「舞弊」只能出現在否定句的免責聲明中
    for line in md.splitlines():
        if "舞弊" in line:
            assert "不代表舞弊" in line, line
    for word in ("作假帳", "做假帳", "財報造假", "確定舞弊", "買進", "賣出"):
        assert word not in md


def test_small_peer_group_still_reports_and_says_so(sim_settings):
    """同業不足（模擬C 只有 2 家）：照樣出報告，但必須說明無法判斷產業或公司特有。"""
    run = run_pipeline(sim_settings, "9022", as_of="2025-09-30")
    statuses = dict((name, r["status"]) for name, r in run.steps)
    assert statuses["analyze_peers"] == "insufficient_evidence"
    assert run.ok
    assert "無法判斷" in _report_text(sim_settings, run)


def test_unknown_company_stops_before_report(sim_settings):
    run = run_pipeline(sim_settings, "1234")
    assert [name for name, _ in run.steps] == ["detect_red_flags"]
    assert run.steps[0][1]["status"] == "not_found"
    assert not run.ok and run.report is None


def test_every_step_is_audited(sim_settings):
    run = run_pipeline(sim_settings, "9002")
    log = sim_settings.logs_dir / "tool_calls.jsonl"
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [e["result_id"] for e in entries] == [r["result_id"] for _, r in run.steps]


@pytest.mark.parametrize("stock_id", ["9021", "9022"])
def test_report_carries_every_upstream_warning(sim_settings, stock_id):
    """9021 歷史不足、9022 缺存貨與股價：前面工具的警告都要出現在報告，草稿結果也要提醒。"""
    run = run_pipeline(sim_settings, stock_id)
    md = _report_text(sim_settings, run)
    upstream = [w for name, r in run.steps if name != "draft_report" for w in r["warnings"]]
    assert upstream and all(w in md for w in upstream)
    assert run.ok
    assert any("同業資料不足" in w for w in run.report["warnings"])
    assert any("資料限制" in w for w in run.report["warnings"])
