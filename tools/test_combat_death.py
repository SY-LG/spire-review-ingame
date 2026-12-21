"""Combat death needs both a finished run and the end of its last attempt."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_actions
import combat_steps
import review
import saved_reports


class CombatDeathTests(unittest.TestCase):
    def setUp(self):
        self.files = TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        self.root = Path(self.files.name)
        self.room = dict(rooms=[dict(model_id="ENCOUNTER.TEST")], player_stats=[dict(current_hp=0)])
        self.run = dict(seed="SEED", start_time=100, win=False, was_abandoned=False, players=[{}],
                        map_point_history=[[self.room]], killed_by_encounter="ENCOUNTER.TEST")
        common = dict(schema=2, attempt="final", floor=1, act=0, seed="SEED", start=100,
                      session="live", serial=2, round=1)
        self.begin = dict(common, type="combat_begin", session="old", serial=15, hp=8)
        self.play = dict(common, type="action", seq=1, serial=1, verb="play_card")
        self.finish = dict(common, type="action", seq=2, verb="end_turn")
        self.end = dict(common, type="combat_end", hp=0, won=False)
        self.records = [self.begin, self.play, self.finish, self.end]
        first = dict(id="live:1", session="live", serial=1, step=1, act=1, floor=1, round=1, won=0,
                     kind="COMBAT", combat=True, chosen="play", decision_verb="PLAY_CARD",
                     model="model", hp=8, pwin=.62, automatic=False)
        self.rows = [first, dict(first, id="live:2", serial=2, step=2, hp=3, pwin=.013,
                                 automatic=True, chosen="", decision_verb="END_TURN")]

    def report(self, *, preview=False):
        log = self.root / "combat-actions.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in self.records), encoding="utf-8")
        ledger = combat_actions.load(log, self.run)
        errors = []
        if preview:
            decisions = combat_steps.preview(ledger, self.rows, None)
        else:
            decisions = combat_steps.complete(self.run, self.rows, errors, None, None, [], "", print, ledger=ledger)
        with patch.object(combat_steps, "load_ledger", side_effect=AssertionError("reread on publish")):
            return review.assemble_report(self.run, self.root / "test.run", review.historic_floors(self.run),
                                          [], decisions, errors, combat_log=ledger)

    def assert_unknown(self, report):
        point = report["points"][-1]
        self.assertNotIn("死亡", point["stage"])
        self.assertIsNone(point["pwin"])
        self.assertIsNone(point["battle"]["actual_win"])
        self.assertIsNone(point["battle"]["actual"])
        self.assertNotIn("action_after_pwin", report["decisions"][-1])

    def test_confirmed_death_in_preview_final_and_saved_report(self):
        self.records.insert(0, dict(self.begin, attempt="discarded"))
        for preview in (True, False):
            result = self.report(preview=preview)
            path = self.root / "report.json"
            saved_reports.save(path, result)
            report = saved_reports.load(path)
            before, last = report["decisions"]
            start, point = report["points"]
            self.assertEqual((before["action_after_hp"], before["action_after_pwin"]), (3, .013))
            self.assertEqual((last["hp"], last["pwin"], last["combat_seq"]), (3, .013, 2))
            self.assertEqual((last["action_after_hp"], last["action_after_pwin"]), (0, 0.0))
            self.assertEqual((start["pwin"], point["review_before"], point["pwin"]), (.62, .62, 0.0))
            self.assertEqual((point["hp"], point["reloaded"]), (0, True))
            self.assertIn("死亡", point["review_label"])
            self.assertEqual(report["battles"], [point["battle"]])
            self.assertEqual((point["battle"]["actual"], point["battle"]["actual_win"]), (0, 0.0))
            self.assertEqual(report["combat_actions"], 2)
        self.assertNotIn("action_after_pwin", self.rows[-1])

    def test_run_must_confirm_combat_death(self):
        for changes in (dict(win=True), dict(win=None), dict(was_abandoned=True), dict(was_abandoned=None),
                        dict(killed_by_encounter="NONE.NONE"), dict(killed_by_encounter="ENCOUNTER.OTHER"),
                        dict(players=[{}, {}]), dict(map_point_history=[[self.room, self.room]])):
            with self.subTest(changes=changes), patch.dict(self.run, changes):
                self.assert_unknown(self.report())
        for hp in (1, -1, None, False):
            with self.subTest(hp=hp), patch.dict(self.room["player_stats"][0], current_hp=hp):
                self.assert_unknown(self.report())

    def test_incomplete_or_inconsistent_end_never_implies_death(self):
        for changes in (dict(won=True), dict(won=None), dict(hp=None), dict(hp=1), dict(hp=-1),
                        dict(hp=False), dict(start=0), dict(seed="other"), dict(attempt="other"),
                        dict(floor=2), dict(act=1)):
            with self.subTest(changes=changes), patch.dict(self.end, changes):
                self.assert_unknown(self.report())
        self.records.pop()
        self.rows[-1]["pwin"] = 0.0
        self.assert_unknown(self.report())

    def test_death_before_retry_is_not_the_final_outcome(self):
        self.records.extend(dict(r, attempt="new") for r in (self.begin, self.play, self.finish))
        self.assert_unknown(self.report())

    def test_observed_defeat_overrides_model_on_zero_hp_boundary(self):
        self.end["serial"] = 3
        self.rows.append(dict(self.rows[0], id="live:3", serial=3, step=3, combat=False, kind="EVENT",
                              hp=0, chosen="", pwin=.2))
        report = self.report()
        self.assertEqual(report["decisions"][1]["action_after_pwin"], 0.0)
        self.assertEqual(report["decisions"][2]["pwin"], .2)
        self.assertEqual(report["battles"][0]["actual_win"], 0.0)
        self.assertIn("死亡", report["points"][-1]["stage"])

    def test_lethal_play_is_not_restricted_to_end_turn(self):
        self.finish["verb"] = "play_card"
        self.rows[-1].update(chosen="play", decision_verb="PLAY_CARD", automatic=False)
        report = self.report()
        self.assertEqual(report["decisions"][-1]["action_after_pwin"], 0.0)
        self.assertEqual(report["battles"][-1]["actual_win"], 0.0)

    def test_unverified_last_input_cannot_receive_a_delta(self):
        self.rows.pop()
        result = self.report()
        first, missing = result["decisions"]
        self.assertIsNone(first.get("action_after_pwin"))
        self.assertEqual(missing["observation"], "action_only")
        self.assertIsNone(missing.get("action_after_pwin"))
        self.assertEqual(result["points"][-1]["review_before"], .62)
        self.assertEqual(result["points"][-1]["pwin"], 0.0)
        self.assertEqual(result["battles"][-1]["actual"], 0)

    def test_unmatched_end_cannot_attribute_death_to_the_last_recorded_input(self):
        for changes in (dict(session="other"), dict(serial=3)):
            with self.subTest(changes=changes), patch.dict(self.end, changes):
                result = self.report()
                self.assertNotIn("action_after_pwin", result["decisions"][-1])

    def test_victory_keeps_the_actual_post_combat_estimate(self):
        self.run.update(win=True, killed_by_encounter="NONE.NONE")
        self.room["player_stats"][0]["current_hp"] = 2
        self.end.update(won=True, hp=2)
        self.rows.append(dict(self.rows[0], id="live:3", serial=3, step=3, combat=False, kind="REWARD",
                              hp=2, won=1, chosen="", pwin=.91))
        report = self.report()
        self.assertEqual(report["decisions"][1]["action_after_pwin"], .91)
        self.assertEqual(report["battles"][0]["actual_win"], .91)
        self.assertNotIn("死亡", report["points"][-1]["stage"])

    def test_ledger_only_no_fake_decisions_or_model(self):
        self.records = [self.begin, self.end]
        self.rows = []
        result = self.report()
        self.assertEqual(result["decisions"], [])
        self.assertFalse(saved_reports.has_model_estimates(result))
        self.assertEqual(result["points"][0]["battle"]["actual_win"], 0.0)
        self.assertIn("死亡", result["points"][0]["review_label"])

    def test_death_before_first_action_does_not_change_the_previous_choice(self):
        self.records = [self.begin, self.end]
        self.rows = [dict(self.rows[0], kind="EVENT", combat=False, chosen="")]
        result = self.report()
        earlier, fight = result["points"]
        self.assertEqual(earlier["pwin"], .62)
        self.assertNotIn("action_after_pwin", result["decisions"][0])
        self.assertEqual(fight["pwin"], 0.0)
        self.assertEqual(result["battles"], [fight["battle"]])


if __name__ == "__main__":
    unittest.main()
