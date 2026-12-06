"""Caveat-aware streaming VALORANT analyzer for GRID feeds + 3D ability supplements.

Handles:
- Multi-session feeds (sequenceNumber resets on grid-started-feed)
- Rolled-back / abandoned games (series-!started-game)
- Ability supplement quality flags (ok, gap_exceeded nearest-frame fallback, missing_after/before)
- Automatic 1 Hz vs 5 Hz movement sampling rate detection
- 3D cast-to-inferred-landing ray/ballistic projection calibrated by ability archetype
- Operator economy, duel sightlines, survival, and first-blood profiling
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

try:
    from compression import zstd as _zstd  # Python 3.14+ stdlib
except ImportError:  # pragma: no cover
    import zstandard as _zstd  # type: ignore[no-redef]

from .catalog import GridCatalog


# Ability archetype classification for transparent cast-to-landing projection.
# Distances are conservative horizontal projection ranges (cm) when a landing spot is not in GRID.
ABILITY_ARCHETYPES: dict[str, tuple[str, float]] = {
    # Priority 1: Placeable Sentinel / trap utility (Cypher, Killjoy, Vyse, Chamber, Deadlock, Sage)
    "trapwire": ("placeable", 550.0),
    "cyber-cage": ("placeable", 1200.0),
    "spycam": ("placeable", 900.0),
    "alarmbot": ("placeable", 650.0),
    "turret": ("placeable", 600.0),
    "shear": ("placeable", 750.0),
    "arc-rose": ("placeable", 950.0),
    "razorvine": ("placeable", 1400.0),
    "trademark": ("placeable", 650.0),
    "sonic-sensor": ("placeable", 650.0),
    "barrier-mesh": ("placeable", 1300.0),
    "barrier-orb": ("placeable", 700.0),
    # Projectiles / throwables (ballistic arc influenced by view.z and caster velocity)
    "paint-shells": ("throwable", 2200.0),
    "hot-hands": ("throwable", 2100.0),
    "snake-bite": ("throwable", 2400.0),
    "mosh-pit": ("throwable", 2100.0),
    "frag-ment": ("throwable", 2100.0),
    "incendiary": ("throwable", 2600.0),
    "aftershock": ("throwable", 1800.0),
    "nanoswarm": ("throwable", 2000.0),
    "poison-cloud": ("throwable", 1800.0),
    "gravnet": ("throwable", 2200.0),
    "cascade": ("wall_smoke", 2600.0),
    "high-tide": ("wall_smoke", 3000.0),
    "toxic-screen": ("wall_smoke", 3400.0),
    "blaze": ("wall_smoke", 2200.0),
    "fast-lane": ("wall_smoke", 2500.0),
    "dark-cover": ("wall_smoke", 2800.0),
    "sky-smoke": ("wall_smoke", 2600.0),
    "nebula": ("wall_smoke", 2600.0),
    "cloudburst": ("wall_smoke", 1900.0),
    "meddle": ("throwable", 2000.0),
    # Flashes / blinds
    "flashpoint": ("flash", 1600.0),
    "curveball": ("flash", 1400.0),
    "blindside": ("flash", 1700.0),
    "paranoia": ("flash", 2200.0),
    "leer": ("flash", 1500.0),
    "guiding-light": ("flash", 2000.0),
    "dizzy": ("flash", 1900.0),
    "zero-point": ("recon", 2600.0),
    "recon-bolt": ("recon", 3000.0),
    "haunt": ("recon", 2300.0),
    "shock-bolt": ("throwable", 2500.0),
    "prowler": ("recon", 1800.0),
    "trailblazer": ("recon", 1700.0),
    "stealth-drone": ("recon", 1800.0),
    "owl-drone": ("recon", 1700.0),
    "boom-bot": ("recon", 1800.0),
    "wingman": ("recon", 1600.0),
    "relay-bolt": ("stun", 2200.0),
    "fault-line": ("stun", 2500.0),
    "nova-pulse": ("stun", 2000.0),
    "seize": ("throwable", 2100.0),
    # Movement / self
    "tailwind": ("movement", 900.0),
    "updraft": ("movement", 600.0),
    "blast-pack": ("movement", 800.0),
    "high-gear": ("movement", 900.0),
    "shrouded-step": ("movement", 1500.0),
    "gatecrash": ("movement", 1600.0),
    "rendezvous": ("movement", 900.0),
    "dismiss": ("movement", 700.0),
    "devour": ("self", 350.0),
}


_RELEVANT_GRID_LINE_RE = re.compile(
    r'"(?:grid-started-feed|series-!started-game|game-started-round|'
    r'round-ended-freezetime|player-pickedUp-item|player-completed-plantBomb|'
    r'player-killed-player|player-used-ability|team-won-round)"'
    r'|"includesFullState"\s*:\s*true'
)


def iter_jsonl_zst(path: Path, *, pattern: re.Pattern[str] | None = None) -> Iterator[dict[str, Any]]:
    """Stream JSON objects line by line from a zstd-compressed JSONL file."""
    with _zstd.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if pattern is not None and not pattern.search(line):
                continue
            line = line.strip()
            if line:
                yield json.loads(line)


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _select_supplement_pose(rec: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Select the cleanest 3D cast pose while obeying val-ability-supplements/README.md caveats."""
    quality = rec.get("quality") or "unknown"
    if quality == "gap_exceeded":
        fb = rec.get("frame_before")
        fa = rec.get("frame_after")
        candidates = [f for f in (fb, fa) if isinstance(f, dict) and f.get("position")]
        if candidates:
            best = min(candidates, key=lambda f: abs(f.get("offset_ms", 999999)))
            return best, "gap_exceeded_nearest_frame"
        return None, "gap_exceeded_unusable"
    interp = rec.get("interpolated")
    if isinstance(interp, dict) and interp.get("position"):
        return interp, quality
    for key in ("frame_before", "frame_after"):
        frame = rec.get(key)
        if isinstance(frame, dict) and frame.get("position"):
            return frame, f"{quality}_fallback"
    return None, "missing_pose"


