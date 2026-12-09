"""模擬財報產生器：產生「已知答案」的虛構公司，用來驗證紅旗偵測是否抓得到、會不會誤報。

為什麼需要模擬資料：真實財報沒有標準答案（不知道哪家真的有問題），無法量化偵測率。
這裡的每家公司都刻意埋入一種異常（或刻意保持正常），並附上 ground truth。

設計原則：
- 寫進和真實資料相同的資料表（financial_items、quarter_prices 等），MCP 工具不需要區分來源。
- 固定亂數種子，每次產生的數字完全相同，測試結果可重現。
- 代號 9001～9099、名稱以「模擬」開頭，寫進獨立的資料庫（預設 data/simulated.duckdb），不和真實資料混用。
- 簡化：現金餘額不和現金流量表勾稽（只保證資產負債表平衡），因為偵測規則用不到兩者的勾稽。

情境（異常都埋在最後幾季，分析基準季＝最後一季）：
- normal：正常公司，只有隨機波動
- channel_stuffing（塞貨）：營收突增，但多出來的營收都掛在應收帳款
- slow_inventory（滯銷）：營收下滑、存貨堆積、毛利率下滑
- poor_earnings（盈餘品質差）：帳上獲利正常，營業現金流連續轉負
- asset_misappropriation（資金挪用）：關係人其他應收款突然大增，現金減少
- margin_divergence（毛利率背離）：營收季減 25%，毛利率卻上升 5 個百分點
- industry_downturn（景氣下行，干擾項）：同一群組 3 家公司一起營收下滑、存貨上升
  → 自身歷史會亮紅燈，但同業比較應判讀為「產業共同因素」，不是公司特有的異常
- short_history、missing_core（資料品質）：歷史不足 8 季、最新一季缺存貨與股價
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .data_source import init_db, store_peer_groups

SIM_FETCHED_AT = datetime(2026, 1, 1)
DEFAULT_END = "2025-12-31"
DEFAULT_QUARTERS = 20
SEASON = {1: 0.95, 2: 1.00, 3: 1.04, 4: 1.02}  # 光電業：Q1 淡季、Q3 旺季
DAYS = 365 / 4

ITEM_NAMES: dict[tuple[str, str], str] = {
    ("IS", "Revenue"): "營業收入",
    ("IS", "CostOfGoodsSold"): "營業成本",
    ("IS", "GrossProfit"): "營業毛利（毛損）",
    ("IS", "OperatingExpenses"): "營業費用",
    ("IS", "OperatingIncome"): "營業利益（損失）",
    ("IS", "TotalNonoperatingIncomeAndExpense"): "營業外收入及支出",
    ("IS", "PreTaxIncome"): "稅前淨利（淨損）",
    ("IS", "TAX"): "所得稅費用（利益）",
    ("IS", "IncomeAfterTaxes"): "本期淨利（淨損）",
    ("BS", "CashAndCashEquivalents"): "現金及約當現金",
    ("BS", "AccountsReceivableNet"): "應收帳款淨額",
    ("BS", "OtherReceivable"): "其他應收款淨額",
    ("BS", "OtherReceivablesDueFromRelatedParties"): "其他應收款－關係人淨額",
    ("BS", "Prepayments"): "預付款項",
    ("BS", "Inventories"): "存貨",
    ("BS", "OtherCurrentAssets"): "其他流動資產",
    ("BS", "CurrentAssets"): "流動資產合計",
    ("BS", "PropertyPlantAndEquipment"): "不動產、廠房及設備",
    ("BS", "RightOfUseAsset"): "使用權資產",
    ("BS", "OtherNoncurrentAssets"): "其他非流動資產",
    ("BS", "NoncurrentAssets"): "非流動資產合計",
    ("BS", "TotalAssets"): "資產總額",
    ("BS", "ShorttermBorrowings"): "短期借款",
    ("BS", "LongtermLiabilitiesCurrentPortion"): "一年或一營業週期內到期長期負債",
    ("BS", "CurrentLiabilities"): "流動負債合計",
    ("BS", "NoncurrentLiabilities"): "非流動負債合計",
    ("BS", "Liabilities"): "負債總額",
    ("BS", "CapitalStock"): "股本合計",
    ("BS", "RetainedEarnings"): "保留盈餘合計",
    ("BS", "Equity"): "權益總額",
    ("BS", "TotalLiabilitiesEquity"): "負債及權益總計",
    ("CF", "CashFlowsFromOperatingActivities"): "營業活動之淨現金流入（流出）",
    ("CF", "Depreciation"): "折舊費用",
    ("CF", "PropertyAndPlantAndEquipment"): "取得不動產、廠房及設備",
}


@dataclass(frozen=True)
class Check:
    """ground truth 中可直接用 metrics 驗證的條件。kind：value（指標值）或 z（相對自身近 8 季的 z 值）。"""

    metric: str
    kind: str
    op: str  # ">" 或 "<"
    threshold: float
    quarters_back: int = 0  # 0 = 分析基準季，1 = 前一季

    def describe(self) -> str:
        target = f"{self.metric} 的 z 值" if self.kind == "z" else self.metric
        when = "" if self.quarters_back == 0 else f"（前 {self.quarters_back} 季）"
        return f"{target}{when} {self.op} {self.threshold}"


@dataclass(frozen=True)
class Scenario:
    stock_id: str
    name: str
    scenario: str
    group: str
    description: str
    expected_red: tuple[int, ...]  # detect_red_flags 應亮紅燈的指標編號（設計文件 5.1）
    peer_pattern: str  # company_specific / industry_wide / none
    checks: tuple[Check, ...] = ()
    seed: int = 0
    quarters: int = DEFAULT_QUARTERS
    params: dict[str, float] = field(default_factory=dict)

    def ground_truth(self) -> dict[str, Any]:
        d = asdict(self)
        d["checks"] = [c.describe() for c in self.checks]
        d.pop("params")
        return d


GROUP_A = "模擬A（個別公司異常）"
GROUP_B = "模擬B（景氣下行）"
GROUP_C = "模擬C（資料品質）"

SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        "9001", "模擬正常", "normal", GROUP_A,
        "正常公司：營收、毛利率、週轉天數只有隨機波動。用來確認不會誤報。",
        expected_red=(), peer_pattern="none", seed=101,
        checks=(
            Check("dio", "z", "<", 2.5), Check("dso", "z", "<", 2.5),
            Check("other_assets_ratio", "z", "<", 2.5),
            Check("receivables_gap_pp", "value", "<", 15), Check("inventory_gap_pp", "value", "<", 15),
            Check("accrual_ratio_ttm", "value", "<", 0.05), Check("cfo", "value", ">", 0),
        ),
    ),
    Scenario(
        "9002", "模擬塞貨", "channel_stuffing", GROUP_A,
        "最後 2 季營收比正常高 12%，但多出的營收沒有收到現金，應收帳款週轉天數從 75 天升到 120 天。",
        expected_red=(2,), peer_pattern="company_specific", seed=102,
        checks=(Check("receivables_gap_pp", "value", ">", 30), Check("dso", "z", ">", 2.5)),
    ),
    Scenario(
        "9003", "模擬滯銷", "slow_inventory", GROUP_A,
        "最後 3 季營收逐季下滑（−5%、−10%、−12%），存貨週轉天數 25 → 48 天，毛利率下滑 3 個百分點。",
        expected_red=(1,), peer_pattern="company_specific", seed=103,
        checks=(
            Check("dio", "z", ">", 2.5), Check("inventory_gap_pp", "value", ">", 15),
            Check("gross_margin_yoy_pp", "value", "<", 0),
        ),
    ),
    Scenario(
        "9004", "模擬盈餘品質差", "poor_earnings", GROUP_A,
        "帳上淨利正常，但最後 4 季營業現金流逐季惡化，最後 2 季轉為負數。",
        expected_red=(3,), peer_pattern="company_specific", seed=104,
        checks=(
            Check("cfo", "value", "<", 0), Check("cfo", "value", "<", 0, quarters_back=1),
            Check("net_income", "value", ">", 0), Check("net_income", "value", ">", 0, quarters_back=1),
        ),
    ),
    Scenario(
        "9005", "模擬資金挪用", "asset_misappropriation", GROUP_A,
        "最後 2 季資金借給關係人（其他應收款－關係人），約占總資產 4% → 8%，現金同額減少。",
        expected_red=(4,), peer_pattern="company_specific", seed=105,
        checks=(Check("other_assets_ratio", "z", ">", 2.5), Check("other_assets_ratio_yoy_pp", "value", ">", 5)),
    ),
    Scenario(
        "9006", "模擬毛利背離", "margin_divergence", GROUP_A,
        "最後一季營收季減約 25%，毛利率卻上升 5 個百分點（營收大減時毛利率通常下滑，需確認成本歸屬）。",
        expected_red=(5,), peer_pattern="company_specific", seed=106,
        checks=(Check("revenue_qoq", "value", "<", -0.20), Check("gross_margin_qoq_pp", "value", ">", 4)),
    ),
    *(
        Scenario(
            sid, f"模擬景氣{label}", "industry_downturn", GROUP_B,
            "景氣下行：同群組 3 家一起營收下滑（−10%、−20%、−25%）、毛利率下滑、存貨週轉天數上升。"
            "自身歷史會亮紅燈，但同業比較應判讀為產業共同因素。",
            expected_red=(1,), peer_pattern="industry_wide", seed=seed,
            checks=(Check("dio", "z", ">", 2.5), Check("inventory_gap_pp", "value", ">", 15)),
            params={"rev_base": base},
        )
        for sid, label, seed, base in (("9011", "甲", 111, 8e9), ("9012", "乙", 112, 12e9), ("9013", "丙", 113, 6e9))
    ),
    Scenario(
        "9021", "模擬短歷史", "short_history", GROUP_C,
        "只有 6 季財報（例如新上市），歷史基準不足 8 季，應回傳 needs_review。",
        expected_red=(), peer_pattern="none", seed=121, quarters=6,
    ),
    Scenario(
        "9022", "模擬缺值", "missing_core", GROUP_C,
        "最新一季缺存貨科目與季末股價，相關指標應為缺值、回傳 needs_review，不可視為正常。",
        expected_red=(), peer_pattern="none", seed=122,
    ),
)


def _ramp(n: int, values: list[float], default: float) -> np.ndarray:
    """長度 n 的陣列，最後 len(values) 季依序套用 values，其他季為 default。"""
    out = np.full(n, default, dtype=float)
    out[n - len(values):] = values
    return out


def simulate_company(sc: Scenario, end: str = DEFAULT_END) -> tuple[pd.DataFrame, pd.DataFrame]:
    """產生一家公司的單季財報（長表，欄位同 financial_items）與季末股價。"""
    rng = np.random.default_rng(sc.seed)
    n = sc.quarters
    periods = pd.date_range(end=end, periods=n, freq="QE")
    t = np.arange(n)
    p = {"rev_base": 10e9, "growth": 0.03, "gm": 0.20, "dio": 25.0, "dso": 75.0, "opex": 0.10, **sc.params}

    season = np.array([SEASON[q] for q in periods.quarter])
    rev = p["rev_base"] * (1 + p["growth"]) ** (t / 4) * season * (1 + rng.normal(0, 0.02, n))
    gm = p["gm"] + rng.normal(0, 0.004, n)
    dio = p["dio"] + rng.normal(0, 0.6, n)
    dso = p["dso"] + rng.normal(0, 1.2, n)
    cfo_frac = np.full(n, np.nan)  # 若有值：營業現金流 = 淨利 × 該比例（覆寫正常的現金流）
    rp_loan = np.zeros(n)  # 借給關係人的金額（占「正常營收」倍數）
    pb = 2.0 * (1 + rng.normal(0, 0.05, n))

    s = sc.scenario
    if s == "channel_stuffing":
        rev *= _ramp(n, [1.12, 1.12], 1.0)
        dso = np.where(t >= n - 2, _ramp(n, [115, 120], 0), dso)
    elif s == "slow_inventory":
        rev *= _ramp(n, [0.95, 0.90, 0.88], 1.0)
        dio = np.where(t >= n - 3, _ramp(n, [32, 40, 48], 0), dio)
        gm -= _ramp(n, [0.01, 0.02, 0.03], 0.0)
    elif s == "poor_earnings":
        cfo_frac = _ramp(n, [0.3, 0.0, -0.6, -0.9], np.nan)
    elif s == "asset_misappropriation":
        rp_loan = _ramp(n, [0.30, 0.60], 0.0)
    elif s == "margin_divergence":
        rev *= _ramp(n, [0.75], 1.0)
        gm += _ramp(n, [0.05], 0.0)
    elif s == "industry_downturn":
        rev *= _ramp(n, [0.90, 0.80, 0.75], 1.0)
        gm -= _ramp(n, [0.02, 0.04, 0.06], 0.0)
        dio += _ramp(n, [5, 10, 15], 0.0)
        pb *= _ramp(n, [0.8, 0.6, 0.5], 1.0)

    base_rev = p["rev_base"] * (1 + p["growth"]) ** (t / 4)  # 不受情境影響的「正常規模」
    cogs = rev * (1 - gm)
    gross = rev - cogs
    opex = rev * p["opex"]
    op_income = gross - opex
    nonop = rev * 0.005
    pretax = op_income + nonop
    tax = pretax * 0.2
    net_income = pretax - tax

    inventory = cogs * dio / DAYS
    receivables = rev * dso / DAYS
    ppe = base_rev * 3.0
    depreciation = ppe * 0.025
    capex = -(np.diff(ppe, prepend=ppe[0] / (1 + p["growth"]) ** 0.25) + depreciation)
    d_ar = np.diff(receivables, prepend=receivables[0])
    d_inv = np.diff(inventory, prepend=inventory[0])
    cfo = net_income + depreciation - d_ar - d_inv + rng.normal(0, 0.01, n) * rev
    cfo = np.where(np.isnan(cfo_frac), cfo, net_income * cfo_frac)

    related = base_rev * rp_loan
    other_rec = base_rev * 0.30 * (1 + rng.normal(0, 0.04, n))
    prepay = base_rev * 0.05 * (1 + rng.normal(0, 0.04, n))
    other_ca = base_rev * 0.15 * (1 + rng.normal(0, 0.04, n))
    cash = base_rev * 1.2 * (1 + rng.normal(0, 0.03, n)) - related
    rou = base_rev * 0.10
    other_nca = base_rev * 1.0

    current_assets = cash + receivables + other_rec + related + prepay + inventory + other_ca
    noncurrent_assets = ppe + rou + other_nca
    total_assets = current_assets + noncurrent_assets
    liabilities = total_assets * 0.35
    current_liab = total_assets * 0.22
    short_borrow = total_assets * 0.04
    lt_current = total_assets * 0.02
    equity = total_assets - liabilities
    capital = np.full(n, p["rev_base"] * 0.8)
    retained = equity - capital * 1.3

    values = {
        ("IS", "Revenue"): rev, ("IS", "CostOfGoodsSold"): cogs, ("IS", "GrossProfit"): gross,
        ("IS", "OperatingExpenses"): opex, ("IS", "OperatingIncome"): op_income,
        ("IS", "TotalNonoperatingIncomeAndExpense"): nonop, ("IS", "PreTaxIncome"): pretax,
        ("IS", "TAX"): tax, ("IS", "IncomeAfterTaxes"): net_income,
        ("BS", "CashAndCashEquivalents"): cash, ("BS", "AccountsReceivableNet"): receivables,
        ("BS", "OtherReceivable"): other_rec, ("BS", "OtherReceivablesDueFromRelatedParties"): related,
        ("BS", "Prepayments"): prepay, ("BS", "Inventories"): inventory, ("BS", "OtherCurrentAssets"): other_ca,
        ("BS", "CurrentAssets"): current_assets, ("BS", "PropertyPlantAndEquipment"): ppe,
        ("BS", "RightOfUseAsset"): rou, ("BS", "OtherNoncurrentAssets"): other_nca,
        ("BS", "NoncurrentAssets"): noncurrent_assets, ("BS", "TotalAssets"): total_assets,
        ("BS", "ShorttermBorrowings"): short_borrow, ("BS", "LongtermLiabilitiesCurrentPortion"): lt_current,
        ("BS", "CurrentLiabilities"): current_liab, ("BS", "NoncurrentLiabilities"): liabilities - current_liab,
        ("BS", "Liabilities"): liabilities, ("BS", "CapitalStock"): capital, ("BS", "RetainedEarnings"): retained,
        ("BS", "Equity"): equity, ("BS", "TotalLiabilitiesEquity"): total_assets,
        ("CF", "CashFlowsFromOperatingActivities"): cfo, ("CF", "Depreciation"): depreciation,
        ("CF", "PropertyAndPlantAndEquipment"): capex,
    }
    frames = []
    for (statement, item), arr in values.items():
        df = pd.DataFrame({
            "stock_id": sc.stock_id, "period_end": periods, "statement": statement, "item": item,
            "item_name": ITEM_NAMES[(statement, item)], "value": np.round(arr), "value_ytd": np.nan,
        })
        if statement == "CF":  # 和真實資料一致：保留原始年度累計數
            df["value_ytd"] = df.groupby(df["period_end"].dt.year)["value"].cumsum()
        if statement == "BS" and item == "OtherReceivablesDueFromRelatedParties" and not related.any():
            continue  # 真實財報：金額為 0 的明細科目通常不列示
        frames.append(df)
    items = pd.concat(frames, ignore_index=True)

    shares = capital / 10
    close = np.round(equity * pb / shares, 2)
    prices = pd.DataFrame({
        "stock_id": sc.stock_id, "period_end": periods, "trade_date": periods,
        "close": close, "shares_issued": shares,
    })

    if s == "missing_core":
        last = periods[-1]
        items = items[~((items["period_end"] == last) & (items["item"] == "Inventories"))]
        prices = prices[prices["period_end"] != last]
    return items.reset_index(drop=True), prices.reset_index(drop=True)


def build_simulated_db(
    con: duckdb.DuckDBPyConnection,
    scenarios: tuple[Scenario, ...] = SCENARIOS,
    end: str = DEFAULT_END,
) -> list[dict[str, Any]]:
    """把模擬公司寫進資料庫（會先清除同代號的舊資料），回傳 ground truth。"""
    init_db(con)
    ids = [sc.stock_id for sc in scenarios]
    for table in ("financial_items", "quarter_prices", "companies"):
        con.execute(f"DELETE FROM {table} WHERE stock_id IN (SELECT unnest(?))", [ids])
    groups: dict[str, list[str]] = {}
    for sc in scenarios:
        groups.setdefault(sc.group, []).append(sc.stock_id)
    store_peer_groups(con, groups)

    for sc in scenarios:
        items, prices = simulate_company(sc, end)
        items = items.assign(fetched_at=SIM_FETCHED_AT)
        prices = prices.assign(fetched_at=SIM_FETCHED_AT)
        con.register("_sim_items", items)
        con.register("_sim_prices", prices)
        try:
            con.execute(
                "INSERT INTO financial_items SELECT stock_id, CAST(period_end AS DATE), statement, item, "
                "item_name, value, value_ytd, fetched_at FROM _sim_items"
            )
            con.execute(
                "INSERT INTO quarter_prices (stock_id, period_end, trade_date, close, fetched_at, shares_issued) "
                "SELECT stock_id, CAST(period_end AS DATE), CAST(trade_date AS DATE), close, fetched_at, "
                "shares_issued FROM _sim_prices"
            )
        finally:
            con.unregister("_sim_items")
            con.unregister("_sim_prices")
        con.execute(
            "INSERT INTO companies VALUES (?, ?, 'sim', '模擬資料', NULL, ?)",
            [sc.stock_id, sc.name, SIM_FETCHED_AT],
        )
    return [sc.ground_truth() | {"as_of": end} for sc in scenarios]
