"""追溯重編修正：解析、計算、防呆與資料庫流程。

測試數字取自瑞儀（6176）公開財報：114 年前三季在 115 年報表中追溯重編，
原始公告的前三季淨利合計 3,428,688 千元，隔年報表的比較欄是 3,289,925 千元；
114 年度全年淨利 4,343,421 千元已含重編，所以第 4 季應為 1,053,496 千元（FinMind 推出 914,733）。
"""

from __future__ import annotations

import json
import urllib.error
from datetime import date, datetime

import duckdb
import pytest

from finstat_agent.data_source import init_db, restate_existing_database
from finstat_agent.restatement import (
    ITEM_LABELS,
    MopsClient,
    MopsError,
    apply_restatements,
    normalize_label,
    parse_income_report,
    report_matches_database,
    restate_year,
)

K = 1000  # 報表單位千元 → 資料庫單位元
BASE = "https://mops.example/api/t164sb04"
NOW = datetime(2026, 12, 22, 12, 0, 0)

# 114 年（原始公告，千元）與隔年（115 年）資料
REVENUE_2025 = [12_028_618, 12_565_822, 12_559_339, 11_629_468]
NI_2025 = [1_085_261, 825_756, 1_517_671, 914_733]
REVENUE_2026 = [12_046_097, 11_078_447, 11_286_845]
NI_2026 = [1_052_121, 239_783, 788_077]


def _row(label: str, *amounts: int | None) -> list[str]:
    cells = [label]
    for a in amounts:
        cells += ["" if a is None else f"{a:,}", "" if a is None else "1.00"]
    return cells


def report_payload(season: int, rows: dict[str, tuple[int, int, int, int]]) -> dict:
    """做出公開資訊觀測站的報表回應。rows[label] = (當年單季, 前一年單季, 當年累計, 前一年累計)，千元。

    第 1 季的欄位順序與第 2、3 季不同（累計在前），解析必須依標題判讀。
    """
    end_month = season * 3
    last_day = {3: 31, 6: 30, 9: 30}[end_month]
    cur_s, pri_s = f"115年第{season}季", f"114年第{season}季"
    cur_y = f"115年01月01日至115年{end_month:02d}月{last_day}日"
    pri_y = f"114年01月01日至114年{end_month:02d}月{last_day}日"
    if season == 1:
        order = [cur_y, cur_s, pri_y, pri_s]
        pick = lambda t: (t[2], t[0], t[3], t[1])  # noqa: E731
    else:
        order = [cur_s, pri_s, cur_y, cur_y.replace("115", "114", 1) and pri_y]
        pick = lambda t: t  # noqa: E731
    return {
        "reportType": "合併",
        "titles": [{"main": "會計項目", "sub": []}, *({"main": t, "sub": []} for t in order)],
        "reportList": [
            _row("營業費用"),  # 標題列：金額全空
            *(_row("　" + label, *pick(vals)) for label, vals in rows.items()),
        ],
    }


def six_reports() -> dict[int, dict]:
    """115 年第 1～3 季報表（營收未重編、淨利重編）。"""
    rev, ni = ITEM_LABELS["Revenue"], ITEM_LABELS["IncomeAfterTaxes"]
    return {
        1: report_payload(1, {
            rev: (12_046_097, 12_028_618, 12_046_097, 12_028_618),
            ni: (1_052_121, 1_023_579, 1_052_121, 1_023_579),
        }),
        2: report_payload(2, {
            rev: (11_078_447, 12_565_822, 23_124_544, 24_594_440),
            ni: (239_783, 787_221, 1_291_904, 1_810_800),
        }),
        3: report_payload(3, {
            rev: (11_286_845, 12_559_339, 34_411_389, 37_153_779),
            ni: (788_077, 1_479_125, 2_079_981, 3_289_925),
        }),
    }


