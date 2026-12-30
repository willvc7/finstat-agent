"""紅旗評分引擎：依設計文件第 5 節計算 6 項指標、總分與風險等級。

全部是確定性計算，不交給 LLM。門檻集中在 config/settings.yaml 的 red_flags 區段。

三值邏輯：每個條件的結果是 True（符合）、False（不符合）或 None（資料不足，無法判斷）。
- 「或」：任一 True → True；否則有 None → None；否則 False
- 「且」：任一 False → False；否則有 None → None；否則 True
- 指標燈號：紅燈條件 True → 紅燈；否則黃燈條件 True → 黃燈；
  否則任一條件 None → 資料不足（不計分，也不算進可計算權重，避免「資料越少分數越低」）；否則綠燈
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .common.config import RedFlagSettings, Settings
from .metrics import (
    PARENT_NET_INCOME,
    TRADE_RECEIVABLE_ITEMS,
    _col,
    _lag,
    _sum_detail,
    _ttm,
    baseline,
    compute_metrics,
    load_items,
    load_prices,
)

# 報告與工具回傳一律用文字：圖示在色盲、黑白列印、貼進 Word／Excel 時無法辨識，
# 而且同一個顏色會同時代表指標燈號與風險等級（例如黃色＝黃燈＝關注），容易混淆。
LEVEL_LABELS = {"red": "紅燈", "yellow": "黃燈", "green": "正常", "insufficient": "資料不足"}

RISK_LEVELS = (  # （總分上限, 代碼, 等級, 查核建議）設計文件 5.4
    (25, "normal", "正常", "符合光電業景氣波動常態，執行例行查核程序"),
    (50, "watch", "關注", "局部指標異常，以法說會資訊或同業數據做質化確認"),
    (75, "high", "高警戒", "多項營運資金指標惡化，列為查核重點科目、擴大證實程序"),
    (100, "critical", "極高風險", "財報可能嚴重失真或面臨流動性危機，優先查核並評估繼續經營假設"),
)
DISCLAIMER = "分數代表查核優先順序，不代表舞弊或錯誤的結論。"

# 設計文件 5.5 第 3 階段：觸發後對應的查核程序
PROCEDURES: dict[str, list[str]] = {
    "inventory": [
        "存貨跌價及呆滯損失提列政策與本期提列金額",
        "期後銷售與期後售價測試（是否低於帳面成本）",
        "呆滯料件與庫齡分析；製成品比重需從財報附註人工確認",
        "存貨盤點觀察的範圍與地點",
    ],
    "receivables": [
        "應收帳款帳齡分析（逾期 90 天以上）與備抵損失",
        "前五大客戶變動與新增客戶的交易真實性",
        "期後收款測試、期末前後銷貨截止測試（cut-off）",
        "應收帳款函證",
    ],
    "accruals": [
        "淨利與營業現金流差異調節（應收、存貨、應付變動）",
        "收入認列時點與期末大額交易",
        "費用資本化政策與本期資本化金額",
    ],
    "other_assets": [
        "其他應收款、預付款項明細與對象（是否為關係人）",
        "資金貸與他人、背書保證公告與董事會決議",
        "預付設備款的資本支出承諾與驗收時程",
    ],
    "margin_divergence": [
        "營業成本歸屬與存貨成本計算（是否有成本遞延）",
        "產品組合、售價與匯率變動能否解釋毛利率上升",
        "存貨跌價迴轉金額",
    ],
    "models": [
        "Altman Z 偏低：評估繼續經營假設、債務契約（covenant）與銀行授信額度",
        "Beneish M 偏高：依貢獻最大的分項（DSRI、GMI、AQI、SGI、DEPI）追查對應科目",
    ],
}

MANUAL_CHECKS = [
    "匯率變動、產品組合變化能否解釋毛利率或業外損益的異常",
    "法說會的稼動率、訂單能見度",
    "銀行授信額度是否遭縮減",
]


# ---------------------------------------------------------------------------
# 三值邏輯
# ---------------------------------------------------------------------------


def any3(values: Iterable[bool | None]) -> bool | None:
    values = list(values)
    if any(v is True for v in values):
        return True
    return None if any(v is None for v in values) else False


def all3(values: Iterable[bool | None]) -> bool | None:
    values = list(values)
    if any(v is False for v in values):
        return False
    return None if any(v is None for v in values) else True


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) or np.isinf(v) else v


@dataclass
class Condition:
    text: str
    value: float | None
    threshold: float
    op: str  # ">", "<", ">=", "<="
    unit: str = ""
    met: bool | None = field(init=False)

    def __post_init__(self) -> None:
        self.value = _num(self.value)
        if self.value is None:
            self.met = None
        else:
            self.met = {
                ">": self.value > self.threshold,
                "<": self.value < self.threshold,
                ">=": self.value >= self.threshold,
                "<=": self.value <= self.threshold,
            }[self.op]

    def as_dict(self) -> dict[str, Any]:
        return {
            "condition": self.text,
            "value": None if self.value is None else round(self.value, 4),
            "threshold": self.threshold,
            "unit": self.unit,
            "met": self.met,
        }


@dataclass
class Indicator:
    no: int
    key: str
    name: str
    weight: float
    logic: str
    red: bool | None
    yellow: bool | None
    conditions: list[Condition]
    annotations: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def level(self) -> str:
        if self.red is True:
            return "red"
        if self.yellow is True:
            return "yellow"
        if self.red is None or self.yellow is None:
            return "insufficient"
        return "green"

    @property
    def points(self) -> float | None:
        return {"red": self.weight, "yellow": self.weight / 2, "green": 0.0}.get(self.level)

    def as_dict(self) -> dict[str, Any]:
        notes = list(self.annotations)
        if self.level == "yellow" and self.red is None:
            notes.append("紅燈條件因資料不足無法判斷，至少為黃燈。")
        return {
            "no": self.no,
            "key": self.key,
            "name": self.name,
            "weight": self.weight,
            "level": self.level,
            "level_label": LEVEL_LABELS[self.level],
            "points": self.points,
            "logic": self.logic,
            "conditions": [c.as_dict() for c in self.conditions],
            "annotations": notes,
            "evidence": self.evidence,
        }


# ---------------------------------------------------------------------------
# 資料準備
# ---------------------------------------------------------------------------


@dataclass
class CompanyData:
    stock_id: str
    name: str
    wide: pd.DataFrame
    prices: pd.DataFrame
    metrics: pd.DataFrame


def load_company(con: duckdb.DuckDBPyConnection, stock_id: str) -> CompanyData | None:
    wide = load_items(con, stock_id)
    if wide.empty:
        return None
    prices = load_prices(con, stock_id)
    row = con.execute("SELECT stock_name FROM companies WHERE stock_id = ?", [stock_id]).fetchone()
    return CompanyData(stock_id, row[0] if row else stock_id, wide, prices, compute_metrics(wide, prices))


@dataclass
class PeerGroup:
    name: str
    members: list[str]
    peers: dict[str, CompanyData]  # 群組中在分析基準季有資料的其他公司


def load_groups(con: duckdb.DuckDBPyConnection) -> dict[str, list[str]]:
    return {g: list(m) for g, m in con.execute(
        "SELECT group_name, list(stock_id ORDER BY stock_id) FROM peer_groups GROUP BY 1 ORDER BY 1").fetchall()}


def select_peer_group(
    groups: Mapping[str, Sequence[str]], data: Mapping[str, CompanyData], stock_id: str, at: pd.Timestamp
) -> PeerGroup | None:
    """公司屬於多個群組時，選 at 這一季「實際有資料」的同業最多的群組；家數相同時依群組名稱排序取第一個。

    detect_red_flags、analyze_peers 與驗證腳本都用這個函式，確保比較的是同一批同業。
    """
    candidates = [
        PeerGroup(name, list(members), {
            sid: data[sid] for sid in members if sid != stock_id and sid in data and at in data[sid].wide.index
        })
        for name, members in groups.items() if stock_id in members
    ]
    return min(candidates, key=lambda g: (-len(g.peers), g.name)) if candidates else None


def load_peer_group(con: duckdb.DuckDBPyConnection, stock_id: str, at: pd.Timestamp) -> PeerGroup | None:
    groups = {name: members for name, members in load_groups(con).items() if stock_id in members}
    ids = sorted({sid for members in groups.values() for sid in members} - {stock_id})
    data = {sid: d for sid in ids if (d := load_company(con, sid)) is not None}
    return select_peer_group(groups, data, stock_id, at)


def load_peers(
    con: duckdb.DuckDBPyConnection, stock_id: str, min_peer_count: int, at: pd.Timestamp
) -> tuple[str | None, dict[str, CompanyData]]:
    """回傳同業群組名稱與可比較的同業；at 這一季（含本公司）不足 min_peer_count 家時不提供同業。"""
    group = load_peer_group(con, stock_id, at)
    if group is None:
        return None, {}
    return group.name, group.peers if len(group.peers) + 1 >= min_peer_count else {}


def _at(series: pd.Series, at: pd.Timestamp, back: int = 0) -> float | None:
    """at 往前 back 季（必須是連續的季別）的數值。"""
    target = at - pd.offsets.QuarterEnd(back) if back else at
    return _num(series.get(target))


# ---------------------------------------------------------------------------
# Beneish M-Score（5 變數版）與 Altman Z-Score
# ---------------------------------------------------------------------------

BENEISH_COEF = {"DSRI": 0.823, "GMI": 0.906, "AQI": 0.593, "SGI": 0.717, "DEPI": 0.107}
BENEISH_INTERCEPT = -6.065
ALTMAN_COEF = {"X1": 1.2, "X2": 1.4, "X3": 3.3, "X4": 0.6, "X5": 1.0}


def beneish(wide: pd.DataFrame, at: pd.Timestamp) -> dict[str, Any]:
    """近 4 季 vs 前 4 季（需連續 8 季）。回傳 {"m": 值或 None, "components": ..., "reason": 無法計算的原因}。"""
    rev_ttm = _ttm(_col(wide, "Revenue"))
    cogs_ttm = _ttm(_col(wide, "CostOfGoodsSold"))
    dep_ttm = _ttm(_col(wide, "Depreciation"))
    receivables = _sum_detail(wide, TRADE_RECEIVABLE_ITEMS).where(_col(wide, "AccountsReceivableNet").notna())
    hard = _col(wide, "CurrentAssets") + _col(wide, "PropertyPlantAndEquipment") + _col(wide, "RightOfUseAsset", True)
    soft_share = 1 - hard / _col(wide, "TotalAssets")
    # DEPI 資產基礎：折舊費用含使用權資產折舊（使用者 2026/12/08 確認），分母同步加入使用權資產
    ppe = _col(wide, "PropertyPlantAndEquipment") + _col(wide, "RightOfUseAsset", True)

    s1, s0 = _at(rev_ttm, at), _num(_lag(rev_ttm, 4).get(at))
    c1, c0 = _at(cogs_ttm, at), _num(_lag(cogs_ttm, 4).get(at))
    d1, d0 = _at(dep_ttm, at), _num(_lag(dep_ttm, 4).get(at))
    ar1, ar0 = _at(receivables, at), _num(_lag(receivables, 4).get(at))
    q1, q0 = _at(soft_share, at), _num(_lag(soft_share, 4).get(at))
    p1, p0 = _at(ppe, at), _num(_lag(ppe, 4).get(at))
    inputs = [s1, s0, c1, c0, d1, d0, ar1, ar0, q1, q0, p1, p0]
    if any(v is None for v in inputs):
        return {"m": None, "components": None, "reason": "需要連續 8 季的營收、營業成本、折舊與期末應收帳款、資產資料"}
    gm1, gm0 = (s1 - c1) / s1, (s0 - c0) / s0
    if gm1 <= 0 or gm0 <= 0:
        return {"m": None, "components": None, "reason": "近 4 季或前 4 季毛利率為負，GMI 無經濟意義"}
    if ar0 <= 0 or q0 <= 0 or d1 <= 0 or d0 <= 0:
        return {"m": None, "components": None, "reason": "前期應收帳款、非硬資產比重或折舊為 0，比值無法計算"}
    comp = {
        "DSRI": (ar1 / s1) / (ar0 / s0),
        "GMI": gm0 / gm1,
        "AQI": q1 / q0,
        "SGI": s1 / s0,
        "DEPI": (d0 / (d0 + p0)) / (d1 / (d1 + p1)),
    }
    m = BENEISH_INTERCEPT + sum(BENEISH_COEF[k] * v for k, v in comp.items())
    contrib = {k: BENEISH_COEF[k] * (v - 1) for k, v in comp.items()}  # 相對「各項 = 1」的增量
    return {
        "m": m,
        "components": {k: round(v, 4) for k, v in comp.items()},
        "largest_component": max(contrib, key=contrib.get),
        "reason": None,
    }


RECLASS_MIN_SHARE = 0.02  # 無法用淨利解釋的保留盈餘變動 ＞ 總資產 2% 才檢查（回測見設計文件 5.7）


def retained_earnings_reclass(wide: pd.DataFrame, at: pd.Timestamp) -> dict[str, float] | None:
    """偵測保留盈餘的重分類（股份轉換、減資彌補虧損、盈餘轉增資、資本公積彌補虧損）。

    未解釋變動 ＝ 保留盈餘變動 − 本季歸屬母公司淨利；若大部分被「資本公積 ＋ 股本」反向抵銷，視為重分類。
    先扣掉淨利，才不會把「獲利累積剛好碰上現金減資」誤判為重分類（例如瑞儀 2026Q3）。
    沒有歸屬母公司淨利科目時，以合併本期淨利近似；當季淨利缺值時無法判斷，不視為 0。
    """
    re_ = _col(wide, "RetainedEarnings")
    ni = _col(wide, PARENT_NET_INCOME if PARENT_NET_INCOME in wide else "IncomeAfterTaxes")
    re1, re0 = _at(re_, at), _at(re_, at, 1)
    ta, ni1 = _at(_col(wide, "TotalAssets"), at), _at(ni, at)
    if re1 is None or re0 is None or ni1 is None or not ta:
        return None
    unexplained = (re1 - re0) - ni1
    d_cs = (_at(_col(wide, "CapitalSurplus", True), at) or 0.0) - (_at(_col(wide, "CapitalSurplus", True), at, 1) or 0.0)
    d_cap = (_at(_col(wide, "CapitalStock", True), at) or 0.0) - (_at(_col(wide, "CapitalStock", True), at, 1) or 0.0)
    if abs(unexplained) > RECLASS_MIN_SHARE * ta and abs(unexplained + d_cs + d_cap) < 0.5 * abs(unexplained):
        return {"unexplained": unexplained, "d_capital_surplus": d_cs, "d_capital_stock": d_cap}
    return None


def altman(
    wide: pd.DataFrame, prices: pd.DataFrame, at: pd.Timestamp, name: str, tolerance: float
) -> dict[str, Any]:
    """Altman Z-Score（1968 上市製造業版）。市值 ＝ 季末收盤價 × 已發行股數（不假設面額）。"""
    review: list[str] = []
    ta = _at(_col(wide, "TotalAssets"), at)
    ca, cl = _at(_col(wide, "CurrentAssets"), at), _at(_col(wide, "CurrentLiabilities"), at)
    re_, tl = _at(_col(wide, "RetainedEarnings"), at), _at(_col(wide, "Liabilities"), at)
    ebit = _at(_ttm(_col(wide, "PreTaxIncome") + _col(wide, "InterestExpense", True)), at)
    sales = _at(_ttm(_col(wide, "Revenue")), at)
    capital = _at(_col(wide, "OrdinaryShare"), at) or _at(_col(wide, "CapitalStock"), at)

    close = shares = None
    if not prices.empty and at in prices.index:
        close, shares = _num(prices.at[at, "close"]), _num(prices.at[at, "shares_issued"])
    share_source = "已發行股數（FinMind NumberOfSharesIssued）"
    if close is not None and shares is None and capital:
        shares = capital / 10
        share_source = "股本 ÷ 10（取不到已發行股數，假設面額 10 元）"
        review.append("已發行股數缺值，改用股本 ÷ 10 估算市值，請人工確認面額。")
    elif shares is not None and capital:
        diff = abs(shares / (capital / 10) - 1)
        if diff > tolerance:
            review.append(f"已發行股數與「股本 ÷ 10」差異 {diff:.1%}，可能為彈性面額或股本變動，請人工確認市值。")
    if "-KY" in name or "*" in name:
        review.append("公司簡稱含 -KY 或 *，面額可能不是 10 元，請人工確認市值。")

    mve = close * shares if close is not None and shares is not None else None
    inputs = [ta, ca, cl, re_, tl, ebit, sales, mve]
    if any(v is None for v in inputs) or not ta or not tl:
        missing = "季末股價或股數" if mve is None else "資產負債表或近 4 季損益"
        return {"z": None, "components": None, "reason": f"缺少{missing}", "needs_review": review}
    comp = {"X1": (ca - cl) / ta, "X2": re_ / ta, "X3": ebit / ta, "X4": mve / tl, "X5": sales / ta}
    z = sum(ALTMAN_COEF[k] * v for k, v in comp.items())

    notes = []
    reclass = retained_earnings_reclass(wide, at)
    if reclass:
        notes.append(
            f"保留盈餘較上季變動中，有 {reclass['unexplained'] / 1e8:+,.1f} 億元無法用本季淨利解釋，"
            f"且被資本公積與股本反向抵銷（資本公積 {reclass['d_capital_surplus'] / 1e8:+,.1f} 億、股本 {reclass['d_capital_stock'] / 1e8:+,.1f} 億），"
            "可能是股份轉換、減資彌補虧損或盈餘轉增資等重分類；X2（保留盈餘 ÷ 總資產）不具可比性，請人工判斷 Z 值。"
        )
    return {
        "z": z,
        "components": {k: round(v, 4) for k, v in comp.items()},
        "market_cap": mve,
        "share_source": share_source,
        "reason": None,
        "needs_review": review,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# 6 項指標
# ---------------------------------------------------------------------------


def _z(series: pd.Series, at: pd.Timestamp, quarters: int) -> float | None:
    return baseline(series, at, quarters).z


def ind_inventory(c: CompanyData, at, rf: RedFlagSettings, peers: dict[str, CompanyData], group: str | None,
                  min_peer: int) -> Indicator:
    t = lambda k: rf.t("inventory", k)  # noqa: E731
    col = "dio" if rf.turnover_basis == "average" else "dio_end"
    m = c.metrics
    b = baseline(m[col], at, rf.baseline_quarters)
    gap = _at(m["inventory_gap_pp"], at)
    conds_yellow = [Condition(f"DIO 高於近 {rf.baseline_quarters} 季均值 {t('yellow_sigma')}σ", b.z, t("yellow_sigma"), ">", "σ")]
    notes: list[str] = []
    peer_values = {sid: v for sid, d in peers.items() if (v := _at(d.metrics[col], at)) is not None}
    evidence: dict[str, Any] = {"dio": b.value, "dio_mean": b.mean, "dio_std": b.std, "inventory_gap_pp": gap}
    if len(peer_values) + 1 >= min_peer and b.value is not None:
        median = float(np.median(list(peer_values.values())))
        conds_yellow.append(Condition(f"DIO 高於同業中位數 {t('peer_premium'):.0%}（{group}）",
                                      b.value / median - 1 if median > 0 else None, t("peer_premium"), ">", "倍數差"))
        evidence["peer_dio_median"] = median
        evidence["peer_dio"] = peer_values
        if len(peer_values) < 3:
            notes.append(f"同業樣本偏少：只有 {len(peer_values)} 家同業（不含本公司），中位數容易受單一公司影響。")
    else:
        notes.append(f"同業不足 {min_peer} 家（含本公司）或同業缺本季資料，只用自身歷史條件（5.2 e）。")
    red_conds = [
        Condition(f"DIO 高於近 {rf.baseline_quarters} 季均值 {t('red_sigma')}σ", b.z, t("red_sigma"), ">", "σ"),
        Condition(f"存貨 YoY − 營收 YoY ＞ {t('red_gap_pp'):g} 個百分點", gap, t("red_gap_pp"), ">", "百分點"),
    ]
    ind = Indicator(
        1, "inventory", "存貨呆滯與跌價風險", rf.weights["inventory"],
        "黃燈：任一黃燈條件；紅燈：兩個紅燈條件同時成立",
        red=all3(cd.met for cd in red_conds), yellow=any3(cd.met for cd in conds_yellow),
        conditions=conds_yellow + red_conds, annotations=notes, evidence=evidence,
    )
    if ind.level in ("red", "yellow"):
        gm_yoy = _at(m["gross_margin_yoy_pp"], at)
        if gm_yoy is not None:
            ind.annotations.append(
                f"毛利率較去年同季 {gm_yoy:+.1f} 個百分點："
                + ("較符合滯銷或跌價特徵。" if gm_yoy < 0 else "較符合接單備貨，請確認訂單能見度。")
            )
        ind.annotations.append("財報沒有製成品細項，製成品比重需從財報附註人工確認。")
    return ind


def ind_receivables(c: CompanyData, at, rf: RedFlagSettings) -> Indicator:
    t = lambda k: rf.t("receivables", k)  # noqa: E731
    col = "dso" if rf.turnover_basis == "average" else "dso_end"
    m = c.metrics
    b = baseline(m[col], at, rf.baseline_quarters)
    gap = _at(m["receivables_gap_pp"], at)
    yellow = [
        Condition(f"應收帳款 YoY − 營收 YoY ＞ {t('yellow_gap_pp'):g} 個百分點", gap, t("yellow_gap_pp"), ">", "百分點"),
        Condition(f"DSO 高於近 {rf.baseline_quarters} 季均值 {t('yellow_sigma')}σ", b.z, t("yellow_sigma"), ">", "σ"),
    ]
    red = [
        Condition(f"應收帳款 YoY − 營收 YoY ＞ {t('red_gap_pp'):g} 個百分點", gap, t("red_gap_pp"), ">", "百分點"),
        Condition(f"DSO 高於近 {rf.baseline_quarters} 季均值 {t('red_sigma')}σ", b.z, t("red_sigma"), ">", "σ"),
    ]
    notes = []
    qoq = _at(m["revenue_qoq"], at)
    if rf.turnover_basis == "average" and qoq is not None and qoq < -0.15 and b.z is not None and b.z > t("yellow_sigma"):
        notes.append(f"營收季減 {qoq:.0%}：平均餘額法的 DSO 會被上一季的高應收餘額拉高，請對照期末餘額 DSO。")
    return Indicator(
        2, "receivables", "應收帳款與塞貨風險", rf.weights["receivables"], "黃燈、紅燈皆為任一條件成立",
        red=any3(cd.met for cd in red), yellow=any3(cd.met for cd in yellow), conditions=yellow + red,
        annotations=notes,
        evidence={"dso": b.value, "dso_mean": b.mean, "dso_std": b.std, "dso_end": _at(m["dso_end"], at),
                  "receivables_gap_pp": gap},
    )


def ind_accruals(c: CompanyData, at, rf: RedFlagSettings) -> Indicator:
    t = lambda k: rf.t("accruals", k)  # noqa: E731
    m = c.metrics
    acc = m["accrual_ratio_ttm"]
    yq, rq, nq = int(t("yellow_quarters")), int(t("red_quarters")), int(t("negative_cfo_quarters"))
    yellow = [Condition(f"應計比率（近 4 季）＞ {t('yellow_ratio'):.0%}" + (f"（前 {i} 季）" if i else "（本季）"),
                        _at(acc, at, i), t("yellow_ratio"), ">", "比率") for i in range(yq)]
    ni, cfo = _at(m["net_income"], at), _at(m["cfo"], at)
    yellow.append(Condition("本季營業現金流 − 淨利 ＜ 0", None if ni is None or cfo is None else cfo - ni, 0, "<", "元"))
    red_a = [Condition(f"應計比率（近 4 季）＞ {t('red_ratio'):.0%}" + (f"（前 {i} 季）" if i else "（本季）"),
                       _at(acc, at, i), t("red_ratio"), ">", "比率") for i in range(rq)]
    red_b: list[Condition] = []
    for i in range(nq):
        suffix = f"（前 {i} 季）" if i else "（本季）"
        red_b.append(Condition(f"淨利為正{suffix}", _at(m["net_income"], at, i), 0, ">", "元"))
        red_b.append(Condition(f"單季營業現金流為負{suffix}", _at(m["cfo"], at, i), 0, "<", "元"))
    return Indicator(
        3, "accruals", "獲利與現金流背離", rf.weights["accruals"],
        f"黃燈：連續 {yq} 季應計比率 ＞ {t('yellow_ratio'):.0%} 且本季營業現金流 ＜ 淨利；"
        f"紅燈：連續 {rq} 季 ＞ {t('red_ratio'):.0%}，或淨利為正但營業現金流連續 {nq} 季為負",
        red=any3([all3(cd.met for cd in red_a), all3(cd.met for cd in red_b)]),
        yellow=all3(cd.met for cd in yellow),
        conditions=yellow + red_a + red_b,
        evidence={"accrual_ratio_ttm": _at(acc, at), "net_income": ni, "cfo": cfo},
    )


def ind_other_assets(c: CompanyData, at, rf: RedFlagSettings) -> Indicator:
    t = lambda k: rf.t("other_assets", k)  # noqa: E731
    m = c.metrics
    b = baseline(m["other_assets_ratio"], at, rf.baseline_quarters)
    yoy = _at(m["other_assets_ratio_yoy_pp"], at)
    yellow = [
        Condition(f"比重高於近 {rf.baseline_quarters} 季均值 {t('yellow_sigma')}σ", b.z, t("yellow_sigma"), ">", "σ"),
        Condition(f"比重較去年同季增加 ＞ {t('yellow_yoy_pp'):g} 個百分點", yoy, t("yellow_yoy_pp"), ">", "百分點"),
    ]
    red = [
        Condition(f"比重高於近 {rf.baseline_quarters} 季均值 {t('red_sigma')}σ", b.z, t("red_sigma"), ">", "σ"),
        Condition(f"比重較去年同季增加 ＞ {t('red_yoy_pp'):g} 個百分點", yoy, t("red_yoy_pp"), ">", "百分點"),
    ]
    items = ("OtherReceivable", "OtherReceivablesDueFromRelatedParties", "Prepayments", "OtherCurrentAssets")
    composition = {i: _at(_col(c.wide, i, True), at) for i in items}
    return Indicator(
        4, "other_assets", "其他應收與預付比重異常", rf.weights["other_assets"], "黃燈、紅燈皆為任一條件成立",
        red=any3(cd.met for cd in red), yellow=any3(cd.met for cd in yellow), conditions=yellow + red,
        evidence={"ratio": b.value, "ratio_mean": b.mean, "ratio_std": b.std, "yoy_pp": yoy, "composition": composition},
    )


def ind_margin_divergence(c: CompanyData, at, rf: RedFlagSettings) -> Indicator:
    t = lambda k: rf.t("margin_divergence", k)  # noqa: E731
    m = c.metrics
    qoq, gm = _at(m["revenue_qoq"], at), _at(m["gross_margin_qoq_pp"], at)
    yellow = [Condition(f"營收季減 ＞ {-t('yellow_revenue_qoq'):.0%}", qoq, t("yellow_revenue_qoq"), "<", "比率"),
              Condition(f"毛利率較上季上升 ＞ {t('yellow_margin_pp'):g} 個百分點", gm, t("yellow_margin_pp"), ">", "百分點")]
    red = [Condition(f"營收季減 ＞ {-t('red_revenue_qoq'):.0%}", qoq, t("red_revenue_qoq"), "<", "比率"),
           Condition(f"毛利率較上季上升 ＞ {t('red_margin_pp'):g} 個百分點", gm, t("red_margin_pp"), ">", "百分點")]
    return Indicator(
        5, "margin_divergence", "毛利率與營收背離", rf.weights["margin_divergence"],
        "黃燈、紅燈皆為兩個條件同時成立（以營收代替稼動率）",
        red=all3(cd.met for cd in red), yellow=all3(cd.met for cd in yellow), conditions=yellow + red,
        evidence={"revenue_qoq": qoq, "gross_margin_qoq_pp": gm},
    )


def ind_models(c: CompanyData, at, rf: RedFlagSettings) -> tuple[Indicator, dict[str, Any], dict[str, Any]]:
    b = beneish(c.wide, at)
    z = altman(c.wide, c.prices, at, c.name, rf.t("altman", "share_count_tolerance"))
    yellow = [Condition(f"Beneish M ＞ {rf.t('beneish', 'yellow')}", b["m"], rf.t("beneish", "yellow"), ">"),
              Condition(f"Altman Z ≦ {rf.t('altman', 'yellow')}", z["z"], rf.t("altman", "yellow"), "<=")]
    red = [Condition(f"Beneish M ＞ {rf.t('beneish', 'red')}", b["m"], rf.t("beneish", "red"), ">"),
           Condition(f"Altman Z ＜ {rf.t('altman', 'red')}", z["z"], rf.t("altman", "red"), "<")]
    notes = [f"Beneish 無法計算：{b['reason']}" for _ in [0] if b["reason"]]
    notes += [f"Altman 無法計算：{z['reason']}" for _ in [0] if z["reason"]]
    notes += z.get("notes", [])
    if b["m"] is not None and b["m"] > rf.t("beneish", "yellow"):
        notes.append(f"Beneish 貢獻最大的分項：{b['largest_component']}。")
    notes.append("Beneish 用 5 變數版；AQI 的硬資產加入使用權資產（台股調整，見設計文件 5.2 g）。")
    ind = Indicator(
        6, "models", "綜合量化模型（Beneish M、Altman Z）", rf.weights["models"],
        "M 或 Z 任一達紅燈即紅燈；任一達黃燈即黃燈（5.2 i）",
        red=any3(cd.met for cd in red), yellow=any3(cd.met for cd in yellow), conditions=yellow + red,
        annotations=notes,
        evidence={"beneish_m": b["m"], "altman_z": z["z"]},
    )
    return ind, b, z


# ---------------------------------------------------------------------------
# 總評
# ---------------------------------------------------------------------------


def risk_level(score: float) -> dict[str, str]:
    for upper, code, label, advice in RISK_LEVELS:
        if score <= upper:
            return {"code": code, "label": label, "advice": advice}
    raise ValueError(score)


def apply_red_floor(level: dict[str, Any], score: float, floor: str, reds: list[Indicator]) -> dict[str, Any]:
    """任一指標亮紅燈時，等級至少為 floor（設計文件 5.4 補充規則）。

    單一指標紅燈最多 25 分，照總分會落在「正常」；但紅燈代表該科目已達極端偏離，等級用語不應是「正常」。
    """
    codes = [code for _, code, _, _ in RISK_LEVELS]
    if codes.index(level["code"]) >= codes.index(floor):
        return level
    _, code, label, advice = RISK_LEVELS[codes.index(floor)]
    names = "、".join(f"指標{i.no}" for i in reds)
    return {
        "code": code,
        "label": label,
        "advice": advice,
        "score_level": level["label"],
        "adjusted_reason": f"總分 {score:g} 分對應「{level['label']}」，但{names}亮紅燈，依規則調升為「{label}」。",
    }


def assess(
    c: CompanyData,
    at: pd.Timestamp,
    settings: Settings,
    peers: dict[str, CompanyData] | None = None,
    group: str | None = None,
) -> dict[str, Any]:
    """計算單一公司在 at 這一季的紅旗評分（不含 I/O，方便驗證腳本逐季重算）。"""
    rf = settings.red_flags
    ind6, ben, alt = ind_models(c, at, rf)
    indicators = [
        ind_inventory(c, at, rf, peers or {}, group, settings.peers.min_peer_count),
        ind_receivables(c, at, rf),
        ind_accruals(c, at, rf),
        ind_other_assets(c, at, rf),
        ind_margin_divergence(c, at, rf),
        ind6,
    ]
    computable = [i for i in indicators if i.level != "insufficient"]
    computable_weight = sum(i.weight for i in computable)
    score = sum(i.points for i in computable)
    review = list(alt.get("needs_review", []))
    if computable_weight < rf.min_computable_weight:
        review.insert(0, f"可計算權重只有 {computable_weight:g}／100（低於 {rf.min_computable_weight:g}），不給風險等級。")
    level = risk_level(score) if computable_weight >= rf.min_computable_weight else None
    reds = [i for i in indicators if i.level == "red"]
    floor_reds = [i for i in reds if i.key not in rf.red_light_floor_exclude]
    if level is not None and floor_reds:
        level = apply_red_floor(level, score, rf.red_light_min_level, floor_reds)
    excluded = [i for i in reds if i.key in rf.red_light_floor_exclude]
    if level is not None and excluded and "adjusted_reason" not in level:
        names = "、".join(f"指標{i.no}" for i in excluded)
        level = {**level, "note": f"{names}亮紅燈，但依規則不單獨調升等級（M／Z 在資本密集產業常長期偏低）；"
                                  "仍照常計分並列出查核程序，請搭配同業比較判讀。"}
    triggered = [i for i in indicators if i.level in ("red", "yellow")]
    m = c.metrics
    return {
        "as_of": str(at.date()),
        "total_score": score,
        "computable_weight": computable_weight,
        "risk_level": level,
        "score_is_lower_bound": computable_weight < 100,
        "indicators": [i.as_dict() for i in indicators],
        "models": {
            "beneish": {"m": ben["m"], "components": ben["components"], "reason": ben["reason"],
                        "thresholds": {"yellow": rf.t("beneish", "yellow"), "red": rf.t("beneish", "red")}},
            "altman": {"z": alt["z"], "components": alt["components"], "reason": alt["reason"],
                       "market_cap": alt.get("market_cap"), "share_source": alt.get("share_source"),
                       "thresholds": {"yellow": rf.t("altman", "yellow"), "red": rf.t("altman", "red")}},
        },
        "audit_focus": [
            {"indicator": f"{i.no}. {i.name}", "level": LEVEL_LABELS[i.level], "procedures": PROCEDURES[i.key]}
            for i in sorted(triggered, key=lambda i: (i.level != "red", -i.weight))
        ],
        "liquidity": {  # 第 4 階段：不計分，列在報告
            "fcf_ttm": _num(m["fcf_ttm"].get(at)),
            "cash_to_short_debt": _num(m["cash_to_short_debt"].get(at)),
        },
        "needs_review": review,
        "manual_checks": MANUAL_CHECKS,
        "turnover_basis": rf.turnover_basis,
        "disclaimer": DISCLAIMER,
    }


def flag_levels(result: dict[str, Any]) -> dict[int, str]:
    """{指標編號: 燈號}，驗證腳本用。"""
    return {i["no"]: i["level"] for i in result["indicators"]}
