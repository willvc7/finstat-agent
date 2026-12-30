"""財務指標計算：從 analysis_items 取出單季資料，計算各項比率與自身歷史基準。

口徑（設計文件第 5 節）：
- 單季比率（DIO、DSO、毛利率）用單季損益數字；週轉類用「期初、期末平均餘額」。
- 「近 4 季合計」（TTM）需要連續 4 季都有資料，否則為缺值。
- YoY 一律和去年同季比較，避開季節性。
- 明細科目（其他應收款、預付款項、借款等）未列示視為 0（5.2 j）；
  核心科目（營收、營業成本、存貨、應收帳款、總資產）缺值時，相關比率為缺值，不視為正常。
- 自身歷史基準：以「當季之前」的 8 季計算平均與標準差（不含當季，避免異常值拉高 σ 而自我掩蓋）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import duckdb
import numpy as np
import pandas as pd

DAYS_PER_QUARTER = 365 / 4
BASELINE_QUARTERS = 8

CORE_ITEMS = ("Revenue", "CostOfGoodsSold", "GrossProfit", "IncomeAfterTaxes", "Inventories", "TotalAssets")
# 明細科目：未列示代表金額為 0 或併入其他科目（資產負債表勾稽已全數通過）
DETAIL_ITEMS = (
    "BillsReceivableNet",
    "AccountsReceivableNet",
    "AccountsReceivableDuefromRelatedPartiesNet",
    "OtherReceivable",
    "OtherReceivablesDueFromRelatedParties",
    "Prepayments",
    "OtherCurrentAssets",
    "ShorttermBorrowings",
    "LongtermLiabilitiesCurrentPortion",
    "RightOfUseAsset",
)
TRADE_RECEIVABLE_ITEMS = ("BillsReceivableNet", "AccountsReceivableNet", "AccountsReceivableDuefromRelatedPartiesNet")
OTHER_ASSET_ITEMS = ("OtherReceivable", "OtherReceivablesDueFromRelatedParties", "Prepayments", "OtherCurrentAssets")

METRIC_LABELS: dict[str, str] = {
    "revenue": "營業收入（單季）",
    "gross_margin": "毛利率（單季）",
    "net_income": "本期淨利（單季）",
    "cfo": "營業活動淨現金流（單季）",
    "dio": "存貨週轉天數 DIO",
    "dso": "應收帳款週轉天數 DSO",
    "dio_end": "存貨週轉天數（期末餘額）",
    "dso_end": "應收帳款週轉天數（期末餘額）",
    "revenue_yoy": "營收 YoY",
    "inventory_yoy": "存貨 YoY",
    "receivables_yoy": "應收帳款 YoY",
    "receivables_gap_pp": "應收帳款 YoY − 營收 YoY（百分點）",
    "inventory_gap_pp": "存貨 YoY − 營收 YoY（百分點）",
    "gross_margin_yoy_pp": "毛利率較去年同季變動（百分點）",
    "revenue_qoq": "營收 QoQ",
    "gross_margin_qoq_pp": "毛利率較上季變動（百分點）",
    "accrual_ratio_ttm": "應計比率（近 4 季）",
    "other_assets_ratio": "（其他應收款＋預付款項＋其他流動資產）÷ 總資產",
    "other_assets_ratio_yoy_pp": "上述比重較去年同季變動（百分點）",
    "fcf_ttm": "自由現金流（近 4 季）",
    "cash_to_short_debt": "現金 ÷ 一年內到期借款",
    "market_cap": "季末市值",
}

# 這些指標會和自身近 8 季歷史比較（設計文件指標 1、2、4 的 σ 條件）
BASELINE_METRICS = ("dio", "dso", "other_assets_ratio", "gross_margin")


@dataclass(frozen=True)
class Baseline:
    metric: str
    value: float | None
    mean: float | None
    std: float | None
    z: float | None
    n: int
    sufficient: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label": METRIC_LABELS.get(self.metric, self.metric),
            "value": self.value,
            "mean": self.mean,
            "std": self.std,
            "z": self.z,
            "n": self.n,
            "sufficient": self.sufficient,
        }


# FinMind 不同報表會用同一個科目代碼，但意義不同：EquityAttributableToOwnersOfParent 在損益表是
# 「淨利歸屬於母公司業主」，在資產負債表是「歸屬於母公司業主之權益合計」。寬表必須分開命名。
PARENT_NET_INCOME = "NetIncomeAttributableToOwnersOfParent"
ITEM_ALIASES = {("IS", "EquityAttributableToOwnersOfParent"): PARENT_NET_INCOME}


def load_items(con: duckdb.DuckDBPyConnection, stock_id: str) -> pd.DataFrame:
    """取出一家公司所有單季資料，轉成「期末日 × 科目」的寬表。

    同一科目代碼出現在多張報表時，原代碼保留給資產負債表，其他報表加上前綴（例如 ``CF:AccountsPayable``），
    避免不同意義的數字互相覆蓋；程式會用到的科目另在 ``ITEM_ALIASES`` 取有意義的名稱。
    """
    df = con.execute(
        "SELECT period_end, statement, item, value FROM analysis_items WHERE stock_id = ?", [stock_id]
    ).df()
    if df.empty:
        return pd.DataFrame()
    for (statement, item), alias in ITEM_ALIASES.items():
        df.loc[(df["statement"] == statement) & (df["item"] == item), "item"] = alias
    shared = (df.groupby("item")["statement"].transform("nunique") > 1) & (df["statement"] != "BS")
    df.loc[shared, "item"] = df["statement"] + ":" + df["item"]
    df["period_end"] = pd.to_datetime(df["period_end"])
    wide = df.pivot_table(index="period_end", columns="item", values="value", aggfunc="last", dropna=False)
    wide = wide.sort_index()
    wide.columns.name = None
    return wide


def load_prices(con: duckdb.DuckDBPyConnection, stock_id: str) -> pd.DataFrame:
    df = con.execute(
        "SELECT period_end, close, shares_issued FROM analysis_prices WHERE stock_id = ?", [stock_id]
    ).df()
    if df.empty:
        return pd.DataFrame(columns=["close", "shares_issued"])
    df["period_end"] = pd.to_datetime(df["period_end"])
    return df.set_index("period_end").sort_index()


def _col(wide: pd.DataFrame, item: str, detail: bool = False) -> pd.Series:
    if item in wide.columns:
        s = wide[item].astype("float64")
        return s.fillna(0.0) if detail else s
    return pd.Series(0.0 if detail else np.nan, index=wide.index, dtype="float64")


def _sum_detail(wide: pd.DataFrame, items: tuple[str, ...]) -> pd.Series:
    return sum((_col(wide, i, detail=True) for i in items), pd.Series(0.0, index=wide.index))


def _consecutive(index: pd.DatetimeIndex, lag: int) -> pd.Series:
    """index[i] 與 index[i-lag] 是否正好相隔 lag 季（期間中間沒有缺季）。"""
    q = index.year * 4 + (index.month // 3)
    q = pd.Series(q, index=index)
    return (q - q.shift(lag)) == lag


def _lag(s: pd.Series, lag: int) -> pd.Series:
    """往前 lag 季的數值；若中間有缺季則為缺值（避免把兩年前誤當去年同季）。"""
    shifted = s.shift(lag)
    return shifted.where(_consecutive(s.index, lag))


def _ttm(s: pd.Series) -> pd.Series:
    """近 4 季合計：需要連續 4 季且都有數值。"""
    total = s.rolling(4, min_periods=4).sum()
    return total.where(_consecutive(s.index, 3))


def _safe_div(a: pd.Series, b: pd.Series) -> pd.Series:
    b = b.where(b != 0)
    return a / b


def compute_metrics(wide: pd.DataFrame, prices: pd.DataFrame | None = None) -> pd.DataFrame:
    """計算各季比率，回傳「期末日 × 指標」的表。"""
    if wide.empty:
        return pd.DataFrame()
    idx = wide.index
    revenue = _col(wide, "Revenue")
    cogs = _col(wide, "CostOfGoodsSold")
    gross = _col(wide, "GrossProfit")
    net_income = _col(wide, "IncomeAfterTaxes")
    inventory = _col(wide, "Inventories")
    total_assets = _col(wide, "TotalAssets")
    cfo = _col(wide, "CashFlowsFromOperatingActivities")
    capex = _col(wide, "PropertyAndPlantAndEquipment")  # 取得不動產、廠房及設備（流出為負）
    cash = _col(wide, "CashAndCashEquivalents")
    receivables = _sum_detail(wide, TRADE_RECEIVABLE_ITEMS).where(_col(wide, "AccountsReceivableNet").notna())
    other_assets = _sum_detail(wide, OTHER_ASSET_ITEMS)
    short_debt = _sum_detail(wide, ("ShorttermBorrowings", "LongtermLiabilitiesCurrentPortion"))

    avg_inventory = (inventory + _lag(inventory, 1)) / 2
    avg_receivables = (receivables + _lag(receivables, 1)) / 2

    m = pd.DataFrame(index=idx)
    m["revenue"] = revenue
    m["net_income"] = net_income
    m["cfo"] = cfo
    m["gross_margin"] = _safe_div(gross, revenue)
    m["dio"] = _safe_div(avg_inventory, cogs) * DAYS_PER_QUARTER
    m["dso"] = _safe_div(avg_receivables, revenue) * DAYS_PER_QUARTER
    # 期末餘額版：營收驟降時不受上一季高餘額影響（見設計文件 6.1）
    m["dio_end"] = _safe_div(inventory, cogs) * DAYS_PER_QUARTER
    m["dso_end"] = _safe_div(receivables, revenue) * DAYS_PER_QUARTER

    m["revenue_yoy"] = _safe_div(revenue, _lag(revenue, 4)) - 1
    m["inventory_yoy"] = _safe_div(inventory, _lag(inventory, 4)) - 1
    m["receivables_yoy"] = _safe_div(receivables, _lag(receivables, 4)) - 1
    m["receivables_gap_pp"] = (m["receivables_yoy"] - m["revenue_yoy"]) * 100
    m["inventory_gap_pp"] = (m["inventory_yoy"] - m["revenue_yoy"]) * 100
    m["gross_margin_yoy_pp"] = (m["gross_margin"] - _lag(m["gross_margin"], 4)) * 100
    m["revenue_qoq"] = _safe_div(revenue, _lag(revenue, 1)) - 1
    m["gross_margin_qoq_pp"] = (m["gross_margin"] - _lag(m["gross_margin"], 1)) * 100

    avg_assets_ttm = (total_assets + _lag(total_assets, 4)) / 2
    m["accrual_ratio_ttm"] = _safe_div(_ttm(net_income) - _ttm(cfo), avg_assets_ttm)

    m["other_assets_ratio"] = _safe_div(other_assets, total_assets)
    m["other_assets_ratio_yoy_pp"] = (m["other_assets_ratio"] - _lag(m["other_assets_ratio"], 4)) * 100

    m["fcf_ttm"] = _ttm(cfo) + _ttm(capex)
    m["cash_to_short_debt"] = _safe_div(cash, short_debt)

    if prices is not None and not prices.empty:
        px = prices.reindex(idx)
        m["market_cap"] = px["close"] * px["shares_issued"]
    else:
        m["market_cap"] = np.nan
    return m.replace([np.inf, -np.inf], np.nan)


def baseline(series: pd.Series, at: pd.Timestamp, quarters: int = BASELINE_QUARTERS) -> Baseline:
    """以 ``at`` 之前連續的 ``quarters`` 季計算平均與標準差（不含當季）。"""
    name = str(series.name)
    value = series.get(at)
    value = None if value is None or pd.isna(value) else float(value)
    history = series[series.index < at].tail(quarters)
    # 歷史期間必須是緊接在當季之前、連續且無缺值的 quarters 季
    full_index = pd.date_range(end=at, periods=quarters + 1, freq="QE")[:-1]
    history = history.reindex(full_index)
    n = int(history.notna().sum())
    if n < quarters:
        return Baseline(name, value, None, None, None, n, False)
    mean = float(history.mean())
    std = float(history.std(ddof=1))
    z = None if value is None or std == 0 else (value - mean) / std
    return Baseline(name, value, mean, std, z, n, True)


def missing_core_items(wide: pd.DataFrame, at: pd.Timestamp) -> list[str]:
    if wide.empty or at not in wide.index:
        return list(CORE_ITEMS)
    row = wide.loc[at]
    return [item for item in CORE_ITEMS if item not in wide.columns or pd.isna(row.get(item))]
