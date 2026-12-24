"""Synthetic combat steps. No player data or model weights required."""
import base64
from tempfile import TemporaryDirectory
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_steps as cs
import combat_observations as co
import practice_spec
import review

if __package__:
    from .verify_combat_coverage import verify_coverage
else:
    from verify_combat_coverage import verify_coverage

sys.path.insert(0, str(review.search_game() / "server"))
from spire import schema as s


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.actions = [
            dict(verb="choice_result", data={"combatCards": [{}, {}]}, serial=8),
            dict(verb="play_card", serial=9),
            dict(verb="play_card", serial=9),
        ]
        for i, action in enumerate(self.actions, 1):
            action.update(seq=i, floor=2, round=1, session="sample", attempt="current")
        self.attempt = dict(attempt="current", floor=2, actions=self.actions, won=True, end=dict(hp=30, won=True))
        self.steps = []
        self.frames = {}
        for i, (seq, part, phase, verb) in enumerate([
                (1, 0, "pick", s.Verb.SELECT_CARD), (1, 1, "pick", s.Verb.SELECT_CARD),
                (1, 2, "confirm", s.Verb.CONFIRM_SELECTION),
                (2, 0, "action", s.Verb.PLAY_CARD), (3, 0, "action", s.Verb.PLAY_CARD)]):
            body = bytes(64) + bytes([i])
            self.frames[body] = NS(payload=body, n_actions=1, kind=s.Kind.CARD_SELECT if seq == 1 else s.Kind.COMBAT,
                                   gvals={s.G.IN_COMBAT: 1, s.G.TOTAL_FLOOR: 2, s.G.COMBAT_ROUND: 1},
                                   table=lambda _, v=verb: [{s.ActionCol.VERB: v}])
            self.steps.append(dict(seq=seq, step=i, substep=part, phase=phase, turn=1, action=0,
                                   frame=base64.b64encode(body).decode()))
        self.decoder = NS(schema=s, decode=self.frames.__getitem__)
        self.base = dict(ok=True, combatStarted=True, combatFinished=True, combatWon=True, finalSnapshot={"hp": 30},
                         stepsConsumed=3, stepsRecorded=3, hostSteps=5, stepFrames=self.steps)
        self.enterContext(patch.object(cs.combat_replay, "verify_frame_digests",
                                       return_value=dict(matched=1, mismatched=[], skipped_shared=2)))

    def validate(self):
        return cs._validated_frames(self.base, self.attempt, None, self.decoder)

    def test_full_interval_is_a_checked_input_even_without_an_exact_frame(self):
        proof = dict(matched=0, skipped_shared=0, mismatched=[], transient_relic=1, trigger_resets=1)
        with patch.object(cs.combat_replay, "verify_frame_digests", return_value=proof):
            self.validate()
            proof["trigger_resets"] = 0
            with self.assertRaisesRegex(ValueError, "缺少实战局面校验"):
                self.validate()

    def test_many_to_one_and_last_shared_group(self):
        frames, spans = self.validate()
        self.assertEqual(spans, [range(3), range(3, 4), range(4, 5)])
        files = {("sample", 9): NS(read_bytes=lambda: frames[3].payload)}
        cs._verify_group([1, 2], frames, self.actions, dict(session="sample", serial=9), files,
                         anchors={}, steps=self.steps, spans=spans, decoder=self.decoder)
        files["sample", 9] = NS(read_bytes=lambda: frames[4].payload)
        with self.assertRaises(ValueError):
            cs._verify_group([1, 2], frames, self.actions, dict(session="sample", serial=9), files,
                             anchors={}, steps=self.steps, spans=spans, decoder=self.decoder)

    def test_new_selection_at_right_boundary_starts_at_first_pick(self):
        frames, spans = self.validate()
        actions = self.actions[1:] + [dict(self.actions[0], serial=12)]
        spans = spans[1:] + spans[:1]
        files = {("sample", n): NS(read_bytes=lambda i=k: frames[i].payload) for n,k in ((9,3),(10,0),(12,2))}
        cs._verify_group([0, 1], frames, actions, dict(session="sample", serial=9), files,
                         anchors={}, steps=self.steps, spans=spans, decoder=self.decoder)
        del files["sample", 10]
        with self.assertRaises(ValueError):
            cs._verify_group([0, 1], frames, actions, dict(session="sample", serial=9), files,
                             anchors={}, steps=self.steps, spans=spans, decoder=self.decoder)

    def test_automatic_shared_input_requires_a_unique_legal_action(self):
        frames, spans = self.validate()
        key = ("sample", 9)
        row = dict(session="sample", serial=9, automatic=True, chosen="", floor=2, combat=True, won=0)
        files = {key: NS(read_bytes=lambda: frames[3].payload)}
        groups = cs.combat_ledger.Plan([self.attempt], [row], {}).anchored_gaps()
        self.assertEqual(groups, {key: [1, 2]})
        args = (groups[key], frames, self.actions, row, files)
        opts = dict(anchors={key: row}, steps=self.steps, spans=spans, decoder=self.decoder)
        cs._verify_group(*args, **opts)
        self.assertEqual(cs._peek_steps(self.actions, frames, spans, {key: row}, files, groups), {3})
        frames[3].n_actions = 2
        with self.assertRaisesRegex(ValueError, "唯一"):
            cs._verify_group(*args, **opts)
        frames[3].n_actions = 1
        with patch.dict(self.steps[3], action=1), self.assertRaisesRegex(ValueError, "唯一"):
            cs._verify_group(*args, **opts)

    def test_auto_confirmation_is_not_the_preceding_manual_pick(self):
        frames, spans = self.validate()
        key = ("sample", 8)
        anchors = {key: dict(automatic=True)}
        files = {key: NS(read_bytes=lambda: frames[2].payload)}
        self.assertEqual(cs._peek_steps(self.actions, frames, spans, anchors, files, {}), {2})
        spans[0] = range(2)
        self.assertEqual(cs._peek_steps(self.actions, frames, spans, anchors, files, {}), set())

    def test_last_burst_counter_lag_requires_matching_relic_evidence(self):
        frames, spans = self.validate()
        files = {("sample", 9): NS(read_bytes=lambda: bytes(64) + b"lag")}
        opts = dict(anchors={}, steps=self.steps, spans=spans, decoder=self.decoder)
        args = ([1, 2], frames, self.actions, dict(session="sample", serial=9), files)
        with patch.object(cs.combat_replay, "_classify_relic_counter_diff", return_value="transient"):
            for recorded, replayed in (("", ""), ("actual", "wrong"), ("same", "same")):
                self.attempt["end"]["relicEvidence"] = dict(digest=recorded)
                self.base["finalSnapshot"]["relicEvidence"] = dict(digest=replayed)
                valid = cs._end_relic_verified(self.attempt, self.base)
                if recorded == "same":
                    cs._verify_group(*args, **opts, end_relic_verified=valid)
                else:
                    with self.assertRaises(ValueError):
                        cs._verify_group(*args, **opts, end_relic_verified=valid)

    def test_coverage_finds_missing_groups_even_if_no_report_row_survives(self):
        ledger = {2: [dict(actions=[dict(a, serial=15) for a in self.actions]), self.attempt]}
        rows = [dict(combat=True, combat_attempt="current", floor=2, round=1, session="sample", serial=9, chosen="打击",
                     combat_seq=i, decision_verb="PLAY_CARD", reconstructed=i > 2, pwin=0.4)
                for i in (2, 3)]
        rows.insert(0, dict(rows[0], combat_seq=1, serial=8, chosen="选牌", decision_verb="CONFIRM_SELECTION"))
        self.assertEqual(verify_coverage(ledger, rows), dict(
            battles=1, groups=1, actions=3, covered=3, unvalued=0, errors=[]))
        for changed in ([], rows[:1], rows[1:], rows[::-1], [rows[0], rows[0]], [*rows, rows[1]],
                        [rows[0], dict(rows[1], round=2), rows[2]], [*rows[:2], dict(rows[2], session="other")],
                        [dict(rows[0], combat_attempt="old"), *rows[1:]]):
            with self.subTest(rows=changed):
                self.assertTrue(verify_coverage(ledger, changed)["errors"])

    def test_empty_single_auto_close_and_manual_confirm(self):
        for data, phases in ((dict(indexes=[-1]), ["empty"]),
                             (dict(canonicalCards=["a"]), ["pick"]),
                             (dict(indexes=[1]), ["pick","confirm"]),
                             (dict(indexes=[1,2]), ["pick","pick"])):
            cs._validate_span(dict(self.actions[0], data=data), phases)

    def test_queued_use_requires_explicit_confirmation(self):
        with self.assertRaises(ValueError):
            cs._validate_span(dict(self.actions[0], queuedFromPick=0), ["pick", "pick"])

    def test_truncated_reordered_or_unowned_steps(self):
        for i, field, value in ((0,"seq",2),(4,"seq",2),(2,"substep",1),(2,"phase","pick"),
                                (4,"turn",2),(3,"action",1),(4,"step",8)):
            with self.subTest(field=field, value=value), patch.dict(self.steps[i], {field:value}):
                with self.assertRaises(ValueError):
                    self.validate()
        self.steps.pop()
        with self.assertRaises(ValueError):
            self.validate()

    def test_unconsumed_pick_and_wrong_final_hp(self):
        self.actions[0]["data"]["combatCards"].append({})
        with self.assertRaises(ValueError):
            self.validate()
        self.actions[0]["data"]["combatCards"].pop()
        self.base["finalSnapshot"]["hp"] = 29
        with self.assertRaises(ValueError):
            self.validate()

    def test_checked_context_is_host_offset_and_no_partial_commit(self):
        frames, spans = self.validate()
        first = dict(id="sample:9", serial=9, chosen="a", automatic=False, model="m", _chosen_index=0)
        backend = NS(engine=None, evaluate=lambda *args: {"model":"different"})
        with patch.object(cs.combat_replay, "install_context", return_value=0) as install:
            with self.assertRaisesRegex(ValueError, "模型"):
                cs._expand(first, [1,2], self.attempt, frames, self.steps, spans, {4:"right"}, backend,
                           self.decoder, None, "unit", lambda:None)
            self.assertEqual(install.call_args.args[-1], "right")
        self.assertNotIn("combat_seq", first)


