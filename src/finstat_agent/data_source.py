"""財報資料來源：從 FinMind 抓取、整理成單季數字，存進本機 DuckDB。

設計重點：
- MCP 工具只讀本機資料庫，不在對話中即時呼叫外部 API：結果可重現，Demo 不怕網路或額度問題。
- 三張報表的口徑不同，入庫前統一成「單季」：
  - 綜合損益表（IS）：FinMind 已提供單季數字（含由全年推算的第 4 季）。
  - 資產負債表（BS）：期末餘額，不需拆分。
  - 現金流量表（CF）：FinMind 提供的是**年度累計**數字，必須自行拆成單季：
    單季 = 本期累計 − 同年度上一季累計；第 1 季直接採用累計值。
    同年度上一季缺資料時，該季單季值記為 NULL，不猜測。
- 一次抓取以「整年」為單位（起始日調整到該年 1 月 1 日），確保累計數拆分有第 1 季可用。
- 重抓時以最新抓取的數字取代舊資料（處理財報重編），並記錄抓取時間；
  只取代本次有回傳的期間，API 回傳空資料或漏掉部分期間時保留既有資料。
- 公司代號沿革（例如改組為投資控股公司）：原始資料按各自代號保存在 financial_items；
  另建 lineage_items，把舊代號的歷史接在新代號之前。MCP 工具一律讀 analysis_items 檢視表。
  新代號第一份財報的損益表是**年度累計數**（FinMind 沒有同代號的前幾季可拆），
  需用舊代號同年度前幾季的單季數字拆回單季。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .restatement import MopsClient, apply_restatements, init_restatement_tables

STATEMENT_DATASETS: dict[str, str] = {
    "IS": "TaiwanStockFinancialStatements",  # 綜合損益表（單季）
    "BS": "TaiwanStockBalanceSheet",  # 資產負債表（期末餘額）
    "CF": "TaiwanStockCashFlowsStatement",  # 現金流量表（年度累計）
}
INFO_DATASET = "TaiwanStockInfo"
PRICE_DATASET = "TaiwanStockPrice"
SHARES_DATASET = "TaiwanStockShareholding"  # 含已發行股數 NumberOfSharesIssued

QUARTER_END_MONTH_DAY = {(3, 31), (6, 30), (9, 30), (12, 31)}
PRICE_LOOKBACK_DAYS = 10  # 季末前若連續停牌超過此天數，不使用過舊的收盤價

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS companies (
    stock_id            VARCHAR PRIMARY KEY,
    stock_name          VARCHAR NOT NULL,
    market              VARCHAR,              -- twse（上市）、tpex（上櫃）等
    industry_categories VARCHAR,              -- 可能有多個，以「;」分隔
    info_date           DATE,
    fetched_at          TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS peer_groups (
    group_name VARCHAR NOT NULL,
    stock_id   VARCHAR NOT NULL,
    PRIMARY KEY (group_name, stock_id)
);

CREATE TABLE IF NOT EXISTS financial_items (
    stock_id   VARCHAR NOT NULL,
    period_end DATE    NOT NULL,
    statement  VARCHAR NOT NULL CHECK (statement IN ('IS', 'BS', 'CF')),
    item       VARCHAR NOT NULL,              -- FinMind 英文科目代碼，例如 Revenue
    item_name  VARCHAR,                       -- 中文科目名稱，例如 營業收入
    value      DOUBLE,                        -- 單季（IS、CF）或期末餘額（BS）；無法計算時為 NULL
    value_ytd  DOUBLE,                        -- 只有 CF：原始年度累計數
    fetched_at TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_id, period_end, statement, item)
);
CREATE INDEX IF NOT EXISTS idx_items_item ON financial_items (item, period_end);

CREATE TABLE IF NOT EXISTS quarter_prices (
    stock_id   VARCHAR NOT NULL,
    period_end DATE    NOT NULL,
    trade_date DATE    NOT NULL,              -- 季末當天或之前最後一個交易日
    close      DOUBLE  NOT NULL CHECK (close > 0),
    fetched_at TIMESTAMP NOT NULL,
    shares_issued DOUBLE,                     -- 季末當天或之前最後一筆已發行股數（不假設面額）
    PRIMARY KEY (stock_id, period_end)
);

CREATE TABLE IF NOT EXISTS stock_lineage (
    successor_id   VARCHAR PRIMARY KEY,       -- 新代號（分析時使用）
    predecessor_id VARCHAR NOT NULL UNIQUE,   -- 舊代號
    effective_date DATE    NOT NULL,
    note           VARCHAR
);

-- 新代號的接續資料：舊代號歷史 + 新代號自己的財報（單季口徑已修正）
CREATE TABLE IF NOT EXISTS lineage_items (
    stock_id        VARCHAR NOT NULL,         -- 新代號
    period_end      DATE    NOT NULL,
    statement       VARCHAR NOT NULL CHECK (statement IN ('IS', 'BS', 'CF')),
    item            VARCHAR NOT NULL,
    item_name       VARCHAR,
    value           DOUBLE,
    value_ytd       DOUBLE,
    fetched_at      TIMESTAMP NOT NULL,
    source_stock_id VARCHAR NOT NULL,         -- 這筆數字實際來自哪個代號
    PRIMARY KEY (stock_id, period_end, statement, item)
);

CREATE TABLE IF NOT EXISTS fetch_log (
    fetched_at TIMESTAMP NOT NULL,
    stock_id   VARCHAR,
    dataset    VARCHAR NOT NULL,
    status     VARCHAR NOT NULL CHECK (status IN ('ok', 'empty', 'error')),
    rows       INTEGER NOT NULL,
    message    VARCHAR
);
"""

