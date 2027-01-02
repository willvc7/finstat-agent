"""追溯重編修正：用隔年報表的比較欄，修正 FinMind 單季損益數字的不一致。

問題：FinMind 的損益表是「各季公告當時的數字」，第 4 季則是「全年 − 前三季」推出來的。
公司若在隔年追溯重編（例如併購的收購價格分攤調整），年報的全年數字已含重編，
但前三季仍是重編前的原始數字，推出來的第 4 季就會失真（瑞儀 2025Q4 淨利少了 138,763 千元）。

做法：隔年的第 1～3 季報表都附有前一年同期的比較欄，那是重編後的數字。
- 前一年第 1～3 季：改用隔年同季報表的「前一年同季單季」比較欄。
- 前一年第 4 季：全年（FinMind 四季合計）− 重編後前三季累計（隔年第 3 季報表的前一年累計欄）。

防呆（寧可不改，也不亂改）：
- 隔年報表的「當期欄」必須和資料庫同一期的數字吻合，才信任科目對應；對不上就略過並回報。
- 重編後前三季單季合計必須等於重編後累計，否則略過。
- 缺任何一季、任何一份隔年報表時，整個年度不修正並回報原因。
- 修正前後的數字都寫進 restatement_log，原始報表回應快取在 mops_reports，可追溯、可重跑。

目前只處理綜合損益表（現金流量表的營業現金流不受這類重編影響；資產負債表不在此處理）。
每股盈餘無法由加減推得，不修正。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import duckdb

# FinMind 科目代碼 → 公開資訊觀測站損益表的科目名稱（比對前會去除前導空白並統一斜線）
ITEM_LABELS: dict[str, str] = {
    "Revenue": "營業收入合計",
    "CostOfGoodsSold": "營業成本合計",
    "GrossProfit": "營業毛利（毛損）",
    "OperatingExpenses": "營業費用合計",
    "OTHNOE": "其他收益及費損淨額",
    "OperatingIncome": "營業利益（損失）",
    "TotalNonoperatingIncomeAndExpense": "營業外收入及支出合計",
    "PreTaxIncome": "稅前淨利（淨損）",
    "TAX": "所得稅費用（利益）合計",
    "IncomeFromContinuingOperations": "繼續營業單位本期淨利（淨損）",
    "IncomeAfterTaxes": "本期淨利（淨損）",
    "EquityAttributableToOwnersOfParent": "母公司業主（淨利／損）",
    "NoncontrollingInterests": "非控制權益（淨利／損）",
}
HIGHLIGHT_ITEM = "IncomeAfterTaxes"  # 回報時用來舉例的科目

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mops_reports (
    stock_id    VARCHAR   NOT NULL,           -- 實際查詢的公司代號（沿革時可能是新代號）
    report_year INTEGER   NOT NULL,           -- 西元年
    season      INTEGER   NOT NULL,
    payload     VARCHAR   NOT NULL,           -- 公開資訊觀測站回應的 result（JSON 原文）
    fetched_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_id, report_year, season)
);

CREATE TABLE IF NOT EXISTS restatement_log (
    stock_id       VARCHAR   NOT NULL,
    period_end     DATE      NOT NULL,
    item           VARCHAR   NOT NULL,
    original_value DOUBLE    NOT NULL,        -- FinMind 的數字（元）
    restated_value DOUBLE    NOT NULL,        -- 修正後的數字（元）
    source         VARCHAR   NOT NULL,        -- 例如「6176 115 年第 1～3 季報表比較欄」
    applied_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_id, period_end, item)
);
"""


class MopsError(RuntimeError):
    """公開資訊觀測站回傳錯誤或連線失敗。"""


Fetcher = Callable[[str, bytes, Mapping[str, str], float], bytes]