class FakeMops:
    """依（公司, 民國年, 季別）回傳預設報表；沒有預設的回 406（查無資料）。"""

    def __init__(self, reports: dict[tuple[str, int, int], dict] | None = None, error: Exception | None = None):
        self.reports = reports or {}
        self.error = error
        self.requests: list[tuple[str, int, int]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
        req = json.loads(body)
        key = (req["companyId"], int(req["year"]), int(req["season"]))
        self.requests.append(key)
        if self.error:
            raise self.error
        if key in self.reports:
            return json.dumps({"code": 200, "message": "查詢成功", "result": self.reports[key]}).encode()
        return json.dumps({"code": 406, "message": "查無相符資料", "result": None}).encode()


def client_for(fake: FakeMops) -> MopsClient:
    return MopsClient(BASE, fetch=fake, min_interval=0)


def _insert(con, stock_id: str, period_end: date, item: str, value_k: float) -> None:
    con.execute(
        "INSERT INTO financial_items VALUES (?, ?, 'IS', ?, ?, ?, NULL, ?)",
        [stock_id, period_end, item, item, value_k * K, NOW],
    )


def make_db(tmp_path, stock_id: str = "6176", with_2026: bool = True):
    con = duckdb.connect(str(tmp_path / "t.duckdb"))
    init_db(con)
    for q, (rev, ni) in enumerate(zip(REVENUE_2025, NI_2025, strict=True), start=1):
        pe = date(2025, q * 3, 31 if q in (1, 4) else 30)
        _insert(con, stock_id, pe, "Revenue", rev)
        _insert(con, stock_id, pe, "IncomeAfterTaxes", ni)
    if with_2026:
        for q, (rev, ni) in enumerate(zip(REVENUE_2026, NI_2026, strict=True), start=1):
            pe = date(2026, q * 3, 31 if q == 1 else 30)
            _insert(con, stock_id, pe, "Revenue", rev)
            _insert(con, stock_id, pe, "IncomeAfterTaxes", ni)
    return con


def ni_values(con, stock_id: str = "6176", year: int = 2025) -> list[float]:
    rows = con.execute(
        "SELECT value FROM financial_items WHERE stock_id=? AND item='IncomeAfterTaxes' "
        "AND year(period_end)=? ORDER BY period_end",
        [stock_id, year],
    ).fetchall()
    return [r[0] / K for r in rows]


def full_fake(company: str = "6176") -> FakeMops:
    return FakeMops({(company, 115, s): r for s, r in six_reports().items()})


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_normalize_label_strips_indent_and_unifies_slashes():
    assert normalize_label("　　　母公司業主（淨利∕損）") == "母公司業主（淨利／損）"
    assert normalize_label("　母公司業主（淨利/損）") == "母公司業主（淨利／損）"
    assert normalize_label(" 營業收入合計 ") == "營業收入合計"


def test_parse_reads_columns_by_title_not_position():
    rev = ITEM_LABELS["Revenue"]
    q1 = parse_income_report(report_payload(1, {rev: (12_046_097, 12_028_618, 12_046_097, 12_028_618)}), 2026, 1)
    assert q1.singles == {2026: {rev: 12_046_097 * K}, 2025: {rev: 12_028_618 * K}}
    assert q1.ytds == q1.singles  # 第 1 季累計等於單季

    q3 = parse_income_report(report_payload(3, {rev: (11_286_845, 12_559_339, 34_411_389, 37_153_779)}), 2026, 3)
    assert q3.singles[2025][rev] == 12_559_339 * K
    assert q3.ytds[2025][rev] == 37_153_779 * K
    assert q3.ytds[2026][rev] == 34_411_389 * K


def _cumulative_only(payload: dict) -> dict:
    """只留累計欄的第 1 季報表（多數年度的實際版面）。"""
    titles = payload["titles"]
    keep = [k for k, title in enumerate(titles[1:]) if "01月01日" in title["main"]]
    rows = [[r[0], *(c for k in keep for c in r[1 + 2 * k : 3 + 2 * k])] for r in payload["reportList"]]
    return {**payload, "titles": [titles[0], *(titles[1 + k] for k in keep)], "reportList": rows}


def test_parse_q1_report_with_only_cumulative_columns_fills_singles():
    q1 = parse_income_report(_cumulative_only(six_reports()[1]), 2026, 1)
    ni = normalize_label(ITEM_LABELS["IncomeAfterTaxes"])
    assert q1.singles[2025][ni] == 1_023_579 * K


def test_parse_header_rows_do_not_override_detail_rows():
    label = ITEM_LABELS["OTHNOE"]
    payload = report_payload(3, {label: (71_439, 117_650, 202_389, 154_598)})
    payload["reportList"].insert(0, _row(label))  # 同名的標題列（金額全空）排在前面
    payload["reportList"].append(_row(label))  # 或排在後面
    parsed = parse_income_report(payload, 2026, 3)
    assert parsed.singles[2026][label] == 71_439 * K


def test_parse_rejects_unknown_column_title():
    payload = report_payload(3, {ITEM_LABELS["Revenue"]: (1, 1, 1, 1)})
    payload["titles"][2]["main"] = "上年度"
    with pytest.raises(ValueError, match="無法判讀"):
        parse_income_report(payload, 2026, 3)


def test_parse_skips_rows_with_unexpected_width():
    payload = report_payload(3, {ITEM_LABELS["Revenue"]: (1, 1, 1, 1)})
    payload["reportList"].append(["怪列", "1"])
    assert "怪列" not in parse_income_report(payload, 2026, 3).singles[2026]


# ---------------------------------------------------------------------------
# 當期欄與資料庫對照（信任科目對應的前提）
# ---------------------------------------------------------------------------


def _q3_report():
    return parse_income_report(six_reports()[3], 2026, 3)


def test_matches_when_current_quarter_equals_database():
    ok, mismatched = report_matches_database(
        _q3_report(), {"Revenue": 11_286_845 * K, "IncomeAfterTaxes": 788_077 * K}, 1000
    )
    assert (ok, mismatched) == (True, set())


def test_core_item_mismatch_means_report_is_not_trusted():
    ok, mismatched = report_matches_database(
        _q3_report(), {"Revenue": 11_286_845 * K, "IncomeAfterTaxes": 999 * K}, 1000
    )
    assert ok is False and mismatched == {"IncomeAfterTaxes"}


def test_non_core_mismatch_only_excludes_that_item():
    # 季中重分類：營業成本在營業外之間移動，營收與淨利不變
    report = parse_income_report(
        report_payload(3, {
            ITEM_LABELS["Revenue"]: (11_286_845, 12_559_339, 34_411_389, 37_153_779),
            ITEM_LABELS["IncomeAfterTaxes"]: (788_077, 1_479_125, 2_079_981, 3_289_925),
            ITEM_LABELS["CostOfGoodsSold"]: (8_873_348, 9_656_916, 26_931_204, 29_169_767),
        }),
        2026, 3,
    )
    db = {"Revenue": 11_286_845 * K, "IncomeAfterTaxes": 788_077 * K, "CostOfGoodsSold": 8_800_000 * K}
    assert report_matches_database(report, db, 1000) == (True, {"CostOfGoodsSold"})


def test_matches_cumulative_figure_for_first_report_of_new_ticker():
    # 新代號第一份財報：FinMind 的「單季」其實是累計數
    ok, mismatched = report_matches_database(_q3_report(), {"Revenue": 34_411_389 * K}, 1000)
    assert (ok, mismatched) == (True, set())


def test_nothing_to_compare_is_not_trusted():
    assert report_matches_database(_q3_report(), {}, 1000) == (False, set())
    # 只比對到非核心科目，無法確認科目對應是否正確
    assert report_matches_database(_q3_report(), {"GrossProfit": 1.0}, 1000)[0] is False


# ---------------------------------------------------------------------------
# 計算
# ---------------------------------------------------------------------------


def _original(year_rev=REVENUE_2025, year_ni=NI_2025):
    out = {}
    for q in range(4):
        pe = date(2025, (q + 1) * 3, 31 if q in (0, 3) else 30)
        out[(pe, "Revenue")] = year_rev[q] * K
        out[(pe, "IncomeAfterTaxes")] = year_ni[q] * K
    return out


def _parsed():
    return {s: parse_income_report(r, 2026, s) for s, r in six_reports().items()}


def test_restate_year_real_example_q4_net_income():
    result = restate_year(2025, _original(), _parsed(), 1000)
    got = [result.overrides[(date(2025, m, d), "IncomeAfterTaxes")] / K for m, d in ((3, 31), (6, 30), (9, 30), (12, 31))]
    assert got == [1_023_579, 787_221, 1_479_125, 1_053_496]
    assert sum(got) == 4_343_421  # 四季合計仍等於年報全年數
    assert result.originals[(date(2025, 12, 31), "IncomeAfterTaxes")] == 914_733 * K
    assert "914,733 → 1,053,496" in result.note


def test_restate_year_leaves_unrestated_items_alone():
    result = restate_year(2025, _original(), _parsed(), 1000)
    assert not any(item == "Revenue" for _, item in result.overrides)


def test_restate_year_ignores_rounding_noise():
    ni = [v + 1 for v in NI_2025]  # 每季差 1 千元 ＝ 四捨五入誤差
    reports = _parsed()
    result = restate_year(2025, _original(year_ni=ni), reports, 1000)
    # 原始四季各加 1 千元：Q1～Q3 與比較欄差距遠大於誤差，仍會修正；Revenue 沒有差異
    assert all(item == "IncomeAfterTaxes" for _, item in result.overrides)
    # 營收的誤差測試：把原始營收加 1 千元，不應產生修正
    result = restate_year(2025, _original(year_rev=[v + 1 for v in REVENUE_2025]), reports, 1000)
    assert not any(item == "Revenue" for _, item in result.overrides)


def test_restate_year_rejects_inconsistent_comparatives():
    reports = _parsed()
    label = ITEM_LABELS["IncomeAfterTaxes"]
    reports[3].ytds[2025][label] += 50_000 * K  # 累計欄與三個單季合計對不上
    result = restate_year(2025, _original(), reports, 1000)
    assert not any(item == "IncomeAfterTaxes" for _, item in result.overrides)
    assert any("不符" in i for i in result.issues)


def test_restate_year_skips_item_missing_in_later_reports():
    reports = _parsed()
    del reports[2].singles[2025][ITEM_LABELS["IncomeAfterTaxes"]]
    result = restate_year(2025, _original(), reports, 1000)
    assert result.overrides == {}


def test_restate_year_needs_all_four_original_quarters():
    original = _original()
    del original[(date(2025, 12, 31), "IncomeAfterTaxes")]
    assert restate_year(2025, original, _parsed(), 1000).overrides == {}


def test_restate_year_exclude_skips_item():
    result = restate_year(2025, _original(), _parsed(), 1000, exclude={"IncomeAfterTaxes"})
    assert result.overrides == {}


def test_restate_year_without_q3_report_does_nothing():
    reports = _parsed()
    del reports[3]
    assert restate_year(2025, _original(), reports, 1000).overrides == {}


# ---------------------------------------------------------------------------
# 用戶端
# ---------------------------------------------------------------------------


def test_client_sends_roc_year_and_season_and_returns_result():
    fake = full_fake()
    result = client_for(fake).income_statement("6176", 2026, 3)
    assert result is not None and result["reportType"] == "合併"
    assert fake.requests == [("6176", 115, 3)]


def test_client_returns_none_when_report_not_found():
    assert client_for(FakeMops()).income_statement("6176", 2027, 1) is None


def test_client_raises_on_error_code():
    def fetch(url, body, headers, timeout):
        return json.dumps({"code": 500, "message": "公司代號格式錯誤", "result": None}).encode()

    with pytest.raises(MopsError, match="公司代號格式錯誤"):
        MopsClient(BASE, fetch=fetch, min_interval=0).income_statement("9999", 2026, 1)


def test_client_wraps_network_errors_and_bad_json():
    with pytest.raises(MopsError, match="連線失敗"):
        client_for(FakeMops(error=urllib.error.URLError("timeout"))).income_statement("6176", 2026, 1)
    with pytest.raises(MopsError, match="HTTP 503"):
        err = urllib.error.HTTPError(BASE, 503, "x", None, None)  # type: ignore[arg-type]
        client_for(FakeMops(error=err)).income_statement("6176", 2026, 1)
    with pytest.raises(MopsError, match="不是 JSON"):
        MopsClient(BASE, fetch=lambda *a: b"<html>", min_interval=0).income_statement("6176", 2026, 1)


def test_client_waits_between_calls():
    sleeps: list[float] = []
    now = [0.0]
    client = MopsClient(
        BASE, fetch=FakeMops(), min_interval=1.5, sleep=sleeps.append, clock=lambda: now[0]
    )
    client.income_statement("6176", 2026, 1)
    now[0] += 0.5
    client.income_statement("6176", 2026, 2)
    assert sleeps == [pytest.approx(1.0)]
    assert client.calls == 2


# ---------------------------------------------------------------------------
# 資料庫流程
# ---------------------------------------------------------------------------


def test_apply_corrects_database_and_logs_originals(tmp_path):
    fake = full_fake()
    with make_db(tmp_path) as con:
        notes = apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]
        assert ni_values(con, year=2026) == NI_2026  # 隔年本身不動
        revenue = con.execute(
            "SELECT value FROM financial_items WHERE item='Revenue' AND year(period_end)=2025 ORDER BY period_end"
        ).fetchall()
        assert [r[0] / K for r in revenue] == REVENUE_2025
        log = con.execute(
            "SELECT period_end, original_value, restated_value, source FROM restatement_log "
            "WHERE item='IncomeAfterTaxes' ORDER BY period_end"
        ).fetchall()
        assert [(r[1] / K, r[2] / K) for r in log] == list(zip(NI_2025, [1_023_579, 787_221, 1_479_125, 1_053_496], strict=True))
        assert "6176" in log[0][3] and "2026" in log[0][3]
        assert con.execute("SELECT count(*) FROM mops_reports").fetchone()[0] == 3
    assert any("914,733 → 1,053,496" in m for m in notes["6176"])
    # 2026 年資料庫還沒有 2027 的隔年報表，不會發出任何請求
    assert {r[1] for r in fake.requests} == {115}