# MCP 工具讀取用的檢視表：有沿革的新代號改用接續資料，其他公司直接用原始資料。
VIEWS_SQL = """
CREATE OR REPLACE VIEW analysis_items AS
SELECT stock_id, period_end, statement, item, item_name, value, value_ytd, fetched_at,
       stock_id AS source_stock_id
FROM financial_items
WHERE stock_id NOT IN (SELECT successor_id FROM stock_lineage)
UNION ALL
SELECT stock_id, period_end, statement, item, item_name, value, value_ytd, fetched_at, source_stock_id
FROM lineage_items;

CREATE OR REPLACE VIEW analysis_prices AS
SELECT stock_id, period_end, trade_date, close, shares_issued, stock_id AS source_stock_id
FROM quarter_prices
WHERE stock_id NOT IN (SELECT successor_id FROM stock_lineage)
UNION ALL
SELECT l.successor_id, q.period_end, q.trade_date, q.close, q.shares_issued, q.stock_id
FROM stock_lineage l
JOIN quarter_prices q ON q.stock_id = l.successor_id
UNION ALL
SELECT l.successor_id, q.period_end, q.trade_date, q.close, q.shares_issued, q.stock_id
FROM stock_lineage l
JOIN quarter_prices q ON q.stock_id = l.predecessor_id
WHERE q.period_end < l.effective_date
  AND q.period_end NOT IN (SELECT period_end FROM quarter_prices WHERE stock_id = l.successor_id);
"""

NON_ADDITIVE_ITEMS = {"EPS"}  # 每股盈餘不能用加減拆單季


class FinMindError(RuntimeError):
    """FinMind 回傳錯誤（額度用完、參數錯誤、網路問題等）。"""


Fetcher = Callable[[str, Mapping[str, str], float], bytes]


def _urllib_fetch(url: str, headers: Mapping[str, str], timeout: float) -> bytes:
    request = urllib.request.Request(url, headers=dict(headers))
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 — URL 來自設定檔
        return response.read()


