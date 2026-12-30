from __future__ import annotations

import asyncio
from dataclasses import replace

import duckdb
import numpy as np
import pandas as pd
import pytest
from conftest import CONFIG

from finstat_agent.common.config import load_settings
from finstat_agent.common.results import run_tool
from finstat_agent.red_flags import (
    Condition,
    all3,
    altman,
    any3,
    assess,
    beneish,
    flag_levels,
    load_company,
    load_peers,
    risk_level,
)
from finstat_agent.simulator import SCENARIOS, build_simulated_db
from finstat_agent.tools.detect_red_flags import detect_red_flags

BY_ID = {sc.stock_id: sc for sc in SCENARIOS}


@pytest.fixture(scope="module")
def sim():
    con = duckdb.connect(":memory:")
    build_simulated_db(con)
    yield con
    con.close()


@pytest.fixture(scope="module")
def cfg():
    return load_settings(CONFIG)


def run(con, settings, sid, at=None):
    c = load_company(con, sid)
    at = c.wide.index.max() if at is None else pd.Timestamp(at)
    group, peers = load_peers(con, sid, settings.peers.min_peer_count, at)
    return assess(c, at, settings, peers, group)


# --- 三值邏輯與條件 ---------------------------------------------------------


def test_three_valued_logic():
    assert any3([False, True, None]) is True
    assert any3([False, None]) is None
    assert any3([False, False]) is False
    assert all3([True, False, None]) is False
    assert all3([True, None]) is None
    assert all3([True, True]) is True


def test_condition_handles_missing_and_boundaries():
    assert Condition("x", None, 1, ">").met is None
    assert Condition("x", float("nan"), 1, ">").met is None
    assert Condition("x", 1.0, 1, ">").met is False  # 門檻值本身不算超過
    assert Condition("x", 2.99, 2.99, "<=").met is True


def test_risk_level_boundaries():
    assert risk_level(0)["code"] == "normal"
    assert risk_level(25)["code"] == "normal"
    assert risk_level(25.5)["code"] == "watch"
    assert risk_level(50)["code"] == "watch"
    assert risk_level(75)["code"] == "high"
    assert risk_level(100)["code"] == "critical"


# --- 模擬資料：ground truth ---------------------------------------------------


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda sc: f"{sc.stock_id}-{sc.scenario}")
def test_expected_red_flags(sim, cfg, sc):
    levels = flag_levels(run(sim, cfg, sc.stock_id))
    reds = {i for i, lv in levels.items() if lv == "red"}
    assert set(sc.expected_red) <= reds, levels


def test_normal_company_is_clean(sim, cfg):
    r = run(sim, cfg, "9001")
    assert set(flag_levels(r).values()) == {"green"}
    assert r["total_score"] == 0 and r["computable_weight"] == 100
    assert r["risk_level"]["code"] == "normal" and r["audit_focus"] == []


def test_scoring_and_audit_focus(sim, cfg):
    r = run(sim, cfg, "9002")
    ind = {i["no"]: i for i in r["indicators"]}
    assert ind[2]["points"] == 20 and ind[2]["level_label"] == "紅燈"
    assert r["total_score"] == sum(i["points"] for i in r["indicators"] if i["points"] is not None)
    assert r["audit_focus"][0]["indicator"].startswith("2.")
    assert any("帳齡" in p for p in r["audit_focus"][0]["procedures"])
    assert r["disclaimer"].startswith("分數代表查核優先順序")


def test_yellow_scores_half_weight(sim, cfg):
    r = run(sim, cfg, "9011")
    ind = {i["no"]: i for i in r["indicators"]}
    assert ind[6]["level"] == "yellow" and ind[6]["points"] == 5  # 景氣下行使 Altman Z 落入灰色地帶


def test_inventory_annotations(sim, cfg):
    ind = {i["no"]: i for i in run(sim, cfg, "9003")["indicators"]}[1]
    text = " ".join(ind["annotations"])
    assert "較符合滯銷或跌價特徵" in text and "製成品比重" in text
    assert ind["evidence"]["peer_dio_median"] > 0  # 模擬A 群組 6 家，啟用同業中位數條件


def test_peer_condition_skipped_for_small_group(sim, cfg):
    small = replace(cfg, peers=replace(cfg.peers, min_peer_count=10))
    ind = {i["no"]: i for i in run(sim, small, "9003")["indicators"]}[1]
    assert not any("同業中位數" in c["condition"] for c in ind["conditions"])
    assert any("只用自身歷史" in a for a in ind["annotations"])


