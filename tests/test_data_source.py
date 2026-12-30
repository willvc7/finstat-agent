import io
import math
import urllib.error
from datetime import date, datetime

import duckdb
import pandas as pd
import pytest
from conftest import FakeFinMind, finmind_ok, item

from finstat_agent.data_source import (
    FinMindClient,
    FinMindError,
    balance_sheet_issues,
    company_frame,
    decumulate_ytd,
    fetch_all,
    quarter_end_closes,
    quarter_end_shares,
    statement_frame,
    year_start,
)

BASE = "https://example.test/api/v4/data"


def _cf(rows):
    return decumulate_ytd(statement_frame(rows, "CF"))


def _values(df, item_name="Depreciation"):
    sub = df[df["item"] == item_name].sort_values("period_end")
    return {str(pe): v for pe, v in zip(sub["period_end"], sub["value"], strict=True)}


# ---------------------------------------------------------------------------
# 現金流量表：年度累計拆單季
# ---------------------------------------------------------------------------


def test_decumulate_full_year_matches_real_example():
    # 瑞儀 2025 年折舊（累計）：2.55 → 4.91 → 7.25 → 9.79 億
    rows = [
        item("6176", "2025-03-31", "Depreciation", 254_683_000),
        item("6176", "2025-06-30", "Depreciation", 491_175_000),
        item("6176", "2025-09-30", "Depreciation", 725_222_000),
        item("6176", "2025-12-31", "Depreciation", 979_072_000),
    ]
    v = _values(_cf(rows))
    assert v == {
        "2025-03-31": 254_683_000,
        "2025-06-30": 236_492_000,
        "2025-09-30": 234_047_000,
        "2025-12-31": 253_850_000,
    }
    # 四季單季加總必須等於全年累計
    assert sum(v.values()) == 979_072_000


def test_decumulate_resets_each_year():
    rows = [
        item("6176", "2025-09-30", "Depreciation", 725),
        item("6176", "2025-12-31", "Depreciation", 979),
        item("6176", "2026-03-31", "Depreciation", 253),
        item("6176", "2026-06-30", "Depreciation", 506),
    ]
    v = _values(_cf(rows))
    assert v["2026-03-31"] == 253  # 新年度第 1 季直接用累計值，不和去年第 4 季相減
    assert v["2026-06-30"] == 253
    assert math.isnan(v["2025-09-30"])  # 2025 年缺第 1、2 季，無法拆出第 3 季
    assert v["2025-12-31"] == 254


def test_decumulate_missing_quarter_gives_null_not_guess():
    rows = [
        item("6176", "2025-03-31", "Depreciation", 100),
        # 缺 2025-06-30
        item("6176", "2025-09-30", "Depreciation", 330),
        item("6176", "2025-12-31", "Depreciation", 450),
    ]
    v = _values(_cf(rows))
    assert v["2025-03-31"] == 100
    assert math.isnan(v["2025-09-30"])  # 上一季不存在：不可用第 1 季去推
    assert v["2025-12-31"] == 120


def test_decumulate_missing_value_propagates_as_null():
    rows = [
        item("6176", "2025-03-31", "Depreciation", 100),
        item("6176", "2025-06-30", "Depreciation", None),
        item("6176", "2025-09-30", "Depreciation", 330),
    ]
    v = _values(_cf(rows))
    assert math.isnan(v["2025-06-30"])
    assert math.isnan(v["2025-09-30"])


def test_decumulate_keeps_original_ytd_and_separates_items_and_stocks():
    rows = [
        item("6176", "2025-03-31", "Depreciation", 10),
        item("6176", "2025-06-30", "Depreciation", 25),
        item("6176", "2025-03-31", "CashFlowsFromOperatingActivities", 1000),
        item("6176", "2025-06-30", "CashFlowsFromOperatingActivities", 900),  # 第 2 季單季為負
        item("2409", "2025-03-31", "Depreciation", 500),
        item("2409", "2025-06-30", "Depreciation", 1100),
    ]
    df = _cf(rows)
    q2 = df[df["period_end"] == date(2025, 6, 30)].set_index(["stock_id", "item"])
    assert q2.loc[("6176", "Depreciation"), "value"] == 15
    assert q2.loc[("6176", "Depreciation"), "value_ytd"] == 25
    assert q2.loc[("6176", "CashFlowsFromOperatingActivities"), "value"] == -100
    assert q2.loc[("2409", "Depreciation"), "value"] == 600