def _urllib_post(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> bytes:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 — URL 來自設定檔
        return response.read()


class MopsClient:
    """公開資訊觀測站「合併綜合損益表」查詢的最小封裝（只讀公開資料，限速、固定識別名稱）。"""

    def __init__(
        self,
        base_url: str,
        timeout: float = 30.0,
        min_interval: float = 1.5,
        fetch: Fetcher | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.min_interval = min_interval
        self._fetch = fetch or _urllib_post
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None
        self.calls = 0

    def income_statement(self, stock_id: str, year: int, season: int) -> dict[str, Any] | None:
        """回傳報表的 result 內容；查無資料（尚未公告、該代號當期沒有報表）時回傳 None。"""
        if self._last_call is not None:
            wait = self.min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        body = json.dumps(
            {
                "companyId": stock_id,
                "dataType": "2",
                "subsidiaryCompanyId": "",
                "year": str(year - 1911),
                "season": str(season),
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "finstat-agent/0.1"}
        self._last_call = self._clock()
        self.calls += 1
        label = f"{stock_id} {year}Q{season}"
        try:
            raw = self._fetch(self.base_url, body, headers, self.timeout)
        except urllib.error.HTTPError as exc:
            raise MopsError(f"公開資訊觀測站 {label} HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MopsError(f"公開資訊觀測站 {label} 連線失敗：{exc}") from exc
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MopsError(f"公開資訊觀測站 {label} 回傳的不是 JSON") from exc
        if not isinstance(payload, dict):
            raise MopsError(f"公開資訊觀測站 {label} 回傳格式不符")
        code = payload.get("code")
        if code == 406:
            return None
        result = payload.get("result")
        if code != 200 or not isinstance(result, dict):
            raise MopsError(f"公開資訊觀測站 {label} 回傳錯誤：{payload.get('message')}")
        return result


# ---------------------------------------------------------------------------
# 解析與修正計算（純函式，可獨立測試）
# ---------------------------------------------------------------------------

_SINGLE_RE = re.compile(r"(\d+)年第(\d)季")
_YTD_RE = re.compile(r"(\d+)年01月01日至(\d+)年(\d+)月(\d+)日")


def normalize_label(label: str) -> str:
    """去除前導空白（含全形空白），並統一斜線（不同年度的報表用過 ／ 與 ∕）。"""
    return label.strip().replace("\u3000", "").replace(" ", "").replace("∕", "／").replace("/", "／")


def _amount(text: str) -> float | None:
    text = text.strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text) * 1000  # 報表單位是千元
    except ValueError:
        return None


@dataclass
class ParsedReport:
    """一份損益表報表中，各欄的科目數字（元）。

    singles[年][科目名稱]：某年該季的單季數字；ytds[年][科目名稱]：某年年初至該季的累計數字。
    """

    year: int
    season: int
    singles: dict[int, dict[str, float]] = field(default_factory=dict)
    ytds: dict[int, dict[str, float]] = field(default_factory=dict)


def parse_income_report(result: Mapping[str, Any], year: int, season: int) -> ParsedReport:
    """把公開資訊觀測站的報表回應整理成 ParsedReport。欄位依標題判讀，不假設欄位順序（第 1 季的順序與其他季不同）。"""
    titles = [t.get("main", "") for t in result.get("titles", [])][1:]  # 第 0 欄是「會計項目」
    columns: list[tuple[str, int]] = []
    for title in titles:
        single = _SINGLE_RE.fullmatch(title.strip())
        ytd = _YTD_RE.fullmatch(title.strip())
        if single and int(single.group(2)) == season:
            columns.append(("single", int(single.group(1)) + 1911))
        elif ytd and int(ytd.group(3)) == season * 3:
            columns.append(("ytd", int(ytd.group(1)) + 1911))
        else:
            raise ValueError(f"無法判讀報表欄位標題：{title!r}")

    parsed = ParsedReport(year=year, season=season)
    for row in result.get("reportList", []):
        if len(row) != 1 + 2 * len(columns):
            continue  # 版面與預期不符的列（例如標題列）不處理
        label = normalize_label(str(row[0]))
        for k, (kind, col_year) in enumerate(columns):
            value = _amount(str(row[1 + 2 * k]))
            if value is None:
                continue  # 空白欄（科目標題列）不覆蓋同名的明細列
            target = parsed.singles if kind == "single" else parsed.ytds
            target.setdefault(col_year, {})[label] = value
    # 第 1 季的累計數就是單季數；多數年度的第 1 季報表只有累計欄，不補上會讓整年比對不到
    if season == 1:
        for col_year, values in parsed.ytds.items():
            parsed.singles[col_year] = {**values, **parsed.singles.get(col_year, {})}
    return parsed


CORE_ITEMS = ("Revenue", "IncomeAfterTaxes")  # 用來確認科目對應正確：這兩個必須和資料庫吻合


def report_matches_database(
    report: ParsedReport, db_values: Mapping[str, float], tolerance: float
) -> tuple[bool, set[str]]:
    """報表「當期欄」與資料庫同一期是否吻合。回傳（是否信任這份報表, 對不上的科目）。

    - 營收與本期淨利（CORE_ITEMS）至少要比對到一個，而且比對到的都必須吻合，否則整份報表不信任。
    - 其他科目對不上通常是季中重分類（例如營業成本與營業外之間移動，淨利不變），
      這些科目不信任、不修正，但不影響其他科目。
    - 允許與當期單季欄或當期累計欄吻合：新代號的第一份財報，FinMind 的「單季」其實是累計數。
    """
    cur_single = report.singles.get(report.year, {})
    cur_ytd = report.ytds.get(report.year, {})
    mismatched: set[str] = set()
    core_compared = 0
    for item, label in ITEM_LABELS.items():
        db = db_values.get(item)
        label = normalize_label(label)
        if db is None or (label not in cur_single and label not in cur_ytd):
            continue
        near = [v for v in (cur_single.get(label), cur_ytd.get(label)) if v is not None]
        matched = any(abs(db - v) <= tolerance for v in near)
        if item in CORE_ITEMS:
            core_compared += 1
        if not matched:
            mismatched.add(item)
    trusted = core_compared > 0 and not (mismatched & set(CORE_ITEMS))
    return trusted, mismatched


@dataclass
class YearRestatement:
    year: int
    overrides: dict[tuple[date, str], float] = field(default_factory=dict)  # (期末日, 科目) → 修正後數字（元）
    originals: dict[tuple[date, str], float] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)  # 沒有修正成功的原因
    note: str = ""  # 有修正時的說明


# 彼此有加減關係的科目：只改其中一部分，毛利、營業利益就和費用對不起來，所以要改就整組改
LINKED_ITEMS = frozenset({
    "CostOfGoodsSold", "GrossProfit", "OperatingExpenses", "OTHNOE",
    "OperatingIncome", "TotalNonoperatingIncomeAndExpense",
})


QUARTER_ENDS = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}


def quarter_end(year: int, season: int) -> date:
    return date(year, *QUARTER_ENDS[season])


def restate_year(
    year: int,
    original: Mapping[tuple[date, str], float],
    reports: Mapping[int, ParsedReport],
    tolerance: float,
    exclude: Iterable[str] = (),
) -> YearRestatement:
    """計算某一年度四季的重編後單季數字。

    original：資料庫中該年度四季的原始數字，key 為（期末日, 科目代碼）。
    reports：隔年第 1、2、3 季的報表（key 為季別）。
    exclude：不信任、不修正的科目（隔年報表的當期欄與資料庫對不上）。
    """
    out = YearRestatement(year=year)
    q3 = reports.get(3)
    skipped = set(exclude)
    unusable = set(skipped)  # 不信任或合計不符的科目
    compared = 0
    for item, label in ITEM_LABELS.items():
        if item in skipped:
            continue
        label = normalize_label(label)
        orig = [original.get((quarter_end(year, q), item)) for q in range(1, 5)]
        if any(v is None for v in orig):
            continue
        singles = [reports[s].singles.get(year, {}).get(label) if s in reports else None for s in (1, 2, 3)]
        ytd9 = q3.ytds.get(year, {}).get(label) if q3 else None
        if any(v is None for v in singles) or ytd9 is None:
            continue  # 這個科目在隔年報表沒有對應的比較欄
        compared += 1
        if abs(sum(singles) - ytd9) > tolerance * 3:
            out.issues.append(f"{item}：重編後前三季單季合計與累計數不符，未修正")
            unusable.add(item)
            continue
        annual = sum(orig)  # FinMind 的第 4 季＝全年 − 原始前三季，所以四季合計就是年報的全年數
        restated = [*singles, annual - ytd9]
        # 第 4 季是全年減前三季，會累積三個季度的四捨五入誤差，容許值放大為 3 倍
        limits = [tolerance, tolerance, tolerance, tolerance * 3]
        if all(abs(a - b) <= lim for a, b, lim in zip(restated, orig, limits, strict=True)):
            continue
        for q, (before, after) in enumerate(zip(orig, restated, strict=True), start=1):
            out.overrides[(quarter_end(year, q), item)] = after
            out.originals[(quarter_end(year, q), item)] = before
    held = {item for _, item in out.overrides if item in LINKED_ITEMS} if unusable & LINKED_ITEMS else set()
    if held:
        out.overrides = {k: v for k, v in out.overrides.items() if k[1] not in held}
        out.originals = {k: v for k, v in out.originals.items() if k[1] not in held}
        out.issues.append(f"{'、'.join(sorted(held))}：和未修正的科目有加減關係，一併保留原數字")
    # 三份報表都拿到卻一個科目都比不到，代表版面或解析有問題，不能當成「沒有重編」
    if compared == 0 and all(s in reports for s in (1, 2, 3)) and any(original.values()):
        out.issues.append("隔年報表沒有可比對的比較欄，本年度未檢查")
    if out.overrides:
        item = HIGHLIGHT_ITEM
        q4 = quarter_end(year, 4)
        if (q4, item) in out.overrides:
            out.note = (
                f"{year} 年度四季改用隔年報表比較欄（追溯重編）：本期淨利 Q4 "
                f"{out.originals[(q4, item)] / 1000:,.0f} → {out.overrides[(q4, item)] / 1000:,.0f} 千元"
            )
        else:
            out.note = f"{year} 年度四季改用隔年報表比較欄（追溯重編），共 {len(out.overrides) // 4} 個科目"
    return out


# ---------------------------------------------------------------------------
# 資料庫與流程
# ---------------------------------------------------------------------------


def init_restatement_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(SCHEMA_SQL)


def _cached_report(
    con: duckdb.DuckDBPyConnection, client: MopsClient, stock_id: str, year: int, season: int, fetched_at: datetime
) -> ParsedReport | None:
    row = con.execute(
        "SELECT payload FROM mops_reports WHERE stock_id = ? AND report_year = ? AND season = ?",
        [stock_id, year, season],
    ).fetchone()
    if row is not None:
        return parse_income_report(json.loads(row[0]), year, season)
    result = client.income_statement(stock_id, year, season)
    if result is None:
        return None
    parsed = parse_income_report(result, year, season)  # 先解析成功才存，格式異常的回應不進快取
    con.execute(
        "INSERT INTO mops_reports VALUES (?, ?, ?, ?, ?)",
        [stock_id, year, season, json.dumps(result, ensure_ascii=False), fetched_at],
    )
    return parsed


def apply_restatements(
    con: duckdb.DuckDBPyConnection,
    client: MopsClient,
    stock_ids: Iterable[str],
    successors: Mapping[str, str] | None = None,
    from_year: int = 2016,
    tolerance: float = 1000.0,
    fetched_at: datetime | None = None,
) -> dict[str, list[str]]:
    """對每家公司套用追溯重編修正，回傳 {公司代號: 需要讓使用者知道的事項}。

    successors：舊代號 → 新代號。改組後的報表在新代號底下，舊代號的比較欄要從新代號查。
    資料庫裡的 financial_items 會被直接改成重編後數字；原始值留在 restatement_log。
    """
    fetched_at = fetched_at or datetime.now().replace(microsecond=0)
    successors = successors or {}
    init_restatement_tables(con)
    messages: dict[str, list[str]] = {}
    for stock_id in dict.fromkeys(stock_ids):
        issues = _restate_company(con, client, stock_id, successors.get(stock_id), from_year, tolerance, fetched_at)
        messages[stock_id] = issues
    return messages


def _load_income(con: duckdb.DuckDBPyConnection, stock_id: str) -> dict[tuple[date, str], float]:
    rows = con.execute(
        "SELECT period_end, item, value FROM financial_items WHERE stock_id = ? AND statement = 'IS' AND value IS NOT NULL",
        [stock_id],
    ).fetchall()
    return {(pe, item): float(v) for pe, item, v in rows}


def _restate_company(
    con: duckdb.DuckDBPyConnection,
    client: MopsClient,
    stock_id: str,
    successor_id: str | None,
    from_year: int,
    tolerance: float,
    fetched_at: datetime,
) -> list[str]:
    current = _load_income(con, stock_id)
    if not current:
        return []
    successor = _load_income(con, successor_id) if successor_id else {}

    # 資料庫目前的數字若仍是先前修正後的數字，原始值在 log 裡；重跑時以原始值為基準，結果才會一致
    logged = {
        (pe, item): (before, after)
        for pe, item, before, after in con.execute(
            "SELECT period_end, item, original_value, restated_value FROM restatement_log WHERE stock_id = ?",
            [stock_id],
        ).fetchall()
    }
    own = dict(current)
    carrying = {k: v for k, v in logged.items() if k in own and abs(own[k] - v[1]) <= 0.5}
    for key, (before, _) in carrying.items():
        own[key] = before

    messages: list[str] = []
    latest_year = max(pe.year for pe, _ in own)
    have = {pe for pe, _ in own}
    full_years = [
        y for y in range(from_year, latest_year + 1) if all(quarter_end(y, q) in have for q in range(1, 5))
    ]
    successor_have = {pe for pe, _ in successor}

    processed: dict[int, YearRestatement] = {}
    sources: dict[int, str] = {}
    for year in full_years:
        reports: dict[int, ParsedReport] = {}
        used: list[str] = []
        excluded: set[str] = set()
        problem = ""
        missing_next_year = False
        for season in (1, 2, 3):
            period = quarter_end(year + 1, season)
            # 該期資料出現在哪個代號底下，就用哪個代號查報表（改組後在新代號）
            if period in have:
                source, source_data = stock_id, own
            elif successor_id and period in successor_have:
                source, source_data = successor_id, successor
            else:
                problem, missing_next_year = f"資料庫還沒有 {year + 1}Q{season}", True
                break
            try:
                report = _cached_report(con, client, source, year + 1, season, fetched_at)
            except (MopsError, ValueError) as exc:
                problem = f"取得 {source} {year + 1}Q{season} 報表失敗：{exc}"
                break
            if report is None:
                problem = f"公開資訊觀測站查無 {source} {year + 1}Q{season} 報表"
                break
            db_values = {item: v for (pe, item), v in source_data.items() if pe == period}
            trusted, mismatched = report_matches_database(report, db_values, tolerance)
            if not trusted:
                problem = f"{source} {year + 1}Q{season} 報表的當期欄與資料庫不符，無法信任科目對應"
                break
            excluded |= mismatched
            reports[season] = report
            used.append(source)
        if problem:
            # 這一年沒有成功處理：資料庫維持現狀（先前已修正的數字不會被悄悄還原）
            if missing_next_year:
                messages.append(f"{year}Q4 單季是「全年 − 原始前三季」推得，{problem}，無法確認是否遭追溯重編")
            else:
                messages.append(f"{year} 年度未做重編修正：{problem}")
            continue
        result = restate_year(year, own, reports, tolerance, exclude=excluded)
        if excluded:
            messages.append(
                f"{year} 年度 {'、'.join(sorted(excluded))} 在隔年報表當期欄與資料庫不同（多半是季中重分類），這些科目未修正"
            )
        for issue in result.issues:
            messages.append(f"{year} 年度 {issue}")
        if result.overrides:
            messages.append(result.note)
        processed[year] = result
        sources[year] = "、".join(dict.fromkeys(used))

    _write(con, stock_id, processed, sources, carrying, fetched_at)
    return messages


def _write(
    con: duckdb.DuckDBPyConnection,
    stock_id: str,
    processed: Mapping[int, YearRestatement],
    sources: Mapping[int, str],
    carrying: Mapping[tuple[date, str], tuple[float, float]],
    fetched_at: datetime,
) -> None:
    """只動本次成功處理的年度：寫入修正後數字與 log；先前修正過、這次已不需修正的科目還原成原始值。"""
    update = "UPDATE financial_items SET value = ? WHERE stock_id = ? AND period_end = ? AND statement = 'IS' AND item = ?"
    con.execute("BEGIN TRANSACTION")
    try:
        for year, result in processed.items():
            for (pe, item), (before, _) in carrying.items():
                if pe.year == year and (pe, item) not in result.overrides:
                    con.execute(update, [before, stock_id, pe, item])
                    con.execute(
                        "DELETE FROM restatement_log WHERE stock_id = ? AND period_end = ? AND item = ?",
                        [stock_id, pe, item],
                    )
            for (pe, item), after in result.overrides.items():
                con.execute(update, [after, stock_id, pe, item])
                con.execute(
                    "INSERT OR REPLACE INTO restatement_log VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [stock_id, pe, item, result.originals[(pe, item)], after,
                     f"{sources[year]} {year + 1} 年第 1～3 季報表比較欄", fetched_at],
                )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