class ObservationTests(unittest.TestCase):
    @staticmethod
    def frame(selected):
        g = [0] * (max(s.G) + 1)
        g[s.G.SEL_COUNT] = selected
        cards = np.zeros((2, max(s.CardCol)+1), dtype=int)
        cards[0,s.CardCol.ZONE] = s.Zone.HAND
        cards[1,s.CardCol.ZONE] = s.Zone.CHOICE
        cards[1,s.CardCol.SEL_COUNT] = selected
        actions = np.zeros((1, max(s.ActionCol)+1), dtype=int)
        actions[0,s.ActionCol.VERB] = s.Verb.CONFIRM_SELECTION if selected else s.Verb.SELECT_CARD
        actions[0,s.ActionCol.SRC_TABLE] = s.Table.CARDS
        actions[0,s.ActionCol.SRC_ROW] = 1
        tables = {t:np.zeros((1,1), dtype=int) for t in s.Table}
        tables.update({s.Table.CARDS:cards, s.Table.ACTIONS:actions})
        return NS(gvals=tuple(g), vocab_hash=1, kind=s.Kind.CARD_SELECT, table=tables.__getitem__)

    def test_only_one_card_may_change(self):
        before, after = self.frame(1), self.frame(0)
        self.assertEqual(co._toggle(before, after, s), (1,-1,0))
        self.assertEqual(co._toggle(after, before, s), (1,1,0))
        after.table(s.Table.SEATS)[0,0] += 1
        self.assertIsNone(co._toggle(before, after, s))

    def test_auto_confirm_can_change_only_the_single_marked_choice(self):
        before, after = self.frame(1), self.frame(1)
        for frame in (before, after):
            frame.step_id, frame.n_actions = 4, 1
            frame.gvals = list(frame.gvals)
            frame.gvals[s.G.SEL_MAX] = 1
            frame.table(s.Table.CARDS)[0, s.CardCol.ZONE] = s.Zone.CHOICE
        after.table(s.Table.CARDS)[:, s.CardCol.SEL_COUNT] = [1, 0]
        self.assertTrue(practice_spec._same_auto_confirm(before, after, s))
        after.table(s.Table.CARDS)[1, s.CardCol.CARD_ID] += 1
        self.assertFalse(practice_spec._same_auto_confirm(before, after, s))

    def test_undo_to_identical_empty_picker_rewinds_before_the_temporary_pick(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        empty, marked = self.frame(0), self.frame(1)
        for i, frame in enumerate((empty, marked)):
            frame.gvals = list(frame.gvals)
            frame.gvals[s.G.IN_COMBAT] = frame.gvals[s.G.SEL_MAX] = 1
            frame.gvals[s.G.TOTAL_FLOOR], frame.gvals[s.G.COMBAT_ROUND] = 2, 1
            frame.episode_id, frame.step_id = 1, 10 + i
        raw = [bytes(64) + bytes([i]) for i in range(2)]
        for n, suffix, body in ((5, "", raw[0]), (6, "-auto", raw[1]), (7, "", raw[0])):
            (folder / f"{n:05d}-CardSelect{suffix}.bin").write_bytes(body)
        decoder = NS(schema=s, decode=dict(zip(raw, (empty, marked))).__getitem__)
        self.assertEqual(practice_spec._selection_opening(folder, 7, 2, 1, decoder)[0], 5)
        marked.table(s.Table.SEATS)[0, 0] += 1
        self.assertEqual(practice_spec._selection_opening(folder, 7, 2, 1, decoder)[0], 7)

    def test_final_selected_copy_must_match(self):
        decoder = NS(schema=s, vocab=lambda:NS(name=lambda *args:"a"))
        card = dict(cardId="a", upgradeLevel=0, pile="hand", pilePos=0)
        action = dict(data=dict(combatCards=[card]))
        self.assertTrue(co._confirmed(self.frame(1), action, decoder))
        card["pilePos"] = 1
        self.assertFalse(co._confirmed(self.frame(1), action, decoder))

    def test_visible_transitions_skip_visual_reset_and_stop_at_incomplete_group(self):
        def row(i, **kwargs):
            return dict(id=str(i), session="s", continuity="s", model="m", floor=2, round=1,
                        won=0, combat=True, chosen="a", pwin=1-i/10, hp=30, **kwargs)
        rows = [row(1), row(2, observation="relic_counter"), row(3, queued_execution=True),
                row(4, observation="temporary_pick"), row(5, observation="deselect"),
                row(6, incomplete_group=True), row(7)]
        retained, _ = review.review_path(rows)
        self.assertEqual(retained[0]["action_after_pwin"], rows[2]["pwin"])
        self.assertNotIn("action_after_pwin", retained[5])
        self.assertEqual([r["id"] for r in review.visible_steps(retained)], ["1","3","4","5","6","7"])
        for i in (2, 3, 4):
            self.assertEqual(retained[i]["action_after_pwin"], rows[i+1]["pwin"])


if __name__ == "__main__":
    unittest.main()