def test_decumulate_empty_frame():
    out = decumulate_ytd(statement_frame([], "CF"))
    assert out.empty
    assert {"value", "value_ytd"} <= set(out.columns)


# ---------------------------------------------------------------------------
# 報表整理
# ---------------------------------------------------------------------------


def test_statement_frame_drops_percentage_rows_and_keeps_last_duplicate():
    rows = [
        item("6176", "2025-03-31", "Inventories", 2_140_000_000, "存貨"),
        item("6176", "2025-03-31", "Inventories_per", 3.1, "存貨"),
        item("6176", "2025-03-31", "TotalAssets", 1.0),
        item("6176", "2025-03-31", "TotalAssets", 2.0),  # 重複：保留最後一筆
    ]
    df = statement_frame(rows, "BS")
    assert set(df["item"]) == {"Inventories", "TotalAssets"}
    assert df.loc[df["item"] == "TotalAssets", "value"].item() == 2.0
    assert df.loc[df["item"] == "Inventories", "item_name"].item() == "存貨"
    assert df["period_end"].iloc[0] == date(2025, 3, 31)


def test_statement_frame_rejects_non_quarter_end():
    with pytest.raises(ValueError, match="非季末"):
        statement_frame([item("9999", "2025-04-30", "Revenue", 1)], "IS")


def test_statement_frame_rejects_unknown_statement():
    with pytest.raises(ValueError, match="未知的報表"):
        statement_frame([], "XX")


def test_statement_frame_non_numeric_value_becomes_nan():
    df = statement_frame([item("6176", "2025-03-31", "Revenue", None)], "IS")
    assert math.isnan(df["value"].item())


def test_year_start():
    assert year_start("2016-06-15") == "2016-01-01"


def test_balance_sheet_identity_check():
    rows = [
        item("6176", "2025-03-31", "TotalAssets", 100),
        item("6176", "2025-03-31", "TotalLiabilitiesEquity", 100),
        item("6176", "2025-06-30", "TotalAssets", 100),
        item("6176", "2025-06-30", "TotalLiabilitiesEquity", 90),
    ]
    issues = balance_sheet_issues(statement_frame(rows, "BS"))
    assert len(issues) == 1 and "2025-06-30" in issues[0]


# ---------------------------------------------------------------------------
# 季末股價、公司基本資料
# ---------------------------------------------------------------------------


def _px(d, close, sid="6176"):
    return {"date": d, "stock_id": sid, "close": close}


def test_quarter_end_close_uses_last_trading_day():
    rows = [_px("2026-03-26", 90.0), _px("2026-03-27", 91.0), _px("2026-04-01", 95.0)]
    # 2026-03-31 為週二；假設 3/30、3/31 無交易資料 → 取 3/27
    df = quarter_end_closes(rows, [date(2026, 3, 31)])
    assert df["trade_date"].item() == date(2026, 3, 27)
    assert df["close"].item() == 91.0


def test_quarter_end_close_skips_stale_price():
    rows = [_px("2026-03-01", 90.0)]  # 季末前 30 天才有最後一筆（例如停牌）
    assert quarter_end_closes(rows, [date(2026, 3, 31)]).empty


def test_quarter_end_close_ignores_periods_before_listing_and_zero_close():
    rows = [_px("2026-06-30", 0), _px("2026-06-29", 50.0)]
    df = quarter_end_closes(rows, [date(2026, 3, 31), date(2026, 6, 30)])
    assert list(df["period_end"]) == [date(2026, 6, 30)]
    assert df["close"].item() == 50.0