def test_insufficient_history_is_not_scored(sim, cfg):
    r = run(sim, cfg, "9021")
    levels = flag_levels(r)
    assert levels[1] == levels[2] == levels[4] == levels[6] == "insufficient"
    assert r["computable_weight"] == 30 and r["risk_level"] is None
    assert "不給風險等級" in r["needs_review"][0]


def test_missing_core_item_is_not_scored(sim, cfg):
    r = run(sim, cfg, "9022")
    levels = flag_levels(r)
    assert levels[1] == "insufficient" and levels[6] == "insufficient"
    assert r["computable_weight"] == 65 and r["risk_level"] is None
    assert not any("股本 ÷ 10" in w for w in r["needs_review"])  # 缺的是股價，不該改用股本估股數


def test_turnover_basis_ending_removes_revenue_drop_artifact(sim, cfg):
    avg = {i["no"]: i for i in run(sim, cfg, "9006")["indicators"]}
    assert avg[2]["level"] == "red" and any("期末餘額" in a for a in avg[2]["annotations"])
    ending = replace(cfg, red_flags=replace(cfg.red_flags, turnover_basis="ending"))
    end = {i["no"]: i for i in run(sim, ending, "9006")["indicators"]}
    assert end[2]["level"] != "red" and end[5]["level"] == "red"


def test_earlier_quarter_before_anomaly(sim, cfg):
    r = run(sim, cfg, "9002", at="2025-06-30")
    assert flag_levels(r)[2] == "green"


# --- Beneish 與 Altman 公式 ------------------------------------------------


def _model_frame() -> tuple[pd.DataFrame, pd.DataFrame]:
    idx = pd.date_range(end="2025-12-31", periods=8, freq="QE")
    n = len(idx)
    first, second = np.r_[np.ones(4), np.zeros(4)].astype(bool), np.r_[np.zeros(4), np.ones(4)].astype(bool)
    rev = np.where(first, 100.0, 120.0)  # SGI = 1.2
    wide = pd.DataFrame({
        "Revenue": rev,
        "CostOfGoodsSold": np.where(first, 80.0, 102.0),  # 毛利率 20% → 15%：GMI = 0.2 / 0.15
        "Depreciation": np.where(first, 10.0, 10.0),
        "AccountsReceivableNet": np.where(first, 50.0, 90.0),
        "CurrentAssets": np.full(n, 400.0),
        "PropertyPlantAndEquipment": np.where(first, 400.0, 300.0),
        "RightOfUseAsset": np.full(n, 100.0),
        "TotalAssets": np.full(n, 1000.0),
        "CurrentLiabilities": np.full(n, 200.0),
        "Liabilities": np.full(n, 500.0),
        "RetainedEarnings": np.full(n, 300.0),
        "Equity": np.full(n, 500.0),
        "PreTaxIncome": np.full(n, 20.0),
        "InterestExpense": np.full(n, 5.0),
        "OrdinaryShare": np.full(n, 100.0),
    }, index=idx)
    prices = pd.DataFrame({"close": [50.0], "shares_issued": [10.0]}, index=idx[-1:])
    del second
    return wide, prices


def test_beneish_formula():
    wide, _ = _model_frame()
    b = beneish(wide, wide.index[-1])
    s1, s0 = 480, 400
    c = b["components"]
    assert c["SGI"] == pytest.approx(s1 / s0)
    assert c["DSRI"] == pytest.approx((90 / s1) / (50 / s0), rel=1e-3)
    assert c["GMI"] == pytest.approx(0.2 / 0.15, rel=1e-3)
    assert c["AQI"] == pytest.approx((1 - 800 / 1000) / (1 - 900 / 1000), rel=1e-3)  # 硬資產含使用權資產
    assert c["DEPI"] == pytest.approx((40 / 540) / (40 / 440), rel=1e-3)  # 資產基礎 ＝ 不動產廠房及設備 ＋ 使用權資產
    expected = -6.065 + 0.823 * c["DSRI"] + 0.906 * c["GMI"] + 0.593 * c["AQI"] + 0.717 * c["SGI"] + 0.107 * c["DEPI"]
    assert b["m"] == pytest.approx(expected, rel=1e-4)  # 分項回傳時四捨五入到小數 4 位


