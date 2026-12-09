"""MCP 工具統一回傳格式、結果儲存與稽核日誌。

設計重點：
- 每個工具回傳相同結構的 JSON（status / message / data / sources / warnings），
  Agent 只需理解一種格式。
- 每次呼叫的結果以 result_id 存檔於伺服器端。draft_report 只接受 result_id，
  從伺服器讀取原始結果產生報告，LLM 無法竄改或編造數據。
- 每次呼叫寫入稽核日誌（JSON Lines），可追溯誰在何時以什麼參數呼叫了什麼。
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import traceback
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .config import Settings

Status = Literal[
    "ok",                     # 成功
    "needs_review",           # 有結果，但部分需人工確認（科目缺值、可計算權重不足）
    "not_found",              # 查無資料（Agent 不得自行編造）
    "invalid_input",          # 輸入格式錯誤
    "insufficient_evidence",  # 資料不足以下結論
    "error",                  # 系統錯誤
]

RESULT_ID_PATTERN = re.compile(r"^[a-z_]+-\d{14}-[0-9a-f]{6}$")

logger = logging.getLogger("finstat_agent")


def make_result(
    tool: str,
    status: Status,
    message: str,
    data: dict[str, Any] | None = None,
    sources: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
    report_message: str | None = None,
) -> dict[str, Any]:
    """建立統一回傳結構。

    ``message`` 是給 Agent 的摘要（可能含操作指引）；``report_message`` 是給
    人類報告用的摘要。draft_report 只會使用 report_message，避免把
    「請告知使用者」「禁止……」這類 Agent 指令寫進正式報告。
    """
    return {
        "tool": tool,
        "status": status,
        "message": message,
        "report_message": report_message or message,
        "data": data or {},
        "sources": sources or [],
        "warnings": warnings or [],
    }


def _json_safe(value: Any) -> Any:
    """將非有限浮點數轉成 None，避免輸出非嚴格 JSON 的 NaN/Infinity。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _json_default(value: Any) -> Any:
    if hasattr(value, "item"):  # numpy 純量
        return value.item()
    return str(value)


class ResultStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def new_id(self, tool: str) -> str:
        return f"{tool}-{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"

    def save(self, result: dict[str, Any]) -> str:
        self.directory.mkdir(parents=True, exist_ok=True)
        result_id = result["result_id"]
        path = self.directory / f"{result_id}.json"
        tmp = path.with_name(f"{path.name}.tmp")
        payload = json.dumps(
            _json_safe(result),
            ensure_ascii=False,
            indent=2,
            default=_json_default,
            allow_nan=False,
        )
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        return result_id

    def load(self, result_id: str) -> dict[str, Any] | None:
        if not RESULT_ID_PATTERN.match(result_id or ""):
            return None
        path = self.directory / f"{result_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("failed to read result %s: %s", result_id, exc)
            return None
        return data if isinstance(data, dict) else None


def _append_warning(result: dict[str, Any], message: str) -> None:
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
        result["warnings"] = warnings
    warnings.append(message)


def _audit(settings: Settings, record: dict[str, Any]) -> None:
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    with (settings.logs_dir / "tool_calls.jsonl").open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                _json_safe(record),
                ensure_ascii=False,
                default=_json_default,
                allow_nan=False,
            )
            + "\n"
        )


def run_tool(
    settings: Settings,
    tool: str,
    func: Callable[..., dict[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    """執行工具：計時、例外攔截、指派 result_id、存檔、寫稽核日誌。"""
    started = time.perf_counter()
    try:
        result = func(settings, **kwargs)
    except Exception as exc:  # noqa: BLE001 — 對 Agent 一律回傳結構化錯誤，不讓例外中斷對話
        logger.exception("tool %s failed", tool)
        result = make_result(
            tool,
            "error",
            f"{tool} 執行失敗：{type(exc).__name__}: {exc}。請將此錯誤回報給使用者，不要自行推測結果。",
            data={"traceback": traceback.format_exc(limit=3)},
            report_message=f"{tool} 執行失敗：{type(exc).__name__}: {exc}。請確認系統狀態後再試。",
        )

    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    store = ResultStore(settings.results_dir)
    result["result_id"] = store.new_id(tool)
    result["created_at"] = datetime.now().isoformat(timespec="seconds")

    # 結果存檔與稽核失敗不應讓整個 MCP 呼叫變成未處理例外；但必須讓呼叫者知道
    # 這次結果無法被 draft_report 引用，或稽核紀錄不完整。
    try:
        store.save(result)
    except Exception as exc:  # noqa: BLE001
        logger.exception("failed to persist result for tool %s", tool)
        _append_warning(result, f"結果存檔失敗（{type(exc).__name__}），此 result_id 無法供後續報告引用。")

    try:
        _audit(
            settings,
            {
                "timestamp": result["created_at"],
                "tool": tool,
                "args": kwargs,
                "status": result["status"],
                "result_id": result["result_id"],
                "duration_ms": duration_ms,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("failed to write audit log for tool %s", tool)
        _append_warning(result, f"稽核日誌寫入失敗（{type(exc).__name__}），此次呼叫可能無法追溯。")

    return result