def _sh(d, shares, sid="6176"):
    return {"date": d, "stock_id": sid, "NumberOfSharesIssued": shares}


def test_quarter_end_shares_uses_last_record_on_or_before_quarter_end():
    rows = [_sh("2026-09-25", 348_000_000), _sh("2026-09-29", 348_770_447), _sh("2026-10-02", 350_000_000)]
    df = quarter_end_shares(rows, [date(2026, 9, 30)])
    assert df["shares_issued"].item() == 348_770_447
    assert df["as_of"].item() == date(2026, 9, 29)


def test_quarter_end_shares_skips_stale_and_invalid():
    rows = [_sh("2026-07-01", 1_000), _sh("2026-09-30", 0)]
    assert quarter_end_shares(rows, [date(2026, 9, 30)]).empty


def test_shares_failure_keeps_prices(tmp_path):
    responses = _responses()
    responses[("TaiwanStockShareholding", "6176")] = urllib.error.URLError("timeout")
    with _db(tmp_path) as con:
        summaries, _ = fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0),
                                 ["6176"], "2025-01-01", {})
        assert any("TaiwanStockShareholding" in e for e in summaries[0].errors)
        rows = con.execute("SELECT close, shares_issued FROM quarter_prices ORDER BY period_end").fetchall()
        assert rows == [(120.0, None), (110.0, None)]


def test_old_database_without_shares_column_is_migrated(tmp_path):
    with _db(tmp_path) as con:
        con.execute(
            "CREATE TABLE quarter_prices (stock_id VARCHAR NOT NULL, period_end DATE NOT NULL, "
            "trade_date DATE NOT NULL, close DOUBLE NOT NULL, fetched_at TIMESTAMP NOT NULL, "
            "PRIMARY KEY (stock_id, period_end))"
        )
        fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(_responses()), min_interval=0), ["6176"], "2025-01-01", {})
        assert con.execute("SELECT count(shares_issued) FROM analysis_prices").fetchone()[0] == 2


def test_company_frame_merges_categories_and_uses_latest_date():
    rows = [
        {"stock_id": "6176", "stock_name": "瑞儀", "type": "twse", "industry_category": "光電業", "date": "2026-12-08"},
        {"stock_id": "6176", "stock_name": "瑞儀", "type": "twse", "industry_category": "電子工業", "date": "2026-12-08"},
        {"stock_id": "6176", "stock_name": "瑞儀", "type": "emerging", "industry_category": "其他", "date": "2001-01-01"},
        {"stock_id": "1101", "stock_name": "其他公司", "type": "twse", "industry_category": "水泥工業", "date": "2026-12-08"},
    ]
    df = company_frame(rows, ["6176"])
    assert len(df) == 1
    row = df.iloc[0]
    assert row["industry_categories"] == "光電業;電子工業"
    assert row["market"] == "twse"
    assert row["info_date"] == date(2026, 12, 8)


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------


def test_client_sends_token_in_header_not_url():
    fake = FakeFinMind({("TaiwanStockInfo", None): []})
    client = FinMindClient(BASE, token="secret-token", fetch=fake, min_interval=0)
    client.get("TaiwanStockInfo")
    params, headers = fake.requests[0]
    assert "secret-token" not in str(params)
    assert headers["Authorization"] == "Bearer secret-token"


def test_client_without_token_sends_no_auth_header():
    fake = FakeFinMind({})
    FinMindClient(BASE, fetch=fake, min_interval=0).get("TaiwanStockInfo")
    assert "Authorization" not in fake.requests[0][1]


def test_client_raises_on_api_error_status():
    def fetch(url, headers, timeout):
        return b'{"msg": "parameter error", "status": 400}'

    with pytest.raises(FinMindError, match="parameter error"):
        FinMindClient(BASE, fetch=fetch, min_interval=0).get("TaiwanStockInfo")


