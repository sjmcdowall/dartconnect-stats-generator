"""Data processing module for DartConnect Statistics Generator."""

import pandas as pd
import numpy as np
from pathlib import Path
from typing import Dict, List, Any, Optional
from datetime import datetime
import logging
from urllib.parse import urlparse

from .config import Config
from .url_fetcher import DartConnectURLFetcher

GENDER_OVERRIDES_PATH = Path(__file__).resolve().parent.parent / "config" / "gender_overrides.yaml"


def load_gender_overrides(path=None) -> Dict[str, str]:
    """Load manual gender overrides as {player_key: 'M'|'F'}.

    Keys match DataProcessor._player_key_series: lower-cased email, or
    "name:<Player Name>|team:<Team>" for players without an email.
    Missing file -> {}. Invalid values raise ValueError.
    """
    import yaml

    path = Path(path) if path else GENDER_OVERRIDES_PATH
    if not path.exists():
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    out = {}
    for email, g in (data.get("by_email") or {}).items():
        out[str(email).strip().lower()] = str(g).strip().upper()
    for tn, g in (data.get("by_team_name") or {}).items():
        team, _, name = str(tn).partition("|")
        if not name:
            raise ValueError(f"gender override key '{tn}' must be 'Team|Player Name'")
        out["name:" + name.strip() + "|team:" + team.strip()] = str(g).strip().upper()
    bad = {k: v for k, v in out.items() if v not in ("M", "F")}
    if bad:
        raise ValueError(f"gender overrides must be M or F: {bad}")
    return out


QUALIFICATION_OVERRIDES_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "qualification_overrides.yaml"
)


def _season_number(value) -> Optional[str]:
    """'76th' / 76 / 'season76' -> '76' (digits only); None if no digits."""
    import re

    if value is None:
        return None
    m = re.search(r"\d+", str(value))
    return m.group(0) if m else None


def load_qualification_overrides(path=None, season=None) -> Dict[str, str]:
    """Load manual qualification overrides as {player_key: 'QUALIFIED'|'INELIGIBLE'}.

    Same key scheme as load_gender_overrides / DataProcessor._player_key_series:
    lower-cased email, or "name:<Player Name>|team:<Team>" for by_team_name.
    Missing file -> {}. Invalid values raise ValueError.

    Season-scoped: the file must declare "season: <N>". When "season" (the
    current season from config.yaml season.number) is given and differs, the
    overrides are NOT applied (returns {}), so they cannot leak into the next
    season. A file with entries but no "season:" raises ValueError.
    """
    import yaml

    path = Path(path) if path else QUALIFICATION_OVERRIDES_PATH
    if not path.exists():
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    out = {}
    for email, v in (data.get("by_email") or {}).items():
        out[str(email).strip().lower()] = str(v).strip().upper()
    for tn, v in (data.get("by_team_name") or {}).items():
        team, _, name = str(tn).partition("|")
        if not name:
            raise ValueError(
                f"qualification override key '{tn}' must be 'Team|Player Name'"
            )
        out["name:" + name.strip() + "|team:" + team.strip()] = str(v).strip().upper()
    bad = {k: v for k, v in out.items() if v not in ("QUALIFIED", "INELIGIBLE")}
    if bad:
        raise ValueError(
            f"qualification overrides must be QUALIFIED or INELIGIBLE: {bad}"
        )
    if out:
        file_season = _season_number(data.get("season"))
        if file_season is None:
            raise ValueError(
                f"{path} has overrides but no 'season:' key (season-scoped; add e.g. 'season: 76')"
            )
        cur = _season_number(season)
        if cur is not None and cur != file_season:
            logging.getLogger(__name__).warning(
                f"Qualification overrides in {path} are for season {file_season}, "
                f"current season is {cur} - NOT applied"
            )
            return {}
    return out



def load_games_credits(path=None, season=None) -> Dict[str, int]:
    """Load forfeit games credits as {player_key: games_to_add}.

    Read from the "games_credits" section of config/qualification_overrides.yaml.
    Same key scheme and season scoping as load_qualification_overrides.
    A credit adds to Games Played before qualification is decided, so
    eligibility follows from the credited count. Legs, wins, losses and the
    rating are not changed. Missing file or missing section -> {}.
    """
    import yaml

    path = Path(path) if path else QUALIFICATION_OVERRIDES_PATH
    if not path.exists():
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    section = data.get("games_credits") or {}
    if not isinstance(section, dict):
        raise ValueError(f"{path} games_credits must be a mapping")
    out = {}
    for email, v in (section.get("by_email") or {}).items():
        out[str(email).strip().lower()] = v
    for tn, v in (section.get("by_team_name") or {}).items():
        team, _, name = str(tn).partition("|")
        if not name:
            raise ValueError(f"games credit key '{tn}' must be 'Team|Player Name'")
        out["name:" + name.strip() + "|team:" + team.strip()] = v
    bad = {}
    for k, v in list(out.items()):
        try:
            n = int(v)
        except (TypeError, ValueError):
            bad[k] = v
            continue
        if n <= 0 or str(v).strip() != str(n):
            bad[k] = v
            continue
        out[k] = n
    if bad:
        raise ValueError(f"games credits must be positive whole numbers: {bad}")
    if out:
        file_season = _season_number(data.get("season"))
        if file_season is None:
            raise ValueError(
                f"{path} has games credits but no 'season:' key (season-scoped; add e.g. 'season: 76')"
            )
        cur = _season_number(season)
        if cur is not None and cur != file_season:
            logging.getLogger(__name__).warning(
                f"Games credits in {path} are for season {file_season}, "
                f"current season is {cur} - NOT applied"
            )
            return {}
    return out


ROSTER_FILENAME = "players_roster.csv"


def _norm(v) -> str:
    return " ".join(str(v).split()).lower() if v is not None and not pd.isna(v) else ""


def load_players_roster(path):
    """Load the league-portal Players roster (scripts/fetch_roster.py).

    Returns (by_email, by_team_name) mapping to sets of genders, or None if the
    file is missing. by_email keys are lower-cased emails; by_team_name keys are
    (team, player name), both lower-cased and whitespace-normalised.
    """
    path = Path(path)
    if not path.exists():
        return None
    r = pd.read_csv(path, dtype=str, keep_default_na=False)
    by_email, by_tn = {}, {}
    for _, row in r.iterrows():
        g = str(row.get("gender", "")).strip().upper()
        if g not in ("M", "F"):
            continue
        email = _norm(row.get("email"))
        if email:
            by_email.setdefault(email, set()).add(g)
        by_tn.setdefault((_norm(row.get("team")), _norm(row.get("player_name"))), set()).add(g)
    return by_email, by_tn


def roster_gender_for(roster, email, name, teams):
    """Roster gender set for a player: by email, else by any team + name."""
    if not roster:
        return set()
    by_email, by_tn = roster
    e = _norm(email)
    if e and e != "nan" and e in by_email:
        return by_email[e]
    out = set()
    for t in teams:
        out |= by_tn.get((_norm(t), _norm(name)), set())
    return out


# Placeholder names to exclude from reports
PLACEHOLDER_NAMES = {"ghost", "placeholder", "test", "dummy"}


def export_players_missing_from_roster(csv_path, roster_path):
    """Export players with no row in the cached roster (used by the roster cache).

    A player counts as present if their email is in the roster, or (team, name)
    matches a roster row - the same identity rules roster_gender_for() uses.
    Returns a sorted list of (name, team, email) tuples; raises if the roster
    file is missing.
    """
    r = pd.read_csv(roster_path, dtype=str, keep_default_na=False)
    emails = {_norm(e) for e in r.get("email", []) if _norm(e)}
    tns = {(_norm(t), _norm(n)) for t, n in zip(r.get("team", []), r.get("player_name", []))}
    raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False, low_memory=False)
    missing = set()
    for _, row in raw.iterrows():
        first = " ".join(str(row.get("First Name", "")).split())
        if not first or not str(row.get("Date", "")).strip() or first.lower() in PLACEHOLDER_NAMES:
            continue
        last = str(row.get("Last Name, FI", "")).split(",")[0].strip()
        name = f"{first} {last}".strip()
        team = str(row.get("Team", "")).strip()
        email = _norm(row.get("Email", ""))
        if (email and email in emails) or (_norm(team), _norm(name)) in tns:
            continue
        missing.add((name, team, email))
    return sorted(missing)