def test_beneish_requires_eight_quarters_and_positive_margin():
    wide, _ = _model_frame()
    assert beneish(wide.iloc[1:], wide.index[-1])["m"] is None
    loss = wide.assign(CostOfGoodsSold=130.0)
    assert "毛利率為負" in beneish(loss, wide.index[-1])["reason"]


def test_altman_formula_uses_shares_issued():
    wide, prices = _model_frame()
    z = altman(wide, prices, wide.index[-1], "測試", 0.05)
    c = z["components"]
    assert c["X1"] == pytest.approx(0.2) and c["X2"] == pytest.approx(0.3)
    assert c["X3"] == pytest.approx(100 / 1000) and c["X5"] == pytest.approx(480 / 1000)
    assert c["X4"] == pytest.approx(500 / 500)  # 市值 50 × 10 股
    assert z["z"] == pytest.approx(1.2 * 0.2 + 1.4 * 0.3 + 3.3 * 0.1 + 0.6 * 1.0 + 1.0 * 0.48)
    assert z["needs_review"] == []


def test_altman_share_checks():
    wide, prices = _model_frame()
    at = wide.index[-1]
    mismatch = prices.assign(shares_issued=20.0)  # 股本 100 ÷ 10 = 10 股，差 100%
    assert "差異" in altman(wide, mismatch, at, "測試", 0.05)["needs_review"][0]
    no_shares = prices.assign(shares_issued=np.nan)
    z = altman(wide, no_shares, at, "測試", 0.05)
    assert z["share_source"].startswith("股本") and z["z"] is not None
    assert "-KY" in altman(wide, prices, at, "測試-KY", 0.05)["needs_review"][0]


def test_altman_flags_retained_earnings_reclassification():
    wide, prices = _model_frame()
    wide["CapitalSurplus"] = 50.0
    wide["IncomeAfterTaxes"] = 0.0
    wide.loc[wide.index[-1], "RetainedEarnings"] = 50.0  # 保留盈餘 300 → 50
    wide.loc[wide.index[-1], "CapitalSurplus"] = 300.0  # 資本公積 50 → 300（同額轉入）
    z = altman(wide, prices, wide.index[-1], "測試", 0.05)
    assert any("重分類" in n for n in z["notes"])
    wide.loc[wide.index[-1], "CapitalSurplus"] = 50.0  # 沒有反向變動 → 不提示
    assert not altman(wide, prices, wide.index[-1], "測試", 0.05)["notes"]


# --- 設定檔驗證 ------------------------------------------------------------


def test_config_rejects_bad_red_flag_settings(tmp_path):
    import yaml

    raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    for mutate, msg in [
        (lambda r: r["red_flags"]["weights"].update(inventory=30), "合計需為 100"),
        (lambda r: r["red_flags"].update(turnover_basis="median"), "turnover_basis"),
        (lambda r: r["red_flags"]["receivables"].update(red_gap_pp=10), "yellow_gap_pp 必須小於 red_gap_pp"),
        (lambda r: r["red_flags"]["altman"].update(red=3.5), "red 必須小於 yellow"),
    ]:
        bad = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        mutate(bad)
        path = tmp_path / "bad.yaml"
        path.write_text(yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
        with pytest.raises(ValueError, match=msg):
            load_settings(path, root=tmp_path)
    del raw


# --- MCP 工具 ------------------------------------------------------------------


@pytest.fixture
def sim_settings(settings):
    settings.database.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(settings.database)) as con:
        build_simulated_db(con)
    return settings


def test_tool_ok(sim_settings):
    r = detect_red_flags(sim_settings, "9002")
    assert r["status"] == "ok"
    assert "紅燈：2. 應收帳款與塞貨風險" in r["message"] and "不代表舞弊" in r["message"]
    assert r["data"]["peer_group_used"] == "模擬A（個別公司異常）"
    assert any(s.get("purpose", "").startswith("同業 DIO") for s in r["sources"])


def test_tool_needs_review_and_errors(sim_settings):
    assert detect_red_flags(sim_settings, "9021")["status"] == "needs_review"
    assert detect_red_flags(sim_settings, "9001", as_of="2030-12-31")["status"] == "not_found"
    assert detect_red_flags(sim_settings, "9001", as_of="12/31")["status"] == "invalid_input"
    assert detect_red_flags(sim_settings, "1' OR 1=1")["status"] == "invalid_input"
    assert detect_red_flags(sim_settings, "5371")["data"]["suggested_stock_id"] == "3718"
    assert detect_red_flags(sim_settings, "1234")["status"] == "not_found"