def test_client_quota_error_has_hint():
    def fetch(url, headers, timeout):
        raise urllib.error.HTTPError(url, 402, "Payment Required", {}, io.BytesIO(b""))

    with pytest.raises(FinMindError, match="額度"):
        FinMindClient(BASE, fetch=fetch, min_interval=0).get("TaiwanStockInfo")


def test_client_rejects_non_json():
    with pytest.raises(FinMindError, match="JSON"):
        FinMindClient(BASE, fetch=lambda *a: b"<html>", min_interval=0).get("TaiwanStockInfo")


def test_client_waits_between_calls():
    sleeps: list[float] = []
    now = [100.0]
    client = FinMindClient(
        BASE,
        fetch=lambda *a: finmind_ok([]),
        min_interval=1.0,
        sleep=sleeps.append,
        clock=lambda: now[0],
    )
    client.get("A")
    now[0] += 0.3
    client.get("B")
    assert sleeps == [pytest.approx(0.7)]
    assert client.calls == 2


# ---------------------------------------------------------------------------
# 端到端：抓取 → 入庫
# ---------------------------------------------------------------------------


def _responses(revenue_q1: float = 12_028_618_000):
    sid = "6176"
    return {
        ("TaiwanStockInfo", None): [
            {"stock_id": sid, "stock_name": "瑞儀", "type": "twse", "industry_category": "光電業", "date": "2026-12-08"}
        ],
        ("TaiwanStockFinancialStatements", sid): [
            item(sid, "2025-03-31", "Revenue", revenue_q1, "營業收入"),
            item(sid, "2025-06-30", "Revenue", 12_565_822_000, "營業收入"),
        ],
        ("TaiwanStockBalanceSheet", sid): [
            item(sid, "2025-03-31", "TotalAssets", 100.0),
            item(sid, "2025-03-31", "TotalLiabilitiesEquity", 100.0),
            item(sid, "2025-03-31", "TotalAssets_per", 100.0),
            item(sid, "2025-06-30", "TotalAssets", 110.0),
            item(sid, "2025-06-30", "TotalLiabilitiesEquity", 110.0),
        ],
        ("TaiwanStockCashFlowsStatement", sid): [
            item(sid, "2025-03-31", "CashFlowsFromOperatingActivities", 2_662_119_000),
            item(sid, "2025-06-30", "CashFlowsFromOperatingActivities", 4_000_326_000),
        ],
        ("TaiwanStockPrice", sid): [_px("2025-03-31", 120.0), _px("2025-06-30", 110.0)],
        ("TaiwanStockShareholding", sid): [_sh("2025-03-31", 348_770_447), _sh("2025-06-27", 348_770_447)],
    }


def _db(tmp_path):
    return duckdb.connect(str(tmp_path / "t.duckdb"))


def test_fetch_all_populates_all_tables(tmp_path):
    fake = FakeFinMind(_responses())
    client = FinMindClient(BASE, fetch=fake, min_interval=0)
    with _db(tmp_path) as con:
        summaries, errors = fetch_all(con, client, ["6176"], "2025-05-01", {"背光模組": ["6176", "5371"]})
        assert errors == []
        assert summaries[0].ok
        assert summaries[0].rows == {"IS": 2, "BS": 4, "CF": 2, "SHARES": 2, "PRICE": 2}

        cfo = con.execute(
            "SELECT period_end, value, value_ytd FROM financial_items "
            "WHERE statement='CF' ORDER BY period_end"
        ).fetchall()
        assert [r[1] for r in cfo] == [2_662_119_000, 1_338_207_000]
        assert [r[2] for r in cfo] == [2_662_119_000, 4_000_326_000]

        assert con.execute("SELECT count(*) FROM financial_items WHERE item LIKE '%_per'").fetchone()[0] == 0
        assert con.execute("SELECT stock_name, industry_categories FROM companies").fetchone() == ("瑞儀", "光電業")
        assert con.execute("SELECT count(*) FROM peer_groups").fetchone()[0] == 2
        assert con.execute("SELECT close FROM quarter_prices ORDER BY period_end").fetchall() == [(120.0,), (110.0,)]
        assert con.execute("SELECT count(*) FROM fetch_log WHERE status='ok'").fetchone()[0] == 6
        assert con.execute("SELECT shares_issued FROM quarter_prices ORDER BY period_end").fetchall() == [
            (348_770_447,), (348_770_447,)
        ]

    # 起始日調整到年初，確保有第 1 季可拆現金流量表
    starts = {p.get("start_date") for p, _ in fake.requests if "start_date" in p}
    assert starts == {"2025-01-01"}


