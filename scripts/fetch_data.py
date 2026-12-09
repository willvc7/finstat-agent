"""抓取同業群組公司的財報與季末股價，存進本機 DuckDB。

用法：
    uv run python scripts/fetch_data.py                  # 抓設定檔中所有同業群組公司
    uv run python scripts/fetch_data.py --stocks 6176 2409
    uv run python scripts/fetch_data.py --start-date 2020-01-01

FinMind token（選填，可提高額度）從環境變數讀取（預設 FINMIND_TOKEN），不寫進設定檔或命令列。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from finstat_agent.common.config import load_settings  # noqa: E402
from finstat_agent.data_source import FinMindClient, fetch_all  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")  # Windows cp950 主控台也能顯示中文與符號

    settings = load_settings()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stocks", nargs="+", help="公司代號；省略時抓設定檔中所有同業群組公司")
    parser.add_argument("--start-date", default=settings.data_source.start_date, help="起始日（會調整到該年 1 月 1 日）")
    parser.add_argument("--db", type=Path, default=settings.database, help="資料庫路徑")
    args = parser.parse_args(argv)

    stock_ids = args.stocks or list(settings.fetch_stock_ids())
    pattern = re.compile(settings.query.stock_id_pattern)
    bad = [s for s in stock_ids if not pattern.fullmatch(s)]
    if bad:
        parser.error(f"公司代號格式不符（{settings.query.stock_id_pattern}）：{', '.join(bad)}")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.start_date):
        parser.error("--start-date 需為 YYYY-MM-DD")

    token = os.environ.get(settings.data_source.token_env)
    client = FinMindClient(
        settings.data_source.base_url,
        token=token,
        timeout=settings.data_source.timeout_seconds,
        min_interval=settings.data_source.min_interval_seconds,
    )

    args.db.parent.mkdir(parents=True, exist_ok=True)
    print(f"抓取 {len(stock_ids)} 家公司，起始 {args.start_date[:4]}-01-01，{'有' if token else '未設定'} token")
    with duckdb.connect(str(args.db)) as con:
        summaries, global_errors = fetch_all(
            con, client, stock_ids, args.start_date, settings.peers.groups, lineage=settings.lineage
        )

    print(f"\n共呼叫 API {client.calls} 次，資料庫：{settings.relpath(args.db)}\n")
    for e in global_errors:
        print(f"⚠ {e}")
    for s in summaries:
        span = s.periods.get("IS") or s.periods.get("BS")
        span_text = f"{span[0]} ~ {span[1]}" if span else "無資料"
        rows = "、".join(f"{k} {v}" for k, v in s.rows.items())
        print(f"{'✓' if s.ok else '✗'} {s.stock_id}  {span_text}  （{rows}）")
        for issue in s.issues:
            print(f"    · {issue}")
        for err in s.errors:
            print(f"    ✗ {err}")

    return 0 if all(s.ok for s in summaries) and not global_errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