def test_tool_without_database(settings):
    r = run_tool(settings, "detect_red_flags", detect_red_flags, stock_id="9001")
    assert r["status"] == "error" and "fetch_data.py" in r["message"]


def test_server_registers_both_tools():
    from finstat_agent.server import mcp

    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"query_financials", "detect_red_flags", "analyze_peers", "draft_report"}
    assert "不代表舞弊" in mcp.instructions


# --- 紅燈保底規則（使用者 2026/12/08 決定：任一紅燈至少列為關注）--------------------


@pytest.mark.parametrize("sid", ["9003", "9004", "9005"])
def test_single_red_raises_level_to_watch(sim, cfg, sid):
    r = run(sim, cfg, sid)
    assert r["total_score"] <= 25  # 只亮一項紅燈，照總分是「正常」
    assert r["risk_level"]["code"] == "watch"
    assert r["risk_level"]["score_level"] == "正常"
    assert "依規則調升" in r["risk_level"]["adjusted_reason"]


def test_red_floor_does_not_lower_or_touch_clean_companies(sim, cfg):
    assert "adjusted_reason" not in run(sim, cfg, "9001")["risk_level"]  # 沒有紅燈
    assert "adjusted_reason" not in run(sim, cfg, "9006")["risk_level"]  # 總分已是關注以上
    assert run(sim, cfg, "9021")["risk_level"] is None  # 可計算權重不足仍不給等級


def test_red_floor_can_be_disabled(sim, cfg):
    off = replace(cfg, red_flags=replace(cfg.red_flags, red_light_min_level="normal"))
    assert run(sim, off, "9003")["risk_level"]["code"] == "normal"


def test_tool_summary_explains_adjustment(sim_settings):
    msg = detect_red_flags(sim_settings, "9005")["message"]
    assert "風險等級：關注" in msg and "依規則調升" in msg


def test_config_rejects_unknown_floor(tmp_path):
    import yaml

    bad = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    bad["red_flags"]["red_light_min_level"] = "orange"
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="red_light_min_level"):
        load_settings(path, root=tmp_path)


# --- 保底規則排除指標 6（使用者 2026/12/08 決定）------------------------------------


def test_default_floor_excludes_models(cfg):
    assert cfg.red_flags.red_light_floor_exclude == ("models",)


def test_excluded_indicator_red_does_not_raise_level(sim, cfg):
    # 模擬資料沒有「只有指標 6 紅燈」的公司，改用排除指標 1 驗證同一機制
    ex = replace(cfg, red_flags=replace(cfg.red_flags, red_light_floor_exclude=("inventory",)))
    r = run(sim, ex, "9003")
    assert flag_levels(r)[1] == "red"
    assert r["risk_level"]["code"] == "normal" and "adjusted_reason" not in r["risk_level"]
    assert "不單獨調升等級" in r["risk_level"]["note"]
    assert r["total_score"] >= 25  # 照常計分
    assert r["audit_focus"][0]["indicator"].startswith("1.")  # 照常列出查核程序


def test_excluded_red_with_other_red_still_raises(sim, cfg):
    ex = replace(cfg, red_flags=replace(cfg.red_flags, red_light_floor_exclude=("inventory",)))
    r = run(sim, ex, "9004")  # 總分 20；指標 3 紅燈不在排除清單
    assert r["risk_level"]["code"] == "watch" and "指標3" in r["risk_level"]["adjusted_reason"]


def test_config_rejects_unknown_floor_exclusion(tmp_path):
    import yaml

    bad = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    bad["red_flags"]["red_light_floor_exclude"] = ["altman"]
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(bad, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="red_light_floor_exclude"):
        load_settings(path, root=tmp_path)


# --- 第三方建議採納（2026/12/08）---------------------------------------------------


def _reclass_frame(**last):
    wide, _ = _model_frame()
    wide["CapitalSurplus"] = 50.0
    wide["CapitalStock"] = 100.0
    wide["IncomeAfterTaxes"] = 0.0
    for col, value in last.items():
        wide.loc[wide.index[-1], col] = value
    return wide


