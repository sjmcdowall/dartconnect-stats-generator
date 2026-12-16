"""Tests for config/qualification_overrides.yaml loading and application."""
import pandas as pd
import pytest

from src.config import Config
from src.data_processor import DataProcessor, load_qualification_overrides, load_games_credits


def _write(tmp_path, text):
    p = tmp_path / "qualification_overrides.yaml"
    p.write_text(text)
    return p


def test_load_keys_and_season_scope(tmp_path):
    p = _write(tmp_path, "season: 76\nby_email:\n  a@example.com: qualified\nby_team_name:\n  'Team X|Jane Doe': QUALIFIED\n")
    assert load_qualification_overrides(p, season="76th") == {
        "a@example.com": "QUALIFIED",
        "name:Jane Doe|team:Team X": "QUALIFIED",
    }
    # Different season -> not applied
    assert load_qualification_overrides(p, season="77th") == {}


def test_missing_file_is_empty(tmp_path):
    assert load_qualification_overrides(tmp_path / "nope.yaml", season="76th") == {}


def test_requires_season_and_valid_values(tmp_path):
    with pytest.raises(ValueError):
        load_qualification_overrides(_write(tmp_path, "by_email:\n  a@example.com: QUALIFIED\n"), season="76th")
    with pytest.raises(ValueError):
        load_qualification_overrides(_write(tmp_path, "season: 76\nby_email:\n  a@example.com: MAYBE\n"), season="76th")


def test_apply_override_forces_qualified():
    dp = DataProcessor(Config())
    dp._qualification_overrides = {"a@example.com": "QUALIFIED"}
    pdf = pd.DataFrame({"player_key": ["a@example.com"], "Team": ["Team X"], "player_name": ["Jane Doe"]})
    out = dp._apply_qualification_override(
        {"name": "Jane Doe", "games": 20, "qualify": 2, "eligibility": "INELIGIBLE"}, pdf, "Jane Doe"
    )
    assert out["eligibility"] == "QUALIFIED" and out["qualify"] == 0
    assert out["eligibility_computed"] == "INELIGIBLE"
    other = pd.DataFrame({"player_key": ["b@example.com"], "Team": ["Team X"], "player_name": ["John Doe"]})
    out2 = dp._apply_qualification_override(
        {"name": "John Doe", "games": 20, "qualify": 2, "eligibility": "INELIGIBLE"}, other, "John Doe"
    )
    assert out2["eligibility"] == "INELIGIBLE" and out2["qualify"] == 2


def test_repo_override_file_lists_the_two_season76_players():
    ov = load_qualification_overrides(season="76th")
    assert ov == {"deforss@gmail.com": "QUALIFIED", "camealin@gmail.com": "QUALIFIED"}


def test_repo_games_credits_lists_the_four_magic_city_players():
    credits = load_games_credits(season="76th")
    assert credits == {
        "pahferrell@gmail.com": 4,
        "gordon@pg1restaurants.com": 4,
        "bp7je@virginia.edu": 4,
        "tatum@legnasoftware.com": 4,
    }
    assert load_games_credits(season="77th") == {}


def test_games_credit_lookup_by_email():
    dp = DataProcessor(Config())
    dp._games_credits = {"pahferrell@gmail.com": 4}
    pdf = pd.DataFrame({"player_key": ["pahferrell@gmail.com"], "Team": ["Magic City Sundays"], "player_name": ["Trish Ferrell"]})
    assert dp._games_credit_for(pdf, "Trish Ferrell") == 4
    other = pd.DataFrame({"player_key": ["other@example.com"], "Team": ["Magic City Sundays"], "player_name": ["Brian Lewis"]})
    assert dp._games_credit_for(other, "Brian Lewis") == 0
