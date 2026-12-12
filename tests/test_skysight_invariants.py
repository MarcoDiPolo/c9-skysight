"""Synthetic unit tests for C9 SkySight without requiring proprietary GRID files."""

from __future__ import annotations

from pathlib import Path
import unittest

from skysight.__main__ import check_compliance
from skysight.engine import _select_supplement_pose, build_coach_brief


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestSkySightInvariants(unittest.TestCase):
    def test_license_compliance_clean(self) -> None:
        self.assertEqual(check_compliance(PROJECT_ROOT), [])

    def test_gap_exceeded_uses_nearest_frame(self) -> None:
        rec = {
            "quality": "gap_exceeded",
            "frame_before": {"offset_ms": -45, "position": {"x": 100.0, "y": 200.0, "z": 10.0}},
            "frame_after": {"offset_ms": 14500, "position": {"x": 9999.0, "y": 9999.0, "z": 10.0}},
            "interpolated": {"position": {"x": 5000.0, "y": 5000.0, "z": 10.0}},
        }
        pose, quality = _select_supplement_pose(rec)
        self.assertEqual(quality, "gap_exceeded_nearest_frame")
        self.assertEqual(pose["position"]["x"], 100.0)

    def test_synthetic_coach_brief_renders_without_grid_data(self) -> None:
        analysis = {
            "series": {
                "series_id": "SYN-TEST-01",
                "event": "Synthetic Cup",
                "stage": "Playoffs",
                "teams": "Nimbus Nine vs Valkyrie Five",
                "scheduled_start": "2026-12-01T18:00:00Z",
            },
            "data_quality": {
                "has_ability_supplement": True,
                "median_sample_interval_ms": 200.0,
                "low_rate_1hz_series": False,
                "rolled_back_games": [],
                "feed_valid_flag": True,
            },
            "team_summaries": [
                {
                    "name": "Nimbus Nine",
                    "maps_won": 1,
                    "rounds_won": 13,
                    "rounds_played": 20,
                    "round_win_rate": 65.0,
                    "attack_wins": 6,
                    "attack_rounds": 10,
                    "attack_win_rate": 60.0,
                    "defense_wins": 7,
                    "defense_rounds": 10,
                    "defense_win_rate": 70.0,
                    "pistol_wins": 2,
                    "pistol_rounds": 2,
                    "first_blood_wins": 9,
                    "first_bloods": 12,
                    "fb_conversion_rate": 75.0,
                    "op_rounds": 5,
                    "op_round_win_rate": 80.0,
                }
            ],
            "operator_profile": [
                {
                    "player_name": "Juno",
                    "team_name": "Nimbus Nine",
                    "primary_agent": "jett",
                    "op_rounds": 5,
                    "attack_op_rounds": 1,
                    "defense_op_rounds": 4,
                    "op_kills": 6,
                    "kills_per_op_round": 1.2,
                    "op_first_kills": 3,
                    "op_survival_rate": 80.0,
                    "op_round_win_rate": 80.0,
                    "avg_loadout": 6900,
                }
            ],
            "anti_strats": [],
            "self_scouting": [],
            "games": [],
        }
        brief = build_coach_brief(analysis)
        self.assertIn("Nimbus Nine", brief)
        self.assertIn("Juno", brief)
        self.assertIn("Operator Profiler", brief)


if __name__ == "__main__":
    unittest.main()
