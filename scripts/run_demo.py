"""離線 Demo：不經 LLM，依標準流程串接 4 個 MCP 工具，產出查核規劃備忘錄草稿。

用法：
    uv run python scripts/run_demo.py                               # 模擬資料，預設 9002（塞貨情境）
    uv run python scripts/run_demo.py --stock 9011                  # 模擬：景氣下行（產業共同因素）
    uv run python scripts/run_demo.py --rebuild                     # 重新產生模擬資料庫（更新程式後使用）
    uv run python scripts/run_demo.py --stock 6176 --source real    # 真實資料（需先執行 fetch_data.py）
    uv run python scripts/run_demo.py --stock 3481 --source real --as-of 2026-06-30

--source simulated 不需要 FinMind token，也不需要網路：模擬資料庫不存在時會自動產生。
成功產出報告時結束碼為 0，否則為 1。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

import duckdb

from finstat_agent.common.config import load_settings
from finstat_agent.pipeline import run_pipeline
from finstat_agent.simulator import SCENARIOS, build_simulated_db

ROOT = Path(__file__).resolve().parents[1]
SIM_DB = ROOT / "data" / "simulated.duckdb"


def ensure_simulated_db(db: Path, rebuild: bool = False) -> None:
    if db.is_file() and not rebuild:
        return
    print(f"{'重新產生模擬資料庫' if db.is_file() else '模擬資料庫不存在，產生中'}：{db}")
    db.unlink(missing_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db)) as con:
        truth = build_simulated_db(con)
    db.with_name(db.stem + "_ground_truth.json").write_text(
        json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    # Windows 主控台常為 cp950；統一用 UTF-8 輸出，避免中文與燈號符號造成 UnicodeEncodeError。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    scenarios = "、".join(f"{sc.stock_id} {sc.name}" for sc in SCENARIOS)
    ap = argparse.ArgumentParser(description="離線 Demo：串接 4 個 MCP 工具產出報告草稿")
    ap.add_argument("--stock", default="9002", help=f"公司代號。模擬資料可用：{scenarios}")
    ap.add_argument("--source", choices=("simulated", "real"), default="simulated",
                    help="simulated：模擬資料（離線、免 token）；real：data/finstat.duckdb")
    ap.add_argument("--as-of", default=None, help="分析基準季末日 YYYY-MM-DD；省略時用最新一季")
    ap.add_argument("--rebuild", action="store_true", help="重新產生模擬資料庫，避免沿用舊版模擬資料")
    args = ap.parse_args()
    if args.rebuild and args.source != "simulated":
        ap.error("--rebuild 只適用於 --source simulated")

    settings = load_settings()
    if args.source == "simulated":
        ensure_simulated_db(SIM_DB, args.rebuild)
        settings = replace(settings, database=SIM_DB)
    elif not settings.database.is_file():
        print(f"找不到真實資料庫 {settings.relpath(settings.database)}。\n"
              "請先執行：uv run python scripts/fetch_data.py（需要網路；FINMIND_TOKEN 選填），"
              "或改用 --source simulated。")
        return 1

    print(f"資料來源：{args.source}（{settings.relpath(settings.database)}）　公司：{args.stock}")
    run = run_pipeline(settings, args.stock, args.as_of)
    for i, (name, r) in enumerate(run.steps, 1):
        print(f"\n[{i}] {name}　status={r['status']}　result_id={r['result_id']}")
        print(f"    {r['message']}")
        for w in r.get("warnings", []):
            print(f"    [!] {w}")

    if not run.ok:
        print("\n未產生報告：請依上方狀態訊息處理（例如公司代號、季別或資料不足）。")
        return 1
    print(f"\n報告草稿：{run.report['data']['report_path']}（狀態：待人員確認）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