def _classify_ability(ability: str | None, slot: str | None) -> tuple[str, float]:
    name = (ability or "").lower()
    if name in ABILITY_ARCHETYPES:
        return ABILITY_ARCHETYPES[name]
    if slot == "ULTIMATE":
        return ("ultimate", 1800.0)
    if any(k in name for k in ("trap", "wire", "alarm", "turret", "trip", "trademark", "shear", "razorvine", "sensor", "cage", "spycam")):
        return ("placeable", 700.0)
    if any(k in name for k in ("smoke", "screen", "wall", "cloud", "nebula", "cascade", "tide")):
        return ("wall_smoke", 2600.0)
    if any(k in name for k in ("flash", "blind", "leer", "curve", "dizzy")):
        return ("flash", 1600.0)
    if any(k in name for k in ("recon", "dart", "haunt", "drone", "bot", "prowler", "spycam")):
        return ("recon", 2200.0)
    if any(k in name for k in ("mol", "nade", "shell", "bite", "swarm", "burn", "grenade", "frag")):
        return ("throwable", 2100.0)
    if any(k in name for k in ("dash", "step", "tp", "teleport", "gear", "pack", "updraft", "slide")):
        return ("movement", 900.0)
    return ("utility", 1500.0)


def _infer_landing_2d(
    pose: dict[str, Any],
    archetype: str,
    base_range_cm: float,
    bounds: dict[str, dict[str, float]] | None,
) -> dict[str, float]:
    """Project an estimated 2D landing point from 3D cast position, unit aim vector, and velocity.

    Explicitly marked as an inference (GRID does not record true impact coordinates).
    For throwables, uses a simple pitch-modulated ballistic scale plus horizontal caster momentum.
    """
    pos = pose["position"]
    view = pose.get("view") or {"x": 0.0, "y": 0.0, "z": 0.0}
    vel = pose.get("velocity") or {"x": 0.0, "y": 0.0, "z": 0.0}

    vx, vy, vz = float(view.get("x", 0.0)), float(view.get("y", 0.0)), float(view.get("z", 0.0))
    horiz_norm = math.hypot(vx, vy)
    if horiz_norm < 1e-4:
        return {"x": round(float(pos["x"]), 1), "y": round(float(pos["y"]), 1), "projected_m": 0.0}

    ux, uy = vx / horiz_norm, vy / horiz_norm
    pitch_clamped = max(-0.85, min(0.85, vz))
    if archetype == "throwable":
        # Upward pitch extends arc up to ~45 deg; steep downward pitch lands short near caster.
        pitch_factor = max(0.25, math.cos(math.asin(pitch_clamped)) * (1.0 + 0.7 * max(0.0, pitch_clamped)))
        flight_t = 0.75 * pitch_factor
        dx = ux * base_range_cm * pitch_factor + float(vel.get("x", 0.0)) * 0.25 * flight_t
        dy = uy * base_range_cm * pitch_factor + float(vel.get("y", 0.0)) * 0.25 * flight_t
    elif archetype in ("wall_smoke", "recon", "flash", "stun"):
        pitch_factor = max(0.35, 1.0 - 0.55 * abs(pitch_clamped))
        dx = ux * base_range_cm * pitch_factor
        dy = uy * base_range_cm * pitch_factor
    else:
        dx = ux * base_range_cm
        dy = uy * base_range_cm

    tx = float(pos["x"]) + dx
    ty = float(pos["y"]) + dy
    if bounds and "min" in bounds and "max" in bounds:
        tx = max(float(bounds["min"]["x"]), min(float(bounds["max"]["x"]), tx))
        ty = max(float(bounds["min"]["y"]), min(float(bounds["max"]["y"]), ty))

    dist_m = round(math.hypot(tx - float(pos["x"]), ty - float(pos["y"])) / 100.0, 1)
    return {"x": round(tx, 1), "y": round(ty, 1), "projected_m": dist_m}


def _round_phase(elapsed_s: float | None, plant_elapsed_s: float | None) -> str:
    if elapsed_s is None:
        return "unknown"
    if plant_elapsed_s is not None and elapsed_s >= plant_elapsed_s:
        return "post_plant"
    if elapsed_s < 0:
        return "buy_phase"
    if elapsed_s <= 20.0:
        return "early_0_20s"
    if elapsed_s <= 55.0:
        return "mid_20_55s"
    return "late_55s_plus"


