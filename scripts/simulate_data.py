"""產生模擬財報資料庫（含 ground truth），用來驗證紅旗偵測。

用法：uv run python scripts/simulate_data.py [--db data/simulated.duckdb]
輸出：資料庫 + 同名的 _ground_truth.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import duckdb

from finstat_agent.simulator import build_simulated_db

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / "data" / "simulated.duckdb"))
    args = parser.parse_args()
    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db)) as con:
        truth = build_simulated_db(con)
    out = db.with_name(db.stem + "_ground_truth.json")
    out.write_text(json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")
    for t in truth:
        red = "、".join(f"指標{i}" for i in t["expected_red"]) or "無"
        print(f"{t['stock_id']} {t['name']:<8} 情境 {t['scenario']:<22} 預期紅燈：{red}")
    print(f"\n資料庫：{db}\nground truth：{out}")


if __name__ == "__main__":
    main()