def test_rerun_is_idempotent_and_uses_cache(tmp_path):
    fake = full_fake()
    with make_db(tmp_path) as con:
        apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        first = con.execute("SELECT * FROM restatement_log ORDER BY period_end, item").fetchall()
        requests_after_first = len(fake.requests)
        apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert con.execute("SELECT * FROM restatement_log ORDER BY period_end, item").fetchall() == first
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]
    assert len(fake.requests) == requests_after_first  # 第二次只讀快取


def test_refetch_from_finmind_then_reapply_gives_same_result(tmp_path):
    fake = full_fake()
    with make_db(tmp_path) as con:
        apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        # 模擬重新抓取 FinMind：2025 年的數字被取代回原始值，log 還留著
        for q, ni in enumerate(NI_2025, start=1):
            pe = date(2025, q * 3, 31 if q in (1, 4) else 30)
            con.execute(
                "UPDATE financial_items SET value=? WHERE item='IncomeAfterTaxes' AND period_end=?", [ni * K, pe]
            )
        assert ni_values(con) == NI_2025
        apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]
        assert con.execute("SELECT count(*) FROM restatement_log WHERE item='IncomeAfterTaxes'").fetchone()[0] == 4


def test_untrusted_report_changes_nothing_and_says_why(tmp_path):
    with make_db(tmp_path) as con:
        con.execute(
            "UPDATE financial_items SET value=1 WHERE item='IncomeAfterTaxes' AND period_end='2026-03-31'"
        )  # 資料庫的 2026Q1 與報表當期欄不一致
        notes = apply_restatements(con, client_for(full_fake()), ["6176"], fetched_at=NOW)
        assert ni_values(con) == NI_2025
        assert con.execute("SELECT count(*) FROM restatement_log").fetchone()[0] == 0
    assert any("當期欄與資料庫不符" in m for m in notes["6176"])