def test_refetch_replaces_restated_numbers_without_duplicates(tmp_path):
    with _db(tmp_path) as con:
        fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(_responses()), min_interval=0),
                  ["6176"], "2025-01-01", {}, fetched_at=datetime(2026, 12, 1))
        fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(_responses(revenue_q1=11_000_000_000)), min_interval=0),
                  ["6176"], "2025-01-01", {}, fetched_at=datetime(2026, 12, 8))
        rows = con.execute(
            "SELECT value, fetched_at FROM financial_items WHERE item='Revenue' AND period_end='2025-03-31'"
        ).fetchall()
        assert rows == [(11_000_000_000, datetime(2026, 12, 8))]
        assert con.execute("SELECT count(*) FROM financial_items WHERE item='Revenue'").fetchone()[0] == 2


def test_one_dataset_failure_does_not_stop_others(tmp_path):
    responses = _responses()
    responses[("TaiwanStockCashFlowsStatement", "6176")] = urllib.error.URLError("timeout")
    with _db(tmp_path) as con:
        summaries, _ = fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0),
                                 ["6176"], "2025-01-01", {})
        s = summaries[0]
        assert not s.ok
        assert any("TaiwanStockCashFlowsStatement" in e for e in s.errors)
        assert s.rows["IS"] == 2 and s.rows["BS"] == 4
        logged = con.execute("SELECT dataset, message FROM fetch_log WHERE status='error'").fetchall()
        assert logged[0][0] == "TaiwanStockCashFlowsStatement"


def test_unknown_company_is_reported(tmp_path):
    fake = FakeFinMind({("TaiwanStockInfo", None): []})
    with _db(tmp_path) as con:
        summaries, errors = fetch_all(con, FinMindClient(BASE, fetch=fake, min_interval=0), ["9999"], "2025-01-01", {})
        assert any("9999" in e for e in errors)
        assert summaries[0].rows["IS"] == 0
        assert summaries[0].periods["IS"] is None


def test_balance_sheet_issue_surfaces_in_summary(tmp_path):
    responses = _responses()
    responses[("TaiwanStockBalanceSheet", "6176")][1] = item("6176", "2025-03-31", "TotalLiabilitiesEquity", 90.0)
    with _db(tmp_path) as con:
        summaries, _ = fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0),
                                 ["6176"], "2025-01-01", {})
    assert any("不相等" in i for i in summaries[0].issues)


def test_cash_flow_gap_surfaces_in_summary(tmp_path):
    responses = _responses()
    responses[("TaiwanStockCashFlowsStatement", "6176")] = [
        item("6176", "2025-06-30", "CashFlowsFromOperatingActivities", 4_000_326_000)  # 缺第 1 季
    ]
    with _db(tmp_path) as con:
        summaries, _ = fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0),
                                 ["6176"], "2025-01-01", {})
        assert any("無法拆出單季" in i for i in summaries[0].issues)
        value = con.execute("SELECT value FROM financial_items WHERE statement='CF'").fetchone()[0]
        assert value is None


def test_pandas_frames_roundtrip_dates(tmp_path):
    # period_end 存成 DATE 型別，之後 SQL 可直接以日期比較
    with _db(tmp_path) as con:
        fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(_responses()), min_interval=0), ["6176"], "2025-01-01", {})
        types = {r[0]: r[1] for r in con.execute("DESCRIBE financial_items").fetchall()}
        assert types["period_end"] == "DATE"
        df = con.execute("SELECT * FROM financial_items WHERE period_end >= DATE '2025-04-01'").df()
        assert isinstance(df, pd.DataFrame) and set(df["period_end"].astype(str)) == {"2025-06-30"}