def test_reclass_detects_capital_reduction_to_offset_deficit():
    from finstat_agent.red_flags import retained_earnings_reclass

    # 減資彌補虧損：股本 100 → 40，保留盈餘 300 → 360（不是來自淨利）
    wide = _reclass_frame(CapitalStock=40.0, RetainedEarnings=360.0)
    hit = retained_earnings_reclass(wide, wide.index[-1])
    assert hit and hit["unexplained"] == 60 and hit["d_capital_stock"] == -60


def test_reclass_ignores_profit_with_coincidental_capital_reduction():
    from finstat_agent.red_flags import retained_earnings_reclass

    # 瑞儀 2026Q3 型態：保留盈餘增加來自本季淨利，同季現金減資，不是重分類
    wide = _reclass_frame(IncomeAfterTaxes=60.0, RetainedEarnings=360.0, CapitalStock=40.0)
    assert retained_earnings_reclass(wide, wide.index[-1]) is None


def test_reclass_ignores_small_changes():
    from finstat_agent.red_flags import retained_earnings_reclass

    wide = _reclass_frame(RetainedEarnings=290.0, CapitalSurplus=60.0)  # 1% 總資產，低於 2% 門檻
    assert retained_earnings_reclass(wide, wide.index[-1]) is None


def test_small_peer_sample_note(sim, cfg):
    small = {i["no"]: i for i in run(sim, cfg, "9011")["indicators"]}[1]  # 模擬B 共 3 家 → 同業 2 家
    assert any("同業樣本偏少" in a for a in small["annotations"])
    large = {i["no"]: i for i in run(sim, cfg, "9003")["indicators"]}[1]  # 模擬A 共 6 家 → 同業 5 家
    assert not any("同業樣本偏少" in a for a in large["annotations"])


# --- 第三方建議採納（2026/12/30）---------------------------------------------------


@pytest.mark.parametrize("item", ["NetIncomeAttributableToOwnersOfParent", "IncomeAfterTaxes"])
def test_reclass_is_undetermined_when_net_income_is_missing(item):
    from finstat_agent.red_flags import retained_earnings_reclass

    wide = _reclass_frame(CapitalStock=40.0, RetainedEarnings=360.0)
    wide[item] = 0.0
    assert retained_earnings_reclass(wide, wide.index[-1])  # 淨利確實為 0 → 照常判斷
    wide.loc[wide.index[-1], item] = np.nan
    assert retained_earnings_reclass(wide, wide.index[-1]) is None  # 缺值不可視為 0


def test_reclass_uses_parent_net_income_not_parent_equity():
    """損益表與資產負債表共用同一個科目代碼時，要取淨利而不是權益（達運 2021Q2 的型態）。"""
    from finstat_agent.metrics import load_items
    from finstat_agent.red_flags import retained_earnings_reclass

    code = "EquityAttributableToOwnersOfParent"
    rows = [
        (pe, statement, item, value)
        for pe, re_, cs in (("2021-03-31", -3.7, 43.1), ("2021-06-30", 2.1, 34.9))
        for statement, item, value in (
            ("IS", code, -2.4), ("BS", code, 105.0), ("BS", "RetainedEarnings", re_), ("BS", "CapitalSurplus", cs),
            ("BS", "CapitalStock", 66.6), ("BS", "TotalAssets", 193.2),
            ("BS", "AccountsPayable", 60.0), ("CF", "AccountsPayable", -4.0),
        )
    ]
    for ordered in (rows, rows[::-1]):  # 結果不可取決於資料庫的列順序
        with duckdb.connect(":memory:") as con:
            con.execute("CREATE TABLE analysis_items (stock_id VARCHAR, period_end DATE, statement VARCHAR, item VARCHAR, value DOUBLE)")
            con.executemany("INSERT INTO analysis_items VALUES ('6120', ?, ?, ?, ?)", ordered)
            wide = load_items(con, "6120")
        at = wide.index[-1]
        assert wide.at[at, "NetIncomeAttributableToOwnersOfParent"] == -2.4 and wide.at[at, code] == 105.0
        assert wide.at[at, "AccountsPayable"] == 60.0 and wide.at[at, "CF:AccountsPayable"] == -4.0
        hit = retained_earnings_reclass(wide, at)
        assert hit and hit["unexplained"] == pytest.approx(8.2)