def test_non_core_mismatch_still_corrects_net_income_and_names_excluded_item(tmp_path):
    reports = six_reports()
    cogs = ITEM_LABELS["CostOfGoodsSold"]
    reports[1]["reportList"].append(_row("　" + cogs, 9_349_041, 9_642_293, 9_349_041, 9_642_293))
    reports[2]["reportList"].append(_row("　" + cogs, 8_708_815, 9_870_558, 18_057_856, 19_512_851))
    reports[3]["reportList"].append(_row("　" + cogs, 8_873_348, 9_656_916, 26_931_204, 29_169_767))
    fake = FakeMops({("6176", 115, s): r for s, r in reports.items()})
    with make_db(tmp_path) as con:
        for q, v in enumerate([9_349_041, 8_708_815, 8_873_348]):  # 資料庫的 2026 成本與報表當期欄不同
            pe = date(2026, (q + 1) * 3, 31 if q == 0 else 30)
            _insert(con, "6176", pe, "CostOfGoodsSold", v + 500)
        notes = apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]
        assert con.execute("SELECT count(*) FROM restatement_log WHERE item='CostOfGoodsSold'").fetchone()[0] == 0
    assert any("CostOfGoodsSold" in m and "未修正" in m for m in notes["6176"])


def test_sources_mention_restatement_only_when_numbers_were_corrected(tmp_path):
    from finstat_agent.tools._shared import sources_for

    with make_db(tmp_path) as con:
        assert [s["type"] for s in sources_for(con, "6176", "~2026-09-30")] == ["database", "api"]
        apply_restatements(con, client_for(full_fake()), ["6176"], fetched_at=NOW)
        sources = sources_for(con, "6176", "~2026-09-30")
        assert sources[-1]["provider"].startswith("公開資訊觀測站")
        assert sources[-1]["items"] == 4  # 測試資料只有營收與本期淨利；營收沒變，所以只有淨利 4 季
        assert sources[-1]["corrected_periods"] == "2025-03-31~2025-12-31"


