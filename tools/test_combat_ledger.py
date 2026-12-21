"""Action-ledger ordering and verification independent of game binaries and model files."""
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_ledger
import combat_steps as cs
import review

if __package__:
    from .verify_combat_coverage import verify_coverage
else:
    from verify_combat_coverage import verify_coverage


def action(seq, serial, verb="use_potion"):
    data = {"potionId": "EXAMPLE", "slot": seq - 1} if verb == "use_potion" else {}
    return dict(seq=seq, floor=4, round=1, attempt="last", verb=verb, hp=19,
                session="live" if serial else "old", serial=serial, data=data)


def observed(serial, verb="PLAY_CARD", **changes):
    row = dict(id=f"live:{serial}", combat=True, session="live", serial=serial, won=2,
               kind="COMBAT", floor=4, act=1, round=1, chosen="实选", decision_verb=verb,
               automatic=False, hp=19, max_hp=70, pwin=.4, model="m", top=[], live_result=True)
    row.update(changes)
    return row


def attempt(actions):
    return dict(attempt="last", floor=4, act=0, actions=actions, won=False,
                begin=dict(session="old", serial=7, hp=19, maxHp=70),
                end=dict(session="live", serial=14, hp=0, won=False, relicEvidence=dict(digest="end")))


def selection(serial, count, pwin, verb="SELECT_CARD", **changes):
    return observed(serial, verb, kind="CARDSELECT", pwin=pwin, _selected_count=count,
                    _picker=(5, 0, 2, 107, 0, 7), **changes)


class TurnChoiceTests(unittest.TestCase):
    def report(self, rows, commits):
        actions = [action(i, n, "choice_result" if choice else "play_card")
                   for i, (n, choice) in enumerate(commits, 1)]
        merged = cs.preview({4: [attempt(actions)]}, rows, None)
        return review.assemble_report({}, Path("test.run"), [], [], merged, [])["decisions"]

    def test_single_pick_and_confirmation_keep_individual_values(self):
        rows = [observed(7), selection(8, 0, .9194066),
                selection(9, 1, .9194881, "CONFIRM_SELECTION", automatic=True, chosen=""),
                observed(10, pwin=.9185724)]
        play, pick, confirm, following = self.report(rows, [(7, False), (9, True), (10, False)])
        self.assertEqual(play["action_after_pwin"], pick["pwin"])
        self.assertEqual(pick["action_after_pwin"], confirm["pwin"])
        self.assertEqual(confirm["action_after_pwin"], following["pwin"])
        self.assertEqual(confirm["choice_before_pwin"], pick["pwin"])
        self.assertEqual(round((confirm["action_after_pwin"] - confirm["choice_before_pwin"]) * 100, 2), -.08)
        self.assertTrue(all("choice_before_pwin" not in r for r in (play, pick, following)))
        self.assertTrue(all("_picker" not in r and "_selected_count" not in r for r in (pick, confirm)))

    def test_edits_are_part_of_one_choice_and_adjacent_choices_stay_separate(self):
        rows = [selection(7, 0, .81, observation="temporary_pick"),
                selection(8, 1, .83, "DESELECT_CARD", observation="deselect"),
                selection(9, 0, .82), selection(10, 1, .84),
                selection(11, 2, .80, "CONFIRM_SELECTION"),
                selection(12, 0, .85), selection(13, 1, .86, "CONFIRM_SELECTION"),
                observed(14, pwin=.87)]
        result = self.report(rows, [(11, True), (13, True), (14, False)])
        self.assertEqual(len(result), len(rows))
        self.assertEqual([(r["choice_before_pwin"], r["action_after_pwin"]) for r in result
                          if "choice_before_pwin" in r], [(.81, .85), (.85, .87)])

    def test_direct_selection_and_skip_use_their_own_start(self):
        rows = [selection(8, 0, .6), selection(9, 0, .62, "SKIP"), observed(10)]
        pick, skip, _ = self.report(rows, [(8, True), (9, True), (10, False)])
        self.assertEqual(pick["choice_before_pwin"], .6)
        self.assertEqual(skip["choice_before_pwin"], .62)

    def test_missing_opening_or_inconsistent_picker_never_uses_confirmation_alone(self):
        for change in (None, dict(_selected_count=1), dict(_picker=(9,)), dict(round=2),
                       dict(model="other"), dict(pwin=None)):
            with self.subTest(change=change):
                rows = [] if change is None else [dict(selection(8, 0, .6), **change)]
                rows.extend([selection(9, 2, .5, "CONFIRM_SELECTION"), observed(10)])
                final = self.report(rows, [(9, True), (10, False)])[-2]
                self.assertIsNone(final["choice_before_pwin"])
                self.assertEqual(final["pwin"], .5)
                self.assertEqual(final["action_after_pwin"], .4)


