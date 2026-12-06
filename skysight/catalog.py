"""Metadata catalog and local dataset discovery for Sky's The Limit 2026 GRID data."""

from __future__ import annotations

import csv
import os
from collections import defaultdict
from pathlib import Path
from typing import Any


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    """Resolve the external GRID starter repository path without storing data inside the project."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("STL_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    project_root = Path(__file__).resolve().parent.parent
    candidates = [
        project_root.parent / "stl-hackathon-2026-grid-starter",
        Path.cwd().parent / "stl-hackathon-2026-grid-starter",
        Path.cwd() / "stl-hackathon-2026-grid-starter",
    ]
    for candidate in candidates:
        if (candidate / "val" / "series.csv").exists():
            return candidate.resolve()
    return candidates[0].resolve()


class GridCatalog:
    """Fast CSV index over meta/*.csv and val/series.csv without decompressing any .zst feed."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = resolve_data_dir(data_dir)
        self.val_series: list[dict[str, Any]] = []
        self.series_by_id: dict[str, dict[str, Any]] = {}
        self.teams_by_id: dict[str, dict[str, Any]] = {}
        self.players_by_id: dict[str, dict[str, Any]] = {}
        self.games_by_series: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.rosters_by_game: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._load()

    def _read_csv(self, rel_path: str) -> list[dict[str, str]]:
        path = self.data_dir / rel_path
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))

    def _load(self) -> None:
        for row in self._read_csv("meta/teams.csv"):
            if row.get("title") == "val":
                self.teams_by_id[row["team_id"]] = row

        for row in self._read_csv("meta/players.csv"):
            if row.get("title") == "val":
                self.players_by_id[row["player_id"]] = row

        for row in self._read_csv("meta/games.csv"):
            if row.get("title") == "val":
                self.games_by_series[row["series_id"]].append(row)

        for row in self._read_csv("meta/rosters.csv"):
            if row.get("title") == "val":
                self.rosters_by_game[row["game_id"]].append(row)

        for row in self._read_csv("val/series.csv"):
            sid = row["series_id"]
            feed_path = self.data_dir / row["file"]
            sup_rel = row.get("ability_supplement") or ""
            sup_path = (self.data_dir / sup_rel) if sup_rel else None
            games = self.games_by_series.get(sid, [])
            valid_games = [g for g in games if str(g.get("session_valid", "true")).lower() == "true"]
            entry = {
                "series_id": sid,
                "event": row["event"],
                "stage": row["stage"],
                "scheduled_start": row["scheduled_start"],
                "teams": row["teams"],
                "file": row["file"],
                "ability_supplement": sup_rel,
                "has_local_feed": feed_path.exists(),
                "has_local_supplement": bool(sup_path and sup_path.exists()),
                "is_cloud9": "cloud9" in row["teams"].lower(),
                "maps": [g["map"] for g in valid_games if g.get("map")],
                "game_count": len(valid_games),
                "session_valid": all(str(g.get("session_valid", "true")).lower() == "true" for g in games) if games else True,
            }
            self.val_series.append(entry)
            self.series_by_id[sid] = entry

    def list_series(
        self,
        *,
        local_only: bool = False,
        team_query: str = "",
        cloud9_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Filter VALORANT series sorted newest-first, prioritizing local Cloud9 feeds."""
        q = team_query.strip().lower()
        results = []
        for s in self.val_series:
            if local_only and not s["has_local_feed"]:
                continue
            if cloud9_only and not s["is_cloud9"]:
                continue
            if q and q not in s["teams"].lower() and q not in s["event"].lower() and q != s["series_id"]:
                continue
            results.append(s)
        results.sort(
            key=lambda x: (
                1 if x["has_local_feed"] else 0,
                1 if x["is_cloud9"] else 0,
                x["scheduled_start"],
            ),
            reverse=True,
        )
        return results[:limit]

    def team_meta_summary(self, team_query: str) -> dict[str, Any]:
        """Compute instant cross-season map win rates and agent picks from meta/*.csv alone."""
        q = team_query.strip().lower()
        matching_teams = [
            t for t in self.teams_by_id.values()
            if q in t["name"].lower() or q in (t.get("other_names") or "").lower()
        ]
        team_ids = {t["team_id"] for t in matching_teams}
        map_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"played": 0, "wins": 0, "rounds_for": 0, "rounds_against": 0})
        agent_counts: dict[str, int] = defaultdict(int)
        player_games: dict[str, int] = defaultdict(int)
        valid_game_ids: set[str] = set()

        for games in self.games_by_series.values():
            for g in games:
                if str(g.get("session_valid", "true")).lower() != "true":
                    continue
                if g.get("team1_id") not in team_ids and g.get("team2_id") not in team_ids:
                    continue
                is_t1 = g.get("team1_id") in team_ids
                mp = g.get("map") or "unknown"
                s_for = int(g["team1_score"]) if is_t1 and g.get("team1_score") else int(g.get("team2_score") or 0)
                s_ag = int(g["team2_score"]) if is_t1 and g.get("team2_score") else int(g.get("team1_score") or 0)
                won = g.get("winner_team_id") in team_ids
                map_stats[mp]["played"] += 1
                map_stats[mp]["wins"] += 1 if won else 0
                map_stats[mp]["rounds_for"] += s_for
                map_stats[mp]["rounds_against"] += s_ag
                valid_game_ids.add(g["game_id"])

        for gid in valid_game_ids:
            for r in self.rosters_by_game.get(gid, []):
                if r.get("team_id") in team_ids:
                    if r.get("character_name"):
                        agent_counts[r["character_name"]] += 1
                    if r.get("player_name"):
                        player_games[r["player_name"]] += 1

        maps_ranked = []
        for mp, st in sorted(map_stats.items(), key=lambda kv: (-kv[1]["played"], kv[0])):
            wr = round(100.0 * st["wins"] / st["played"], 1) if st["played"] else 0.0
            maps_ranked.append({"map": mp, **st, "win_rate": wr})

        return {
            "query": team_query,
            "matched_teams": [{"team_id": t["team_id"], "name": t["name"], "series_count": int(t.get("series_count") or 0)} for t in matching_teams],
            "total_valid_maps": len(valid_game_ids),
            "map_pool": maps_ranked,
            "top_agents": [{"agent": k, "picks": v} for k, v in sorted(agent_counts.items(), key=lambda kv: -kv[1])[:12]],
            "top_players": [{"player": k, "maps": v} for k, v in sorted(player_games.items(), key=lambda kv: -kv[1])[:10]],
        }
