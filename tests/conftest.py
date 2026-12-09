from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from finstat_agent.common.config import Settings, load_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG = REPO_ROOT / "config" / "settings.yaml"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """每個測試使用獨立的輸出目錄與資料庫路徑。"""
    return load_settings(CONFIG, root=tmp_path)


def finmind_ok(data: list[dict[str, Any]]) -> bytes:
    return json.dumps({"msg": "success", "status": 200, "data": data}).encode("utf-8")


class FakeFinMind:
    """依 dataset 與 data_id 回傳預設資料的假 API，並記錄收到的請求。"""

    def __init__(self, responses: dict[tuple[str, str | None], list[dict[str, Any]] | Exception]) -> None:
        self.responses = responses
        self.requests: list[tuple[dict[str, str], dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> bytes:
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.requests.append((params, dict(headers)))
        key = (params["dataset"], params.get("data_id"))
        response = self.responses.get(key, [])
        if isinstance(response, Exception):
            raise response
        return finmind_ok(response)


def item(stock_id: str, date: str, type_: str, value: float, name: str = "") -> dict[str, Any]:
    return {"date": date, "stock_id": stock_id, "type": type_, "value": value, "origin_name": name or type_}
