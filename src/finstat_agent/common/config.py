"""設定檔讀取：所有門檻值、路徑、同業群組集中於 config/settings.yaml。

專案根目錄判定順序：
1. 環境變數 FINSTAT_AGENT_HOME
2. 本檔案往上推算（src/finstat_agent/common/config.py → 專案根目錄）

設定檔路徑可用環境變數 FINSTAT_AGENT_CONFIG 覆寫（測試時使用）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

REQUIRED_SECTIONS = ("paths", "data_source", "query", "peers", "red_flags")
RISK_LEVEL_CODES = ("normal", "watch", "high", "critical")
RED_FLAG_WEIGHTS = ("inventory", "receivables", "accruals", "other_assets", "margin_divergence", "models")


def project_root() -> Path:
    """回傳專案根目錄。

    優先使用 FINSTAT_AGENT_HOME；否則從本檔往上尋找含 config/settings.yaml 的目錄。
    找不到時（例如以 wheel 安裝）退回目前工作目錄，讓相對路徑有合理基準。
    """
    env = os.environ.get("FINSTAT_AGENT_HOME")
    if env:
        return Path(env).resolve()

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config" / "settings.yaml").is_file():
            return parent
    return Path.cwd().resolve()


def bundled_config_path() -> Path | None:
    """wheel 內附的預設設定檔（原始碼安裝時不存在）。"""
    candidate = Path(__file__).resolve().parents[1] / "config" / "settings.yaml"
    return candidate if candidate.is_file() else None


@dataclass(frozen=True)
class DataSourceSettings:
    base_url: str
    start_date: str
    timeout_seconds: float
    min_interval_seconds: float
    token_env: str


@dataclass(frozen=True)
class RestatementSettings:
    """用隔年報表比較欄修正追溯重編（公開資訊觀測站；見 restatement.py）。"""

    enabled: bool = True
    base_url: str = "https://mops.twse.com.tw/mops/api/t164sb04"
    from_year: int = 2016
    timeout_seconds: float = 30.0
    min_interval_seconds: float = 1.5
    tolerance_ntd: float = 1000.0  # 差異在此金額（元）以內視為四捨五入誤差


@dataclass(frozen=True)
class QuerySettings:
    stock_id_pattern: str


@dataclass(frozen=True)
class PeerSettings:
    min_peer_count: int
    groups: Mapping[str, tuple[str, ...]]

    def all_stock_ids(self) -> tuple[str, ...]:
        """所有同業群組中的公司代號（去重、保留設定檔順序）。"""
        seen: dict[str, None] = {}
        for members in self.groups.values():
            for sid in members:
                seen.setdefault(sid, None)
        return tuple(seen)

    def groups_of(self, stock_id: str) -> tuple[str, ...]:
        return tuple(name for name, members in self.groups.items() if stock_id in members)


@dataclass(frozen=True)
class Lineage:
    """公司代號沿革：successor（新代號）接續 predecessor（舊代號）的歷史資料。"""

    successor_id: str
    predecessor_id: str
    effective_date: str
    note: str = ""


@dataclass(frozen=True)
class ReportSettings:
    author_label: str


@dataclass(frozen=True)
class RedFlagSettings:
    """紅旗評分門檻。各指標的門檻放在 thresholds[指標代碼][門檻名稱]。"""

    baseline_quarters: int
    turnover_basis: str
    min_computable_weight: float
    red_light_min_level: str
    red_light_floor_exclude: tuple[str, ...]
    weights: Mapping[str, float]
    thresholds: Mapping[str, Mapping[str, float]]

    def t(self, indicator: str, name: str) -> float:
        return self.thresholds[indicator][name]


@dataclass(frozen=True)
class PeerAnalysisSettings:
    industry_share: float = 0.5
    structural_window: int = 8
    structural_min_hits: int = 6
    relative_gap: float = 0.20
    margin_gap_pp: float = 5.0


@dataclass(frozen=True)
class Settings:
    root: Path
    database: Path
    outputs: Path
    data_source: DataSourceSettings
    query: QuerySettings
    peers: PeerSettings
    report: ReportSettings
    red_flags: RedFlagSettings
    lineage: tuple[Lineage, ...] = ()
    peer_analysis: PeerAnalysisSettings = PeerAnalysisSettings()
    restatement: RestatementSettings = RestatementSettings()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def fetch_stock_ids(self) -> tuple[str, ...]:
        """需要抓取的公司：同業群組公司，加上其舊代號（用來接續歷史資料）。"""
        ids = dict.fromkeys(self.peers.all_stock_ids())
        for link in self.lineage:
            if link.successor_id in ids:
                ids.setdefault(link.predecessor_id, None)
        return tuple(ids)

    @property
    def results_dir(self) -> Path:
        return self.outputs / "results"

    @property
    def reports_dir(self) -> Path:
        return self.outputs / "reports"

    @property
    def logs_dir(self) -> Path:
        return self.outputs / "logs"

    def relpath(self, path: Path | str) -> str:
        """回傳相對於專案根目錄的路徑（POSIX 格式），無法相對化時回傳絕對路徑。"""
        p = Path(path).resolve()
        try:
            return p.relative_to(self.root).as_posix()
        except ValueError:
            return p.as_posix()


def _resolve(root: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (root / p).resolve()


RED_FLAG_THRESHOLDS: dict[str, tuple[str, ...]] = {
    "inventory": ("yellow_sigma", "red_sigma", "peer_premium", "red_gap_pp"),
    "receivables": ("yellow_gap_pp", "red_gap_pp", "yellow_sigma", "red_sigma"),
    "accruals": ("yellow_ratio", "yellow_quarters", "red_ratio", "red_quarters", "negative_cfo_quarters"),
    "other_assets": ("yellow_sigma", "red_sigma", "yellow_yoy_pp", "red_yoy_pp"),
    "margin_divergence": ("yellow_revenue_qoq", "yellow_margin_pp", "red_revenue_qoq", "red_margin_pp"),
    "beneish": ("yellow", "red"),
    "altman": ("yellow", "red", "share_count_tolerance"),
}


def _red_flags(raw: Mapping[str, Any]) -> RedFlagSettings:
    if not isinstance(raw, dict):
        raise TypeError("red_flags 必須是 mapping")
    weights = {k: float(raw["weights"][k]) for k in RED_FLAG_WEIGHTS}
    thresholds = {
        ind: MappingProxyType({name: float(raw[ind][name]) for name in names})
        for ind, names in RED_FLAG_THRESHOLDS.items()
    }
    rf = RedFlagSettings(
        baseline_quarters=int(raw["baseline_quarters"]),
        turnover_basis=str(raw["turnover_basis"]),
        min_computable_weight=float(raw["min_computable_weight"]),
        red_light_min_level=str(raw.get("red_light_min_level", "normal")),
        red_light_floor_exclude=tuple(str(k) for k in (raw.get("red_light_floor_exclude") or ())),
        weights=MappingProxyType(weights),
        thresholds=MappingProxyType(thresholds),
    )
    if abs(sum(weights.values()) - 100) > 1e-9:
        raise ValueError(f"red_flags.weights 合計需為 100（目前 {sum(weights.values()):g}）")
    if rf.turnover_basis not in ("average", "ending"):
        raise ValueError("red_flags.turnover_basis 只能是 average 或 ending")
    if rf.red_light_min_level not in RISK_LEVEL_CODES:
        raise ValueError(f"red_flags.red_light_min_level 只能是 {', '.join(RISK_LEVEL_CODES)}")
    unknown = [k for k in rf.red_light_floor_exclude if k not in RED_FLAG_WEIGHTS]
    if unknown:
        raise ValueError(f"red_flags.red_light_floor_exclude 有未知的指標代碼：{', '.join(unknown)}")
    if rf.baseline_quarters < 4:
        raise ValueError("red_flags.baseline_quarters 至少為 4")
    pairs = [("inventory", "yellow_sigma", "red_sigma"), ("receivables", "yellow_sigma", "red_sigma"),
             ("receivables", "yellow_gap_pp", "red_gap_pp"), ("accruals", "yellow_ratio", "red_ratio"),
             ("other_assets", "yellow_sigma", "red_sigma"), ("other_assets", "yellow_yoy_pp", "red_yoy_pp"),
             ("margin_divergence", "yellow_margin_pp", "red_margin_pp"), ("beneish", "yellow", "red"),
             ("altman", "red", "yellow")]
    for ind, low, high in pairs:
        if not rf.t(ind, low) < rf.t(ind, high):
            raise ValueError(f"red_flags.{ind}：{low} 必須小於 {high}")
    if not rf.t("margin_divergence", "red_revenue_qoq") < rf.t("margin_divergence", "yellow_revenue_qoq") < 0:
        raise ValueError("red_flags.margin_divergence：紅燈的營收季減門檻必須比黃燈更負，且都小於 0")
    return rf


def load_settings(config_path: Path | str | None = None, root: Path | None = None) -> Settings:
    root = (root or project_root()).resolve()
    if config_path is None:
        config_path = os.environ.get("FINSTAT_AGENT_CONFIG")
    if config_path is None:
        project_config = root / "config" / "settings.yaml"
        config_path = project_config if project_config.is_file() else bundled_config_path() or project_config
    config_path = Path(config_path)
    if not config_path.is_file():
        raise FileNotFoundError(
            f"找不到設定檔 {config_path}。請設定 FINSTAT_AGENT_HOME（專案根目錄）"
            "或 FINSTAT_AGENT_CONFIG（設定檔路徑）。"
        )

    with config_path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict):
        raise ValueError(f"設定檔 {config_path} 內容必須是 YAML 物件（mapping）。")

    missing_sections = [k for k in REQUIRED_SECTIONS if k not in raw]
    if missing_sections:
        raise ValueError(f"設定檔 {config_path} 缺少必要區段：{', '.join(missing_sections)}")

    try:
        paths = raw["paths"]
        src = raw["data_source"]
        qry = raw["query"]
        prs = raw["peers"]
        rpt = raw.get("report", {}) or {}

        data_source = DataSourceSettings(
            base_url=str(src["base_url"]),
            start_date=str(src["start_date"]),
            timeout_seconds=float(src["timeout_seconds"]),
            min_interval_seconds=float(src["min_interval_seconds"]),
            token_env=str(src.get("token_env", "FINMIND_TOKEN")),
        )
        query = QuerySettings(stock_id_pattern=str(qry["stock_id_pattern"]))
        raw_groups = prs["groups"]
        if not isinstance(raw_groups, dict):
            raise TypeError("peers.groups 必須是「群組名稱: [公司代號, ...]」的 mapping")
        groups = MappingProxyType({str(name): tuple(str(s) for s in members) for name, members in raw_groups.items()})
        peers = PeerSettings(min_peer_count=int(prs["min_peer_count"]), groups=groups)
        report = ReportSettings(author_label=str(rpt.get("author_label", "財報異常分析 Agent")))
        raw_lineage = raw.get("lineage") or {}
        if not isinstance(raw_lineage, dict):
            raise TypeError("lineage 必須是「新代號: {predecessor, effective_date, note}」的 mapping")
        lineage = tuple(
            Lineage(
                successor_id=str(successor),
                predecessor_id=str(spec["predecessor"]),
                effective_date=str(spec["effective_date"]),
                note=str(spec.get("note", "")),
            )
            for successor, spec in raw_lineage.items()
        )
        red_flags = _red_flags(raw["red_flags"])
        pa = raw.get("peer_analysis") or {}
        peer_analysis = PeerAnalysisSettings(
            industry_share=float(pa.get("industry_share", 0.5)),
            structural_window=int(pa.get("structural_window", 8)),
            structural_min_hits=int(pa.get("structural_min_hits", 6)),
            relative_gap=float(pa.get("relative_gap", 0.20)),
            margin_gap_pp=float(pa.get("margin_gap_pp", 5.0)),
        )
        rs = raw.get("restatement") or {}
        restatement = RestatementSettings(
            enabled=bool(rs.get("enabled", True)),
            base_url=str(rs.get("base_url", RestatementSettings.base_url)),
            from_year=int(rs.get("from_year", RestatementSettings.from_year)),
            timeout_seconds=float(rs.get("timeout_seconds", RestatementSettings.timeout_seconds)),
            min_interval_seconds=float(rs.get("min_interval_seconds", RestatementSettings.min_interval_seconds)),
            tolerance_ntd=float(rs.get("tolerance_ntd", RestatementSettings.tolerance_ntd)),
        )
    except KeyError as exc:
        raise ValueError(f"設定檔 {config_path} 缺少必要欄位：{exc.args[0]}") from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f"設定檔 {config_path} 格式錯誤：{exc}") from exc

    # 基本驗證：設定錯誤應在啟動時明確失敗，而不是在分析途中才出現難以理解的例外。
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_source.start_date):
        raise ValueError("data_source.start_date 需為 YYYY-MM-DD 格式。")
    if data_source.timeout_seconds <= 0:
        raise ValueError("data_source.timeout_seconds 必須大於 0。")
    if data_source.min_interval_seconds < 0:
        raise ValueError("data_source.min_interval_seconds 不可為負值。")
    if restatement.timeout_seconds <= 0 or restatement.min_interval_seconds < 0 or restatement.tolerance_ntd < 0:
        raise ValueError("restatement.timeout_seconds 必須大於 0，min_interval_seconds 與 tolerance_ntd 不可為負值。")
    if not 2010 <= restatement.from_year <= 2100:
        raise ValueError("restatement.from_year 需為合理的西元年。")

    try:
        stock_re = re.compile(query.stock_id_pattern)
    except re.error as exc:
        raise ValueError(f"query.stock_id_pattern 不是合法的正規表示式：{exc}") from exc

    if peers.min_peer_count < 2:
        raise ValueError("peers.min_peer_count 至少為 2（同業比較至少需要 2 家公司）。")
    if not peers.groups:
        raise ValueError("peers.groups 不可為空。")
    for name, members in peers.groups.items():
        if not members:
            raise ValueError(f"peers.groups.{name} 不可為空。")
        if len(set(members)) != len(members):
            raise ValueError(f"peers.groups.{name} 的公司代號不可重複。")
        bad = [m for m in members if not stock_re.fullmatch(m)]
        if bad:
            raise ValueError(f"peers.groups.{name} 有不符合 stock_id_pattern 的代號：{', '.join(bad)}")

    if not 0 < peer_analysis.industry_share <= 1:
        raise ValueError("peer_analysis.industry_share 需介於 0 與 1 之間。")
    if not 1 <= peer_analysis.structural_min_hits <= peer_analysis.structural_window:
        raise ValueError("peer_analysis.structural_min_hits 需介於 1 與 structural_window 之間。")

    successors = {link.successor_id for link in lineage}
    for link in lineage:
        where = f"lineage.{link.successor_id}"
        bad = [s for s in (link.successor_id, link.predecessor_id) if not stock_re.fullmatch(s)]
        if bad:
            raise ValueError(f"{where} 有不符合 stock_id_pattern 的代號：{', '.join(bad)}")
        if link.successor_id == link.predecessor_id:
            raise ValueError(f"{where} 的新舊代號不可相同。")
        if link.predecessor_id in successors:
            raise ValueError(f"{where}：舊代號 {link.predecessor_id} 本身也是新代號，暫不支援多層沿革。")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", link.effective_date):
            raise ValueError(f"{where}.effective_date 需為 YYYY-MM-DD 格式。")
    predecessors = [link.predecessor_id for link in lineage]
    if len(set(predecessors)) != len(predecessors):
        raise ValueError("lineage：同一個舊代號不可接續到多個新代號。")
    in_groups = set(peers.all_stock_ids())
    retired = sorted(set(predecessors) & in_groups)
    if retired:
        raise ValueError(f"peers.groups 應使用新代號，請把舊代號 {', '.join(retired)} 換成 lineage 中的新代號。")

    return Settings(
        root=root,
        database=_resolve(root, paths["database"]),
        outputs=_resolve(root, paths["outputs"]),
        data_source=data_source,
        query=query,
        peers=peers,
        report=report,
        red_flags=red_flags,
        lineage=lineage,
        peer_analysis=peer_analysis,
        restatement=restatement,
        raw=raw,
    )
