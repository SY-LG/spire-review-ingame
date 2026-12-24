"""Synthetic in-memory unit tests for tools/verify_combat_runs.py (no game or model required)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import verify_combat_runs as vcr


class VerifyCombatRunsTests(unittest.TestCase):
    def test_cli_rejects_no_l3_with_diff_or_full(self):
        for flag in ("--diff", "--full"):
            with self.assertRaises(SystemExit) as cm:
                vcr.main(["--no-l3", flag])
            self.assertEqual(cm.exception.code, 2)

    def test_validate_takeover_result_rejects_empty_and_accepts_valid_loss(self):
        self.assertIsNotNone(vcr._validate_takeover_result({"ok": True}))
        self.assertIsNotNone(
            vcr._validate_takeover_result({"ok": True, "combatWon": True, "combatFinished": True, "finalSnapshot": None, "turns": []})
        )
        # Valid defeat combat must still pass validation
        valid_loss = {
            "ok": True,
            "combatWon": False,
            "combatFinished": True,
            "finalSnapshot": {"hp": 0},
            "turns": [{"turn": 1, "actions": []}],
            "modelSteps": 3,
        }
        self.assertIsNone(vcr._validate_takeover_result(valid_loss))

    def test_validate_diff_result_checks_turn_set_and_counts(self):
        baseline = {"turnStartSnapshots": {"1": {"hp": 50}, "2": {"hp": 45}}}
        # Empty turns rejected
        self.assertIsNotNone(vcr._validate_diff_result({"ok": True, "turns": [], "totalTurns": 0, "diffTurns": 0}, baseline))
        # Missing turn 2 rejected
        self.assertIsNotNone(
            vcr._validate_diff_result(
                {"ok": True, "turns": [{"turn": 1, "ok": True, "isDiff": False}], "totalTurns": 1, "diffTurns": 0},
                baseline,
            )
        )
        # Duplicate turn rejected
        self.assertIsNotNone(
            vcr._validate_diff_result(
                {
                    "ok": True,
                    "turns": [{"turn": 1, "ok": True, "isDiff": False}, {"turn": 1, "ok": True, "isDiff": False}],
                    "totalTurns": 2,
                    "diffTurns": 0,
                },
                baseline,
            )
        )
        # Mismatched diffTurns rejected
        self.assertIsNotNone(
            vcr._validate_diff_result(
                {
                    "ok": True,
                    "turns": [{"turn": 1, "ok": True, "isDiff": True}, {"turn": 2, "ok": True, "isDiff": False}],
                    "totalTurns": 2,
                    "diffTurns": 0,
                },
                baseline,
            )
        )
        # Exact match accepted
        self.assertIsNone(
            vcr._validate_diff_result(
                {
                    "ok": True,
                    "turns": [{"turn": 1, "ok": True, "isDiff": True}, {"turn": 2, "ok": True, "isDiff": False}],
                    "totalTurns": 2,
                    "diffTurns": 1,
                },
                baseline,
            )
        )

    def test_zero_combats_returns_no_data_and_writes_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            run_file = tmp_path / "empty.run"
            run_file.write_text(
                json.dumps({"seed": "SEED1", "start_time": 100, "players": [{"character": "CHARACTER.DEFECT"}]}),
                encoding="utf-8",
            )
            out_file = tmp_path / "report.json"
            fake_mod = tmp_path / "SpireReviewInGame"
            with (
                mock.patch.object(vcr, "_resolve_mod_dir", return_value=fake_mod),
                mock.patch.object(vcr.bridge, "_resolve_combat_engine", return_value=(Path("dotnet"), Path("host.dll"), Path("game"), Path("vocab"))),
                mock.patch.object(vcr.bridge, "_load_game_names", return_value={}),
                mock.patch.object(vcr.recording_source, "select", return_value=mock.Mock(engine="0.15.0")),
                mock.patch.object(vcr.bridge, "_load_combat_recording",
                                  return_value=({}, mock.Mock(attempts={}), None, {})),
            ):
                rc = vcr.main(["--run", str(run_file), "--out", str(out_file)])
            self.assertEqual(rc, 2)
            self.assertTrue(out_file.is_file())
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(data["ok"])
            self.assertEqual(data["status"], "NO_DATA")
            self.assertEqual(data["totals"]["combats"], 0)
            self.assertEqual(data["totals"]["skipped_runs"], 1)

    def test_ensure_advisor_server_on_path_adds_server_dir_in_baseline_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_advisor = tmp_path / "SpireAdvisor"
            fake_server = fake_advisor / "server"
            fake_server.mkdir(parents=True)
            fake_mod = tmp_path / "SpireReviewInGame"
            fake_mod.mkdir(parents=True)
            orig_path = list(sys.path)
            try:
                sys.path[:] = [p for p in orig_path if p != str(fake_server)]
                with mock.patch.object(vcr.review, "search_game", return_value=fake_advisor):
                    added = vcr._ensure_advisor_server_on_path(fake_mod)
                self.assertEqual(added, fake_server)
                self.assertIn(str(fake_server), sys.path)
            finally:
                sys.path[:] = orig_path


if __name__ == "__main__":
    unittest.main()