def test_missing_report_changes_nothing(tmp_path):
    fake = FakeMops({("6176", 115, 1): six_reports()[1], ("6176", 115, 2): six_reports()[2]})  # 缺 Q3
    with make_db(tmp_path) as con:
        notes = apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == NI_2025
    assert any("查無" in m and "2026Q3" in m for m in notes["6176"])


def test_network_failure_does_not_revert_earlier_correction(tmp_path):
    with make_db(tmp_path) as con:
        apply_restatements(con, client_for(full_fake()), ["6176"], fetched_at=NOW)
        con.execute("DELETE FROM mops_reports")  # 快取被清掉，這次又連不上
        failing = FakeMops(error=urllib.error.URLError("offline"))
        notes = apply_restatements(con, client_for(failing), ["6176"], fetched_at=NOW)
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]
        assert con.execute("SELECT count(*) FROM restatement_log WHERE item='IncomeAfterTaxes'").fetchone()[0] == 4
    assert any("取得" in m and "失敗" in m for m in notes["6176"])


def test_latest_full_year_without_next_year_reports_is_flagged(tmp_path):
    fake = FakeMops()
    with make_db(tmp_path, with_2026=False) as con:
        notes = apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == NI_2025
    assert fake.requests == []
    assert any("2025Q4" in m and "無法確認是否遭追溯重編" in m for m in notes["6176"])


