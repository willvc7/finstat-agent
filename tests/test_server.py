"""MCP Server：工具註冊、唯讀標註與 instructions 中的防呆規則。"""

import asyncio

from finstat_agent.server import mcp

TOOLS = {"query_financials", "detect_red_flags", "analyze_peers", "draft_report"}


def _tools():
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_exactly_four_tools_registered():
    tools = _tools()
    assert set(tools) == TOOLS
    for t in tools.values():
        assert t.description and t.input_schema["properties"]


def test_analysis_tools_are_read_only():
    tools = _tools()
    for name in ("query_financials", "detect_red_flags", "analyze_peers"):
        assert tools[name].annotations.read_only_hint is True
    # draft_report 會寫報告檔，所以不是唯讀，但也不是破壞性操作
    assert tools["draft_report"].annotations.read_only_hint is False
    assert tools["draft_report"].annotations.destructive_hint is False


def test_draft_report_only_takes_result_ids():
    props = _tools()["draft_report"].input_schema["properties"]
    assert set(props) == {"red_flags_result_id", "peers_result_id", "financials_result_id", "analyst_notes"}
    assert _tools()["draft_report"].input_schema["required"] == ["red_flags_result_id"]


def test_instructions_contain_guardrails():
    text = mcp.instructions
    for rule in ("禁止自行編造", "不代表舞弊", "不可說「這家公司作假帳」", "不提供投資建議", "沒有寄送功能",
                 "只要有 warnings 就要一併告知使用者"):
        assert rule in text, rule


def test_instructions_list_peer_groups_from_settings():
    for group in ("面板", "背光模組", "光學鏡頭"):
        assert group in mcp.instructions


def test_instructions_follow_pipeline_order():
    text = mcp.instructions
    order = ["1. detect_red_flags", "2. analyze_peers", "3. query_financials", "4. draft_report"]
    positions = [text.index(step) for step in order]
    assert positions == sorted(positions)
    assert "沿用 detect_red_flags 回傳的 as_of" in text and "不要傳入" in text
