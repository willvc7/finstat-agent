from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from finstat_agent.metrics import (
    DAYS_PER_QUARTER,
    _lag,
    _ttm,
    baseline,
    compute_metrics,
    missing_core_items,
)


def idx(*periods: str) -> pd.DatetimeIndex:
    return pd.to_datetime(list(periods))


Q9 = idx("2023-12-31", "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31",
         "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31")


def test_lag_skips_non_consecutive_quarters():
    # 2024Q3 缺季：位置上的「前 4 列」其實是 5 季前，不能當成去年同季
    s = pd.Series([1.0, 2.0, 4.0, 5.0, 6.0, 7.0],
                  index=idx("2024-03-31", "2024-06-30", "2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30"))
    lagged = _lag(s, 4)
    assert math.isnan(lagged["2025-06-30"])
    assert math.isnan(lagged["2025-09-30"])
    assert _lag(s, 1)["2025-03-31"] == 4.0
    assert math.isnan(_lag(s, 1)["2024-12-31"])  # 前一列是 2024Q2，中間缺 Q3


def test_lag_across_year_boundary():
    s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0], index=Q9[:5])
    assert _lag(s, 4)["2024-12-31"] == 1.0  # 2023Q4 → 2024Q4
    assert _lag(s, 1)["2024-03-31"] == 1.0  # 2023Q4 → 2024Q1


def test_ttm_requires_four_consecutive_quarters():
    s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0], index=Q9[:5])
    t = _ttm(s)
    assert math.isnan(t["2024-06-30"])
    assert t["2024-09-30"] == 10.0
    assert t["2024-12-31"] == 14.0

    gap = pd.Series([1.0, 2.0, 3.0, 4.0], index=idx("2024-03-31", "2024-06-30", "2024-12-31", "2025-03-31"))
    assert _ttm(gap).isna().all()

    with_nan = pd.Series([1.0, np.nan, 3.0, 4.0, 5.0], index=Q9[:5])
    assert math.isnan(_ttm(with_nan)["2024-09-30"])


def test_turnover_days_use_average_balances():
    wide = pd.DataFrame({
        "Revenue": [1000.0, 1200.0],
        "CostOfGoodsSold": [800.0, 900.0],
        "GrossProfit": [200.0, 300.0],
        "Inventories": [400.0, 500.0],
        "AccountsReceivableNet": [600.0, 700.0],
        "BillsReceivableNet": [np.nan, 100.0],  # 明細科目未列示視為 0
        "TotalAssets": [5000.0, 5200.0],
    }, index=idx("2025-06-30", "2025-09-30"))
    m = compute_metrics(wide)
    assert math.isnan(m.at[pd.Timestamp("2025-06-30"), "dio"])  # 沒有期初餘額
    assert m.at[pd.Timestamp("2025-09-30"), "dio"] == pytest.approx((400 + 500) / 2 / 900 * DAYS_PER_QUARTER)
    assert m.at[pd.Timestamp("2025-09-30"), "dso"] == pytest.approx((600 + 800) / 2 / 1200 * DAYS_PER_QUARTER)
    assert m.at[pd.Timestamp("2025-09-30"), "gross_margin"] == pytest.approx(0.25)
    assert m.at[pd.Timestamp("2025-09-30"), "revenue_qoq"] == pytest.approx(0.2)
    assert m.at[pd.Timestamp("2025-09-30"), "gross_margin_qoq_pp"] == pytest.approx(5.0)


def test_detail_items_zero_but_core_items_nan():
    wide = pd.DataFrame({
        "Revenue": [1000.0, np.nan],
        "CostOfGoodsSold": [800.0, 800.0],
        "Inventories": [400.0, 400.0],
        "OtherCurrentAssets": [50.0, 50.0],  # 其他應收款、預付款項沒有列示
        "TotalAssets": [1000.0, 1000.0],
    }, index=idx("2025-06-30", "2025-09-30"))
    m = compute_metrics(wide)
    assert m["other_assets_ratio"].tolist() == pytest.approx([0.05, 0.05])
    # 沒有應收帳款科目 → DSO 缺值（不是 0 天）
    assert m["dso"].isna().all()
    # 營收缺值 → 毛利率缺值，不會變成 0 或無限大
    assert math.isnan(m.at[pd.Timestamp("2025-09-30"), "gross_margin"])
    # 現金除以借款：沒有借款時不產生無限大
    assert m["cash_to_short_debt"].isna().all()