class RelicHistoryTests(unittest.TestCase):
    def test_start_events_serial_boundaries_and_persistent_gold_source(self):
        entries = [dict(pos=i, id=key, spent=False) for i, key in enumerate(
            ("ANCHOR", "DEMON_TONGUE", "LAVA_LAMP", "DRAGON_FRUIT"))]
        a = attempt([])
        a["begin"]["relicStart"] = dict(entries=entries, events=[dict(entries[0], triggerTurn=0)])
        a["relic_frames"] = [
            dict(action(1, 10), events=[dict(entries[1], triggerTurn=1), dict(entries[2], lost=True)]),
            dict(action(1, 8), session="abandoned", events=[dict(entries[1], triggerTurn=1)]),
            dict(action(1, 8), attempt="abandoned", events=[dict(entries[2], lost=True)]),
            dict(action(1, 8), events=[dict(entries[0], pos=1, triggerTurn=1)]),
        ]
        shared = [dict(pos=e["pos"], id=e["id"]) for e in entries]
        rows = [observed(n, context=dict(inventory=dict(relics=shared, canGainGold=n == 9)))
                for n in (8, 9, 10, 11, 12)]
        rows[2]["reconstructed"] = True
        combat_ledger.attach_relic_history(rows, a)
        inv = [row["context"]["inventory"] for row in rows]
        self.assertEqual([i["canGainGold"] for i in inv], [False, True, True, True, True])
        self.assertEqual([i["relics"][0]["triggerTurn"] for i in inv], [0] * 5)
        self.assertEqual([i["relics"][1].get("triggerTurn") for i in inv], [None, None, None, 1, 1])
        self.assertEqual([i["relics"][2].get("lost", False) for i in inv], [False] * 3 + [True] * 2)
        self.assertNotIn("triggerTurn", shared[0])
        self.assertTrue(all(row["pwin"] == .4 for row in rows))

    def test_retry_uses_only_final_attempt_and_persists_entry_status(self):
        first = attempt([action(1, 8, "play_card")])
        last = attempt([action(1, 9, "play_card")])
        item = dict(pos=0, id="LIZARD_TAIL")
        first["begin"]["relicStart"] = dict(entries=[dict(item, spent=False)], events=[dict(item, triggerTurn=1)])
        last["begin"]["relicStart"] = dict(entries=[dict(item, spent=True)])
        ctx = dict(inventory=dict(relics=[item], canGainGold=False))
        rows = cs.preview({4: [first, last]}, [observed(9, context=ctx)], None)
        relic = rows[0]["context"]["inventory"]["relics"][0]
        self.assertTrue(relic["start"]["spent"])
        self.assertNotIn("triggerTurn", relic)

    def test_draw_change_only_reaches_the_next_observation_of_that_copy(self):
        a = attempt([])
        entries = [dict(id="RING_OF_THE_SNAKE", pos=i, spent=False) for i in (0, 1)]
        a["begin"]["relicStart"] = dict(entries=entries)
        a["relic_frames"] = [dict(action(1, 9), events=[dict(entries[0], triggerTurn=1)])]
        inv = dict(relics=entries, playerTurn=1, playerPhase="Start")
        rows = [observed(i, kind="CARDSELECT", context=dict(inventory=inv)) for i in (8, 9)]
        combat_ledger.attach_relic_history(rows, a)
        self.assertEqual([[r.get("triggerTurn") for r in row["context"]["inventory"]["relics"]]
                          for row in rows], [[None, None], [1, None]])
        self.assertNotIn("triggerTurn", entries[0])

    def test_unset_armed_bit_needs_positive_evidence_in_the_same_attempt_and_slot(self):
        def frame(turn, ready, pos=0, key="MUSIC_BOX"):
            item = dict(pos=pos, id=key, armed=ready)
            return observed(9, context=dict(inventory=dict(relics=[item], playerTurn=turn)))
        rows = [frame(1, False), frame(1, True), frame(1, False, 1), frame(1, False, key="REGALITE"),
                frame(1, False), frame(2, False), frame(2, True), frame(2, False)]
        combat_ledger.attach_relic_history(rows, attempt([]))
        later = [frame(1, False)]
        combat_ledger.attach_relic_history(later, attempt([]))
        self.assertEqual([row["context"]["inventory"]["relics"][0].get("lastArmedTurn")
                          for row in rows + later], [None, None, None, None, 1, 1, None, 2, None])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.old = observed(7, id="old:7", session="old")
        self.live = observed(8)
        self.actions = [action(1, 0), action(2, 0), action(3, 8, "play_card")]
        self.attempt = attempt(self.actions)
        self.ledger = {4: [dict(attempt="previous", actions=[]), self.attempt]}
        self.rows = [self.old, self.live]
        self.plan = next(cs._plans(self.ledger, self.rows, None))
        self.frames = [NS(payload=bytes(64) + bytes([i])) for i in range(3)]
        self.spans = [range(i, i+1) for i in range(3)]
        self.files = {("live", 8): NS(read_bytes=lambda: b"h"*64 + b"\x02")}
        self.baseline = dict(stepFrames=[{}, {}, {}], finalSnapshot=dict(relicEvidence=dict(digest="end")))

    def resolve(self, failure=0):
        def infer(name, seq, serial, model, offset, frames, steps, ctx, *args):
            self.assertEqual((serial, model, ctx[offset]), (0, "m", seq))
            if seq == failure:
                raise ValueError("模型失败")
            return observed(0, "USE_POTION", id=name, chosen=f"药水{seq}", pwin=.7-seq/10,
                            reconstructed=True, live_result=False)

        with patch.object(cs.combat_replay, "build_turn_contexts", return_value={0: 1, 1: 2}) as capture, \
                patch.object(cs, "_infer_step", side_effect=infer) as calls:
            cs._resolve(self.plan, self.attempt, {}, list(self.plan.gaps()), self.baseline, self.frames,
                        self.spans, self.files, {"live": NS()}, NS(engine=None), None, "unit", lambda: None)
        return capture, calls

    def test_prefix_after_reload_has_own_ids_keeps_first_real_decision_and_transitions(self):
        capture, calls = self.resolve()
        self.assertEqual(capture.call_args.kwargs["capture_steps"], {0, 1})
        self.assertEqual(calls.call_count, 2)
        errors = []
        rows = combat_ledger.merge(self.rows, [self.plan], errors)
        self.assertFalse(errors)
        self.assertEqual([r["combat_seq"] for r in rows], [1, 2, 3])
        self.assertEqual([r["serial"] for r in rows], [0, 0, 8])
        self.assertEqual([r["session"] for r in rows], ["live"]*3)
        self.assertEqual([r["id"] for r in rows], ["combat/last/action/1", "combat/last/action/2", "live:8"])
        self.assertTrue(rows[0]["reloaded"])
        self.assertTrue(rows[2]["live_result"])
        self.assertFalse(verify_coverage(self.ledger, rows)["errors"])
        report = review.assemble_report({}, Path("unit.run"), [], [], rows, [])
        self.assertEqual(len(report["battles"]), 1)
        self.assertAlmostEqual(report["battles"][0]["before"], .6)
        self.assertAlmostEqual(report["decisions"][1]["action_after_pwin"], .4)
        self.assertTrue(all("无法估值" not in w for w in report["warnings"]))
        self.assertNotIn("combat_seq", self.live)

    def test_single_missing_input_is_visible_in_preview_and_even_without_a_host(self):
        ledger = {4: [attempt([action(1, 0), action(2, 8, "play_card")])]}
        preview = cs.preview(ledger, self.rows, None)
        errors = []
        rows = cs.complete({}, self.rows, errors, None, None, [], "unit", print, ledger=ledger)
        self.assertEqual([r["id"] for r in preview], [r["id"] for r in rows])
        self.assertEqual([r["combat_seq"] for r in rows], [1, 2])
        self.assertEqual(rows[0]["observation"], "action_only")
        self.assertIn("无法估值", errors[0])
        self.assertIsNone(rows[0]["pwin"])
        self.assertEqual(rows[1]["pwin"], .4)
        self.assertTrue(verify_coverage(ledger, rows[1:])["errors"])
        self.assertEqual(verify_coverage(ledger, rows)["unvalued"], 1)

    def test_anchor_mismatch_prevents_any_inference(self):
        self.files["live", 8] = NS(read_bytes=lambda: b"x"*65)
        capture, calls = self.resolve()
        capture.assert_not_called()
        calls.assert_not_called()
        self.assertIn("实战不一致", self.plan.failures[0])
        self.assertEqual(set(self.plan.resolved), {2})

    def test_failed_second_inference_does_not_attribute_a_combined_change(self):
        self.resolve(failure=2)
        errors = []
        rows = self.plan.render(errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("模型失败", errors[0])
        self.assertEqual([r["pwin"] for r in rows], [None, None, .4])
        retained, _ = review.review_path(rows)
        self.assertFalse(any("action_after_pwin" in r for r in retained))

    def test_missing_middle_and_end_require_evidence(self):
        live = [self.live, observed(10)]
        actions = [action(i+1, 8+i, "play_card") for i in range(3)]
        plan = combat_ledger.Plan([attempt(actions)], live, {})
        plan.bind()
        self.assertEqual(list(plan.gaps()), [[1]])
        files = {("live", i+8): NS(read_bytes=lambda n=i: self.frames[n].payload) for i in (0, 2)}
        def verify():
            return cs._verify_gap(plan, next(plan.gaps()), self.frames, self.spans, files, self.baseline)
        self.assertEqual(verify(), "m")
        files["live", 8] = self.files["live", 8]
        with self.assertRaisesRegex(ValueError, "实战不一致"):
            verify()
        plan = combat_ledger.Plan([attempt(actions)], [self.live], {})
        files["live", 8] = NS(read_bytes=lambda: self.frames[0].payload)
        self.assertEqual(verify(), "m")
        self.baseline["finalSnapshot"] = {}
        with self.assertRaisesRegex(ValueError, "末手"):
            verify()

    def test_all_missing_retains_one_row_per_input_and_orders_by_floor(self):
        rows = [dict(self.live, combat=False, floor=f) for f in (3, 5)]
        errors = []
        rendered = cs.complete({}, rows, errors, None, None, [], "unit", print, ledger=self.ledger)
        self.assertEqual([r["floor"] for r in rendered], [3, 4, 4, 4, 5])
        self.assertEqual(verify_coverage(self.ledger, rendered)["unvalued"], 3)
        self.assertTrue(all(not r["top"] and r["pwin"] is None for r in rendered[1:-1]))
        self.assertTrue(errors)

    def test_valid_live_inputs_do_not_start_a_host_and_conflicts_are_rejected(self):
        actions = [action(1, 8)]
        live = observed(8, "USE_POTION", _observed_input={"verb": "USE_POTION", "slot": 0})
        with patch.object(cs.combat_replay, "CombatReplayClient") as client, \
                patch.object(review, "RecordingBackend", return_value=NS()):
            rows = cs.complete({}, [live], [], Path("mod"), Path("advisor"), [], "unit", print,
                               ledger={4: [attempt(actions)]})
            client.assert_not_called()
        self.assertTrue(rows[0]["live_result"])
        self.assertEqual(rows[0]["combat_seq"], 1)
        live["_observed_input"]["slot"] = 1
        self.assertFalse(combat_ledger.matches(actions[0], live))

    def test_duplicate_or_missing_sequence_is_never_given_a_score(self):
        for seq in (1, 3):
            actions = [action(1, 8, "play_card"), action(seq, 9, "play_card")]
            plan = combat_ledger.Plan([attempt(actions)], [self.live, observed(9)], {})
            plan.bind()
            rows = plan.render([])
            self.assertEqual(len(set(r["id"] for r in rows)), 2)
            self.assertTrue(all(r["pwin"] is None for r in rows))


if __name__ == "__main__":
    unittest.main()
