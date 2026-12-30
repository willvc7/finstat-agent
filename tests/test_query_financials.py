from __future__ import annotations

import asyncio

import duckdb
import pytest

from finstat_agent.common.results import run_tool
from finstat_agent.simulator import build_simulated_db
from finstat_agent.tools.query_financials import query_financials


@pytest.fixture
def sim_settings(settings):
    settings.database.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(settings.database)) as con:
        build_simulated_db(con)
    return settings


def test_ok_for_normal_company(sim_settings):
    r = query_financials(sim_settings, "9001")
    assert r["status"] == "ok"
    d = r["data"]
    assert d["as_of"] == "2025-12-31" and len(d["periods"]) == 8
    assert d["company"]["stock_name"] == "模擬正常"
    assert d["company"]["peer_groups"] == ["模擬A（個別公司異常）"]
    assert set(d["statements"]["營業收入"]) == set(d["periods"])
    assert d["ratios"]["dio"]["unit"] == "天" and d["ratios"]["gross_margin"]["unit"] == "%"
    assert all(b["sufficient"] for b in d["baseline_comparison"])
    assert "未偏離" in r["message"] and "detect_red_flags" in r["message"]
    assert r["sources"][0]["source_stock_ids"] == ["9001"]


def test_units_are_thousands_and_percent(sim_settings):
    r = query_financials(sim_settings, "9001")
    rev = r["data"]["statements"]["營業收入"]["2025-12-31"]
    assert 9e6 < rev < 2e7  # 模擬營收約 100 億元 → 約 1,000 萬千元
    gm = r["data"]["ratios"]["gross_margin"]["values"]["2025-12-31"]
    assert 18 < gm < 22


def test_outlier_is_reported_in_summary(sim_settings):
    r = query_financials(sim_settings, "9002")
    assert r["status"] == "ok"
    assert "應收帳款週轉天數" in r["message"] and "1.5σ 以上" in r["message"]
    dso = next(b for b in r["data"]["baseline_comparison"] if b["metric"] == "dso")
    assert dso["z"] > 2.5


@pytest.mark.parametrize("bad", ["61 76", "6176; DROP TABLE companies", "", "61760", "abcd"])
def test_invalid_stock_id(sim_settings, bad):
    r = query_financials(sim_settings, bad)
    assert r["status"] == "invalid_input"


@pytest.mark.parametrize("kwargs", [{"quarters": 3}, {"quarters": 21}, {"as_of": "2025/12/31"}])
def test_invalid_parameters(sim_settings, kwargs):
    assert query_financials(sim_settings, "9001", **kwargs)["status"] == "invalid_input"


def test_unknown_company_lists_available(sim_settings):
    r = query_financials(sim_settings, "1234")
    assert r["status"] == "not_found"
    assert "9001" in r["data"]["available_stock_ids"]
    assert "不可編造" in r["message"]


def test_predecessor_code_points_to_successor(sim_settings):
    r = query_financials(sim_settings, "5371")
    assert r["status"] == "not_found"
    assert r["data"]["suggested_stock_id"] == "3718"


def test_as_of_selects_earlier_quarter(sim_settings):
    r = query_financials(sim_settings, "9002", quarters=4, as_of="2025-06-30")
    assert r["data"]["periods"][-1] == "2025-06-30" and len(r["data"]["periods"]) == 4
    # 塞貨從 2025Q3 開始，2025Q2 還正常
    assert r["status"] == "ok" and "未偏離" in r["message"]


def test_as_of_not_available(sim_settings):
    r = query_financials(sim_settings, "9001", as_of="2026-03-31")
    assert r["status"] == "not_found"
    assert r["data"]["last_period"] == "2025-12-31"


def test_short_history_needs_review(sim_settings):
    r = query_financials(sim_settings, "9021")
    assert r["status"] == "needs_review"
    assert len(r["data"]["baseline_insufficient"]) == 4
    assert any("不足 8 季" in w for w in r["warnings"])


def test_missing_core_item_needs_review(sim_settings):
    r = query_financials(sim_settings, "9022")
    assert r["status"] == "needs_review"
    assert r["data"]["missing_core_items"] == ["Inventories"]
    assert any("不可視為正常" in w for w in r["warnings"])
    assert any("市值" in w for w in r["warnings"])
    assert r["data"]["ratios"]["dio"]["values"]["2025-12-31"] is None


def test_database_missing_returns_error(settings):
    r = run_tool(settings, "query_financials", query_financials, stock_id="9001")
    assert r["status"] == "error"
    assert "fetch_data.py" in r["message"]
    assert r["result_id"]


def test_server_registers_tool():
    from finstat_agent.server import mcp

    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == "query_financials")
    assert tool.description and set(tool.input_schema["properties"]) == {"stock_id", "quarters", "as_of"}
    assert "禁止自行編造" in mcp.instructions and "不提供投資建議" in mcp.instructions
    assert "6176" in mcp.instructions


@pytest.mark.parametrize("quarters", ["abc", "8", 4.9, True, None])
def test_non_integer_quarters_is_invalid_input(sim_settings, quarters):
    assert query_financials(sim_settings, "9001", quarters=quarters)["status"] == "invalid_input"
