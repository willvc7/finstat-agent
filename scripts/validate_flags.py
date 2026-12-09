"""驗證紅旗評分：模擬資料的偵測率與誤報率，以及真實資料的歷史觸發比例（門檻校準用）。

用法：uv run python scripts/validate_flags.py [--seeds 30] [--since 2018-12-31] [--out docs/validation.md]

1. 模擬資料：每個情境換 N 組亂數種子重新產生，計算
   - 偵測率：預期紅燈的指標全部亮紅燈的比例
   - 誤報：正常公司出現任何紅燈／黃燈的比例；異常公司「非預期」紅燈的次數
   DIO、DSO 同時用「平均餘額」與「期末餘額」兩種口徑跑，比較差異。
2. 真實資料：同業群組每家公司、每一季都重算一次，統計各指標黃燈／紅燈的觸發比例，
   以及 Beneish M、Altman Z 的區間分布（設計文件 5.2 g2：黃燈比例偏高時考慮調整門檻）。
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from finstat_agent.common.config import Settings, load_settings
from finstat_agent.peers import analyze
from finstat_agent.red_flags import CompanyData, assess, flag_levels, load_company
from finstat_agent.simulator import SCENARIOS, build_simulated_db

ROOT = Path(__file__).resolve().parents[1]
INDICATOR_NAMES = {1: "存貨", 2: "應收", 3: "應計", 4: "其他應收／預付", 5: "毛利率背離", 6: "M／Z 模型"}


def with_basis(settings: Settings, basis: str) -> Settings:
    return replace(settings, red_flags=replace(settings.red_flags, turnover_basis=basis))


def _groups(con: duckdb.DuckDBPyConnection) -> dict[str, list[str]]:
    return {g: list(m) for g, m in con.execute(
        "SELECT group_name, list(stock_id ORDER BY stock_id) FROM peer_groups GROUP BY 1").fetchall()}


def _peers_of(sid: str, groups: dict[str, list[str]], data: dict[str, CompanyData], min_peer: int):
    for name, members in sorted(groups.items()):
        if sid in members and len(members) >= min_peer:
            return name, {m: data[m] for m in members if m != sid and m in data}
    return None, {}


def simulate(settings: Settings, seeds: int) -> dict[str, dict]:
    """回傳 {口徑: {情境代號: 統計}}。"""
    out: dict[str, dict] = {}
    for basis in ("average", "ending"):
        s = with_basis(settings, basis)
        stats: dict[str, dict] = defaultdict(lambda: {"n": 0, "detected": 0, "any_red": 0, "any_yellow": 0,
                                                      "extra_red": Counter(), "scores": [],
                                                      "peer_n": 0, "peer_ok": 0})
        for k in range(seeds):
            scenarios = tuple(replace(sc, seed=sc.seed * 1000 + k) for sc in SCENARIOS)
            con = duckdb.connect(":memory:")
            build_simulated_db(con, scenarios)
            groups = _groups(con)
            data = {sc.stock_id: load_company(con, sc.stock_id) for sc in scenarios}
            for sc in scenarios:
                c = data[sc.stock_id]
                group, peers = _peers_of(sc.stock_id, groups, data, s.peers.min_peer_count)
                r = assess(c, c.wide.index.max(), s, peers, group)
                levels = flag_levels(r)
                reds = {i for i, lv in levels.items() if lv == "red"}
                st = stats[sc.stock_id]
                st["scenario"], st["name"], st["expected"] = sc.scenario, sc.name, sc.expected_red
                st["n"] += 1
                st["detected"] += set(sc.expected_red) <= reds
                st["any_red"] += bool(reds)
                st["any_yellow"] += any(lv == "yellow" for lv in levels.values())
                st["extra_red"].update(reds - set(sc.expected_red))
                st["scores"].append(r["total_score"])
                if basis == "average" and sc.peer_pattern != "none" and sc.expected_red:
                    judged = {j["no"]: j["judgement"] for j in analyze(con, sc.stock_id, None, s)["judgements"]}
                    st["peer_n"] += 1
                    st["peer_ok"] += all(judged[i] == sc.peer_pattern for i in sc.expected_red)
            con.close()
        out[basis] = dict(stats)
    return out


def real_history(settings: Settings, since: str) -> tuple[pd.DataFrame, list[str]]:
    with duckdb.connect(str(settings.database), read_only=True) as con:
        ids = list(settings.peers.all_stock_ids())
        groups = _groups(con)
        data = {sid: d for sid in ids if (d := load_company(con, sid)) is not None}
    rows = []
    for sid, c in data.items():
        group, peers = _peers_of(sid, groups, data, settings.peers.min_peer_count)
        for at in c.wide.index[c.wide.index >= pd.Timestamp(since)]:
            r = assess(c, at, settings, peers, group)
            row = {"stock_id": sid, "name": c.name, "as_of": at.date(), "score": r["total_score"],
                   "computable": r["computable_weight"],
                   "level": r["risk_level"]["label"] if r["risk_level"] else "不評等級",
                   "m": r["models"]["beneish"]["m"], "z": r["models"]["altman"]["z"]}
            row.update({f"i{k}": v for k, v in flag_levels(r).items()})
            rows.append(row)
    return pd.DataFrame(rows), ids


def _pct(x: float) -> str:
    return f"{x:.0%}"


def render(sim: dict, hist: pd.DataFrame, settings: Settings, seeds: int, since: str) -> str:
    rf = settings.red_flags
    lines = [
        "# 紅旗評分驗證報告",
        "",
        f"> 由 `scripts/validate_flags.py` 產生（{date.today()}）。門檻見 `config/settings.yaml` 的 `red_flags`；"
        f"目前 DIO／DSO 口徑：**{rf.turnover_basis}**；任一紅燈時等級至少為：**{rf.red_light_min_level}**（不含：{'、'.join(rf.red_light_floor_exclude) or '無'}）。",
        "",
        f"## 1. 模擬資料（{seeds} 組亂數種子 × {len(SCENARIOS)} 家）",
        "",
        "- **偵測率**：預期紅燈的指標全部亮紅燈的比例（正常、資料品質情境沒有預期紅燈，必為 100%）",
        "- **任一紅燈／黃燈**：該情境出現任何紅燈或黃燈的比例；正常公司這兩欄就是誤報率",
        "- **非預期紅燈**：預期以外亮紅燈的指標與次數",
        "- **同業判讀正確**：預期紅燈的指標被 analyze_peers 判為正確類型（模擬A：公司特有；模擬B：產業共同）的比例（只跑平均餘額口徑）",
        "",
    ]
    for basis, label in (("average", "平均餘額（期初＋期末）÷ 2"), ("ending", "期末餘額")):
        lines += [f"### DIO／DSO 用{label}", "",
                  "| 代號 | 情境 | 預期紅燈 | 偵測率 | 任一紅燈 | 任一黃燈 | 平均分數 | 非預期紅燈（次數） | 同業判讀正確 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for sid, st in sim[basis].items():
            exp = "、".join(str(i) for i in st["expected"]) or "—"
            extra = "、".join(f"指標{i}（{n}）" for i, n in sorted(st["extra_red"].items())) or "—"
            mean = sum(st["scores"]) / st["n"]
            lines.append(f"| {sid} | {st['name']} | {exp} | {_pct(st['detected'] / st['n'])} | "
                         f"{_pct(st['any_red'] / st['n'])} | {_pct(st['any_yellow'] / st['n'])} | {mean:.1f} | {extra} | "
                         f"{_pct(st['peer_ok'] / st['peer_n']) if st['peer_n'] else '—'} |")
        lines.append("")

    n = len(hist)
    lines += [
        f"## 2. 真實資料：{since} 起每一季重算（{hist['stock_id'].nunique()} 家、{n} 個公司季）",
        "",
        "### 各指標觸發比例",
        "",
        "| 指標 | 紅燈 | 黃燈 | 正常 | 資料不足 |",
        "|---|---|---|---|---|",
    ]
    for k, name in INDICATOR_NAMES.items():
        vc = hist[f"i{k}"].value_counts()
        lines.append(f"| {k}. {name} | " + " | ".join(_pct(vc.get(lv, 0) / n) for lv in
                                                    ("red", "yellow", "green", "insufficient")) + " |")
    m = hist["m"].dropna()
    z = hist["z"].dropna()
    by, br = rf.t("beneish", "yellow"), rf.t("beneish", "red")
    ay, ar = rf.t("altman", "yellow"), rf.t("altman", "red")
    lines += [
        "",
        "### Beneish M（5 變數版）分布",
        "",
        f"可計算 {len(m)}／{n} 季（毛利率為負的季別無法計算）。",
        "",
        "| 區間 | 比例 |",
        "|---|---|",
        f"| M ≦ {by}（正常） | {_pct((m <= by).mean())} |",
        f"| {by} ＜ M ≦ {br}（黃燈） | {_pct(((m > by) & (m <= br)).mean())} |",
        f"| M ＞ {br}（紅燈） | {_pct((m > br).mean())} |",
        "",
        f"5.2 g2 校準參考：若黃燈下限改為 −2.00，黃燈比例會是 {_pct(((m > -2.00) & (m <= br)).mean())}"
        f"（目前 {_pct(((m > by) & (m <= br)).mean())}）。",
        "",
        "### Altman Z 分布",
        "",
        f"可計算 {len(z)}／{n} 季。",
        "",
        "| 區間 | 比例 |",
        "|---|---|",
        f"| Z ＞ {ay}（安全） | {_pct((z > ay).mean())} |",
        f"| {ar} ≦ Z ≦ {ay}（灰色地帶，黃燈） | {_pct(((z >= ar) & (z <= ay)).mean())} |",
        f"| Z ＜ {ar}（紅燈） | {_pct((z < ar).mean())} |",
        "",
        "### 各公司風險等級分布（季數）",
        "",
    ]
    table = hist.pivot_table(index=["stock_id", "name"], columns="level", values="score", aggfunc="count", fill_value=0)
    cols = [c for c in ("正常", "關注", "高警戒", "極高風險", "不評等級") if c in table.columns]
    lines += ["| 公司 | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for (sid, name), row in table[cols].iterrows():
        lines.append(f"| {sid} {name} | " + " | ".join(str(int(row[c])) for c in cols) + " |")
    latest = hist.sort_values("as_of").groupby("stock_id").tail(1)
    lines += ["", "### 最新一季", "", "| 公司 | 季別 | 分數 | 等級 | 1 | 2 | 3 | 4 | 5 | 6 | M | Z |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    icon = {"red": "🔴", "yellow": "🟡", "green": "🟢", "insufficient": "⚪"}
    for _, r in latest.iterrows():
        mz = lambda v: "—" if pd.isna(v) else f"{v:.2f}"  # noqa: E731
        lines.append(f"| {r['stock_id']} {r['name']} | {r['as_of']} | {r['score']:g} | {r['level']} | "
                     + " | ".join(icon[r[f'i{k}']] for k in range(1, 7)) + f" | {mz(r['m'])} | {mz(r['z'])} |")
    lines += peer_section(settings)
    return "\n".join(lines) + "\n"


def peer_section(settings: Settings) -> list[str]:
    """真實資料最新一季：亮燈指標的同業判讀。"""
    lines = ["", "### 最新一季同業判讀（analyze_peers）", "",
             "| 公司 | 亮燈指標 → 判讀 | 長期高於同業 |", "|---|---|---|"]
    with duckdb.connect(str(settings.database), read_only=True) as con:
        for sid in settings.peers.all_stock_ids():
            r = analyze(con, sid, None, settings)
            name = r.get("names", {}).get(sid, sid)
            if r["status"] != "ok":
                lines.append(f"| {sid} {name} | 同業不足 {settings.peers.min_peer_count} 家，無法判斷 | — |")
                continue
            flagged = "；".join(f"指標{j['no']} {j['own_level_label']} → {j['judgement_label']}"
                                for j in r["judgements"] if j["own_level"] in ("red", "yellow")) or "無"
            high = "、".join(s["label"].split("占")[0] for s in r["structural"] if s["position"] == "high") or "—"
            lines.append(f"| {sid} {name} | {flagged} | {high} |")
    return lines


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--since", default="2018-12-31")
    parser.add_argument("--out", default=str(ROOT / "docs" / "validation.md"))
    args = parser.parse_args()
    settings = load_settings()
    sim = simulate(settings, args.seeds)
    hist, _ = real_history(settings, args.since)
    text = render(sim, hist, settings, args.seeds, args.since)
    Path(args.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
