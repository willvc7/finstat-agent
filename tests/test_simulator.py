from __future__ import annotations

import operator

import duckdb
import pandas as pd
import pytest

from finstat_agent.metrics import baseline, compute_metrics, load_items, load_prices
from finstat_agent.simulator import SCENARIOS, build_simulated_db, simulate_company

OPS = {">": operator.gt, "<": operator.lt}
BY_ID = {sc.stock_id: sc for sc in SCENARIOS}


@pytest.fixture(scope="module")
def sim_con():
    con = duckdb.connect(":memory:")
    build_simulated_db(con)
    yield con
    con.close()


@pytest.mark.parametrize("sc", [sc for sc in SCENARIOS if sc.checks], ids=lambda sc: f"{sc.stock_id}-{sc.scenario}")
def test_planted_signals_are_detectable(sim_con, sc):
    wide = load_items(sim_con, sc.stock_id)
    m = compute_metrics(wide, load_prices(sim_con, sc.stock_id))
    for check in sc.checks:
        at = wide.index[-1 - check.quarters_back]
        value = baseline(m[check.metric], at).z if check.kind == "z" else m.at[at, check.metric]
        assert value is not None and not pd.isna(value), check.describe()
        assert OPS[check.op](value, check.threshold), f"{sc.stock_id} {check.describe()}，實際 {value}"


def test_simulation_is_deterministic():
    a, pa = simulate_company(BY_ID["9002"])
    b, pb = simulate_company(BY_ID["9002"])
    pd.testing.assert_frame_equal(a, b)
    pd.testing.assert_frame_equal(pa, pb)


def test_balance_sheet_balances(sim_con):
    rows = sim_con.execute("""
        SELECT stock_id, period_end,
               max(value) FILTER (item = 'TotalAssets') AS ta,
               max(value) FILTER (item = 'CurrentAssets') + max(value) FILTER (item = 'NoncurrentAssets') AS parts,
               max(value) FILTER (item = 'Liabilities') + max(value) FILTER (item = 'Equity') AS le
        FROM financial_items WHERE statement = 'BS' GROUP BY 1, 2
    """).fetchall()
    assert rows
    for sid, period, ta, parts, le in rows:
        assert abs(ta - parts) <= 2 and abs(ta - le) <= 2, (sid, period)


def test_cash_flow_ytd_matches_quarters(sim_con):
    df = sim_con.execute("""
        SELECT period_end, value, value_ytd FROM financial_items
        WHERE stock_id = '9001' AND item = 'CashFlowsFromOperatingActivities' ORDER BY 1
    """).df()
    df["year"] = pd.to_datetime(df["period_end"]).dt.year
    assert (df.groupby("year")["value"].cumsum() == df["value_ytd"]).all()


def test_groups_and_companies(sim_con):
    groups = dict(sim_con.execute(
        "SELECT group_name, list(stock_id ORDER BY stock_id) FROM peer_groups GROUP BY 1").fetchall())
    assert groups["模擬B（景氣下行）"] == ["9011", "9012", "9013"]
    assert len(groups["模擬A（個別公司異常）"]) == 6
    names = dict(sim_con.execute("SELECT stock_id, stock_name FROM companies").fetchall())
    assert all(name.startswith("模擬") for name in names.values())


def test_rebuild_replaces_previous_data(sim_con):
    before = sim_con.execute("SELECT count(*) FROM financial_items").fetchone()[0]
    build_simulated_db(sim_con)
    assert sim_con.execute("SELECT count(*) FROM financial_items").fetchone()[0] == before


def test_data_quality_scenarios(sim_con):
    short = load_items(sim_con, "9021")
    assert len(short) == 6
    missing = load_items(sim_con, "9022")
    assert pd.isna(missing.iloc[-1]["Inventories"])
    assert load_prices(sim_con, "9022").index.max() < missing.index.max()


def test_ground_truth_shape():
    truth = build_simulated_db(duckdb.connect(":memory:"))
    by_id = {t["stock_id"]: t for t in truth}
    assert by_id["9001"]["expected_red"] == () and by_id["9001"]["peer_pattern"] == "none"
    assert by_id["9011"]["peer_pattern"] == "industry_wide"
    assert all(t["as_of"] == "2025-12-31" for t in truth)
    assert all(isinstance(c, str) for t in truth for c in t["checks"])
