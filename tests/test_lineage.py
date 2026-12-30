"""公司代號沿革：中光電（5371）於 2026-09-03 以 1:1 股份轉換改組為中光電投控（3718）。

測試數字取自實際情況的簡化版本：3718 第一份財報（2026Q3）的營收 297.44 億是前三季累計，
5371 的 2026Q1、Q2 單季營收分別為 93.6 億、100.3 億，所以 Q3 單季應為 103.54 億。
"""

import math
from datetime import date, datetime

import duckdb
import pytest
from conftest import FakeFinMind, item

from finstat_agent.common.config import Lineage
from finstat_agent.data_source import FinMindClient, decumulate_ytd, fetch_all, statement_frame, stitch_items

EFFECTIVE = date(2026, 9, 3)
LINK = Lineage("3718", "5371", "2026-09-03", "中光電改組為投控")
BASE = "https://example.test/api/v4/data"


def _pred():
    is_ = statement_frame(
        [
            item("5371", "2026-03-31", "Revenue", 93.6),
            item("5371", "2026-06-30", "Revenue", 100.3),
            item("5371", "2026-03-31", "EPS", 1.0),
            item("5371", "2026-06-30", "EPS", 1.1),
        ],
        "IS",
    )
    bs = statement_frame(
        [
            item("5371", "2025-12-31", "TotalAssets", 589.6),
            item("5371", "2026-06-30", "TotalAssets", 622.5),
        ],
        "BS",
    )
    cf = decumulate_ytd(
        statement_frame(
            [
                item("5371", "2026-03-31", "CashFlowsFromOperatingActivities", 25.6),
                item("5371", "2026-06-30", "CashFlowsFromOperatingActivities", 24.1),
            ],
            "CF",
        )
    )
    return _concat(is_, bs, cf)


def _succ():
    is_ = statement_frame(
        [item("3718", "2026-09-30", "Revenue", 297.44), item("3718", "2026-09-30", "EPS", 0.0)], "IS"
    )
    bs = statement_frame(
        [
            item("3718", "2025-12-31", "TotalAssets", 589.6),  # 比較期數字
            item("3718", "2026-09-30", "TotalAssets", 658.4),
        ],
        "BS",
    )
    cf = decumulate_ytd(
        statement_frame([item("3718", "2026-09-30", "CashFlowsFromOperatingActivities", 17.87)], "CF")
    )
    return _concat(is_, bs, cf)


def _concat(*frames):
    import pandas as pd

    out = pd.concat(frames, ignore_index=True)
    if "value_ytd" not in out:
        out["value_ytd"] = float("nan")
    return out


def _get(df, statement, item_name, pe):
    row = df[(df["statement"] == statement) & (df["item"] == item_name) & (df["period_end"] == pe)]
    assert len(row) == 1, row
    return row.iloc[0]


def test_first_successor_report_is_converted_from_ytd_to_quarter():
    out, issues = stitch_items(_pred(), _succ(), "3718", "5371", EFFECTIVE)
    q3 = _get(out, "IS", "Revenue", date(2026, 9, 30))
    assert q3["value"] == pytest.approx(297.44 - 93.6 - 100.3)
    assert q3["source_stock_id"] == "3718"
    assert any("年度累計" in i and "拆出單季" in i for i in issues)


def test_eps_cannot_be_decumulated():
    out, _ = stitch_items(_pred(), _succ(), "3718", "5371", EFFECTIVE)
    assert math.isnan(_get(out, "IS", "EPS", date(2026, 9, 30))["value"])
    assert _get(out, "IS", "EPS", date(2026, 6, 30))["value"] == 1.1  # 舊代號的歷史不受影響


def test_history_comes_from_predecessor_and_is_relabelled():
    out, _ = stitch_items(_pred(), _succ(), "3718", "5371", EFFECTIVE)
    assert set(out["stock_id"]) == {"3718"}
    q1 = _get(out, "IS", "Revenue", date(2026, 3, 31))
    assert q1["value"] == 93.6 and q1["source_stock_id"] == "5371"


def test_overlapping_comparative_period_uses_predecessor_before_effective_date():
    out, _ = stitch_items(_pred(), _succ(), "3718", "5371", EFFECTIVE)
    ta = _get(out, "BS", "TotalAssets", date(2025, 12, 31))
    assert ta["source_stock_id"] == "5371"
    assert _get(out, "BS", "TotalAssets", date(2026, 9, 30))["source_stock_id"] == "3718"


def test_cash_flow_is_decumulated_across_codes():
    out, _ = stitch_items(_pred(), _succ(), "3718", "5371", EFFECTIVE)
    q3 = _get(out, "CF", "CashFlowsFromOperatingActivities", date(2026, 9, 30))
    assert q3["value_ytd"] == 17.87
    assert q3["value"] == pytest.approx(17.87 - 24.1)  # 單獨看 3718 時無法拆，接上 5371 後可以
    q2 = _get(out, "CF", "CashFlowsFromOperatingActivities", date(2026, 6, 30))
    assert q2["value"] == pytest.approx(24.1 - 25.6)


def test_incomplete_predecessor_quarters_give_null_and_issue():
    pred = _pred()
    pred = pred[~((pred["statement"] == "IS") & (pred["period_end"] == date(2026, 3, 31)))]
    out, issues = stitch_items(pred, _succ(), "3718", "5371", EFFECTIVE)
    assert math.isnan(_get(out, "IS", "Revenue", date(2026, 9, 30))["value"])
    assert any("不完整" in i for i in issues)


