from pathlib import Path

import pytest
import yaml
from conftest import CONFIG

from finstat_agent.common.config import load_settings


def _write_config(tmp_path: Path, mutate) -> Path:
    raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    mutate(raw)
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return path


def test_default_config_loads(tmp_path):
    s = load_settings(CONFIG, root=tmp_path)
    assert s.database == (tmp_path / "data" / "finstat.duckdb").resolve()
    assert s.peers.groups["背光模組"] == ("6176", "3718", "6120")
    assert s.peers.all_stock_ids()[:3] == ("2409", "3481", "6116")
    assert s.peers.groups_of("6176") == ("背光模組",)


def test_lineage_is_loaded_and_predecessor_is_fetched(tmp_path):
    s = load_settings(CONFIG, root=tmp_path)
    (link,) = s.lineage
    assert (link.successor_id, link.predecessor_id, link.effective_date) == ("3718", "5371", "2026-09-03")
    ids = s.fetch_stock_ids()
    assert "5371" in ids and ids.index("5371") > ids.index("3718")


def test_peer_group_must_use_new_code(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["peers"]["groups"].update(背光模組=["6176", "5371"]))
    with pytest.raises(ValueError, match="新代號"):
        load_settings(path, root=tmp_path)


def test_lineage_same_code_is_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["lineage"]["3718"].update(predecessor="3718"))
    with pytest.raises(ValueError, match="不可相同"):
        load_settings(path, root=tmp_path)


def test_lineage_chain_is_rejected(tmp_path):
    def mutate(raw):
        raw["lineage"]["5371"] = {"predecessor": "1234", "effective_date": "2010-01-01"}
        raw["peers"]["groups"]["背光模組"] = ["6176", "3718"]

    path = _write_config(tmp_path, mutate)
    with pytest.raises(ValueError, match="多層沿革"):
        load_settings(path, root=tmp_path)


def test_lineage_bad_date_is_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["lineage"]["3718"].update(effective_date="2026/09/03"))
    with pytest.raises(ValueError, match="effective_date"):
        load_settings(path, root=tmp_path)


def test_lineage_section_is_optional(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw.pop("lineage"))
    assert load_settings(path, root=tmp_path).lineage == ()


def test_missing_config_file_has_helpful_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="FINSTAT_AGENT_HOME"):
        load_settings(tmp_path / "nope.yaml", root=tmp_path)


def test_missing_required_section_is_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw.pop("peers"))
    with pytest.raises(ValueError, match="缺少必要區段"):
        load_settings(path, root=tmp_path)


def test_missing_required_field_is_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["data_source"].pop("base_url"))
    with pytest.raises(ValueError, match="base_url"):
        load_settings(path, root=tmp_path)


def test_duplicate_peer_members_are_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["peers"]["groups"].update(面板=["2409", "2409"]))
    with pytest.raises(ValueError, match="不可重複"):
        load_settings(path, root=tmp_path)


def test_peer_member_must_match_stock_pattern(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["peers"]["groups"].update(面板=["2409", "AUO"]))
    with pytest.raises(ValueError, match="AUO"):
        load_settings(path, root=tmp_path)


def test_peer_member_given_as_number_is_normalised(tmp_path):
    # YAML 中忘了加引號的代號（2409）會被讀成整數，應轉回字串而不是報錯或漏掉
    path = _write_config(tmp_path, lambda raw: raw["peers"]["groups"].update(面板=[2409, 3481, 6116]))
    s = load_settings(path, root=tmp_path)
    assert s.peers.groups["面板"] == ("2409", "3481", "6116")


def test_invalid_start_date_is_rejected(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["data_source"].update(start_date="2016/01/01"))
    with pytest.raises(ValueError, match="start_date"):
        load_settings(path, root=tmp_path)


def test_min_peer_count_lower_bound(tmp_path):
    path = _write_config(tmp_path, lambda raw: raw["peers"].update(min_peer_count=1))
    with pytest.raises(ValueError, match="min_peer_count"):
        load_settings(path, root=tmp_path)


def test_peer_groups_are_read_only(tmp_path):
    s = load_settings(CONFIG, root=tmp_path)
    with pytest.raises(TypeError):
        s.peers.groups["新群組"] = ("1234",)  # type: ignore[index]