class FinMindClient:
    """FinMind v4 API 的最小封裝。token 以 Authorization header 傳送，不放進 URL。"""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        timeout: float = 30.0,
        min_interval: float = 1.0,
        fetch: Fetcher | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url
        self.token = token or None
        self.timeout = timeout
        self.min_interval = min_interval
        self._fetch = fetch or _urllib_fetch
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None
        self.calls = 0

    def get(self, dataset: str, **params: str) -> list[dict[str, Any]]:
        if self._last_call is not None:
            wait = self.min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        query = urllib.parse.urlencode({"dataset": dataset, **params})
        url = f"{self.base_url}?{query}"
        headers = {"User-Agent": "finstat-agent/0.1"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        self._last_call = self._clock()
        self.calls += 1
        try:
            body = self._fetch(url, headers, self.timeout)
        except urllib.error.HTTPError as exc:
            hint = "（可能是額度用完，請稍後再試或設定 FinMind token）" if exc.code in (402, 429) else ""
            raise FinMindError(f"{dataset} HTTP {exc.code}{hint}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise FinMindError(f"{dataset} 連線失敗：{exc}") from exc

        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise FinMindError(f"{dataset} 回傳的不是 JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") != 200:
            msg = payload.get("msg") if isinstance(payload, dict) else payload
            raise FinMindError(f"{dataset} 回傳錯誤：{msg}")
        data = payload.get("data")
        if not isinstance(data, list):
            raise FinMindError(f"{dataset} 回傳格式不符：缺少 data 陣列")
        return data


# ---------------------------------------------------------------------------
# 資料整理（純函式，可獨立測試）
# ---------------------------------------------------------------------------


def year_start(start_date: str) -> str:
    """把起始日調整到該年 1 月 1 日，確保現金流量表拆單季時有第 1 季。"""
    return f"{start_date[:4]}-01-01"


def statement_frame(rows: Iterable[Mapping[str, Any]], statement: str) -> pd.DataFrame:
    """把 FinMind 長格式資料整理成 financial_items 的欄位。

    - 資產負債表的 ``*_per`` 是占總資產百分比，屬衍生數字，不入庫。
    - 期末日必須是季末（3/31、6/30、9/30、12/31），否則拋出 ValueError，
      避免非曆年制或格式異常的資料被誤當成一般季度處理。
    - 同一期同一科目重複時保留最後一筆（API 回傳順序中較新的版本）。
    """
    if statement not in STATEMENT_DATASETS:
        raise ValueError(f"未知的報表代碼：{statement}")
    columns = ["stock_id", "period_end", "statement", "item", "item_name", "value"]
    records = [
        {
            "stock_id": str(r["stock_id"]),
            "period_end": str(r["date"]),
            "statement": statement,
            "item": str(r["type"]),
            "item_name": r.get("origin_name"),
            "value": r.get("value"),
        }
        for r in rows
        if not str(r.get("type", "")).endswith("_per")
    ]
    if not records:
        return pd.DataFrame(columns=columns)

    df = pd.DataFrame.from_records(records, columns=columns)
    df["period_end"] = pd.to_datetime(df["period_end"], format="%Y-%m-%d").dt.date
    df["value"] = pd.to_numeric(df["value"], errors="coerce").astype("float64")

    bad = sorted({d for d in df["period_end"] if (d.month, d.day) not in QUARTER_END_MONTH_DAY})
    if bad:
        raise ValueError(f"{statement} 有非季末的期末日：{', '.join(map(str, bad))}")

    return df.drop_duplicates(["stock_id", "period_end", "item"], keep="last").reset_index(drop=True)


def decumulate_ytd(df: pd.DataFrame) -> pd.DataFrame:
    """把年度累計數拆成單季數。

    回傳新增 ``value_ytd``（原始累計）與 ``value``（單季）的 DataFrame。
    第 1 季：單季 = 累計；第 n 季：單季 = 本季累計 − 同年度第 n−1 季累計。
    同年度上一季不存在或累計值缺漏時，單季值為 NaN（不猜測）。
    """
    out = df.copy()
    out["value_ytd"] = out["value"].astype("float64")
    if out.empty:
        out["value"] = pd.Series(dtype="float64")
        return out

    period = pd.to_datetime(out["period_end"])
    out["_year"] = period.dt.year
    out["_quarter"] = period.dt.month // 3
    out = out.sort_values(["stock_id", "item", "_year", "_quarter"]).reset_index(drop=True)

    grp = out.groupby(["stock_id", "item", "_year"], sort=False)
    prev_q = grp["_quarter"].shift(1)
    prev_ytd = grp["value_ytd"].shift(1)

    is_q1 = out["_quarter"] == 1
    has_prev = (prev_q == out["_quarter"] - 1) & prev_ytd.notna()
    out["value"] = np.where(
        is_q1,
        out["value_ytd"],
        np.where(has_prev, out["value_ytd"] - prev_ytd, np.nan),
    )
    return out.drop(columns=["_year", "_quarter"])


def quarter_end_closes(
    rows: Iterable[Mapping[str, Any]],
    period_ends: Iterable[date],
    lookback_days: int = PRICE_LOOKBACK_DAYS,
) -> pd.DataFrame:
    """取每個季末當天或之前最後一個交易日的收盤價（季末常是假日）。

    距離季末超過 ``lookback_days`` 天都沒有交易（例如長期停牌）時不提供價格，
    避免用過舊的股價計算市值。
    """
    columns = ["stock_id", "period_end", "trade_date", "close"]
    prices = pd.DataFrame.from_records(
        [
            {"stock_id": str(r["stock_id"]), "trade_date": str(r["date"]), "close": r.get("close")}
            for r in rows
        ],
        columns=["stock_id", "trade_date", "close"],
    )
    if prices.empty:
        return pd.DataFrame(columns=columns)
    prices["trade_date"] = pd.to_datetime(prices["trade_date"], format="%Y-%m-%d").dt.date
    prices["close"] = pd.to_numeric(prices["close"], errors="coerce")
    prices = prices[prices["close"] > 0].sort_values("trade_date")

    out = []
    for stock_id, sub in prices.groupby("stock_id"):
        dates = sub["trade_date"].tolist()
        closes = sub["close"].tolist()
        for pe in sorted(set(period_ends)):
            idx = int(np.searchsorted(np.array(dates, dtype="datetime64[D]"), np.datetime64(pe), side="right")) - 1
            if idx < 0:
                continue
            if (pe - dates[idx]).days > lookback_days:
                continue
            out.append({"stock_id": stock_id, "period_end": pe, "trade_date": dates[idx], "close": float(closes[idx])})
    return pd.DataFrame.from_records(out, columns=columns)


def quarter_end_shares(
    rows: Iterable[Mapping[str, Any]],
    period_ends: Iterable[date],
    lookback_days: int = 31,
) -> pd.DataFrame:
    """取每個季末當天或之前最後一筆「已發行股數」。

    市值 = 股價 × 已發行股數，直接用股數而不是「股本 ÷ 面額」：
    台灣自 2014 年起允許彈性面額，KY 公司也常不是 10 元面額。
    """
    columns = ["stock_id", "period_end", "as_of", "shares_issued"]
    df = pd.DataFrame.from_records(
        [
            {"stock_id": str(r["stock_id"]), "as_of": str(r["date"]), "shares_issued": r.get("NumberOfSharesIssued")}
            for r in rows
        ],
        columns=["stock_id", "as_of", "shares_issued"],
    )
    if df.empty:
        return pd.DataFrame(columns=columns)
    df["as_of"] = pd.to_datetime(df["as_of"], format="%Y-%m-%d").dt.date
    df["shares_issued"] = pd.to_numeric(df["shares_issued"], errors="coerce")
    df = df[df["shares_issued"] > 0].sort_values("as_of")

    out = []
    for stock_id, sub in df.groupby("stock_id"):
        dates = np.array(sub["as_of"].tolist(), dtype="datetime64[D]")
        values = sub["shares_issued"].tolist()
        for pe in sorted(set(period_ends)):
            idx = int(np.searchsorted(dates, np.datetime64(pe), side="right")) - 1
            if idx < 0 or (pe - sub["as_of"].iloc[idx]).days > lookback_days:
                continue
            out.append({"stock_id": stock_id, "period_end": pe, "as_of": sub["as_of"].iloc[idx], "shares_issued": float(values[idx])})
    return pd.DataFrame.from_records(out, columns=columns)


def company_frame(rows: Iterable[Mapping[str, Any]], stock_ids: Iterable[str]) -> pd.DataFrame:
    """整理公司基本資料：每家公司取最新日期的資料；同日多個產業別以「;」合併。

    FinMind 同一家公司可能同時有多筆產業別（例如「光電業」與另一個類別），
    也可能有舊的興櫃紀錄，所以只取最新日期。
    """
    wanted = set(stock_ids)
    columns = ["stock_id", "stock_name", "market", "industry_categories", "info_date"]
    df = pd.DataFrame.from_records(
        [r for r in rows if str(r.get("stock_id")) in wanted],
        columns=["stock_id", "stock_name", "type", "industry_category", "date"],
    )
    if df.empty:
        return pd.DataFrame(columns=columns)
    df["stock_id"] = df["stock_id"].astype(str)
    latest = df.groupby("stock_id")["date"].transform("max")
    df = df[df["date"] == latest]
    out = (
        df.groupby("stock_id")
        .agg(
            stock_name=("stock_name", "last"),
            market=("type", "last"),
            industry_categories=("industry_category", lambda s: ";".join(sorted({str(x) for x in s if x}))),
            info_date=("date", "last"),
        )
        .reset_index()
    )
    out["info_date"] = pd.to_datetime(out["info_date"], format="%Y-%m-%d").dt.date
    return out[columns]


def balance_sheet_issues(df: pd.DataFrame, tolerance: float = 1.0) -> list[str]:
    """資產負債表基本勾稽：資產總額 = 負債及權益總計（容許差額以元計）。"""
    issues: list[str] = []
    if df.empty:
        return issues
    pivot = df.pivot_table(index="period_end", columns="item", values="value", aggfunc="last")
    if {"TotalAssets", "TotalLiabilitiesEquity"} <= set(pivot.columns):
        diff = (pivot["TotalAssets"] - pivot["TotalLiabilitiesEquity"]).abs()
        for pe, d in diff[diff > tolerance].items():
            issues.append(f"{pe} 資產總額與負債及權益總計不相等（差 {d:,.0f} 元）")
    return issues


# ---------------------------------------------------------------------------
# 入庫
# ---------------------------------------------------------------------------


def init_db(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(SCHEMA_SQL)
    # 舊版資料庫沒有股數欄位：補上（新建的資料表已包含，這行不會有作用）
    con.execute("ALTER TABLE quarter_prices ADD COLUMN IF NOT EXISTS shares_issued DOUBLE")
    init_restatement_tables(con)
    con.execute(VIEWS_SQL)


# ---------------------------------------------------------------------------
# 公司代號沿革
# ---------------------------------------------------------------------------


def stitch_items(
    predecessor: pd.DataFrame,
    successor: pd.DataFrame,
    successor_id: str,
    predecessor_id: str,
    effective_date: date,
) -> tuple[pd.DataFrame, list[str]]:
    """把舊代號歷史接在新代號之前，回傳（接續後資料, 需要讓使用者知道的事項）。

    - 以生效日為界：期末日在生效日之前用舊代號，之後用新代號。
      新代號財報中的比較期數字（生效日之前）只在舊代號缺該期時才補用。
    - 綜合損益表：新代號在某年度第一份財報若不是第 1 季，FinMind 給的是年度累計數，
      改用「累計 − 舊代號同年度前幾季單季合計」拆回單季；前幾季有缺時記為 NaN。
      每股盈餘不能相加減，該期記為 NaN。
    - 現金流量表：把兩邊的年度累計數接成一條序列後重新拆單季。
    """
    columns = ["stock_id", "period_end", "statement", "item", "item_name", "value", "value_ytd", "source_stock_id"]
    issues: list[str] = []
    frames: list[pd.DataFrame] = []

    for statement in STATEMENT_DATASETS:
        pred = predecessor[predecessor["statement"] == statement].copy()
        succ = successor[successor["statement"] == statement].copy()
        pred["source_stock_id"] = predecessor_id
        succ["source_stock_id"] = successor_id
        pred = pred[pred["period_end"] < effective_date]
        succ = succ[(succ["period_end"] >= effective_date) | ~succ["period_end"].isin(set(pred["period_end"]))]

        if statement == "IS" and not succ.empty:
            succ = _is_first_year_ytd_to_quarter(pred, succ, successor_id, predecessor_id, effective_date, issues)

        combined = pd.concat([pred, succ], ignore_index=True)
        if combined.empty:
            continue
        combined["stock_id"] = successor_id
        if statement == "CF":
            combined["value"] = combined["value_ytd"]
            combined = decumulate_ytd(combined.drop(columns=["value_ytd"]))
        frames.append(combined)

    if not frames:
        return pd.DataFrame(columns=columns), issues
    out = pd.concat(frames, ignore_index=True)
    if "value_ytd" not in out.columns:
        out["value_ytd"] = np.nan
    return out[columns].sort_values(["statement", "item", "period_end"]).reset_index(drop=True), issues


def _is_first_year_ytd_to_quarter(
    pred: pd.DataFrame,
    succ: pd.DataFrame,
    successor_id: str,
    predecessor_id: str,
    effective_date: date,
    issues: list[str],
) -> pd.DataFrame:
    succ = succ.copy()
    period = pd.to_datetime(succ["period_end"])
    succ["_year"] = period.dt.year
    succ["_quarter"] = period.dt.month // 3
    own = succ["period_end"] >= effective_date  # 只修正新代號自己公告的期間
    first_q = succ[own].groupby("_year")["_quarter"].min()
    is_ytd = own & (succ["_quarter"] == succ["_year"].map(first_q)) & (succ["_quarter"] > 1)

    pred_period = pd.to_datetime(pred["period_end"])
    pred = pred.assign(_year=pred_period.dt.year, _quarter=pred_period.dt.month // 3)

    for (year, quarter), idx in succ[is_ytd].groupby(["_year", "_quarter"]).groups.items():
        earlier = pred[(pred["_year"] == year) & (pred["_quarter"] < quarter)]
        have_quarters = set(earlier["_quarter"])
        complete = have_quarters == set(range(1, quarter))
        for i in idx:
            item = succ.at[i, "item"]
            if item in NON_ADDITIVE_ITEMS or not complete:
                succ.at[i, "value"] = np.nan
                continue
            prior = earlier.loc[earlier["item"] == item, "value"]
            if len(prior) != quarter - 1 or prior.isna().any():
                succ.at[i, "value"] = np.nan
            else:
                succ.at[i, "value"] = succ.at[i, "value"] - prior.sum()
        pe = succ.at[idx[0], "period_end"]
        if complete:
            issues.append(
                f"{successor_id} {pe} 是新代號第一份財報，損益表為年度累計數，"
                f"已用 {predecessor_id} 同年度前 {quarter - 1} 季拆出單季（每股盈餘無法拆分，記為空值）"
            )
        else:
            issues.append(
                f"{successor_id} {pe} 損益表為年度累計數，但 {predecessor_id} 同年度前幾季資料不完整，無法拆出單季（記為空值）"
            )
    return succ.drop(columns=["_year", "_quarter"])


def store_lineage(con: duckdb.DuckDBPyConnection, lineage: Iterable[Any]) -> None:
    """沿革設定以設定檔為準，每次整批取代。lineage 元素需有 successor_id 等屬性。"""
    con.execute("DELETE FROM stock_lineage")
    rows = [(lk.successor_id, lk.predecessor_id, lk.effective_date, lk.note) for lk in lineage]
    if rows:
        con.executemany("INSERT INTO stock_lineage VALUES (?, ?, CAST(? AS DATE), ?)", rows)
    con.execute("DELETE FROM lineage_items WHERE stock_id NOT IN (SELECT successor_id FROM stock_lineage)")


def build_lineage_items(
    con: duckdb.DuckDBPyConnection,
    successor_id: str,
    predecessor_id: str,
    effective_date: date,
    fetched_at: datetime,
) -> list[str]:
    """從 financial_items 的原始資料重建新代號的接續資料（可重複執行）。"""
    query = (
        "SELECT stock_id, period_end, statement, item, item_name, value, value_ytd "
        "FROM financial_items WHERE stock_id = ?"
    )
    pred = con.execute(query, [predecessor_id]).df()
    succ = con.execute(query, [successor_id]).df()
    for df in (pred, succ):
        df["period_end"] = pd.to_datetime(df["period_end"]).dt.date
    # CF 的 value_ytd 才是原始累計數；IS、BS 的原始數字在 value
    stitched, issues = stitch_items(pred, succ, successor_id, predecessor_id, effective_date)
    if succ.empty:
        issues.append(f"新代號 {successor_id} 尚無任何財報資料，只能使用舊代號 {predecessor_id} 的歷史")

    data = stitched.assign(fetched_at=fetched_at)
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute("DELETE FROM lineage_items WHERE stock_id = ?", [successor_id])
        if not data.empty:
            con.register("_lineage", data)
            try:
                con.execute(
                    "INSERT INTO lineage_items SELECT stock_id, CAST(period_end AS DATE), statement, item, "
                    "item_name, value, value_ytd, fetched_at, source_stock_id FROM _lineage"
                )
            finally:
                con.unregister("_lineage")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return issues


def store_peer_groups(con: duckdb.DuckDBPyConnection, groups: Mapping[str, Iterable[str]]) -> None:
    """同業群組以設定檔為準，每次整批取代。"""
    con.execute("DELETE FROM peer_groups")
    rows = [(name, sid) for name, members in groups.items() for sid in members]
    if rows:
        con.executemany("INSERT INTO peer_groups VALUES (?, ?)", rows)


def store_companies(con: duckdb.DuckDBPyConnection, df: pd.DataFrame, fetched_at: datetime) -> None:
    if df.empty:
        return
    data = df.assign(fetched_at=fetched_at)
    con.register("_companies", data)
    try:
        con.execute("DELETE FROM companies WHERE stock_id IN (SELECT stock_id FROM _companies)")
        con.execute(
            "INSERT INTO companies SELECT stock_id, stock_name, market, industry_categories, "
            "CAST(info_date AS DATE), fetched_at FROM _companies"
        )
    finally:
        con.unregister("_companies")


def replace_statement(
    con: duckdb.DuckDBPyConnection,
    stock_id: str,
    statement: str,
    df: pd.DataFrame,
    fetched_at: datetime,
) -> int:
    """以本次抓取結果取代同一張報表的相同期間（處理重編：以最新版本為準）。

    只刪除本次有回傳的期間：API 可能暫時回傳空資料或漏掉部分期間，不能因此清掉既有歷史。
    """
    if df.empty:
        return 0
    data = df.copy()
    if "value_ytd" not in data.columns:
        data["value_ytd"] = np.nan
    data["fetched_at"] = fetched_at
    con.execute("BEGIN TRANSACTION")
    try:
        con.register("_items", data)
        try:
            con.execute(
                "DELETE FROM financial_items WHERE stock_id = ? AND statement = ? "
                "AND period_end IN (SELECT CAST(period_end AS DATE) FROM _items)",
                [stock_id, statement],
            )
            con.execute(
                "INSERT INTO financial_items SELECT stock_id, CAST(period_end AS DATE), statement, item, "
                "item_name, value, value_ytd, fetched_at FROM _items"
            )
        finally:
            con.unregister("_items")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(data)


def replace_prices(con: duckdb.DuckDBPyConnection, stock_id: str, df: pd.DataFrame, fetched_at: datetime) -> int:
    """以本次抓取結果取代相同期間的季末股價；沒有回傳的期間保留。

    股價與已發行股數來自不同 API：這次沒取到股數的期間沿用既有股數，不以空值覆蓋。
    """
    if df.empty:
        return 0
    data = df.assign(fetched_at=fetched_at)
    if "shares_issued" not in data.columns:
        data["shares_issued"] = np.nan
    known = dict(
        con.execute(
            "SELECT period_end, shares_issued FROM quarter_prices WHERE stock_id = ? AND shares_issued IS NOT NULL",
            [stock_id],
        ).fetchall()
    )
    data["shares_issued"] = data["shares_issued"].astype("float64").fillna(data["period_end"].map(known).astype("float64"))
    con.execute("BEGIN TRANSACTION")
    try:
        con.register("_prices", data)
        try:
            con.execute(
                "DELETE FROM quarter_prices WHERE stock_id = ? "
                "AND period_end IN (SELECT CAST(period_end AS DATE) FROM _prices)",
                [stock_id],
            )
            con.execute(
                "INSERT INTO quarter_prices (stock_id, period_end, trade_date, close, fetched_at, shares_issued) "
                "SELECT stock_id, CAST(period_end AS DATE), CAST(trade_date AS DATE), close, fetched_at, "
                "shares_issued FROM _prices"
            )
        finally:
            con.unregister("_prices")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return len(data)


def log_fetch(
    con: duckdb.DuckDBPyConnection,
    fetched_at: datetime,
    stock_id: str | None,
    dataset: str,
    status: str,
    rows: int,
    message: str | None = None,
) -> None:
    con.execute(
        "INSERT INTO fetch_log VALUES (?, ?, ?, ?, ?, ?)",
        [fetched_at, stock_id, dataset, status, rows, message],
    )


def _stored_ytd(con: duckdb.DuckDBPyConnection, stock_id: str, since: date) -> pd.DataFrame:
    """資料庫既有的現金流量表年度累計數，欄位與 statement_frame 相同。"""
    df = con.execute(
        "SELECT stock_id, period_end, statement, item, item_name, value_ytd AS value FROM financial_items "
        "WHERE stock_id = ? AND statement = 'CF' AND period_end >= ?",
        [stock_id, since],
    ).df()
    df["period_end"] = pd.to_datetime(df["period_end"]).dt.date
    return df


def _stored_periods(con: duckdb.DuckDBPyConnection, stock_id: str, statement: str, since: date) -> set[date]:
    return {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT period_end FROM financial_items WHERE stock_id = ? AND statement = ? AND period_end >= ?",
            [stock_id, statement, since],
        ).fetchall()
    }


@dataclass
class FetchSummary:
    stock_id: str
    rows: dict[str, int] = field(default_factory=dict)
    periods: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def fetch_and_store_company(
    con: duckdb.DuckDBPyConnection,
    client: FinMindClient,
    stock_id: str,
    start_date: str,
    fetched_at: datetime | None = None,
) -> FetchSummary:
    """抓取一家公司的三張報表、季末股價與已發行股數並入庫。單一資料集失敗不影響其他資料集。"""
    fetched_at = fetched_at or datetime.now().replace(microsecond=0)
    start = year_start(start_date)
    since = date.fromisoformat(start)
    summary = FetchSummary(stock_id=stock_id)
    period_ends: set[date] = set()

    for statement, dataset in STATEMENT_DATASETS.items():
        try:
            rows = client.get(dataset, data_id=stock_id, start_date=start)
            df = statement_frame(rows, statement)
            if statement == "CF":
                # 本次漏掉的季別以資料庫既有的累計數補上，才不會讓下一季拆不出單季值
                returned = set(df["period_end"])
                stored = _stored_ytd(con, stock_id, since)
                stored = stored[~stored["period_end"].isin(returned)]
                df = decumulate_ytd(pd.concat([df, stored], ignore_index=True) if not (df.empty or stored.empty) else df)
                df = df[df["period_end"].isin(returned)].reset_index(drop=True)
                missing = int(df["value"].isna().sum() - df["value_ytd"].isna().sum())
                if missing:
                    summary.issues.append(f"現金流量表有 {missing} 筆因同年度上一季缺資料，無法拆出單季值（記為 NULL）")
            if statement == "BS":
                summary.issues.extend(balance_sheet_issues(df))
            kept = sorted(_stored_periods(con, stock_id, statement, since) - set(df["period_end"]))
            note = None
            if kept:
                note = f"{dataset} 本次未回傳 {kept[0]} ~ {kept[-1]} 共 {len(kept)} 期，保留既有資料，請稍後重抓確認"
                summary.issues.append(note)
            n = replace_statement(con, stock_id, statement, df, fetched_at)
            summary.rows[statement] = n
            if n:
                pes = sorted(set(df["period_end"]))
                period_ends.update(pes)
                summary.periods[statement] = (str(pes[0]), str(pes[-1]))
            else:
                summary.periods[statement] = None
            log_fetch(con, fetched_at, stock_id, dataset, "ok" if n else "empty", n, note)
        except (FinMindError, ValueError) as exc:
            summary.errors.append(f"{dataset}：{exc}")
            log_fetch(con, fetched_at, stock_id, dataset, "error", 0, str(exc))

    try:
        price_rows = client.get(PRICE_DATASET, data_id=stock_id, start_date=start)
        prices = quarter_end_closes(price_rows, period_ends)
        prices["shares_issued"] = np.nan
        try:
            share_rows = client.get(SHARES_DATASET, data_id=stock_id, start_date=start)
            shares = quarter_end_shares(share_rows, period_ends)
            log_fetch(con, fetched_at, stock_id, SHARES_DATASET, "ok" if len(shares) else "empty", len(shares))
            if not prices.empty and not shares.empty:
                prices = prices.drop(columns=["shares_issued"]).merge(
                    shares[["period_end", "shares_issued"]], on="period_end", how="left"
                )
            summary.rows["SHARES"] = int(prices["shares_issued"].notna().sum()) if not prices.empty else 0
        except (FinMindError, ValueError) as exc:
            summary.errors.append(f"{SHARES_DATASET}：{exc}")
            log_fetch(con, fetched_at, stock_id, SHARES_DATASET, "error", 0, str(exc))
        n = replace_prices(con, stock_id, prices, fetched_at)
        summary.rows["PRICE"] = n
        note = None
        if not n:
            stored = con.execute("SELECT count(*) FROM quarter_prices WHERE stock_id = ?", [stock_id]).fetchone()[0]
            if stored:
                note = f"{PRICE_DATASET} 本次沒有可用的季末股價，保留既有資料（{stored} 期）"
                summary.issues.append(note)
        log_fetch(con, fetched_at, stock_id, PRICE_DATASET, "ok" if n else "empty", n, note)
    except (FinMindError, ValueError) as exc:
        summary.errors.append(f"{PRICE_DATASET}：{exc}")
        log_fetch(con, fetched_at, stock_id, PRICE_DATASET, "error", 0, str(exc))

    return summary


def restate_existing_database(
    con: duckdb.DuckDBPyConnection,
    mops: MopsClient,
    stock_ids: Iterable[str],
    lineage: Iterable[Any] = (),
    from_year: int = 2016,
    tolerance: float = 1000.0,
    fetched_at: datetime | None = None,
) -> dict[str, list[str]]:
    """不重抓 FinMind，直接對資料庫裡既有的損益表套用追溯重編修正，並重建代號沿革資料。

    可重複執行：已修正的數字會以 restatement_log 裡的原始值為基準重算，結果一致。
    """
    fetched_at = fetched_at or datetime.now().replace(microsecond=0)
    lineage = list(lineage)
    stock_ids = list(dict.fromkeys(stock_ids))
    init_db(con)
    successors = {link.predecessor_id: link.successor_id for link in lineage}
    notes = apply_restatements(con, mops, stock_ids, successors, from_year, tolerance, fetched_at)
    for link in lineage:
        if link.successor_id in notes:
            notes[link.successor_id].extend(
                build_lineage_items(
                    con, link.successor_id, link.predecessor_id, date.fromisoformat(link.effective_date), fetched_at
                )
            )
    return notes


def fetch_all(
    con: duckdb.DuckDBPyConnection,
    client: FinMindClient,
    stock_ids: Iterable[str],
    start_date: str,
    peer_groups: Mapping[str, Iterable[str]],
    fetched_at: datetime | None = None,
    lineage: Iterable[Any] = (),
    mops: MopsClient | None = None,
    restatement_from_year: int = 2016,
    restatement_tolerance: float = 1000.0,
) -> tuple[list[FetchSummary], list[str]]:
    """抓取公司基本資料與多家公司財報，並重建代號沿革資料。回傳（各公司摘要, 全域錯誤）。

    有提供 ``mops`` 時，會在建立沿革資料之前，用隔年報表的比較欄修正追溯重編造成的單季損益不一致
    （見 restatement.py）。沒提供時維持 FinMind 的原始數字。
    """
    fetched_at = fetched_at or datetime.now().replace(microsecond=0)
    lineage = list(lineage)
    stock_ids = list(dict.fromkeys(stock_ids))
    for link in lineage:  # 有新代號就一併抓舊代號，才接得上歷史
        if link.successor_id in stock_ids and link.predecessor_id not in stock_ids:
            stock_ids.append(link.predecessor_id)
    init_db(con)
    store_peer_groups(con, peer_groups)
    store_lineage(con, lineage)

    global_errors: list[str] = []
    try:
        info = company_frame(client.get(INFO_DATASET), stock_ids)
        store_companies(con, info, fetched_at)
        missing = sorted(set(stock_ids) - set(info["stock_id"]))
        if missing:
            global_errors.append(f"公司基本資料查無：{', '.join(missing)}")
        log_fetch(con, fetched_at, None, INFO_DATASET, "ok", len(info))
    except (FinMindError, ValueError) as exc:
        global_errors.append(f"{INFO_DATASET}：{exc}")
        log_fetch(con, fetched_at, None, INFO_DATASET, "error", 0, str(exc))

    summaries = [fetch_and_store_company(con, client, sid, start_date, fetched_at) for sid in stock_ids]
    by_id = {s.stock_id: s for s in summaries}
    if mops is not None:
        successors = {link.predecessor_id: link.successor_id for link in lineage}
        notes = apply_restatements(
            con, mops, stock_ids, successors, restatement_from_year, restatement_tolerance, fetched_at
        )
        for sid, messages in notes.items():
            by_id[sid].issues.extend(messages)
    for link in lineage:
        if link.successor_id not in by_id:
            continue
        issues = build_lineage_items(
            con, link.successor_id, link.predecessor_id, date.fromisoformat(link.effective_date), fetched_at
        )
        by_id[link.successor_id].issues.append(
            f"已接續舊代號 {link.predecessor_id} 的歷史資料（{link.effective_date} 起改用 {link.successor_id}）"
        )
        by_id[link.successor_id].issues.extend(issues)
    return summaries, global_errors
