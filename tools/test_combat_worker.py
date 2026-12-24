"""Exercise the real result cache and baseline gate with a small deterministic host."""
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import bridge
import combat_diff
import combat_worker
import recording_source
import review
from progressive import AnalysisCancelled


class CombatWorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = SimpleNamespace(run=root / "test.run", cancel=root / "cancel", desktop_replay=True)
        self.args.run.write_text("{}")
        self.save = root / "test.save"
        self.save.write_text("{}")
        self.attempt = dict(attempt="main", won=True, end=dict(hp=25),
                            actions=[dict(round=1, seq=1, verb="end_turn")])
        self.host = Mock()
        self.host.run_baseline.return_value = (dict(
            ok=True, combatStarted=True, combatFinished=True, combatWon=True, stepsConsumed=1,
            stepsRecorded=1, finalSnapshot=dict(hp=25), turnStartSnapshots={"1": {"hp": 30}},
            stepFrames=[], frameDigests=[]), 50.0)
        self.host.run_takeover.return_value = (dict(
            ok=True, combatFinished=True, combatWon=True, finalSnapshot=dict(hp=25),
            turns=[dict(turn=1, actions=[])], modelSteps=1), 20.0)
        self.recording = Mock(return_value=({}, None, None, {}))
        self.load = Mock(return_value=({}, self.attempt, self.save))
        self.engine = Mock()
        self.ckpt = Mock(return_value=(root / "weights.pt", "silent", "abcd"))
        self.estimate = self.enterContext(patch.object(bridge.post_combat, "compare",
            return_value=dict(attempt="main", victory=False, player=.6, ai=.7)))
        self.enterContext(patch.multiple(review, OUTPUT=root, ADVISOR=root))
        self.enterContext(patch.multiple(bridge,
            _load_combat_recording=self.recording, _load_combat_context=self.load,
            _resolve_combat_engine=lambda _: ("dotnet", "host", "game", "vocab"),
            _resolve_model_ckpt=self.ckpt, _load_advisor_engine=self.engine,
            _create_combat_client=Mock(return_value=self.host), _load_game_names=lambda: {}))
        self.session = bridge.CombatSession(self.args)
        self.addCleanup(self.session.close)

    def ask(self, floor=2, start=1):
        return combat_worker.execute(self.session, dict(floor=floor, start=start), lambda _: None)

    def test_one_engine_and_verified_baseline_but_separate_simulations(self):
        for first in (0, 1):
            floor = 2 + first
            self.assertEqual(self.ask(floor, first)["baselineMs"], 50)
            self.assertEqual(self.ask(floor, 1 - first)["baselineMs"], 0)
        self.assertEqual(self.host.run_baseline.call_count, 2)
        self.assertEqual(self.host.run_takeover.call_count, 4)
        self.assertEqual(self.estimate.call_count, 2)
        self.assertEqual([q.kwargs["max_turns"] for q in self.host.run_takeover.call_args_list], [1, 0, 0, 1])
        self.engine.assert_called_once()
        bridge._create_combat_client.assert_called_once()
        self.session.close()
        self.host.close.assert_called_once()
        self.assertEqual(self.session.baseline_bytes, 0)

    def test_middle_turn_inherits_history_even_after_full_takeover(self):
        self.ask()
        with patch.object(bridge.combat_replay, "build_turn_contexts", return_value={2: {"prev_action": 7}}):
            partial = self.ask(start=2)
            self.assertEqual(partial["fromTurn"], 2)
            self.assertNotIn("postCombat", partial)
        self.assertEqual(self.host.run_takeover.call_args.kwargs["initial_context"], {"prev_action": 7})
        self.host.run_baseline.assert_called_once()
        self.assertTrue(self.ask(start=2)["fromCache"])

    def test_terminal_state_and_old_summed_weight_cache_isolation(self):
        current = self.ask(start=0)
        self.assertTrue(current["turns"][0]["modelEnded"])
        self.assertTrue(current["turns"][0]["modelWon"])
        self.assertEqual(current["turns"][0]["modelHpAfter"], 25)
        whole = self.ask(start=1)
        self.assertTrue(whole["modelEnded"])
        self.assertTrue(whole["modelWon"])
        self.assertEqual(whole["modelFinalHp"], 25)
        _, _, common, _ = self.session._fight(self.recording(), 2)
        old = dict(self.session._identity(common, 1), schema=8)
        self.assertNotEqual(old, self.session._identity(common, 1))
        path = combat_diff.save_cached(old, dict(whole, modelFinalHp=1))
        saved = path.read_bytes()
        self.assertEqual(self.ask(start=1)["modelFinalHp"], 25)
        self.assertEqual(path.read_bytes(), saved)

    def test_bad_recheck_drops_baseline_and_never_saves_result(self):
        self.ask()
        self.attempt["end"]["hp"] = 24
        with self.assertRaisesRegex(bridge.BaselineError, "HP mismatch"):
            self.ask(start=0)
        self.assertEqual(self.session.baseline_bytes, 0)
        self.host.run_takeover.assert_called_once()
        self.assertEqual(self.session.cached_fights([2]), [])
        self.attempt["end"]["hp"] = 25
        self.assertEqual(len(self.session.cached_fights([2])), 1)
        self.assertFalse(self.ask(start=0)["fromCache"])
        self.assertEqual(self.host.run_baseline.call_count, 2)

    def test_only_whole_fights_get_ratings_and_failed_values_can_be_retried(self):
        self.assertNotIn("postCombat", self.session.analyze(2, 1, lambda _: None, limit=1))
        self.estimate.assert_not_called()
        self.estimate.side_effect = ValueError("missing reward")
        replay = self.ask()
        self.assertTrue(replay["ok"])
        self.assertEqual(replay["postCombat"], {"error": "missing reward"})
        self.assertEqual(self.session.cached_fights([2]), [])
        self.estimate.side_effect = None
        self.assertFalse(self.ask()["fromCache"])
        self.assertTrue(self.ask()["fromCache"])
        self.assertEqual(self.estimate.call_count, 2)

    def test_model_save_and_action_changes_force_new_calculations(self):
        self.ask()
        self.assertTrue(self.ask()["fromCache"])
        self.ckpt.return_value = (self.save, "other", "new-model")
        self.assertFalse(self.ask()["fromCache"])
        self.assertEqual(self.engine.call_count, 2)
        self.save.write_text('{"revision": 2}')
        self.assertFalse(self.ask()["fromCache"])
        self.attempt["actions"][0]["serial"] = 4
        self.assertFalse(self.ask()["fromCache"])
        self.assertEqual(self.host.run_baseline.call_count, 4)
        self.assertEqual(self.host.run_takeover.call_count, 4)

    def test_cache_batch_no_inference_even_with_corrupt_missing_or_incomplete_entries(self):
        self.ask()
        self.ask(start=0)
        self.ask(floor=3)
        self.ask(floor=4)
        self.session.close()
        self.engine.reset_mock()
        self.recording.reset_mock()
        for f in review.OUTPUT.rglob("*.json"):
            data = json.loads(f.read_bytes())
            if data["identity"]["floor"] == 3:
                f.write_text("broken")
            if data["identity"]["floor"] == 4:
                data["result"]["ok"] = False
                f.write_text(json.dumps(data))
        hits = combat_worker.execute(self.session, {"floors": [2, 2, 3, 4, 7]}, None)["hits"]
        self.assertEqual([(v["floor"], v["mode"]) for v in hits], [(2, "takeover"), (2, "diff")])
        self.assertTrue(all(v["fromCache"] for v in hits))
        self.engine.assert_not_called()
        self.recording.assert_called_once()

    def test_eviction_never_weakens_verification(self):
        self.ask()
        self.session.BASELINE_LIMIT = self.session.baseline_bytes
        self.ask(floor=3)
        self.assertEqual(len(self.session.baselines), 1)
        self.assertEqual(self.ask(start=0)["baselineMs"], 50)

    def test_cancellation_does_not_publish_completed_cache(self):
        def interrupt(*args, **kwargs):
            self.args.cancel.touch()
            return self.host.run_takeover.return_value
        self.host.run_takeover.side_effect = interrupt
        with self.assertRaises(AnalysisCancelled):
            self.ask()
        self.assertFalse(list(review.OUTPUT.rglob("*.json")))
        self.args.cancel.unlink()
        self.host.run_takeover.side_effect = None
        self.assertTrue(self.ask()["ok"])

    def test_worker_rejects_legacy_before_start(self):
        with patch.object(recording_source, "select", return_value=recording_source.Source(recording_source.LEGACY)):
            with self.assertRaisesRegex(RuntimeError, "0.15"):
                combat_worker.serve(self.args)
        self.engine.assert_not_called()

    def test_worker_recovers_after_failure_and_closes_on_eof(self):
        self.host.run_baseline.side_effect = [OSError("disconnected"), self.host.run_baseline.return_value]
        commands = io.StringIO('{"floor": 2, "start": 1}\n' * 2)
        output = io.StringIO()
        with patch.object(recording_source, "select", return_value=recording_source.Source(recording_source.CURRENT)), \
                patch.object(sys, "stdin", commands), patch.object(sys, "stdout", output):
            combat_worker.serve(self.args)
        results = [json.loads(line[8:]) for line in output.getvalue().splitlines() if line.startswith("@result ")]
        self.assertEqual(results[0], {"error": "disconnected"})
        self.assertTrue(results[1]["ok"])
        self.assertEqual(self.host.close.call_count, 2)
        self.assertEqual(self.engine.call_count, 2)


if __name__ == "__main__":
    unittest.main()
