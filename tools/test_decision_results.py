"""No installed game required. Exercise cache identity and failure isolation."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_steps as steps
from decision_results import Results
import progressive
import review


def sha(raw):
    return hashlib.sha256(raw).hexdigest().upper()


class ResultsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "decision-results/session.jsonl"
        self.file.parent.mkdir()
        self.model = self.root / "REGENT-test.pt"
        self.model.write_bytes(b"model")
        self.frame = SimpleNamespace(payload=b"full observation", n_actions=4)
        actions = [dict(row=i, prob=.25, banned=False) for i in range(4)]
        self.data = dict(schema=1, session="session", serial=10, peek=False, sha=sha(self.frame.payload),
                         weights=sha(b"model"), result=dict(id=10, ok=True, model_file=self.model.name,
                         model=self.model.stem, n_actions=4, actions=actions, pwin=.85))

    def read(self, **override):
        self.file.write_text(json.dumps(dict(self.data, **override)) + "\n", encoding="utf8")
        return Results(self.root).lookup("session", 10, self.frame, False, self.model)

    def test_no_capture_no_file_creation(self):
        self.assertIsNone(Results(self.root).lookup("session", 10, self.frame, False, self.model))
        self.assertFalse(self.file.exists())

    def test_exact_with_fourth_option_and_partial_trailing_write(self):
        self.read()
        with self.file.open("a") as f:
            f.write('{"result":')
        self.assertEqual(Results(self.root).lookup("session", 10, self.frame, False, self.model), self.data["result"])

    def test_reject_other_request_duplicate_or_checkpoint(self):
        for change in (dict(schema=2), dict(session="other"), dict(serial=9), dict(sha=sha(b"different")),
                       dict(peek=True), dict(weights=None)):
            self.assertIsNone(self.read(**change))
        self.read()
        self.file.write_bytes(self.file.read_bytes()*2)
        self.assertIsNone(Results(self.root).lookup("session", 10, self.frame, False, self.model))
        self.model.write_bytes(b"different weights")
        self.assertIsNone(self.read())

    def test_incomplete_responses_are_recomputed(self):
        for change in (dict(id=11), dict(character_mismatch=True), dict(pwin=None), dict(pwin=float("nan")),
                       dict(ok=False), dict(actions=self.data["result"]["actions"][:3]),
                       dict(actions=[dict(row=0, prob=.25, banned=False)]*4)):
            self.assertIsNone(self.read(result=dict(self.data["result"], **change)))


class ReconstructionTest(unittest.TestCase):
    def setUp(self):
        self.actions = [dict(attempt="test", floor=2, session="s", serial=n, seq=i+1, verb=verb, round=1)
                        for i, (n, verb) in enumerate([(6, "play_card"), (6, "end_turn"), (7, "play_card")])]
        self.rows = [dict(combat=True, session="s", floor=2, id=f"s:{n}", serial=n, automatic=False,
                          chosen=choice, decision_verb="PLAY_CARD", won=0, round=1, pwin=.8, kind="COMBAT")
                     for n, choice in [(6, ""), (7, "打击")]]
        self.attempt = dict(attempt="test", act=0, actions=self.actions, end=dict(hp=50, won=True), floor=2)
        self.anchors = {("s", r["serial"]): r for r in self.rows}

    def test_independent_session_and_serial(self):
        matched = next(steps._plans({2: [self.attempt]}, self.rows, None))
        self.assertEqual(matched.anchored_gaps(), {("s", 6): [0, 1]})
        stale = next(steps._plans({2: [self.attempt]}, [dict(self.rows[0], session="another")], None))
        self.assertFalse(stale.anchored_gaps())
        self.assertEqual(list(stale.gaps()), [[0, 1, 2]])

    def test_both_boundary_frames_required(self):
        frames = [SimpleNamespace(payload=b"h"*64 + bytes([i])) for i in range(3)]
        files = {("s", 6): SimpleNamespace(read_bytes=lambda: frames[0].payload),
                 ("s", 7): SimpleNamespace(read_bytes=lambda: frames[2].payload)}
        args = ([0, 1], frames, self.actions, self.rows[0])
        options = dict(anchors=self.anchors, steps=[], spans=[range(i, i+1) for i in range(3)], decoder=None)
        steps._verify_group(*args, files, **options)
        for key in files:
            with self.assertRaises(ValueError):
                steps._verify_group(*args, {**files, key: SimpleNamespace(read_bytes=lambda: b"x"*65)}, **options)

    def test_only_verified_card_pick_before_auto_confirm_can_close_group(self):
        ns = SimpleNamespace
        schema = ns(Kind=ns(CARD_SELECT=3), Table=ns(ACTIONS=1), ActionCol=ns(VERB=0),
                    Verb=ns(CONFIRM_SELECTION=4),
                    G=ns(IN_COMBAT=0, TOTAL_FLOOR=1, COMBAT_ROUND=2, KIND_SUB=3,
                         SEL_MIN=4, SEL_MAX=5, SEL_COUNT=6))
        confirm = ns(kind=3, gvals=[1, 2, 2, 4, 1, 1, 1], n_actions=1, table=lambda _: [[4]])
        decoder = ns(schema=schema, decode=lambda data: confirm)
        frames = [ns(payload=b"h"*64 + bytes([i])) for i in range(3)]
        frames[2].kind, frames[2].gvals = 3, [1, 2, 2, 4, 1, 1, 0]
        files = {("s", n): ns(read_bytes=lambda b=b: b"x"*64 + bytes([b]))
                 for n, b in [(6, 0), (7, 2), (8, 3)]}
        self.actions[2].update(verb="choice_result", round=2, serial=8)
        pick = self.rows[1]
        pick.update(kind="CARDSELECT", round=2, decision_verb="SELECT_CARD", _chosen_index=4)
        end = self.anchors["s", 8] = dict(pick, serial=8, automatic=True)

        def verify():
            steps._verify_group([0, 1], frames, self.actions, self.rows[0], files, anchors=self.anchors,
                                steps=[{}, {}, {"action": 4}], spans=[range(i, i+1) for i in range(3)], decoder=decoder)

        verify()
        for obj, change in [(pick, dict(_chosen_index=0)), (pick, dict(floor=3)), (pick, dict(round=1)),
                            (end, dict(automatic=False)), (end, dict(kind="COMBAT")),
                            (self.actions[2], dict(verb="play_card")), (self.actions[2], dict(session="z")),
                            (files, {("s", 7): ns(read_bytes=lambda: b"x"*65)})]:
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(ValueError):
                verify()
        confirm.table = lambda _: [[9]]
        with self.assertRaises(ValueError):
            verify()

    def test_incomplete_baseline_not_used(self):
        with self.assertRaises(ValueError):
            steps._validated_frames(dict(stepsConsumed=2), self.attempt, None, None)

    def test_no_save_retains_every_action_and_failed_reader_keeps_original_rows(self):
        errors = []
        with patch.object(steps.combat_actions, "load", return_value={2: [self.attempt]}), \
                patch.object(review, "RecordingBackend", return_value=SimpleNamespace()), \
                patch.object(steps.room_replay, "archive_for", return_value=None):
            result = steps.complete({}, self.rows, errors, Path("mod"), Path("advisor"), [], "", print)
        self.assertEqual([r["combat_seq"] for r in result], [1, 2, 3])
        self.assertEqual([r["pwin"] for r in result], [None, None, .8])
        self.assertTrue(all(r["incomplete_group"] and r["chosen"] for r in result[:2]))
        self.assertEqual(result[2], dict(self.rows[1], combat_attempt="test", combat_seq=3))
        self.assertNotIn("incomplete_group", self.rows[0])
        self.assertIn("缺少存档或重放引擎", errors[0])
        with patch.object(steps.combat_actions, "load", side_effect=OSError("test")):
            self.assertEqual(steps.complete({}, self.rows, errors, None, None, [], "", print), self.rows)

    def test_cancellation_is_not_an_analysis_warning(self):
        def cancel():
            raise progressive.AnalysisCancelled()
        with patch.object(steps.combat_actions, "load", return_value={2:[self.attempt]}):
            with self.assertRaises(progressive.AnalysisCancelled):
                steps.complete({}, self.rows, [], None, None, [], "", print, check=cancel)

    def test_split_drop_goes_to_correct_step(self):
        rows = [dict(session="s", id=key, combat=True, act=1, floor=2, round=1, hp=60,
                     chosen=label, model="m", pwin=pwin, won=0)
                for key, label, pwin in [("s:6", "打击", .8), ("s:6/action/2", "结束回合", .9), ("s:7", "防御", .7)]]
        retained, _ = review.review_path(rows)
        self.assertEqual(retained[0]["action_after_pwin"], .9)
        self.assertEqual(retained[1]["id"], "s:6/action/2")
        self.assertEqual(retained[1]["action_after_pwin"], .7)
        self.assertNotIn("action_after_pwin", retained[2])