# ---------------------------------------------------------------------------
# API 回傳空資料或部分資料時，不可清掉既有歷史（2026/12/30）
# ---------------------------------------------------------------------------


def _fetch(con, responses):
    summaries, _ = fetch_all(con, FinMindClient(BASE, fetch=FakeFinMind(responses), min_interval=0),
                             ["6176"], "2025-01-01", {})
    return summaries[0]


def _snapshot(con):
    items = con.execute("SELECT period_end, statement, item, value FROM financial_items ORDER BY ALL").fetchall()
    prices = con.execute("SELECT period_end, close, shares_issued FROM quarter_prices ORDER BY ALL").fetchall()
    return items, prices


def test_empty_responses_keep_history_and_say_so(tmp_path):
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        before = _snapshot(con)
        s = _fetch(con, {("TaiwanStockInfo", None): _responses()[("TaiwanStockInfo", None)]})
        assert _snapshot(con) == before
        assert sum("保留既有資料" in i for i in s.issues) == 4  # 三張報表＋股價
        assert con.execute("SELECT count(*) FROM fetch_log WHERE status='empty' AND message LIKE '%保留既有資料%'").fetchone()[0] == 4


def test_failed_statements_do_not_clear_prices(tmp_path):
    responses = _responses()
    for dataset in ("TaiwanStockFinancialStatements", "TaiwanStockBalanceSheet", "TaiwanStockCashFlowsStatement"):
        responses[(dataset, "6176")] = urllib.error.URLError("timeout")
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        before = _snapshot(con)
        assert not _fetch(con, responses).ok
        assert _snapshot(con) == before


def test_partial_response_only_replaces_returned_periods(tmp_path):
    responses = _responses()
    responses[("TaiwanStockFinancialStatements", "6176")] = [item("6176", "2025-06-30", "Revenue", 5.0)]
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        s = _fetch(con, responses)
        revenue = con.execute("SELECT value FROM financial_items WHERE item='Revenue' ORDER BY period_end").fetchall()
        assert revenue == [(12_028_618_000,), (5.0,)]
        assert any("2025-03-31" in i and "保留既有" in i for i in s.issues)


def test_partial_cash_flow_uses_stored_ytd_of_missing_quarter(tmp_path):
    """只回傳第 2 季時，用資料庫既有的第 1 季累計數拆單季，不可把原本正確的單季值蓋成空值。"""
    responses = _responses()
    code = "CashFlowsFromOperatingActivities"
    responses[("TaiwanStockCashFlowsStatement", "6176")] = [item("6176", "2025-06-30", code, 4_000_000_000)]
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        s = _fetch(con, responses)
        rows = con.execute("SELECT value, value_ytd FROM financial_items WHERE item=? ORDER BY period_end", [code]).fetchall()
        assert rows == [(2_662_119_000, 2_662_119_000), (4_000_000_000 - 2_662_119_000, 4_000_000_000)]
        assert not any("無法拆出單季值" in i for i in s.issues)


def test_missing_shares_response_keeps_known_shares(tmp_path):
    responses = _responses()
    responses[("TaiwanStockShareholding", "6176")] = urllib.error.URLError("timeout")
    responses[("TaiwanStockPrice", "6176")] = [_px("2025-03-31", 121.0), _px("2025-06-30", 110.0)]
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        assert not _fetch(con, responses).ok
        rows = con.execute("SELECT close, shares_issued FROM quarter_prices ORDER BY period_end").fetchall()
        assert rows == [(121.0, 348_770_447), (110.0, 348_770_447)]


def test_complete_refetch_has_no_retention_message(tmp_path):
    with _db(tmp_path) as con:
        _fetch(con, _responses())
        assert not any("保留既有" in i for i in _fetch(con, _responses()).issues)