def test_successor_starting_in_q1_needs_no_conversion():
    succ = statement_frame([item("3718", "2027-03-31", "Revenue", 95.0)], "IS")
    succ["value_ytd"] = float("nan")
    out, issues = stitch_items(_pred(), succ, "3718", "5371", date(2027, 1, 2))
    assert _get(out, "IS", "Revenue", date(2027, 3, 31))["value"] == 95.0
    assert issues == []


# ---------------------------------------------------------------------------
# 端到端：抓取 → analysis_items / analysis_prices 檢視表
# ---------------------------------------------------------------------------


def _responses():
    return {
        ("TaiwanStockInfo", None): [
            {"stock_id": "3718", "stock_name": "中光電投控", "type": "tpex", "industry_category": "光電業", "date": "2026-12-08"},
            {"stock_id": "5371", "stock_name": "中光電", "type": "tpex", "industry_category": "光電業", "date": "2026-08-26"},
        ],
        ("TaiwanStockFinancialStatements", "5371"): [
            item("5371", "2026-03-31", "Revenue", 93.6),
            item("5371", "2026-06-30", "Revenue", 100.3),
        ],
        ("TaiwanStockFinancialStatements", "3718"): [item("3718", "2026-09-30", "Revenue", 297.44)],
        ("TaiwanStockBalanceSheet", "5371"): [item("5371", "2026-06-30", "TotalAssets", 622.5)],
        ("TaiwanStockBalanceSheet", "3718"): [item("3718", "2026-09-30", "TotalAssets", 658.4)],
        ("TaiwanStockPrice", "5371"): [{"date": "2026-06-30", "stock_id": "5371", "close": 80.0}],
        ("TaiwanStockPrice", "3718"): [{"date": "2026-09-30", "stock_id": "3718", "close": 70.0}],
    }


def test_fetch_all_builds_lineage_and_views(tmp_path):
    fake = FakeFinMind(_responses())
    with duckdb.connect(str(tmp_path / "t.duckdb")) as con:
        summaries, errors = fetch_all(
            con,
            FinMindClient(BASE, fetch=fake, min_interval=0),
            ["3718"],  # 只指定新代號，舊代號應自動一併抓取
            "2026-01-01",
            {"背光模組": ["6176", "3718"]},
            fetched_at=datetime(2026, 12, 8),
            lineage=[LINK],
        )
        assert errors == []
        assert {s.stock_id for s in summaries} == {"3718", "5371"}
        s3718 = next(s for s in summaries if s.stock_id == "3718")
        assert any("接續舊代號 5371" in i for i in s3718.issues)

        revenue = con.execute(
            "SELECT period_end, value, source_stock_id FROM analysis_items "
            "WHERE stock_id='3718' AND item='Revenue' ORDER BY period_end"
        ).fetchall()
        assert [(str(r[0]), r[2]) for r in revenue] == [
            ("2026-03-31", "5371"),
            ("2026-06-30", "5371"),
            ("2026-09-30", "3718"),
        ]
        assert revenue[-1][1] == pytest.approx(103.54)

        # 原始資料仍按各自代號保存，未被改動
        raw = con.execute("SELECT value FROM financial_items WHERE stock_id='3718' AND item='Revenue'").fetchone()
        assert raw[0] == 297.44

        prices = con.execute(
            "SELECT period_end, close, source_stock_id FROM analysis_prices WHERE stock_id='3718' ORDER BY period_end"
        ).fetchall()
        assert [(str(p[0]), p[1], p[2]) for p in prices] == [("2026-06-30", 80.0, "5371"), ("2026-09-30", 70.0, "3718")]


def test_refetch_without_lineage_clears_stale_lineage_items(tmp_path):
    fake = FakeFinMind(_responses())
    client = FinMindClient(BASE, fetch=fake, min_interval=0)
    with duckdb.connect(str(tmp_path / "t.duckdb")) as con:
        fetch_all(con, client, ["3718"], "2026-01-01", {}, lineage=[LINK])
        fetch_all(con, client, ["3718"], "2026-01-01", {}, lineage=[])
        assert con.execute("SELECT count(*) FROM lineage_items").fetchone()[0] == 0
        # 沒有沿革設定時，analysis_items 直接回到原始資料
        assert con.execute(
            "SELECT value FROM analysis_items WHERE stock_id='3718' AND item='Revenue'"
        ).fetchone()[0] == 297.44


def test_predecessor_price_after_effective_date_is_not_used(tmp_path):
    responses = _responses()
    responses[("TaiwanStockPrice", "3718")] = []  # 新代號缺股價時，不可拿舊代號生效日之後的股價代替
    with duckdb.connect(str(tmp_path / "t.duckdb")) as con:
        fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0), ["3718"], "2026-01-01", {},
                  lineage=[LINK])
        con.execute("INSERT INTO quarter_prices VALUES ('5371', '2026-09-30', '2026-09-30', 81.0, now()::TIMESTAMP, NULL)")
        periods = con.execute("SELECT period_end FROM analysis_prices WHERE stock_id='3718'").fetchall()
        assert periods == [(date(2026, 6, 30),)]