def test_yoy_gap_accrual_and_fcf():
    n = len(Q9)
    rev = np.array([100.0, 100, 100, 100, 100, 110, 110, 110, 120])  # 2024Q4 = 100、2025Q4 = 120
    wide = pd.DataFrame({
        "Revenue": rev,
        "Inventories": rev * 0.5,
        "AccountsReceivableNet": [50.0, 50, 50, 50, 50, 50, 50, 50, 90],
        "IncomeAfterTaxes": np.full(n, 10.0),
        "CashFlowsFromOperatingActivities": np.full(n, 6.0),
        "PropertyAndPlantAndEquipment": np.full(n, -2.0),
        "TotalAssets": np.full(n, 1000.0),
    }, index=Q9)
    m = compute_metrics(wide)
    last = Q9[-1]
    assert m.at[last, "revenue_yoy"] == pytest.approx(0.2)
    assert m.at[last, "receivables_yoy"] == pytest.approx(0.8)
    assert m.at[last, "receivables_gap_pp"] == pytest.approx(60.0)
    assert m.at[last, "inventory_gap_pp"] == pytest.approx(0.0)
    assert m.at[last, "accrual_ratio_ttm"] == pytest.approx((40 - 24) / 1000)
    assert m.at[last, "fcf_ttm"] == pytest.approx(24 - 8)
    assert m["accrual_ratio_ttm"].iloc[:3].isna().all()


def test_market_cap_from_prices():
    wide = pd.DataFrame({"Revenue": [1.0, 1.0]}, index=idx("2025-06-30", "2025-09-30"))
    prices = pd.DataFrame({"close": [50.0], "shares_issued": [1000.0]}, index=idx("2025-09-30"))
    m = compute_metrics(wide, prices)
    assert math.isnan(m.at[pd.Timestamp("2025-06-30"), "market_cap"])
    assert m.at[pd.Timestamp("2025-09-30"), "market_cap"] == 50000.0


def test_baseline_excludes_current_quarter():
    s = pd.Series([10.0, 12, 10, 12, 10, 12, 10, 12, 30], index=Q9, name="dio")
    b = baseline(s, Q9[-1])
    assert b.sufficient and b.n == 8
    assert b.mean == pytest.approx(11.0)
    assert b.std == pytest.approx(np.std([10, 12] * 4, ddof=1))
    assert b.z == pytest.approx((30 - 11) / b.std)
    assert b.value == 30.0


def test_baseline_insufficient_with_gap_or_short_history():
    s = pd.Series(np.arange(9, dtype=float), index=Q9, name="dio")
    assert not baseline(s.drop(Q9[3]), Q9[-1]).sufficient  # 中間缺一季
    assert not baseline(s.iloc[2:], Q9[-1]).sufficient  # 只有 6 季歷史
    with_nan = s.copy()
    with_nan.iloc[4] = np.nan
    b = baseline(with_nan, Q9[-1])
    assert not b.sufficient and b.n == 7 and b.z is None


def test_baseline_zero_std_has_no_z():
    s = pd.Series([5.0] * 9, index=Q9, name="dio")
    b = baseline(s, Q9[-1])
    assert b.sufficient and b.std == 0 and b.z is None


def test_missing_core_items():
    wide = pd.DataFrame({"Revenue": [1.0], "Inventories": [np.nan]}, index=idx("2025-09-30"))
    missing = missing_core_items(wide, pd.Timestamp("2025-09-30"))
    assert "Inventories" in missing and "TotalAssets" in missing and "Revenue" not in missing
    assert missing_core_items(wide, pd.Timestamp("2025-12-31"))  # 不存在的季別：全部缺


def test_load_items_keeps_items_that_only_resemble_per_suffix():
    import duckdb

    from finstat_agent.metrics import load_items

    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE analysis_items (stock_id VARCHAR, period_end DATE, statement VARCHAR, item VARCHAR, value DOUBLE)")
        con.execute("INSERT INTO analysis_items VALUES ('9001', '2025-12-31', 'BS', 'SomeXper', 1.0)")
        assert "SomeXper" in load_items(con, "9001").columns