def test_company_without_income_data_is_skipped(tmp_path):
    with duckdb.connect(str(tmp_path / "t.duckdb")) as con:
        init_db(con)
        assert apply_restatements(con, client_for(FakeMops()), ["6176"], fetched_at=NOW) == {"6176": []}


def test_from_year_limits_which_years_are_corrected(tmp_path):
    fake = full_fake()
    with make_db(tmp_path) as con:
        apply_restatements(con, client_for(fake), ["6176"], from_year=2026, fetched_at=NOW)
        assert ni_values(con) == NI_2025
    assert fake.requests == []


def test_predecessor_uses_successor_report_for_period_after_reorganisation(tmp_path):
    """5371 改組為 3718：2026Q3 的資料與報表都在新代號底下，其「單季」其實是累計數。"""
    reports = six_reports()
    fake = FakeMops({("5371", 115, 1): reports[1], ("5371", 115, 2): reports[2], ("3718", 115, 3): reports[3]})
    with make_db(tmp_path, stock_id="5371", with_2026=False) as con:
        for q, (rev, ni) in enumerate(zip(REVENUE_2026[:2], NI_2026[:2], strict=True), start=1):
            pe = date(2026, q * 3, 31 if q == 1 else 30)
            _insert(con, "5371", pe, "Revenue", rev)
            _insert(con, "5371", pe, "IncomeAfterTaxes", ni)
        _insert(con, "3718", date(2026, 9, 30), "Revenue", 34_411_389)  # FinMind 的新代號首份財報是累計數
        _insert(con, "3718", date(2026, 9, 30), "IncomeAfterTaxes", 2_079_981)
        notes = apply_restatements(con, client_for(fake), ["5371", "3718"], {"5371": "3718"}, fetched_at=NOW)
        assert ni_values(con, "5371") == [1_023_579, 787_221, 1_479_125, 1_053_496]
        assert ni_values(con, "3718", year=2026) == [2_079_981]  # 新代號本身不動
    assert ("3718", 115, 3) in fake.requests and ("5371", 115, 3) not in fake.requests
    assert any("1,053,496" in m for m in notes["5371"])