def analyze_series(catalog: GridCatalog, series_id: str) -> dict[str, Any]:
    """Stream one VALORANT series and its 3D ability supplement into a full scouting report."""
    meta = catalog.series_by_id.get(str(series_id))
    if not meta:
        raise KeyError(f"Unknown VALORANT series_id: {series_id}")
    feed_path = catalog.data_dir / meta["file"]
    if not feed_path.exists():
        raise FileNotFoundError(f"Local GRID feed missing: {feed_path}")

    sup_rel = meta.get("ability_supplement") or ""
    sup_path = (catalog.data_dir / sup_rel) if sup_rel else None
    supplements_by_event: dict[str, dict[str, Any]] = {}
    sample_intervals_ms: list[float] = []
    supplement_quality_counts: Counter[str] = Counter()

    if sup_path and sup_path.exists():
        for rec in iter_jsonl_zst(sup_path):
            supplement_quality_counts[rec.get("quality") or "unknown"] += 1
            fb = rec.get("frame_before")
            fa = rec.get("frame_after")
            if isinstance(fb, dict) and isinstance(fa, dict):
                dt = fa.get("offset_ms", 0) - fb.get("offset_ms", 0)
                if 50 <= dt <= 2000:
                    sample_intervals_ms.append(float(dt))
            if rec.get("in_grid") and rec.get("grid_event_id"):
                supplements_by_event[rec["grid_event_id"]] = rec

    median_interval_ms = 0.0
    if sample_intervals_ms:
        sample_intervals_ms.sort()
        median_interval_ms = sample_intervals_ms[len(sample_intervals_ms) // 2]
    low_rate_1hz = median_interval_ms >= 750.0

    # Game-level state tracking (supports rollback via series-!started-game).
    games: dict[str, dict[str, Any]] = {}
    game_order: list[str] = []
    rolled_back_games: set[str] = set()
    current_game_id: str | None = None
    current_round_num: int = 0
    current_round_live_ts: float | None = None
    current_round_plant_elapsed: float | None = None
    current_round_op_holders: dict[str, dict[str, Any]] = {}  # player_id -> info
    current_round_op_deaths: set[str] = set()
    current_round_op_kills: Counter[str] = Counter()
    current_round_op_first_kills: set[str] = set()
    current_round_teams: dict[str, dict[str, Any]] = {}
    player_roster_cache: dict[tuple[str, str], dict[str, Any]] = {}  # (game_id, player_id) -> {name, team_id, team_name, agent}
    sessions_seen = 0
    final_series_valid: bool | None = None

    def _ensure_game(gid: str, map_obj: dict[str, Any] | None = None) -> dict[str, Any]:
        if gid not in games:
            games[gid] = {
                "game_id": gid,
                "map": (map_obj or {}).get("name") or "unknown",
                "bounds": (map_obj or {}).get("bounds"),
                "teams": {},
                "rounds": [],
                "kills": [],
                "operator_kills": [],
                "operator_rounds": [],
                "odin_kills": [],
                "plants": [],
                "abilities": [],
                "first_bloods": [],
            }
            game_order.append(gid)
        elif map_obj:
            if map_obj.get("name") and games[gid]["map"] == "unknown":
                games[gid]["map"] = map_obj["name"]
            if map_obj.get("bounds") and not games[gid]["bounds"]:
                games[gid]["bounds"] = map_obj["bounds"]
        return games[gid]

    def _finalize_op_round(g: dict[str, Any], winner_team_id: str | None) -> None:
        if not current_round_op_holders:
            return
        for pid, info in current_round_op_holders.items():
            g["operator_rounds"].append({
                "round": current_round_num,
                "player_id": pid,
                "player_name": info["player_name"],
                "team_id": info["team_id"],
                "team_name": info["team_name"],
                "side": info["side"],
                "agent": info.get("agent") or "unknown",
                "loadout_value": info.get("loadout_value", 0),
                "team_avg_loadout": info.get("team_avg_loadout", 0),
                "op_kills": current_round_op_kills.get(pid, 0),
                "op_first_kill": pid in current_round_op_first_kills,
                "survived": pid not in current_round_op_deaths,
                "round_won": (winner_team_id == info["team_id"]) if winner_team_id else False,
            })

    for env in iter_jsonl_zst(feed_path, pattern=_RELEVANT_GRID_LINE_RE):
        occ_ts = _parse_iso(env.get("occurredAt"))
        for e in env.get("events", []):
            etype = e.get("type")
            if etype == "grid-started-feed":
                sessions_seen += 1
                continue

            if e.get("includesFullState") and e.get("seriesState"):
                ss = e["seriesState"]
                if "valid" in ss:
                    final_series_valid = bool(ss["valid"])
                for gobj in ss.get("games", []):
                    gid = str(gobj.get("id") or "")
                    if not gid or gid in rolled_back_games:
                        continue
                    grec = _ensure_game(gid, gobj.get("map"))
                    for tm in gobj.get("teams", []):
                        tid = str(tm.get("id") or "")
                        tname = tm.get("name") or tid
                        grec["teams"][tid] = {
                            "team_id": tid,
                            "name": tname,
                            "score": int(tm.get("score") or 0),
                            "won": bool(tm.get("won")),
                        }
                        for pl in tm.get("players", []):
                            pid = str(pl.get("id") or "")
                            char = (pl.get("character") or {}).get("name") or ""
                            player_roster_cache[(gid, pid)] = {
                                "player_id": pid,
                                "name": pl.get("name") or pid,
                                "team_id": tid,
                                "team_name": tname,
                                "agent": char,
                            }

            if etype == "series-!started-game":
                rolled_gid = str((e.get("target") or {}).get("id") or "")
                if rolled_gid:
                    rolled_back_games.add(rolled_gid)
                    if current_game_id == rolled_gid:
                        current_game_id = None
                continue

            if etype == "game-started-round":
                gid = str((e.get("actor") or {}).get("id") or "")
                if not gid or gid in rolled_back_games:
                    continue
                current_game_id = gid
                grec = _ensure_game(gid, ((e.get("actor") or {}).get("state") or {}).get("map"))
                rstate = (e.get("target") or {}).get("state") or {}
                current_round_num = int(rstate.get("sequenceNumber") or (len(grec["rounds"]) + 1))
                current_round_live_ts = occ_ts
                current_round_plant_elapsed = None
                current_round_op_holders = {}
                current_round_op_deaths = set()
                current_round_op_kills = Counter()
                current_round_op_first_kills = set()
                current_round_teams = {}
                for tm in rstate.get("teams", []):
                    tid = str(tm.get("id") or "")
                    current_round_teams[tid] = {
                        "team_id": tid,
                        "name": tm.get("name") or tid,
                        "side": tm.get("side") or "unknown",
                    }
                continue

            if etype == "round-ended-freezetime" and current_game_id and current_game_id not in rolled_back_games:
                current_round_live_ts = occ_ts
                ss = e.get("seriesState") or {}
                for gobj in ss.get("games", []):
                    if str(gobj.get("id") or "") != current_game_id:
                        continue
                    for tm in gobj.get("teams", []):
                        tid = str(tm.get("id") or "")
                        tname = tm.get("name") or tid
                        tside = tm.get("side") or current_round_teams.get(tid, {}).get("side") or "unknown"
                        players = tm.get("players", [])
                        loadouts = [int(p.get("loadoutValue") or 0) for p in players]
                        team_avg_loadout = round(sum(loadouts) / len(loadouts)) if loadouts else 0
                        current_round_teams[tid] = {
                            "team_id": tid,
                            "name": tname,
                            "side": tside,
                            "avg_loadout": team_avg_loadout,
                        }
                        for p in players:
                            pid = str(p.get("id") or "")
                            items = [
                                str(it.get("id") or it.get("name") or "").lower()
                                for it in ((p.get("inventory") or {}).get("items") or [])
                            ]
                            if any("operator" in it for it in items):
                                cached = player_roster_cache.get((current_game_id, pid), {})
                                current_round_op_holders[pid] = {
                                    "player_id": pid,
                                    "player_name": p.get("name") or cached.get("name") or pid,
                                    "team_id": tid,
                                    "team_name": tname,
                                    "side": tside,
                                    "agent": (p.get("character") or {}).get("name") or cached.get("agent") or "unknown",
                                    "loadout_value": int(p.get("loadoutValue") or 0),
                                    "team_avg_loadout": team_avg_loadout,
                                }
                continue

            if not current_game_id or current_game_id in rolled_back_games or current_game_id not in games:
                continue

            grec = games[current_game_id]
            elapsed_s = round(occ_ts - current_round_live_ts, 2) if (occ_ts and current_round_live_ts) else None

            if etype == "player-pickedUp-item":
                titem = str(((e.get("target") or {}).get("id") or (e.get("target") or {}).get("state", {}).get("name") or "")).lower()
                if "operator" in titem:
                    pid = str((e.get("actor") or {}).get("id") or "")
                    if pid and pid not in current_round_op_holders:
                        astate = (e.get("actor") or {}).get("state") or {}
                        tid = str(astate.get("teamId") or "")
                        cached = player_roster_cache.get((current_game_id, pid), {})
                        current_round_op_holders[pid] = {
                            "player_id": pid,
                            "player_name": astate.get("name") or cached.get("name") or pid,
                            "team_id": tid or cached.get("team_id") or "",
                            "team_name": current_round_teams.get(tid, {}).get("name") or cached.get("team_name") or tid,
                            "side": astate.get("side") or current_round_teams.get(tid, {}).get("side") or "unknown",
                            "agent": cached.get("agent") or "unknown",
                            "loadout_value": int(((astate.get("game") or {}).get("loadoutValue")) or 0),
                            "team_avg_loadout": current_round_teams.get(tid, {}).get("avg_loadout", 0),
                        }

            elif etype == "player-completed-plantBomb":
                astate = (e.get("actor") or {}).get("state") or {}
                pos = (astate.get("game") or {}).get("position")
                if elapsed_s is not None and current_round_plant_elapsed is None:
                    current_round_plant_elapsed = elapsed_s
                if pos and "x" in pos and "y" in pos:
                    tid = str(astate.get("teamId") or "")
                    grec["plants"].append({
                        "round": current_round_num,
                        "player_id": str((e.get("actor") or {}).get("id") or ""),
                        "player_name": astate.get("name") or "",
                        "team_id": tid,
                        "team_name": current_round_teams.get(tid, {}).get("name") or tid,
                        "elapsed_s": elapsed_s,
                        "x": round(float(pos["x"]), 1),
                        "y": round(float(pos["y"]), 1),
                    })

            elif etype == "player-killed-player":
                actor = e.get("actor") or {}
                target = e.get("target") or {}
                astate = actor.get("state") or {}
                tstate = target.get("state") or {}
                adelta_r = (actor.get("stateDelta") or {}).get("round") or {}
                wk = adelta_r.get("weaponKills") or {}
                weapon = next(iter(wk.keys()), "unknown") if isinstance(wk, dict) and wk else "unknown"
                first_kill = bool(adelta_r.get("firstKill"))
                apos = (astate.get("game") or {}).get("position")
                tpos = (tstate.get("game") or {}).get("position")
                killer_id = str(actor.get("id") or "")
                victim_id = str(target.get("id") or "")
                killer_tid = str(astate.get("teamId") or "")
                victim_tid = str(tstate.get("teamId") or "")

                dist_m = None
                if apos and tpos and "x" in apos and "x" in tpos:
                    dist_m = round(math.hypot(float(apos["x"]) - float(tpos["x"]), float(apos["y"]) - float(tpos["y"])) / 100.0, 1)

                krec = {
                    "round": current_round_num,
                    "elapsed_s": elapsed_s,
                    "phase": _round_phase(elapsed_s, current_round_plant_elapsed),
                    "killer_id": killer_id,
                    "killer_name": astate.get("name") or killer_id,
                    "killer_team_id": killer_tid,
                    "killer_team": current_round_teams.get(killer_tid, {}).get("name") or killer_tid,
                    "killer_side": astate.get("side") or current_round_teams.get(killer_tid, {}).get("side") or "unknown",
                    "victim_id": victim_id,
                    "victim_name": tstate.get("name") or victim_id,
                    "victim_team_id": victim_tid,
                    "victim_team": current_round_teams.get(victim_tid, {}).get("name") or victim_tid,
                    "weapon": weapon,
                    "first_kill": first_kill,
                    "distance_m": dist_m,
                    "killer_pos": {"x": round(float(apos["x"]), 1), "y": round(float(apos["y"]), 1)} if apos else None,
                    "victim_pos": {"x": round(float(tpos["x"]), 1), "y": round(float(tpos["y"]), 1)} if tpos else None,
                }
                grec["kills"].append(krec)
                if first_kill:
                    grec["first_bloods"].append(krec)
                if victim_id in current_round_op_holders:
                    current_round_op_deaths.add(victim_id)
                if "odin" in weapon.lower():
                    grec["odin_kills"].append(krec)
                if "operator" in weapon.lower():
                    grec["operator_kills"].append(krec)
                    current_round_op_kills[killer_id] += 1
                    if first_kill:
                        current_round_op_first_kills.add(killer_id)
                    if killer_id not in current_round_op_holders:
                        cached = player_roster_cache.get((current_game_id, killer_id), {})
                        current_round_op_holders[killer_id] = {
                            "player_id": killer_id,
                            "player_name": krec["killer_name"],
                            "team_id": killer_tid,
                            "team_name": krec["killer_team"],
                            "side": krec["killer_side"],
                            "agent": cached.get("agent") or "unknown",
                            "loadout_value": int(((astate.get("game") or {}).get("loadoutValue")) or 0),
                            "team_avg_loadout": current_round_teams.get(killer_tid, {}).get("avg_loadout", 0),
                        }

            elif etype == "player-used-ability":
                eid = e.get("id")
                actor = e.get("actor") or {}
                astate = actor.get("state") or {}
                pid = str(actor.get("id") or "")
                tid = str(astate.get("teamId") or "")
                ability_id = str(((e.get("target") or {}).get("id") or ((e.get("target") or {}).get("state") or {}).get("name") or "unknown"))
                sup = supplements_by_event.get(eid) if eid else None
                pose, pose_quality = _select_supplement_pose(sup) if sup else (None, "no_supplement")
                slot = (sup or {}).get("slot") or "UNKNOWN"
                archetype, base_range = _classify_ability(ability_id, slot)

                if pose and pose.get("position"):
                    cpos = {"x": round(float(pose["position"]["x"]), 1), "y": round(float(pose["position"]["y"]), 1)}
                    view = pose.get("view") or {"x": 0.0, "y": 0.0, "z": 0.0}
                    inferred = _infer_landing_2d(pose, archetype, base_range, grec.get("bounds"))
                else:
                    gpos = (astate.get("game") or {}).get("position")
                    cpos = {"x": round(float(gpos["x"]), 1), "y": round(float(gpos["y"]), 1)} if gpos else None
                    view = None
                    inferred = None

                cached = player_roster_cache.get((current_game_id, pid), {})
                grec["abilities"].append({
                    "round": current_round_num,
                    "elapsed_s": elapsed_s,
                    "phase": _round_phase(elapsed_s, current_round_plant_elapsed),
                    "player_id": pid,
                    "player_name": astate.get("name") or cached.get("name") or pid,
                    "team_id": tid or cached.get("team_id") or "",
                    "team_name": current_round_teams.get(tid, {}).get("name") or cached.get("team_name") or tid,
                    "side": astate.get("side") or current_round_teams.get(tid, {}).get("side") or "unknown",
                    "agent": cached.get("agent") or "unknown",
                    "ability": ability_id,
                    "slot": slot,
                    "archetype": archetype,
                    "pose_quality": pose_quality,
                    "cast_pos": cpos,
                    "view": {"x": round(float(view["x"]), 3), "y": round(float(view["y"]), 3), "z": round(float(view["z"]), 3)} if view else None,
                    "inferred_landing": inferred,
                })

            elif etype == "team-won-round":
                actor = e.get("actor") or {}
                winner_tid = str(actor.get("id") or "")
                astate = actor.get("state") or {}
                adelta = (actor.get("stateDelta") or {}).get("round") or {}
                winner_side = astate.get("side") or current_round_teams.get(winner_tid, {}).get("side") or "unknown"
                grec["rounds"].append({
                    "round": current_round_num,
                    "winner_team_id": winner_tid,
                    "winner_team": astate.get("name") or current_round_teams.get(winner_tid, {}).get("name") or winner_tid,
                    "winner_side": winner_side,
                    "win_type": adelta.get("winType") or adelta.get("winReason") or "unspecified",
                    "had_plant": current_round_plant_elapsed is not None,
                    "plant_elapsed_s": current_round_plant_elapsed,
                    "is_pistol": current_round_num in (1, 13),
                    "teams": list(current_round_teams.values()),
                })
                _finalize_op_round(grec, winner_tid)

    # Assemble clean summaries per valid (non-rolled-back) game.
    clean_games = []
    operator_players: dict[str, dict[str, Any]] = {}
    overall_team_stats: dict[str, dict[str, Any]] = {}
    ability_phase_counts: Counter[str] = Counter()

    for gid in game_order:
        if gid in rolled_back_games:
            continue
        g = games[gid]
        if not g["rounds"]:
            continue

        # Team round & side stats for this map
        map_team_stats: dict[str, dict[str, Any]] = {}
        for tid, tinfo in g["teams"].items():
            map_team_stats[tid] = {
                "team_id": tid,
                "name": tinfo["name"],
                "score": tinfo["score"],
                "won": tinfo["won"],
                "attack_rounds": 0,
                "attack_wins": 0,
                "defense_rounds": 0,
                "defense_wins": 0,
                "pistol_wins": 0,
                "first_bloods": 0,
                "first_blood_wins": 0,
                "plants": 0,
                "op_rounds": 0,
                "op_round_wins": 0,
            }
            if tid not in overall_team_stats:
                overall_team_stats[tid] = {
                    "team_id": tid,
                    "name": tinfo["name"],
                    "maps_won": 0,
                    "rounds_won": 0,
                    "rounds_played": 0,
                    "attack_rounds": 0,
                    "attack_wins": 0,
                    "defense_rounds": 0,
                    "defense_wins": 0,
                    "pistol_rounds": 0,
                    "pistol_wins": 0,
                    "first_bloods": 0,
                    "first_blood_wins": 0,
                    "op_rounds": 0,
                    "op_round_wins": 0,
                }
            if tinfo["won"]:
                overall_team_stats[tid]["maps_won"] += 1

        fb_by_round = {fb["round"]: fb for fb in g["first_bloods"]}
        op_rounds_by_team_round: set[tuple[str, int]] = set()
        for opr in g["operator_rounds"]:
            op_rounds_by_team_round.add((opr["team_id"], opr["round"]))
            pid = opr["player_id"]
            if pid not in operator_players:
                operator_players[pid] = {
                    "player_id": pid,
                    "player_name": opr["player_name"],
                    "team_id": opr["team_id"],
                    "team_name": opr["team_name"],
                    "agents": Counter(),
                    "maps": Counter(),
                    "op_rounds": 0,
                    "attack_op_rounds": 0,
                    "defense_op_rounds": 0,
                    "op_kills": 0,
                    "op_first_kills": 0,
                    "op_survived": 0,
                    "op_round_wins": 0,
                    "loadout_sum": 0,
                }
            op = operator_players[pid]
            op["agents"][opr["agent"]] += 1
            op["maps"][g["map"]] += 1
            op["op_rounds"] += 1
            if opr["side"] == "attacker":
                op["attack_op_rounds"] += 1
            elif opr["side"] == "defender":
                op["defense_op_rounds"] += 1
            op["op_kills"] += opr["op_kills"]
            op["op_first_kills"] += 1 if opr["op_first_kill"] else 0
            op["op_survived"] += 1 if opr["survived"] else 0
            op["op_round_wins"] += 1 if opr["round_won"] else 0
            op["loadout_sum"] += opr["loadout_value"]

        for r in g["rounds"]:
            rnum = r["round"]
            wtid = r["winner_team_id"]
            fb = fb_by_round.get(rnum)
            for rt in r["teams"]:
                tid = rt["team_id"]
                if tid not in map_team_stats:
                    continue
                ms = map_team_stats[tid]
                os_ = overall_team_stats[tid]
                os_["rounds_played"] += 1
                if tid == wtid:
                    os_["rounds_won"] += 1
                if rt["side"] == "attacker":
                    ms["attack_rounds"] += 1
                    os_["attack_rounds"] += 1
                    if tid == wtid:
                        ms["attack_wins"] += 1
                        os_["attack_wins"] += 1
                elif rt["side"] == "defender":
                    ms["defense_rounds"] += 1
                    os_["defense_rounds"] += 1
                    if tid == wtid:
                        ms["defense_wins"] += 1
                        os_["defense_wins"] += 1
                if r["is_pistol"]:
                    os_["pistol_rounds"] += 1
                    if tid == wtid:
                        ms["pistol_wins"] += 1
                        os_["pistol_wins"] += 1
                if fb and fb["killer_team_id"] == tid:
                    ms["first_bloods"] += 1
                    os_["first_bloods"] += 1
                    if tid == wtid:
                        ms["first_blood_wins"] += 1
                        os_["first_blood_wins"] += 1
                if (tid, rnum) in op_rounds_by_team_round:
                    ms["op_rounds"] += 1
                    os_["op_rounds"] += 1
                    if tid == wtid:
                        ms["op_round_wins"] += 1
                        os_["op_round_wins"] += 1

        for pl in g["plants"]:
            if pl["team_id"] in map_team_stats:
                map_team_stats[pl["team_id"]]["plants"] += 1

        for ab in g["abilities"]:
            ability_phase_counts[ab["phase"]] += 1

        # Top recurring ability setups per map (clustered on 8m grid cells)
        setup_clusters: dict[tuple[str, str, str, int, int], list[dict[str, Any]]] = defaultdict(list)
        for ab in g["abilities"]:
            if not ab.get("cast_pos") or ab["phase"] == "buy_phase":
                continue
            gx = int(round(ab["cast_pos"]["x"] / 800.0))
            gy = int(round(ab["cast_pos"]["y"] / 800.0))
            setup_clusters[(ab["team_name"], ab["side"], ab["ability"], gx, gy)].append(ab)

        # Build team side round counts for hard-number setup ratios (e.g. "8/12 rounds, 66.7%")
        team_side_rounds: dict[tuple[str, str], int] = {}
        for ms in map_team_stats.values():
            team_side_rounds[(ms["name"], "attacker")] = ms["attack_rounds"]
            team_side_rounds[(ms["name"], "defender")] = ms["defense_rounds"]

        top_setups = []
        for (tname, side, ab_name, _gx, _gy), items in sorted(
            setup_clusters.items(),
            key=lambda kv: (0 if kv[1][0]["archetype"] == "placeable" else 1, -len(kv[1])),
        )[:14]:
            if len(items) < 2:
                continue
            avg_x = round(sum(i["cast_pos"]["x"] for i in items) / len(items), 1)
            avg_y = round(sum(i["cast_pos"]["y"] for i in items) / len(items), 1)
            timings = [i["elapsed_s"] for i in items if i.get("elapsed_s") is not None]
            avg_t = round(sum(timings) / len(timings), 1) if timings else None
            players = Counter(i["player_name"] for i in items).most_common(1)[0][0]
            unique_rounds = len({i["round"] for i in items})
            denom = team_side_rounds.get((tname, side), len(g["rounds"])) or len(g["rounds"]) or 1
            freq_pct = round(100.0 * unique_rounds / denom, 1)
            top_setups.append({
                "team": tname,
                "side": side,
                "player": players,
                "ability": ab_name,
                "archetype": items[0]["archetype"],
                "uses": len(items),
                "unique_rounds": unique_rounds,
                "side_rounds": denom,
                "frequency_pct": freq_pct,
                "avg_elapsed_s": avg_t,
                "cast_center": {"x": avg_x, "y": avg_y},
            })

        clean_games.append({
            "game_id": gid,
            "map": g["map"],
            "bounds": g["bounds"],
            "teams": list(map_team_stats.values()),
            "round_count": len(g["rounds"]),
            "rounds": g["rounds"],
            "plants": g["plants"],
            "first_bloods": g["first_bloods"],
            "operator_kills": g["operator_kills"],
            "operator_rounds": g["operator_rounds"],
            "odin_kills": g["odin_kills"],
            "abilities": g["abilities"],
            "top_utility_setups": top_setups,
            "ability_count": len(g["abilities"]),
            "kill_count": len(g["kills"]),
        })

    # Compute Operator engagement timing splits (0-20s aggressive vs 20-40s mid vs 40s+ late)
    op_timing_by_player: dict[str, Counter[str]] = defaultdict(Counter)
    total_odin_kills = 0
    for cg in clean_games:
        total_odin_kills += len(cg.get("odin_kills", []))
        for ok in cg.get("operator_kills", []):
            pid = ok.get("killer_id") or ""
            el = ok.get("elapsed_s")
            if el is None:
                continue
            if el <= 20.0:
                op_timing_by_player[pid]["0_20s"] += 1
            elif el <= 40.0:
                op_timing_by_player[pid]["20_40s"] += 1
            else:
                op_timing_by_player[pid]["40s_plus"] += 1

    # Format operator profiler table
    operator_profile = []
    for op in sorted(operator_players.values(), key=lambda x: (-x["op_rounds"], -x["op_kills"])):
        r = op["op_rounds"]
        tc = op_timing_by_player.get(op["player_id"], Counter())
        tk = sum(tc.values())
        early_pct = round(100.0 * tc["0_20s"] / tk, 1) if tk else 0.0
        mid_pct = round(100.0 * tc["20_40s"] / tk, 1) if tk else 0.0
        posture = "Aggressive Early (0-20s)" if (tk and early_pct >= 50.0) else ("Mid/Late Anchor" if tk else "Economic Deterrent")
        operator_profile.append({
            "player_id": op["player_id"],
            "player_name": op["player_name"],
            "team_name": op["team_name"],
            "primary_agent": op["agents"].most_common(1)[0][0] if op["agents"] else "unknown",
            "maps": dict(op["maps"]),
            "op_rounds": r,
            "attack_op_rounds": op["attack_op_rounds"],
            "defense_op_rounds": op["defense_op_rounds"],
            "op_kills": op["op_kills"],
            "kills_per_op_round": round(op["op_kills"] / r, 2) if r else 0.0,
            "op_first_kills": op["op_first_kills"],
            "op_survival_rate": round(100.0 * op["op_survived"] / r, 1) if r else 0.0,
            "op_round_win_rate": round(100.0 * op["op_round_wins"] / r, 1) if r else 0.0,
            "avg_loadout": round(op["loadout_sum"] / r) if r else 0,
            "timing_0_20s_pct": early_pct,
            "timing_20_40s_pct": mid_pct,
            "posture": posture,
        })

    # Generate actionable Anti-Strat Solutions (vs opponent) & Self-Scouting (Cloud9 predictability)
    anti_strats: list[dict[str, Any]] = []
    self_scouting: list[dict[str, Any]] = []
    for cg in clean_games:
        for st in cg["top_utility_setups"]:
            is_c9 = "cloud9" in st["team"].lower()
            cue = (
                f"Pre-clear ({st['cast_center']['x']}, {st['cast_center']['y']}) before {st['avg_elapsed_s'] or 10}s with drone/shock-dart or fake default."
                if st["archetype"] in ("placeable", "throwable", "recon")
                else f"Expect {st['ability']} around {st['avg_elapsed_s'] or 10}s; delay hit or counter-flash."
            )
            item = {
                "map": cg["map"],
                "team": st["team"],
                "side": st["side"],
                "player": st["player"],
                "ability": st["ability"],
                "archetype": st["archetype"],
                "evidence": f"{st['unique_rounds']}/{st['side_rounds']} {st['side']} rounds ({st['frequency_pct']}%), {st['uses']} casts @ {st['avg_elapsed_s']}s",
                "recommendation": cue if not is_c9 else f"High predictability ({st['frequency_pct']}% of {st['side']} rounds): vary timing or mirror setup on opposite lane.",
            }
            if is_c9:
                self_scouting.append(item)
            else:
                anti_strats.append(item)

    team_summaries = []
    for ts in overall_team_stats.values():
        rp = ts["rounds_played"]
        fb = ts["first_bloods"]
        opr = ts["op_rounds"]
        team_summaries.append({
            **ts,
            "round_win_rate": round(100.0 * ts["rounds_won"] / rp, 1) if rp else 0.0,
            "attack_win_rate": round(100.0 * ts["attack_wins"] / ts["attack_rounds"], 1) if ts["attack_rounds"] else 0.0,
            "defense_win_rate": round(100.0 * ts["defense_wins"] / ts["defense_rounds"], 1) if ts["defense_rounds"] else 0.0,
            "fb_conversion_rate": round(100.0 * ts["first_blood_wins"] / fb, 1) if fb else 0.0,
            "op_round_win_rate": round(100.0 * ts["op_round_wins"] / opr, 1) if opr else 0.0,
        })

    return {
        "series": meta,
        "data_quality": {
            "sessions_seen": sessions_seen,
            "rolled_back_games": sorted(rolled_back_games),
            "feed_valid_flag": final_series_valid,
            "has_ability_supplement": bool(sup_path and sup_path.exists()),
            "median_sample_interval_ms": round(median_interval_ms, 1),
            "low_rate_1hz_series": low_rate_1hz,
            "supplement_quality_counts": dict(supplement_quality_counts),
        },
        "team_summaries": team_summaries,
        "operator_profile": operator_profile,
        "odin_kills_total": total_odin_kills,
        "anti_strats": anti_strats[:10],
        "self_scouting": self_scouting[:10],
        "ability_phase_counts": dict(ability_phase_counts),
        "games": clean_games,
    }


def build_coach_brief(analysis: dict[str, Any]) -> str:
    """Render an actionable Markdown scouting brief for coaches from a series analysis."""
    s = analysis["series"]
    dq = analysis["data_quality"]
    lines = [
        f"# C9 SkySight Tactical Brief — {s['teams']}",
        "",
        f"- **Series ID**: `{s['series_id']}` | **Event**: {s['event']} ({s['stage']}) | **Date**: {s['scheduled_start']}",
        f"- **Maps played**: {', '.join(g['map'].title() for g in analysis['games'])}",
        f"- **Data quality**: supplement={'yes' if dq['has_ability_supplement'] else 'no'}, "
        f"sampling={dq['median_sample_interval_ms']} ms "
        f"({'1 Hz low-rate' if dq['low_rate_1hz_series'] else '5 Hz high-rate'}), "
        f"rolled-back maps={len(dq['rolled_back_games'])}",
        "",
        "## 1. Team Tactical Profile",
        "",
        "| Team | Maps Won | Rounds | Attack WR | Defense WR | Pistols | First Blood Conv. | Op Rounds (WR) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for ts in analysis["team_summaries"]:
        lines.append(
            f"| {ts['name']} | {ts['maps_won']} | {ts['rounds_won']}/{ts['rounds_played']} ({ts['round_win_rate']}%) | "
            f"{ts['attack_wins']}/{ts['attack_rounds']} ({ts['attack_win_rate']}%) | "
            f"{ts['defense_wins']}/{ts['defense_rounds']} ({ts['defense_win_rate']}%) | "
            f"{ts['pistol_wins']}/{ts['pistol_rounds']} | "
            f"{ts['first_blood_wins']}/{ts['first_bloods']} ({ts['fb_conversion_rate']}%) | "
            f"{ts['op_rounds']} ({ts['op_round_win_rate']}%) |"
        )

    lines.extend(["", "## 2. Operator Profiler", ""])
    if analysis["operator_profile"]:
        lines.extend([
            "| Player | Team | Agent | Op Rounds (ATK/DEF) | Op Kills (K/R) | Op First Kills | Survival | Op Round WR | Avg Loadout |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ])
        for op in analysis["operator_profile"]:
            lines.append(
                f"| {op['player_name']} | {op['team_name']} | {op['primary_agent']} | "
                f"{op['op_rounds']} ({op['attack_op_rounds']}/{op['defense_op_rounds']}) | "
                f"{op['op_kills']} ({op['kills_per_op_round']}) | {op['op_first_kills']} | "
                f"{op['op_survival_rate']}% | {op['op_round_win_rate']}% | {op['avg_loadout']} |"
            )
    else:
        lines.append("No Operator rounds recorded in this series.")

    lines.extend(["", "## 3. Recurring Utility Setups by Map", ""])
    for g in analysis["games"]:
        lines.append(f"### {g['map'].title()} ({g['round_count']} rounds, {g['ability_count']} casts, {len(g['operator_kills'])} Op kills)")
        setups = g.get("top_utility_setups", [])[:6]
        if setups:
            for st in setups:
                tstr = f"{st['avg_elapsed_s']}s" if st["avg_elapsed_s"] is not None else "n/a"
                lines.append(
                    f"- **{st['team']} ({st['side']}) — {st['player']} `{st['ability']}`** ({st['archetype']}): "
                    f"{st['unique_rounds']}/{st['side_rounds']} rounds ({st['frequency_pct']}%), {st['uses']} casts around "
                    f"({st['cast_center']['x']}, {st['cast_center']['y']}), avg timing {tstr}"
                )
        else:
            lines.append("- No repeated 8m-clustered utility setup detected.")
        lines.append("")

    if analysis.get("anti_strats"):
        lines.extend(["## 4. Cloud9 Anti-Strat Solutions (Data-Backed)", ""])
        for a in analysis["anti_strats"][:5]:
            lines.append(f"- **{a['map'].title()} vs {a['team']} ({a['player']} `{a['ability']}`)**: {a['evidence']} -> {a['recommendation']}")
        lines.append("")

    if analysis.get("self_scouting"):
        lines.extend(["## 5. Cloud9 Self-Scouting Predictability Alerts", ""])
        for s_item in analysis["self_scouting"][:5]:
            lines.append(f"- **{s_item['map'].title()} ({s_item['player']} `{s_item['ability']}`)**: {s_item['evidence']} -> {s_item['recommendation']}")
        lines.append("")

    lines.append("*Note: Utility landing rays are inferred from 3D cast position, unit view vector, and caster velocity because GRID does not record impact locations.*")
    return "\n".join(lines)
