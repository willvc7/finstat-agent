import json

from finstat_agent.common.results import RESULT_ID_PATTERN, ResultStore, make_result, run_tool


def test_make_result_report_message_defaults_to_message():
    r = make_result("x", "ok", "hello")
    assert r["report_message"] == "hello"
    r2 = make_result("x", "ok", "agent only", report_message="human")
    assert r2["message"] == "agent only"
    assert r2["report_message"] == "human"


def test_result_store_writes_strict_json_and_replaces_nan(tmp_path):
    store = ResultStore(tmp_path)
    result = {
        "result_id": "test-20261201000000-abcdef",
        "values": [float("nan"), float("inf"), 1.5],
        "nested": {"x": float("-inf")},
    }
    store.save(result)
    loaded = json.loads((tmp_path / f"{result['result_id']}.json").read_text(encoding="utf-8"))
    assert loaded["values"] == [None, None, 1.5]
    assert loaded["nested"]["x"] is None


def test_corrupt_result_file_returns_none(tmp_path):
    store = ResultStore(tmp_path)
    result_id = "test-20261201000000-abcdef"
    (tmp_path / f"{result_id}.json").write_text("{not json", encoding="utf-8")
    assert store.load(result_id) is None


def test_run_tool_persists_result_and_audit(settings):
    def dummy(s, value):
        return make_result("dummy", "ok", f"value={value}")

    r = run_tool(settings, "dummy", dummy, value=3)
    assert RESULT_ID_PATTERN.match(r["result_id"])
    assert (settings.results_dir / f"{r['result_id']}.json").exists()
    audit = (settings.logs_dir / "tool_calls.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(audit[-1])["result_id"] == r["result_id"]


def test_run_tool_turns_exception_into_structured_error(settings):
    def boom(s):
        raise RuntimeError("kaboom")

    r = run_tool(settings, "boom", boom)
    assert r["status"] == "error"
    assert "kaboom" in r["message"]
    assert "kaboom" in r["report_message"]
    assert (settings.results_dir / f"{r['result_id']}.json").exists()
    assert r["data"] == {} and "Traceback" not in json.dumps(r)  # 堆疊含本機路徑，只寫伺服器 log