def test_restate_existing_database_rebuilds_lineage_items(tmp_path):
    from finstat_agent.common.config import Lineage

    reports = six_reports()
    fake = FakeMops({("5371", 115, 1): reports[1], ("5371", 115, 2): reports[2], ("3718", 115, 3): reports[3]})
    link = Lineage(successor_id="3718", predecessor_id="5371", effective_date="2026-09-03")
    with make_db(tmp_path, stock_id="5371", with_2026=False) as con:
        for q, (rev, ni) in enumerate(zip(REVENUE_2026[:2], NI_2026[:2], strict=True), start=1):
            pe = date(2026, q * 3, 31 if q == 1 else 30)
            _insert(con, "5371", pe, "Revenue", rev)
            _insert(con, "5371", pe, "IncomeAfterTaxes", ni)
        _insert(con, "3718", date(2026, 9, 30), "Revenue", 34_411_389)
        _insert(con, "3718", date(2026, 9, 30), "IncomeAfterTaxes", 2_079_981)
        con.execute("INSERT INTO stock_lineage VALUES ('3718', '5371', DATE '2026-09-03', '')")
        notes = restate_existing_database(
            con, client_for(fake), ["5371", "3718"], [link], from_year=2016, fetched_at=NOW
        )
        q4 = con.execute(
            "SELECT value FROM analysis_items WHERE stock_id='3718' AND item='IncomeAfterTaxes' "
            "AND period_end='2025-12-31'"
        ).fetchone()
    assert q4[0] == 1_053_496 * K  # 沿革資料（分析用）已用修正後的數字
    assert "3718" in notes


def test_apply_with_cumulative_only_q1_report_still_corrects(tmp_path):
    fake = full_fake()
    fake.reports[("6176", 115, 1)] = _cumulative_only(fake.reports[("6176", 115, 1)])
    with make_db(tmp_path) as con:
        apply_restatements(con, client_for(fake), ["6176"], fetched_at=NOW)
        assert ni_values(con) == [1_023_579, 787_221, 1_479_125, 1_053_496]


@pytest.mark.parametrize(("exclude", "expected"), [((), True), (("GrossProfit",), False)])
def test_restate_year_keeps_linked_items_together(exclude, expected):
    label = normalize_label(ITEM_LABELS["OperatingExpenses"])
    reports = _parsed()
    for season, report in reports.items():
        report.singles[2025][label] = 90 * K * 1000
        if season == 3:
            report.ytds[2025][label] = 270 * K * 1000
    original = _original() | {
        (date(2025, m, d), "OperatingExpenses"): 100 * K * 1000
        for m, d in ((3, 31), (6, 30), (9, 30), (12, 31))
    }
    out = restate_year(2025, original, reports, tolerance=K, exclude=exclude)
    assert any(item == "OperatingExpenses" for _, item in out.overrides) is expected
    assert any(item == "IncomeAfterTaxes" for _, item in out.overrides)  # 淨利不受影響