class DataProcessor:
    """Processes DartConnect league data and calculates statistics."""

    def __init__(self, config: Config):
        """
        Initialize data processor.

        Args:
            config: Configuration object
        """
        self.config = config
        self.data_config = config.get_data_processing_config()
        self.stats_config = config.get_statistics_config()
        self.logger = logging.getLogger(__name__)
        self.url_fetcher = DartConnectURLFetcher()
        # Players roster (gender source). None -> <export dir>/players_roster.csv
        self.roster_path = None
        self._input_path = None

    def _games_to_qualify_for_division(
        self, division_name: str, observed_team_count: int
    ) -> int:
        """
        Compute tournament games-to-qualify for a division.

        Formula: int((teams - 1) * rounds * qualify_multiplier)

        Rounds and optional pinned team counts come from config eligibility.* so
        divisions can use different schedules (e.g. Winston double RR, Salem triple RR).
        When teams is pinned in config, that value wins over the observed count so
        early-season partial exports don't lower the threshold.
        """
        eligibility = self.config.get("eligibility", {}) or {}
        multiplier = float(eligibility.get("qualify_multiplier", 1.5))
        default_rounds = int(eligibility.get("default_rounds", 2))
        division_cfg = (eligibility.get("divisions") or {}).get(
            str(division_name).strip(), {}
        ) or {}

        rounds = int(division_cfg.get("rounds", default_rounds))
        if division_cfg.get("teams") is not None:
            num_teams = int(division_cfg["teams"])
        else:
            num_teams = int(observed_team_count)

        if num_teams < 2 or rounds < 1:
            self.logger.warning(
                "Eligibility calc for %s: teams=%s rounds=%s — falling back to 0",
                division_name,
                num_teams,
                rounds,
            )
            return 0

        matches_per_team = (num_teams - 1) * rounds
        games_to_qualify = int(matches_per_team * multiplier)
        self.logger.info(
            "Eligibility %s: %s teams × %s rounds = %s matches → qualify at %s "
            "(multiplier %s)",
            division_name,
            num_teams,
            rounds,
            matches_per_team,
            games_to_qualify,
            multiplier,
        )
        return games_to_qualify

    def process_file(self, file_path: str) -> Dict[str, Any]:
        """
        Process DartConnect data file and return calculated statistics.

        Args:
            file_path: Path to the input data file

        Returns:
            Dictionary containing processed data and statistics
        """
        self.logger.info(f"Processing file: {file_path}")
        self._input_path = Path(file_path)

        # Load data
        df = self._load_data(file_path)

        # Clean and validate data
        df = self._clean_data(df)

        # Calculate statistics
        statistics = self._calculate_statistics(df)

        # Generate derived metrics
        derived_metrics = self._calculate_derived_metrics(df)

        # Process URLs if available
        enhanced_data = self._process_dartconnect_urls(df)

        # Add cache statistics if URL processing was done
        cache_stats = {}
        if hasattr(self.url_fetcher, "get_cache_stats"):
            cache_stats = self.url_fetcher.get_cache_stats()

        # Generate comprehensive team statistics after all data is processed
        team_statistics = self.generate_team_statistics(df, enhanced_data)

        return {
            "raw_data": df,
            "statistics": statistics,
            "derived_metrics": derived_metrics,
            "enhanced_data": enhanced_data,
            "team_statistics": team_statistics,
            "cache_stats": cache_stats,
            "summary": self._generate_summary(df, statistics),
            "processed_at": datetime.now().isoformat(),
        }

    def _load_data(self, file_path: str) -> pd.DataFrame:
        """Load data from various file formats."""
        file_path = Path(file_path)

        if not file_path.exists():
            raise FileNotFoundError(f"Data file not found: {file_path}")

        # Determine file format and load accordingly
        if file_path.suffix.lower() == ".csv":
            df = pd.read_csv(file_path)
        elif file_path.suffix.lower() in [".xlsx", ".xls"]:
            df = pd.read_excel(file_path)
        else:
            raise ValueError(f"Unsupported file format: {file_path.suffix}")

        self.logger.info(f"Loaded {len(df)} rows from {file_path}")
        return df

    def _clean_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """Clean and validate the data."""
        # Preserve First Name column before mapping (placeholder-player filtering)
        # Clean whitespace from First Name to ensure proper matching
        has_first_name = "First Name" in df.columns
        if has_first_name:
            # Strip leading/trailing whitespace from first names
            df["First Name"] = df["First Name"].str.strip()
            df["_first_name_original"] = df["First Name"]

        # Check if essential columns exist (flexible column names)
        column_mapping = self._map_columns(df.columns)

        # Rename columns to standard names
        df = df.rename(columns=column_mapping)

        # Create full player name from first and last names
        # If we have both last_name and player_name (which is currently first name), create full name
        if "last_name" in df.columns:
            # player_name currently contains first name from mapping
            # We need to combine it with last_name to get full name
            if "player_name" in df.columns:
                # Save first name temporarily
                df["first_name_temp"] = df["player_name"]
                # Create full name using first name and last name
                df["player_name"] = df.apply(
                    lambda row: self._create_full_name(
                        row.get("last_name", ""), row.get("first_name_temp", "")
                    ),
                    axis=1,
                )
                # Clean up temp column
                df = df.drop(columns=["first_name_temp"])
            else:
                # If only last_name exists, use it as player_name
                df["player_name"] = df["last_name"]

        # Remove rows with missing essential data
        essential_columns = ["player_name"] if "player_name" in df.columns else []
        if "game_date" in df.columns:
            essential_columns.append("game_date")

        if essential_columns:
            df = df.dropna(subset=essential_columns)

        # Filter out placeholder players
        if "_first_name_original" in df.columns:
            placeholder_mask = (
                df["_first_name_original"].str.lower().isin(PLACEHOLDER_NAMES)
            )
            if placeholder_mask.any():
                removed_count = placeholder_mask.sum()
                self.logger.info(
                    f"🚫 Filtered out {removed_count} placeholder player records (e.g., Ghost Player)"
                )
                df = df[~placeholder_mask]

        # Convert date column to datetime
        try:
            df["game_date"] = pd.to_datetime(df["game_date"])
        except Exception as e:
            self.logger.warning(f"Could not parse dates: {e}")

        # Convert numeric columns (only if they exist)
        numeric_columns = ["score", "average", "checkout_percentage", "games_played"]
        for col in numeric_columns:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        # Gender: league Players roster > non-blank export M/F > manual override
        # (players keyed by email, fallback team+name). No name inference.
        if "M/F" in df.columns and "player_name" in df.columns:
            df = self._resolve_player_gender(df)
        if "_first_name_original" in df.columns:
            df = df.drop(columns=["_first_name_original"])

        self.logger.info(f"Cleaned data: {len(df)} rows remaining")
        return df

    def _map_columns(self, columns: List[str]) -> Dict[str, str]:
        """Map DartConnect column names to standard names."""
        column_mapping = {}

        # Common DartConnect column patterns
        patterns = {
            "player_name": [
                "player",
                "name",
                "player_name",
                "playername",
                "first name",
            ],
            "last_name": ["last name, fi", "lastname", "last_name"],
            "game_date": ["date", "game_date", "gamedate", "match_date"],
            "score": ["score", "total_score", "points", "pts/marks"],
            "average": ["avg", "average", "dart_average", "3da"],
            "checkout_percentage": ["checkout", "checkout_pct", "checkout_percentage"],
            "games_played": ["games", "games_played", "matches"],
            "game_name": ["game name", "game_name", "game_type"],
            "win": ["win", "result", "w/l"],
            "darts": ["darts", "dart_count"],
            "report_url": ["report link", "report_link", "report_url"],
            "event_url": ["event link", "event_link", "event_url"],
        }

        for standard_name, possible_names in patterns.items():
            for col in columns:
                if col.lower() in [name.lower() for name in possible_names]:
                    column_mapping[col] = standard_name
                    break

        return column_mapping

    @staticmethod
    def _player_key_series(df: pd.DataFrame) -> pd.Series:
        """Unique player key: lower-cased email, else team + display name."""
        name = df["player_name"].astype(str).str.strip()
        team = (
            df["Team"].astype(str).str.strip()
            if "Team" in df.columns
            else pd.Series("", index=df.index)
        )
        fallback = "name:" + name + "|team:" + team
        if "Email" in df.columns:
            email = df["Email"].astype(str).str.strip().str.lower()
            valid = df["Email"].notna() & (email != "") & (email != "nan")
            return email.where(valid, fallback)
        return fallback

    def _resolve_player_gender(self, df: pd.DataFrame) -> pd.DataFrame:
        """Resolve one gender per unique player.

        Adds columns: mf_dartconnect (raw by-leg export M/F), player_key,
        player_gender (M/F/blank) and gender_source
        (roster/dartconnect/override/unknown).

        Precedence (players keyed by email, else team + name):
          1. league-portal Players roster (data/<season>/players_roster.csv)
          2. non-blank by-leg export M/F (conflict -> most recent)
          3. manual override (config/gender_overrides.yaml) - only when 1 and 2
             are both blank
        First-name inference was removed (Oct 2026): a player with none of the
        above gets no gender (left off Men/Women lists) and sanity_check.py
        hard-fails.
        Non-blank export M/F values are never overwritten; blank M/F rows are
        filled with the player's resolved gender for compatibility.
        """
        df = df.copy()
        overrides = load_gender_overrides()
        roster_path = self.roster_path
        if roster_path is None and self._input_path is not None:
            roster_path = self._input_path.parent / ROSTER_FILENAME
        roster = load_players_roster(roster_path) if roster_path else None
        if roster is None:
            self.logger.warning(
                f"⚠️  No Players roster at {roster_path}; gender falls back to export M/F, then overrides"
            )
        else:
            self.logger.info(
                f"👥 Players roster: {len(roster[0])} emails, {len(roster[1])} team+name entries from {roster_path}"
            )

        mf = df["M/F"].where(df["M/F"].notna(), "").astype(str).str.strip().str.upper()
        df["mf_dartconnect"] = mf
        df["player_key"] = self._player_key_series(df)
        df["player_gender"] = ""
        df["gender_source"] = "unknown"
        dates = (
            pd.to_datetime(df["game_date"], errors="coerce")
            if "game_date" in df.columns
            else pd.Series(pd.NaT, index=df.index)
        )

        conflicts, filled, unknown = [], [], []
        applied, ignored, roster_conflicts, roster_multi = [], [], [], []
        counts = {}
        for key, idx in df.groupby("player_key").groups.items():
            vals = df.loc[idx, "mf_dartconnect"]
            nonblank = vals[vals != ""]
            name = df.loc[idx, "player_name"].iloc[0]
            email = df.loc[idx, "Email"].iloc[0] if "Email" in df.columns else None
            teams = (
                sorted(set(df.loc[idx, "Team"].dropna().astype(str)))
                if "Team" in df.columns
                else []
            )

            export_g = None
            if len(nonblank):
                uniq = sorted(nonblank.unique())
                if len(uniq) > 1:
                    latest = dates.loc[nonblank.index].sort_values(ascending=False).index[0]
                    export_g = nonblank.loc[latest]
                    conflicts.append((name, key, nonblank.value_counts().to_dict(), export_g))
                else:
                    export_g = uniq[0]

            rset = roster_gender_for(roster, email, name, teams)
            roster_g = None
            if len(rset) == 1:
                roster_g = next(iter(rset))
            elif len(rset) > 1:
                roster_multi.append((name, key, sorted(rset)))

            if roster_g:
                gender, source = roster_g, "roster"
                if export_g and set(nonblank.unique()) != {roster_g}:
                    roster_conflicts.append((name, key, nonblank.value_counts().to_dict(), roster_g))
            elif export_g:
                gender, source = export_g, "dartconnect"
            elif key in overrides:
                gender, source = overrides[key], "override"
                applied.append((name, key, gender))
            else:
                unknown.append((name, key))
                counts["unknown"] = counts.get("unknown", 0) + 1
                continue

            if source in ("roster", "dartconnect") and key in overrides:
                ignored.append((name, key, overrides[key], gender, source))
            blank_idx = vals[vals == ""].index
            if len(blank_idx):
                if source == "dartconnect":
                    filled.append((name, len(blank_idx), gender))
                df.loc[blank_idx, "M/F"] = gender
            df.loc[idx, "player_gender"] = gender
            df.loc[idx, "gender_source"] = source
            counts[source] = counts.get(source, 0) + 1

        self.logger.info(f"👥 Gender sources (unique players): {counts}")
        if filled:
            self.logger.info(
                f"🔧 Filled blank M/F rows from the player's DartConnect export value for {len(filled)} player(s):"
            )
            for name, n, g in filled:
                self.logger.info(f"  • {name}: {n} blank row(s) → {g}")
        for name, key, cnts, g in conflicts:
            self.logger.warning(
                f"⚠️  Conflicting DartConnect M/F for {name} <{key}>: {cnts} → most recent '{g}'"
            )
        for name, key, cnts, g in roster_conflicts:
            self.logger.warning(
                f"⚠️  ROSTER/EXPORT CONFLICT for {name} <{key}>: export M/F {cnts} vs roster '{g}' → using roster"
            )
        for name, key, gs in roster_multi:
            self.logger.warning(f"⚠️  Roster has multiple genders for {name} <{key}>: {gs} (ignored)")
        if applied:
            self.logger.info(
                f"📝 Applied manual gender override for {len(applied)} player(s) with no roster/export M/F:"
            )
            for name, key, g in applied:
                self.logger.info(f"  • {name} <{key}> → {g} (config/gender_overrides.yaml)")
        for name, key, og, g, src in ignored:
            self.logger.info(
                f"  (gender override ignored for {name} <{key}>: {src} has '{g}', override '{og}')"
            )
        unused = set(overrides) - set(df["player_key"].unique())
        for key in sorted(unused):
            self.logger.info(f"  (gender override for <{key}> matched no player in this export)")
        for name, key in unknown:
            self.logger.warning(
                f"⚠️  No gender for {name} <{key}> (not in roster, export M/F blank, no override); "
                f"not on Men/Women lists - add to config/gender_overrides.yaml or fix in DartConnect"
            )
        return df

    def _calculate_statistics(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Calculate basic statistics from the data."""
        stats = {}

        if "player_name" in df.columns:
            # Player statistics (only include columns that exist)
            agg_dict = {"player_name": "count"}  # Always available
            if "score" in df.columns:
                agg_dict["score"] = ["count", "mean", "std", "min", "max"]
            if "average" in df.columns:
                agg_dict["average"] = ["mean", "std"]
            if "checkout_percentage" in df.columns:
                agg_dict["checkout_percentage"] = ["mean"]

            player_stats = (
                df.groupby("player_name")
                .agg(agg_dict)
                .round(self.data_config.get("decimal_places", 2))
            )

            stats["player_statistics"] = player_stats

            # Overall league statistics
            if "score" in df.columns:
                stats["league_statistics"] = {
                    "total_games": len(df),
                    "total_players": df["player_name"].nunique(),
                    "average_score": df["score"].mean(),
                    "highest_score": df["score"].max(),
                    "lowest_score": df["score"].min(),
                }

        # Time-based statistics
        if "game_date" in df.columns:
            stats["time_statistics"] = self._calculate_time_statistics(df)

        return stats

    def _calculate_derived_metrics(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Calculate derived metrics and advanced statistics."""
        metrics = {}

        if "player_name" in df.columns and "score" in df.columns:
            # Player rankings
            player_summary = (
                df.groupby("player_name")
                .agg({"score": ["count", "mean", "sum"]})
                .round(self.data_config.get("decimal_places", 2))
            )

            # Flatten column names
            player_summary.columns = ["games_played", "average_score", "total_score"]

            # Filter players with minimum games
            min_games = self.data_config.get("min_games_threshold", 5)
            qualified_players = player_summary[
                player_summary["games_played"] >= min_games
            ]

            # Rankings
            metrics["rankings"] = {
                "by_average": qualified_players.sort_values(
                    "average_score", ascending=False
                ),
                "by_total": qualified_players.sort_values(
                    "total_score", ascending=False
                ),
                "by_games": qualified_players.sort_values(
                    "games_played", ascending=False
                ),
            }

            # Performance trends
            if self.stats_config.get("calculate_trends", True):
                metrics["trends"] = self._calculate_trends(df)

            # Percentile calculations
            if self.stats_config.get("calculate_percentiles", True):
                metrics["percentiles"] = self._calculate_percentiles(df)

        return metrics

    def _calculate_time_statistics(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Calculate time-based statistics."""
        time_stats = {}

        # Games per month/week
        df["month"] = df["game_date"].dt.to_period("M")
        df["week"] = df["game_date"].dt.to_period("W")

        # Convert Period objects to strings for JSON serialization
        monthly_counts = df.groupby("month").size()
        weekly_counts = df.groupby("week").size()

        time_stats["games_per_month"] = {
            str(period): count for period, count in monthly_counts.items()
        }
        time_stats["games_per_week"] = {
            str(period): count for period, count in weekly_counts.items()
        }

        # Recent activity (last 30 days)
        recent_cutoff = df["game_date"].max() - pd.Timedelta(days=30)
        recent_games = df[df["game_date"] >= recent_cutoff]

        time_stats["recent_activity"] = {
            "total_games": len(recent_games),
            "active_players": (
                recent_games["player_name"].nunique()
                if "player_name" in df.columns
                else 0
            ),
            "games_per_day": len(recent_games) / 30,
        }

        return time_stats

    def _calculate_trends(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Calculate performance trends for players."""
        trends = {}

        if (
            "player_name" in df.columns
            and "score" in df.columns
            and "game_date" in df.columns
        ):
            window = self.stats_config.get("rolling_window_games", 10)

            for player in df["player_name"].unique():
                player_data = df[df["player_name"] == player].sort_values("game_date")

                if len(player_data) >= window:
                    player_data["rolling_avg"] = (
                        player_data["score"].rolling(window=window).mean()
                    )

                    # Calculate trend direction
                    recent_avg = player_data["rolling_avg"].tail(window // 2).mean()
                    earlier_avg = player_data["rolling_avg"].head(window // 2).mean()

                    trends[player] = {
                        "trend_direction": (
                            "improving" if recent_avg > earlier_avg else "declining"
                        ),
                        "recent_average": recent_avg,
                        "earlier_average": earlier_avg,
                        "improvement_rate": (
                            ((recent_avg - earlier_avg) / earlier_avg * 100)
                            if earlier_avg > 0
                            else 0
                        ),
                    }

        return trends

    def _calculate_percentiles(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Calculate percentile statistics."""
        percentiles = {}

        if "score" in df.columns:
            score_percentiles = np.percentile(
                df["score"].dropna(), [25, 50, 75, 90, 95]
            )
            percentiles["score_percentiles"] = {
                "25th": score_percentiles[0],
                "50th": score_percentiles[1],
                "75th": score_percentiles[2],
                "90th": score_percentiles[3],
                "95th": score_percentiles[4],
            }

        return percentiles

    def _generate_summary(
        self, df: pd.DataFrame, stats: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Generate a summary of the processed data."""
        summary = {
            "total_records": len(df),
            "date_range": {
                "start": (
                    df["game_date"].min().isoformat()
                    if "game_date" in df.columns
                    else None
                ),
                "end": (
                    df["game_date"].max().isoformat()
                    if "game_date" in df.columns
                    else None
                ),
            },
            "data_quality": {
                "missing_values": df.isnull().sum().to_dict(),
                "duplicate_rows": df.duplicated().sum(),
            },
        }

        return summary

    def _create_full_name(self, last_name_field: str, first_name_field: str) -> str:
        """Create full name from DartConnect name fields."""
        if not last_name_field and not first_name_field:
            return ""

        # Handle "Last, F" format common in DartConnect exports
        if last_name_field and "," in last_name_field:
            parts = last_name_field.split(",")
            last_name = parts[0].strip()
            first_initial = parts[1].strip() if len(parts) > 1 else ""

            # Use full first name if available, otherwise use initial
            if first_name_field.strip():
                return f"{first_name_field.strip()} {last_name}"
            else:
                return f"{first_initial} {last_name}" if first_initial else last_name

        # Standard first + last name combination
        first = first_name_field.strip() if first_name_field else ""
        last = last_name_field.strip() if last_name_field else ""
        return f"{first} {last}".strip()

    def _process_dartconnect_urls(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Process DartConnect URLs to fetch detailed game data."""
        enhanced_data = {
            "urls_processed": 0,
            "urls_failed": 0,
            "enhanced_games": [],
            "cricket_qp_data": [],
            "501_qp_data": [],
            "enhanced_statistics": {},
            "failed_urls": [],
            "url_qp_totals": {},
        }

        if "report_url" not in df.columns:
            self.logger.info("No report URLs found in data")
            return enhanced_data

        # Get unique URLs to avoid duplicate fetching
        unique_urls = df[df["report_url"].notna()]["report_url"].unique()

        self.logger.info(f"Processing {len(unique_urls)} unique DartConnect URLs")

        url_to_game_data = {}

        # Fetch detailed data for each URL
        for url in unique_urls:
            try:
                # Convert match report URL to game URL format if needed
                game_url = self._convert_to_game_url(url)
                game_data = self.url_fetcher.fetch_game_data(game_url)

                if game_data:
                    url_to_game_data[url] = game_data
                    enhanced_data["urls_processed"] += 1

                    # Extract Cricket games for enhanced QP calculation
                    cricket_games = self.url_fetcher.extract_cricket_stats(game_data)
                    if cricket_games:
                        enhanced_data["cricket_qp_data"].extend(cricket_games)

                    # Extract 501 games for enhanced turn-by-turn QP calculation
                    games_501 = self.url_fetcher.extract_501_stats(game_data)
                    if games_501:
                        enhanced_data["501_qp_data"].extend(games_501)

                    # Per-report QP total (used by the pre-publish sanity check)
                    enhanced_data["url_qp_totals"][url] = sum(
                        p.get("total_qp", 0)
                        for g in (cricket_games or [])
                        for p in g.get("players", [])
                    ) + sum(
                        p.get("total_turn_qp", 0)
                        for g in (games_501 or [])
                        for p in g.get("players", [])
                    )
                else:
                    enhanced_data["urls_failed"] += 1
                    enhanced_data["failed_urls"].append(url)

            except Exception as e:
                self.logger.error(f"Failed to process URL {url}: {e}")
                enhanced_data["urls_failed"] += 1
                enhanced_data["failed_urls"].append(url)

        # Enhanced quality point calculations for Cricket games
        if enhanced_data["cricket_qp_data"]:
            enhanced_data["enhanced_statistics"] = self._calculate_enhanced_qp_stats(
                df, enhanced_data["cricket_qp_data"]
            )

        # Enhanced 501 turn-by-turn QP calculations
        if enhanced_data["501_qp_data"]:
            self._calculate_enhanced_501_qp_stats(enhanced_data)

        # Store enhanced games data
        enhanced_data["enhanced_games"] = list(url_to_game_data.values())

        self.logger.info(
            f"Enhanced data processing complete: "
            f"{enhanced_data['urls_processed']} successful, "
            f"{enhanced_data['urls_failed']} failed"
        )
        if enhanced_data["failed_urls"]:
            self.logger.warning(
                f"⚠️  {len(enhanced_data['failed_urls'])} match report(s) could not be "
                f"fetched/parsed; their QPs will use CSV fallback (Hi Turn / DO): "
                + ", ".join(enhanced_data["failed_urls"])
            )

        return enhanced_data

    def _convert_to_game_url(self, report_url: str) -> str:
        """Convert DartConnect report URL to game URL format."""
        if "/history/report/match/" in report_url:
            # Extract match ID from report URL
            match_id = report_url.split("/history/report/match/")[-1]
            # Convert to game URL format expected by url_fetcher
            return f"https://recap.dartconnect.com/games/{match_id}"
        return report_url

    def _calculate_enhanced_qp_stats(
        self, df: pd.DataFrame, cricket_games: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Calculate enhanced quality point statistics using detailed game data."""
        enhanced_stats = {
            "cricket_enhanced_qp": {},
            "player_enhanced_stats": {},
            "qp_distribution": {},
        }

        # Create player QP tracking
        player_qp_totals = {}

        for game in cricket_games:
            for player_stats in game.get("players", []):
                player_name = player_stats.get("name")
                if not player_name:
                    continue

                # Calculate enhanced Cricket QP using detailed data
                qp = self.url_fetcher.calculate_cricket_qp(player_stats)

                if player_name not in player_qp_totals:
                    player_qp_totals[player_name] = {
                        "total_qp": 0,
                        "cricket_games": 0,
                        "enhanced_games": 0,
                    }

                player_qp_totals[player_name]["total_qp"] += qp
                player_qp_totals[player_name]["cricket_games"] += 1
                player_qp_totals[player_name]["enhanced_games"] += 1

        # Calculate QP distribution
        qp_values = [stats["total_qp"] for stats in player_qp_totals.values()]
        if qp_values:
            enhanced_stats["qp_distribution"] = {
                "mean": np.mean(qp_values),
                "std": np.std(qp_values),
                "min": np.min(qp_values),
                "max": np.max(qp_values),
                "percentiles": {
                    "25th": np.percentile(qp_values, 25),
                    "50th": np.percentile(qp_values, 50),
                    "75th": np.percentile(qp_values, 75),
                },
            }

        enhanced_stats["cricket_enhanced_qp"] = player_qp_totals

        return enhanced_stats

    def _calculate_enhanced_501_qp_stats(self, enhanced_data: Dict[str, Any]) -> None:
        """Aggregate 501 turn QPs per player from URL turn-by-turn data."""
        player_501_qp_totals = {}

        for game in enhanced_data.get("501_qp_data", []):
            for player_stats in game.get("players", []):
                player_name = player_stats.get("name")
                if not player_name:
                    continue

                turn_qp = player_stats.get("total_turn_qp", 0)

                if player_name not in player_501_qp_totals:
                    player_501_qp_totals[player_name] = {
                        "total_turn_qp": 0,
                        "games": 0,
                    }

                player_501_qp_totals[player_name]["total_turn_qp"] += turn_qp
                player_501_qp_totals[player_name]["games"] += 1

        if "enhanced_statistics" not in enhanced_data:
            enhanced_data["enhanced_statistics"] = {}
        enhanced_data["enhanced_statistics"]["501_enhanced_qp"] = player_501_qp_totals

    def generate_team_statistics(
        self, df: pd.DataFrame, enhanced_data: Dict[str, Any]
    ) -> Dict[str, List[Dict]]:
        """Generate statistics grouped by division and team using the vectorized summary."""
        team_stats = {}
        if "Division" not in df.columns or "Team" not in df.columns:
            self.logger.warning(
                "Missing 'Division' or 'Team' columns, cannot generate team statistics."
            )
            return {}

        # Generate the comprehensive player stats summary
        player_summary = self._generate_player_stats_summary(df, enhanced_data)

        # Add team and division info to the summary for easy filtering
        player_team_info = df[["player_name", "Team", "Division"]].drop_duplicates()
        player_summary = pd.merge(player_summary, player_team_info, on="player_name")

        divisions = player_summary["Division"].dropna().unique()

        for division in divisions:
            division_clean = division.strip()
            division_teams = sorted(
                player_summary[player_summary["Division"] == division]["Team"]
                .dropna()
                .unique()
            )

            games_to_qualify = self._games_to_qualify_for_division(
                division_clean, len(division_teams)
            )

            teams_data = []
            for team_name in division_teams:
                team_df = player_summary[player_summary["Team"] == team_name]

                # Sort players by last name
                team_df["last_name"] = team_df["player_name"].apply(
                    lambda x: str(x).split()[-1] if " " in str(x) else str(x)
                )
                team_df = team_df.sort_values("last_name").drop(columns=["last_name"])

                # Add 'qualify' column
                team_df["qualify"] = team_df["games"].apply(
                    lambda x: max(0, games_to_qualify - x)
                )
                team_df["eligibility"] = team_df["games"].apply(
                    lambda x: "QUALIFIED" if x >= games_to_qualify else "INELIGIBLE"
                )

                teams_data.append(
                    {"name": team_name, "players": team_df.to_dict("records")}
                )

            team_stats[division_clean] = teams_data

        return team_stats
        hi_turn_conditions = [
            (df["Hi Turn"] >= 164),
            (df["Hi Turn"] >= 148),
            (df["Hi Turn"] >= 132),
            (df["Hi Turn"] >= 116),
            (df["Hi Turn"] >= 95),
        ]
        hi_turn_choices = [5, 4, 3, 2, 1]
        df["hi_turn_qp"] = np.select(hi_turn_conditions, hi_turn_choices, default=0)

        # Define conditions and choices for DO (checkout) QPs
        do_conditions = [
            (df["DO"] >= 151),
            (df["DO"] >= 129),
            (df["DO"] >= 107),
            (df["DO"] >= 85),
            (df["DO"] >= 61),
        ]
        do_choices = [5, 4, 3, 2, 1]
        df["do_qp"] = np.select(do_conditions, do_choices, default=0)

        # Calculate total 501 QP for each leg
        df["501_qp"] = df["hi_turn_qp"] + df["do_qp"]
        df.drop(columns=["hi_turn_qp", "do_qp"], inplace=True)

        return df

    def _calculate_game_outcomes_vectorized(self, df: pd.DataFrame) -> pd.DataFrame:
        """Determine win/loss outcomes for each game (Set) in a vectorized manner."""
        if "report_url" not in df.columns or "Set #" not in df.columns:
            # Fallback for data without Set # info - treat each leg as a game
            game_outcomes = df.copy()
            game_outcomes["game_win"] = (game_outcomes["win"] == "W").astype(int)
            game_outcomes["game_loss"] = (game_outcomes["win"] == "L").astype(int)
            return game_outcomes

        # Determine the winner of each game (set)
        game_groups = df.groupby(
            ["report_url", "Set #", "player_name", "game_name", "PF"]
        )

        # In each group (game), count legs won and lost
        legs_won = game_groups["win"].apply(lambda x: (x == "W").sum())
        legs_lost = game_groups["win"].apply(lambda x: (x == "L").sum())

        # Create a DataFrame from the results
        game_outcomes = (
            legs_won.to_frame(name="legs_won")
            .join(legs_lost.to_frame(name="legs_lost"))
            .reset_index()
        )

        # Determine game outcome
        game_outcomes["game_win"] = (
            game_outcomes["legs_won"] > game_outcomes["legs_lost"]
        ).astype(int)
        game_outcomes["game_loss"] = (
            game_outcomes["legs_lost"] > game_outcomes["legs_won"]
        ).astype(int)

        return game_outcomes[
            ["player_name", "game_name", "PF", "game_win", "game_loss"]
        ]

    def _generate_player_stats_summary(
        self, df: pd.DataFrame, enhanced_data: Dict
    ) -> pd.DataFrame:
        """Create a comprehensive summary DataFrame of all player stats using vectorized operations."""
        # Step 1: Calculate 501 QPs for each leg
        df_with_qps = self._calculate_501_qps_vectorized(df)

        # Step 2: Determine game outcomes
        game_outcomes = self._calculate_game_outcomes_vectorized(df_with_qps)

        # Step 3: Aggregate wins and losses using pivot_table
        win_loss_summary = game_outcomes.pivot_table(
            index="player_name",
            columns=["game_name", "PF"],
            values=["game_win", "game_loss"],
            aggfunc="sum",
            fill_value=0,
        )
        win_loss_summary.columns = [
            f"{val}_{pf}_{col}".lower().replace(" ", "_").replace("-", "")
            for val, pf, col in win_loss_summary.columns
        ]

        # Rename columns to match the PDF generator's expectations
        column_renames = {
            "501_sido_s_game_win": "s01_w",
            "501_sido_s_game_loss": "s01_l",
            "cricket_s_game_win": "sc_w",
            "cricket_s_game_loss": "sc_l",
            "501_sido_d_game_win": "d01_w",
            "501_sido_d_game_loss": "d01_l",
            "cricket_d_game_win": "dc_w",
            "cricket_d_game_loss": "dc_l",
        }
        win_loss_summary.rename(columns=column_renames, inplace=True)

        # Step 4: Aggregate legs, games played, and QPs
        legs_played = df.groupby("player_name").size().to_frame("legs")
        games_played = df.groupby(["player_name", "report_url", "Set #"]).ngroups

        # Combine QP sources
        qp_501 = df_with_qps.groupby("player_name")["501_qp"].sum()
        cricket_qps = {
            p: d.get("total_qp", 0)
            for p, d in enhanced_data.get("enhanced_statistics", {})
            .get("cricket_enhanced_qp", {})
            .items()
        }
        cricket_qp_series = pd.Series(cricket_qps, name="cricket_qp").rename_axis(
            "player_name"
        )

        # Merge all stats
        summary = (
            legs_played.join(games_played, how="left")
            .join(qp_501, how="left")
            .join(win_loss_summary, how="left")
            .join(cricket_qp_series, how="left")
            .fillna(0)
        )
        summary["qps"] = summary["501_qp"] + summary["cricket_qp"]

        # Calculate derived stats
        win_cols = [col for col in summary.columns if col.endswith("_w")]
        loss_cols = [col for col in summary.columns if col.endswith("_l")]
        summary["total_w"] = summary[win_cols].sum(axis=1)
        summary["total_l"] = summary[loss_cols].sum(axis=1)

        total_games_played = summary["total_w"] + summary["total_l"]
        summary["win_pct"] = (
            (summary["total_w"] / total_games_played * 100)
            .fillna(0)
            .map("{:.2f}%".format)
        )

        summary["rating"] = (
            ((summary["total_w"] * 2) / summary["games"])
            + (summary["qps"] / summary["legs"])
        ).fillna(0)
        summary["rating"] = summary["rating"].map("{:.4f}".format)

        summary["qp_pct"] = (
            (summary["qps"] / summary["legs"] * 100).fillna(0).map("{:.2f}%".format)
        )

        return summary.reset_index()

    def _empty_player_stats(self, player_name: str, games_to_qualify: int):
        """Return empty stats structure for players with no data."""
        return {
            "name": player_name,
            "legs": 0,
            "games": 0,
            "qualify": games_to_qualify,
            "eligibility": "INELIGIBLE",
            "s01_w": 0,
            "s01_l": 0,
            "sc_w": 0,
            "sc_l": 0,
            "d01_w": 0,
            "d01_l": 0,
            "dc_w": 0,
            "dc_l": 0,
            "total_w": 0,
            "total_l": 0,
            "win_pct": "0.00%",
            "qps": 0,
            "qp_pct": "0.00%",
            "rating": "0.0000",
        }

    def generate_team_statistics(
        self, df: pd.DataFrame, enhanced_data: Dict[str, Any]
    ) -> Dict[str, List[Dict]]:
        """Generate statistics grouped by division and team."""
        team_stats = {}

        if "Division" not in df.columns:
            return {}

        divisions = df["Division"].dropna().unique()

        for division in divisions:
            # Map standard division names if needed
            division_clean = division.strip()

            # Get teams for this division
            division_df = df[df["Division"] == division]
            division_teams = sorted(division_df["Team"].dropna().unique())

            # Games to qualify respects per-division rounds (double vs triple RR, etc.)
            games_to_qualify = self._games_to_qualify_for_division(
                division_clean, len(division_teams)
            )

            teams_data = []
            for team_name in division_teams:
                team_df = df[df["Team"] == team_name]

                # Get unique players for this team
                player_names = team_df["player_name"].unique()
                player_list = []
                for name in player_names:
                    # Extract last name (assumed to be last word)
                    parts = str(name).split()
                    last_name = parts[-1] if parts else str(name)
                    player_list.append((last_name, name))

                # Sort by last name
                player_list.sort(key=lambda x: x[0])

                players = []
                for _, full_name in player_list:
                    player_data = self._calculate_player_stats(
                        team_df, full_name, games_to_qualify, enhanced_data
                    )
                    players.append(player_data)

                teams_data.append({"name": team_name, "players": players})

            team_stats[division_clean] = teams_data

        return team_stats

    def _calculate_player_stats(
        self,
        team_df,
        player_name: str,
        games_to_qualify_threshold: int,
        enhanced_data: Dict = None,
    ) -> Dict:
        """Calculate comprehensive player statistics."""
        player_df = team_df[team_df["player_name"] == player_name]

        if len(player_df) == 0:
            return self._empty_player_stats(player_name, games_to_qualify_threshold)

        # Calculate basic stats
        legs_played = len(player_df)
        games_played = self._estimate_games_played(player_df)
        games_remaining = max(0, games_to_qualify_threshold - games_played)
        eligibility = (
            "QUALIFIED" if games_played >= games_to_qualify_threshold else "INELIGIBLE"
        )

        # Calculate game-specific W/L records
        game_stats = self._calculate_game_specific_stats(player_df)

        # Calculate total wins/losses
        total_wins = sum([game_stats[game]["wins"] for game in game_stats])
        total_losses = sum([game_stats[game]["losses"] for game in game_stats])

        # Calculate win percentage
        total_games = total_wins + total_losses
        win_pct = (
            f"{(total_wins / total_games * 100):.2f}%" if total_games > 0 else "0.00%"
        )

        # Calculate QPs properly using CSV data for 501 and enhanced data for Cricket
        qps = self._calculate_total_qps(player_df, player_name, enhanced_data)
        qp_pct = f"{(qps / legs_played * 100):.2f}%" if legs_played > 0 else "0.00%"

        # Calculate rating
        if games_played > 0:
            rating = ((total_wins * 2) / games_played) + (qps / legs_played)
            rating = f"{rating:.4f}"
        else:
            rating = "0.0000"

        return {
            "name": player_name,
            "legs": legs_played,
            "games": games_played,
            "qualify": games_remaining,
            "eligibility": eligibility,
            "s01_w": game_stats.get("501 SIDO_S", {}).get("wins", 0),
            "s01_l": game_stats.get("501 SIDO_S", {}).get("losses", 0),
            "sc_w": game_stats.get("Cricket_S", {}).get("wins", 0),
            "sc_l": game_stats.get("Cricket_S", {}).get("losses", 0),
            "d01_w": game_stats.get("501 SIDO_D", {}).get("wins", 0),
            "d01_l": game_stats.get("501 SIDO_D", {}).get("losses", 0),
            "dc_w": game_stats.get("Cricket_D", {}).get("wins", 0),
            "dc_l": game_stats.get("Cricket_D", {}).get("losses", 0),
            "total_w": total_wins,
            "total_l": total_losses,
            "win_pct": win_pct,
            "qps": qps,
            "qp_pct": qp_pct,
            "rating": rating,
        }

    def _estimate_games_played(self, player_df):
        """Calculate actual games played by counting unique Set# combinations."""
        if len(player_df) == 0:
            return 0

        # Each unique combination of report_url + Set # represents one game
        if "report_url" in player_df.columns and "Set #" in player_df.columns:
            # Count unique games (Set numbers) across all matches
            games = player_df.groupby(["report_url", "Set #"]).ngroups
            return games
        else:
            # Fallback: estimate based on legs (best of 3, so ~2-3 legs per game)
            return max(1, len(player_df) // 3)

    def _calculate_game_specific_stats(self, player_df):
        """Calculate wins/losses by game type and play format (PF), counting games, not legs.

        Produces keys like:
          - '501 SIDO_S' (Singles 501)
          - '501 SIDO_D' (Doubles 501)
          - 'Cricket_S'  (Singles Cricket)
          - 'Cricket_D'  (Doubles Cricket)
        """
        stats = {}

        if "report_url" not in player_df.columns or "Set #" not in player_df.columns:
            # Fallback: count legs if we don't have Set # info
            for game_type in player_df["game_name"].unique():
                for pf in player_df["PF"].unique():
                    game_df = player_df[
                        (player_df["game_name"] == game_type) & (player_df["PF"] == pf)
                    ]
                    if len(game_df) == 0:
                        continue
                    wins = len(game_df[game_df["win"] == "W"])
                    losses = len(game_df[game_df["win"] == "L"])
                    stats[f"{game_type}_{pf}"] = {"wins": wins, "losses": losses}
            return stats

        # Proper calculation: determine who won each game (Set)
        for game_type in player_df["game_name"].unique():
            for pf in player_df["PF"].unique():
                game_df = player_df[
                    (player_df["game_name"] == game_type) & (player_df["PF"] == pf)
                ]
                if len(game_df) == 0:
                    continue
                wins = 0
                losses = 0

                # Group by match and Set to determine game winners
                for (match_url, set_num), set_data in game_df.groupby(
                    ["report_url", "Set #"]
                ):
                    # Count legs won in this set
                    legs_won = (set_data["win"] == "W").sum()
                    legs_lost = (set_data["win"] == "L").sum()

                    # Determine if player won this game (best of 3/5)
                    if legs_won > legs_lost:
                        wins += 1
                    elif legs_lost > legs_won:
                        losses += 1

                stats[f"{game_type}_{pf}"] = {"wins": wins, "losses": losses}

        return stats

    def _calculate_total_qps(
        self, player_df, player_name: str, enhanced_data: Dict = None
    ) -> int:
        """Calculate total Quality Points from 501 (CSV) and Cricket (enhanced data)."""
        total_qps = 0

        # Calculate 501 QPs from CSV columns (Hi Turn and DO)
        total_qps += self._calculate_501_qps_from_csv(player_df)

        # Add Cricket QPs from enhanced data if available
        if enhanced_data:
            cricket_qps = self._get_cricket_qps_for_player(player_name, enhanced_data)
            total_qps += cricket_qps

        return total_qps

    def _calculate_501_qps_from_csv(self, player_df) -> int:
        """Calculate 501 QPs using Hi Turn and DO columns from CSV.

        QP Rules for 501:
        Turn Score QPs (Hi Turn):     Checkout QPs (DO):
        1: 95-115                     1: 61-84 out
        2: 116-131                    2: 85-106 out
        3: 132-147                    3: 107-128 out
        4: 148-163                    4: 129-150 out
        5: 164-180                    5: 151-170 out

        QPs are ADDITIVE - a leg can earn QPs from both columns!
        """
        total_qps = 0

        # Filter for 501 games only
        if "game_name" not in player_df.columns:
            return 0

        games_501 = player_df[player_df["game_name"] == "501 SIDO"]

        for _, row in games_501.iterrows():
            leg_qps = 0

            # QPs from Hi Turn (high score in one turn)
            hi_turn = row.get("Hi Turn", 0)
            if pd.notna(hi_turn):
                try:
                    hi_turn = float(hi_turn)
                    if 164 <= hi_turn <= 180:
                        leg_qps += 5
                    elif 148 <= hi_turn <= 163:
                        leg_qps += 4
                    elif 132 <= hi_turn <= 147:
                        leg_qps += 3
                    elif 116 <= hi_turn <= 131:
                        leg_qps += 2
                    elif 95 <= hi_turn <= 115:
                        leg_qps += 1
                except (ValueError, TypeError):
                    pass

            # QPs from DO (checkout score)
            do_score = row.get("DO", 0)
            if pd.notna(do_score):
                try:
                    do_score = float(do_score)
                    if 151 <= do_score <= 170:
                        leg_qps += 5
                    elif 129 <= do_score <= 150:
                        leg_qps += 4
                    elif 107 <= do_score <= 128:
                        leg_qps += 3
                    elif 85 <= do_score <= 106:
                        leg_qps += 2
                    elif 61 <= do_score <= 84:
                        leg_qps += 1
                except (ValueError, TypeError):
                    pass

            total_qps += leg_qps

        return total_qps

    def _get_cricket_qps_for_player(self, player_name: str, enhanced_data: Dict) -> int:
        """Extract Cricket QPs for a player from enhanced data."""
        if not enhanced_data:
            return 0

        # Check if we have cricket QP data
        cricket_qp_data = enhanced_data.get("enhanced_statistics", {}).get(
            "cricket_enhanced_qp", {}
        )

        if player_name in cricket_qp_data:
            return cricket_qp_data[player_name].get("total_qp", 0)

        return 0

    def _empty_player_stats(self, player_name: str, games_to_qualify: int):
        """Return empty stats structure for players with no data."""
        return {
            "name": player_name,
            "legs": 0,
            "games": 0,
            "qualify": games_to_qualify,
            "eligibility": "INELIGIBLE",
            "s01_w": 0,
            "s01_l": 0,
            "sc_w": 0,
            "sc_l": 0,
            "d01_w": 0,
            "d01_l": 0,
            "dc_w": 0,
            "dc_l": 0,
            "total_w": 0,
            "total_l": 0,
            "win_pct": "0.00%",
            "qps": 0,
            "qp_pct": "0.00%",
            "rating": "0.0000",
        }

    def generate_team_statistics(
        self, df: pd.DataFrame, enhanced_data: Dict[str, Any]
    ) -> Dict[str, List[Dict]]:
        """Generate statistics grouped by division and team."""
        team_stats = {}

        if "Division" not in df.columns:
            return {}

        divisions = df["Division"].dropna().unique()

        for division in divisions:
            # Map standard division names if needed
            division_clean = division.strip()

            # Get teams for this division
            division_df = df[df["Division"] == division]
            division_teams = sorted(division_df["Team"].dropna().unique())

            # Games to qualify respects per-division rounds (double vs triple RR, etc.)
            games_to_qualify = self._games_to_qualify_for_division(
                division_clean, len(division_teams)
            )

            teams_data = []
            for team_name in division_teams:
                team_df = df[df["Team"] == team_name]

                # Get unique players for this team
                player_names = team_df["player_name"].unique()
                player_list = []
                for name in player_names:
                    # Extract last name (assumed to be last word)
                    parts = str(name).split()
                    last_name = parts[-1] if parts else str(name)
                    player_list.append((last_name, name))

                # Sort by last name
                player_list.sort(key=lambda x: x[0])

                players = []
                for _, full_name in player_list:
                    player_data = self._calculate_player_stats(
                        team_df, full_name, games_to_qualify, enhanced_data
                    )
                    players.append(player_data)

                teams_data.append({"name": team_name, "players": players})

            team_stats[division_clean] = teams_data

        return team_stats


    def _games_credit_map(self) -> Dict[str, int]:
        if getattr(self, "_games_credits", None) is None:
            self._games_credits = load_games_credits(
                season=self.config.get("season.number")
            )
        return self._games_credits

    def _games_credit_for(self, player_df, player_name: str) -> int:
        credits = self._games_credit_map()
        if not credits or player_df is None or len(player_df) == 0:
            return 0
        keys = set()
        if "player_key" in player_df.columns:
            keys.update(str(k) for k in player_df["player_key"].dropna().unique())
        if "Team" in player_df.columns:
            for team in player_df["Team"].dropna().unique():
                keys.add(
                    "name:" + str(player_name).strip() + "|team:" + str(team).strip()
                )
        hit = sorted(k for k in keys if k in credits)
        if not hit:
            return 0
        return int(credits[hit[0]])

    def _qualification_override_map(self) -> Dict[str, str]:
        if getattr(self, "_qualification_overrides", None) is None:
            self._qualification_overrides = load_qualification_overrides(
                season=self.config.get("season.number")
            )
        return self._qualification_overrides

    def _apply_qualification_override(
        self, stats: Dict[str, Any], player_df, player_name: str
    ) -> Dict[str, Any]:
        """Force eligibility for players listed in config/qualification_overrides.yaml.

        QUALIFIED also sets "qualify" (Games To Qualify) to 0. Records
        "eligibility_computed" (value before the override) when applied.
        """
        overrides = self._qualification_override_map()
        if not overrides or player_df is None or len(player_df) == 0:
            return stats

        keys = set()
        if "player_key" in player_df.columns:
            keys.update(str(k) for k in player_df["player_key"].dropna().unique())
        if "Team" in player_df.columns:
            for team in player_df["Team"].dropna().unique():
                keys.add(
                    "name:" + str(player_name).strip() + "|team:" + str(team).strip()
                )
        hit = sorted(k for k in keys if k in overrides)
        if not hit:
            return stats
        key = hit[0]
        want = overrides[key]
        before = stats.get("eligibility")
        stats["eligibility_computed"] = before
        stats["eligibility"] = want
        if want == "QUALIFIED":
            stats["qualify"] = 0
        team = str(player_df["Team"].iloc[0]) if "Team" in player_df.columns else "?"
        self.logger.info(
            f"Qualification override: {player_name} ({team}) <{key}> "
            f"{before} -> {want} (config/qualification_overrides.yaml)"
        )
        return stats

    def _calculate_player_stats(
        self,
        team_df,
        player_name: str,
        games_to_qualify_threshold: int,
        enhanced_data: Dict = None,
    ) -> Dict:
        """Calculate comprehensive player statistics."""
        player_df = team_df[team_df["player_name"] == player_name]

        if len(player_df) == 0:
            return self._apply_qualification_override(
                self._empty_player_stats(player_name, games_to_qualify_threshold),
                player_df,
                player_name,
            )

        # Calculate basic stats
        legs_played = len(player_df)
        games_recorded = self._estimate_games_played(player_df)
        games_credit = self._games_credit_for(player_df, player_name)
        games_played = games_recorded + games_credit
        games_remaining = max(0, games_to_qualify_threshold - games_played)
        eligibility = (
            "QUALIFIED" if games_played >= games_to_qualify_threshold else "INELIGIBLE"
        )

        # Calculate game-specific W/L records
        game_stats = self._calculate_game_specific_stats(player_df)

        # Calculate total wins/losses
        total_wins = sum([game_stats[game]["wins"] for game in game_stats])
        total_losses = sum([game_stats[game]["losses"] for game in game_stats])

        # Calculate win percentage
        total_games = total_wins + total_losses
        win_pct = (
            f"{(total_wins / total_games * 100):.2f}%" if total_games > 0 else "0.00%"
        )

        # Calculate QPs properly using CSV data for 501 and enhanced data for Cricket
        qps = self._calculate_total_qps(player_df, player_name, enhanced_data)
        qp_pct = f"{(qps / legs_played * 100):.2f}%" if legs_played > 0 else "0.00%"

        # Calculate rating from games actually recorded in DartConnect, so a
        # forfeit games credit changes qualification but not the rating.
        if games_recorded > 0:
            rating = ((total_wins * 2) / games_recorded) + (qps / legs_played)
            rating = f"{rating:.4f}"
        else:
            rating = "0.0000"

        return self._apply_qualification_override(
            {
            "name": player_name,
            "legs": legs_played,
            "games": games_played,
            "qualify": games_remaining,
            "eligibility": eligibility,
            "games_recorded": games_recorded,
            "games_credit": games_credit,
            "s01_w": game_stats.get("501 SIDO_S", {}).get("wins", 0),
            "s01_l": game_stats.get("501 SIDO_S", {}).get("losses", 0),
            "sc_w": game_stats.get("Cricket_S", {}).get("wins", 0),
            "sc_l": game_stats.get("Cricket_S", {}).get("losses", 0),
            "d01_w": game_stats.get("501 SIDO_D", {}).get("wins", 0),
            "d01_l": game_stats.get("501 SIDO_D", {}).get("losses", 0),
            "dc_w": game_stats.get("Cricket_D", {}).get("wins", 0),
            "dc_l": game_stats.get("Cricket_D", {}).get("losses", 0),
            "total_w": total_wins,
            "total_l": total_losses,
            "win_pct": win_pct,
            "qps": qps,
            "qp_pct": qp_pct,
            "rating": rating,
            },
            player_df,
            player_name,
        )

    def _estimate_games_played(self, player_df):
        """Calculate actual games played by counting unique Set# combinations."""
        if len(player_df) == 0:
            return 0

        # Each unique combination of report_url + Set # represents one game
        if "report_url" in player_df.columns and "Set #" in player_df.columns:
            # Count unique games (Set numbers) across all matches
            games = player_df.groupby(["report_url", "Set #"]).ngroups
            return games
        else:
            # Fallback: estimate based on legs (best of 3, so ~2-3 legs per game)
            return max(1, len(player_df) // 3)

    def _calculate_game_specific_stats(self, player_df):
        """Calculate wins/losses by game type and play format (PF), counting games, not legs."""
        stats = {}

        if "report_url" not in player_df.columns or "Set #" not in player_df.columns:
            # Fallback: count legs if we don't have Set # info
            for game_type in player_df["game_name"].unique():
                for pf in player_df["PF"].unique():
                    game_df = player_df[
                        (player_df["game_name"] == game_type) & (player_df["PF"] == pf)
                    ]
                    if len(game_df) == 0:
                        continue
                    wins = len(game_df[game_df["win"] == "W"])
                    losses = len(game_df[game_df["win"] == "L"])
                    stats[f"{game_type}_{pf}"] = {"wins": wins, "losses": losses}
            return stats

        # Proper calculation: determine who won each game (Set)
        for game_type in player_df["game_name"].unique():
            for pf in player_df["PF"].unique():
                game_df = player_df[
                    (player_df["game_name"] == game_type) & (player_df["PF"] == pf)
                ]
                if len(game_df) == 0:
                    continue
                wins = 0
                losses = 0

                # Group by match and Set to determine game winners
                for (match_url, set_num), set_data in game_df.groupby(
                    ["report_url", "Set #"]
                ):
                    # Count legs won in this set
                    legs_won = (set_data["win"] == "W").sum()
                    legs_lost = (set_data["win"] == "L").sum()

                    # Determine if player won this game (best of 3/5)
                    if legs_won > legs_lost:
                        wins += 1
                    elif legs_lost > legs_won:
                        losses += 1

                stats[f"{game_type}_{pf}"] = {"wins": wins, "losses": losses}

        return stats

    def _calculate_total_qps(
        self, player_df, player_name: str, enhanced_data: Dict = None
    ) -> int:
        """Calculate total Quality Points from 501 and Cricket.

        501 QPs: If URL turn-by-turn data is available, sum QPs from ALL
        qualifying turns (not just Hi Turn) plus checkout (DO) QPs from CSV.
        Otherwise fall back to CSV Hi Turn + DO.

        Cricket QPs: Always from URL enhanced data (sum of all qualifying turns).
        """
        total_qps = 0

        # 501 QPs
        has_enhanced_501 = (
            enhanced_data
            and player_name
            in enhanced_data.get("enhanced_statistics", {}).get(
                "501_enhanced_qp", {}
            )
        )

        if has_enhanced_501:
            # URL turn-by-turn QPs (all qualifying turns) + CSV checkout QPs
            total_qps += self._get_501_turn_qps_for_player(
                player_name, enhanced_data
            )
            total_qps += self._calculate_501_do_qps_from_csv(player_df)
            # Per-game fallback: games whose recap failed have no turn data,
            # so use CSV Hi Turn for those legs (DO already counted above).
            total_qps += self._fallback_qps_for_failed_games(
                player_df, player_name, enhanced_data, include_501=True
            )
        else:
            # Fallback: CSV Hi Turn + DO for every leg
            total_qps += self._calculate_501_qps_from_csv(player_df)
            # Cricket legs of failed games still need a fallback
            total_qps += self._fallback_qps_for_failed_games(
                player_df, player_name, enhanced_data, include_501=False
            )

        # Cricket QPs from enhanced data
        if enhanced_data:
            total_qps += self._get_cricket_qps_for_player(player_name, enhanced_data)

        return total_qps

    @staticmethod
    def _hi_turn_501_qp(hi_turn: float) -> int:
        if 164 <= hi_turn <= 180:
            return 5
        if 148 <= hi_turn <= 163:
            return 4
        if 132 <= hi_turn <= 147:
            return 3
        if 116 <= hi_turn <= 131:
            return 2
        if 95 <= hi_turn <= 115:
            return 1
        return 0

    @staticmethod
    def _hi_turn_cricket_qp(marks: float) -> int:
        """Marks-only cricket QP from the CSV best-turn marks (5H=1 ... 9H=5)."""
        if marks >= 9:
            return 5
        if marks >= 5:
            return int(marks) - 4
        return 0

    def _fallback_qps_for_failed_games(
        self,
        player_df,
        player_name: str,
        enhanced_data: Dict,
        include_501: bool,
    ) -> int:
        """CSV-derived QPs for legs whose recap URL failed to fetch/parse.

        501: Hi Turn -> turn QP (checkout QPs come from DO separately).
        Cricket: Hi Turn (best-turn marks) -> marks-only QP.
        Legs with no usable Hi Turn are recorded as missing, never silently 0.
        """
        if not enhanced_data or "report_url" not in player_df.columns:
            return 0
        failed = set(enhanced_data.get("failed_urls") or [])
        if not failed:
            return 0
        rows = player_df[player_df["report_url"].isin(failed)]
        if rows.empty:
            return 0

        fallback_log = enhanced_data.setdefault("qp_fallback", {})
        missing_log = enhanced_data.setdefault("qp_missing_legs", [])
        total = 0
        for _, row in rows.iterrows():
            game = row.get("game_name")
            if game == "501 SIDO" and not include_501:
                continue
            if game not in ("501 SIDO", "Cricket"):
                continue
            hi_turn = pd.to_numeric(row.get("Hi Turn"), errors="coerce")
            if pd.isna(hi_turn):
                missing_log.append(
                    {"player": player_name, "game": game, "url": row.get("report_url")}
                )
                self.logger.warning(
                    f"QP MISSING: {player_name} {game} leg in {row.get('report_url')} "
                    f"has no recap data and no CSV Hi Turn"
                )
                continue
            qp = (
                self._hi_turn_501_qp(hi_turn)
                if game == "501 SIDO"
                else self._hi_turn_cricket_qp(hi_turn)
            )
            total += qp
            entry = fallback_log.setdefault(player_name, {"legs": 0, "qps": 0})
            entry["legs"] += 1
            entry["qps"] += qp
        return total

    def _calculate_501_qps_from_csv(self, player_df) -> int:
        """Calculate 501 QPs using Hi Turn and DO columns from CSV."""
        total_qps = 0

        # Filter for 501 games only
        if "game_name" not in player_df.columns:
            return 0

        games_501 = player_df[player_df["game_name"] == "501 SIDO"]

        for _, row in games_501.iterrows():
            leg_qps = 0

            # QPs from Hi Turn (high score in one turn)
            hi_turn = row.get("Hi Turn", 0)
            if pd.notna(hi_turn):
                try:
                    hi_turn = float(hi_turn)
                    if 164 <= hi_turn <= 180:
                        leg_qps += 5
                    elif 148 <= hi_turn <= 163:
                        leg_qps += 4
                    elif 132 <= hi_turn <= 147:
                        leg_qps += 3
                    elif 116 <= hi_turn <= 131:
                        leg_qps += 2
                    elif 95 <= hi_turn <= 115:
                        leg_qps += 1
                except (ValueError, TypeError):
                    pass

            # QPs from DO (checkout score)
            do_score = row.get("DO", 0)
            if pd.notna(do_score):
                try:
                    do_score = float(do_score)
                    if 151 <= do_score <= 170:
                        leg_qps += 5
                    elif 129 <= do_score <= 150:
                        leg_qps += 4
                    elif 107 <= do_score <= 128:
                        leg_qps += 3
                    elif 85 <= do_score <= 106:
                        leg_qps += 2
                    elif 61 <= do_score <= 84:
                        leg_qps += 1
                except (ValueError, TypeError):
                    pass

            total_qps += leg_qps

        return total_qps

    def _get_cricket_qps_for_player(self, player_name: str, enhanced_data: Dict) -> int:
        """Extract Cricket QPs for a player from enhanced data."""
        if not enhanced_data:
            return 0

        cricket_qp_data = enhanced_data.get("enhanced_statistics", {}).get(
            "cricket_enhanced_qp", {}
        )

        if player_name in cricket_qp_data:
            return cricket_qp_data[player_name].get("total_qp", 0)

        return 0

    def _get_501_turn_qps_for_player(
        self, player_name: str, enhanced_data: Dict
    ) -> int:
        """Get enhanced 501 turn QPs for a player from URL turn-by-turn data."""
        if not enhanced_data:
            return 0

        qp_data = enhanced_data.get("enhanced_statistics", {}).get(
            "501_enhanced_qp", {}
        )

        if player_name in qp_data:
            return qp_data[player_name].get("total_turn_qp", 0)

        return 0

    def _calculate_501_do_qps_from_csv(self, player_df) -> int:
        """Calculate 501 checkout (DO) QPs only from CSV.

        Checkout QPs:
        1: 61-84 out
        2: 85-106 out
        3: 107-128 out
        4: 129-150 out
        5: 151-170 out
        """
        total_qps = 0

        if "game_name" not in player_df.columns:
            return 0

        games_501 = player_df[player_df["game_name"] == "501 SIDO"]

        for _, row in games_501.iterrows():
            do_score = row.get("DO", 0)
            if pd.notna(do_score):
                try:
                    do_score = float(do_score)
                    if 151 <= do_score <= 170:
                        total_qps += 5
                    elif 129 <= do_score <= 150:
                        total_qps += 4
                    elif 107 <= do_score <= 128:
                        total_qps += 3
                    elif 85 <= do_score <= 106:
                        total_qps += 2
                    elif 61 <= do_score <= 84:
                        total_qps += 1
                except (ValueError, TypeError):
                    pass

        return total_qps

    def _empty_player_stats(self, player_name: str, games_to_qualify: int):
        """Return empty stats structure for players with no data."""
        return {
            "name": player_name,
            "legs": 0,
            "games": 0,
            "qualify": games_to_qualify,
            "eligibility": "INELIGIBLE",
            "s01_w": 0,
            "s01_l": 0,
            "sc_w": 0,
            "sc_l": 0,
            "d01_w": 0,
            "d01_l": 0,
            "dc_w": 0,
            "dc_l": 0,
            "total_w": 0,
            "total_l": 0,
            "win_pct": "0.00%",
            "qps": 0,
            "qp_pct": "0.00%",
            "rating": "0.0000",
        }
