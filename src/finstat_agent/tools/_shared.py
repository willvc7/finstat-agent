"""各工具共用的輸入檢查與公司資訊。"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

import duckdb

from ..common.config import Settings
from ..common.results import make_result


def check_stock_id(settings: Settings, tool: str, stock_id: str) -> dict[str, Any] | None:
    """格式不符回傳 invalid_input；已改組的舊代號回傳 not_found 並建議新代號；正常回傳 None。"""
    if not re.fullmatch(settings.query.stock_id_pattern, stock_id):
        return make_result(
            tool,
            "invalid_input",
            f"公司代號格式不符：{stock_id!r}。台灣上市櫃公司代號為 4 位數字，例如 6176。請向使用者確認，不要自行猜測。",
            report_message=f"公司代號格式不符：{stock_id!r}。",
        )
    link = next((lk for lk in settings.lineage if lk.predecessor_id == stock_id), None)
    if link:
        return make_result(
            tool,
            "not_found",
            f"{stock_id} 已於 {link.effective_date} 改組為 {link.successor_id}（{link.note}）。"
            f"請改查 {link.successor_id}，其資料已接續 {stock_id} 的歷史。",
            data={"suggested_stock_id": link.successor_id},
            report_message=f"{stock_id} 已改組為 {link.successor_id}。",
        )
    return None


def parse_as_of(tool: str, as_of: str | None) -> tuple[date | None, dict[str, Any] | None]:
    if not as_of:
        return None, None
    try:
        return date.fromisoformat(as_of), None
    except ValueError:
        return None, make_result(tool, "invalid_input", f"as_of 需為 YYYY-MM-DD 格式的季末日（收到 {as_of!r}）。")


def company_not_found(con: duckdb.DuckDBPyConnection, tool: str, stock_id: str) -> dict[str, Any]:
    available = [r[0] for r in con.execute("SELECT DISTINCT stock_id FROM analysis_items ORDER BY 1").fetchall()]
    return make_result(
        tool,
        "not_found",
        f"資料庫中沒有 {stock_id} 的財報。目前可查詢的公司：{', '.join(available)}。"
        "請如實告知使用者，不可編造數字；如需新增公司，請執行 scripts/fetch_data.py。",
        data={"available_stock_ids": available},
        report_message=f"資料庫中沒有 {stock_id} 的財報。",
    )


def period_not_found(tool: str, stock_id: str, as_of: str, first: str, last: str) -> dict[str, Any]:
    return make_result(
        tool,
        "not_found",
        f"{stock_id} 沒有 {as_of} 這一季的財報。可用期間：{first} ～ {last}。",
        data={"first_period": first, "last_period": last},
    )


def company_info(con: duckdb.DuckDBPyConnection, settings: Settings, stock_id: str) -> dict[str, Any]:
    row = con.execute(
        "SELECT stock_name, market, industry_categories FROM companies WHERE stock_id = ?", [stock_id]
    ).fetchone()
    info: dict[str, Any] = {
        "stock_id": stock_id,
        "stock_name": row[0] if row else None,
        "market": {"twse": "上市", "tpex": "上櫃"}.get(row[1], row[1]) if row else None,
        "industry_categories": row[2].split(";") if row and row[2] else [],
        # 同業群組以資料庫為準（抓資料時由設定檔寫入；模擬資料庫有自己的群組）
        "peer_groups": [
            r[0] for r in con.execute(
                "SELECT group_name FROM peer_groups WHERE stock_id = ? ORDER BY 1", [stock_id]
            ).fetchall()
        ],
    }
    link = next((lk for lk in settings.lineage if lk.successor_id == stock_id), None)
    if link:
        info["lineage"] = {
            "predecessor_id": link.predecessor_id,
            "effective_date": link.effective_date,
            "note": link.note,
        }
    return info


def lineage_note(company: dict[str, Any]) -> str | None:
    lin = company.get("lineage")
    if not lin:
        return None
    return f"本公司於 {lin['effective_date']} 由 {lin['predecessor_id']} 改組而來，之前的數字取自 {lin['predecessor_id']}。"


def sources_for(con: duckdb.DuckDBPyConnection, stock_id: str, periods: str) -> list[dict[str, Any]]:
    source_rows = con.execute(
        "SELECT DISTINCT source_stock_id FROM analysis_items WHERE stock_id = ?", [stock_id]
    ).fetchall()
    fetched_at = con.execute("SELECT max(fetched_at) FROM analysis_items WHERE stock_id = ?", [stock_id]).fetchone()[0]
    source_ids = sorted(r[0] for r in source_rows)
    sources: list[dict[str, Any]] = [
        {
            "type": "database",
            "table": "analysis_items",
            "key": stock_id,
            "periods": periods,
            "source_stock_ids": source_ids,
        },
        {"type": "api", "provider": "FinMind（公開資訊觀測站資料）", "fetched_at": str(fetched_at) if fetched_at else None},
    ]
    # 有用隔年報表比較欄修正過追溯重編的數字，要在來源中說明（修正前後的數字在 restatement_log）
    if source_ids and con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'restatement_log'"
    ).fetchone()[0]:
        marks = ", ".join("?" for _ in source_ids)
        n, first, last = con.execute(
            f"SELECT count(*), min(period_end), max(period_end) FROM restatement_log WHERE stock_id IN ({marks})",  # noqa: S608
            source_ids,
        ).fetchone()
        if n:
            sources.append(
                {
                    "type": "api",
                    "provider": "公開資訊觀測站（隔年報表比較欄，追溯重編修正）",
                    "items": n,
                    "corrected_periods": f"{first}~{last}",
                }
            )
    return sources
