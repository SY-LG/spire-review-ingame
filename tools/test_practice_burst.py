"""Exercise recorded boundaries and live Advisor prefix selection without a game."""
import base64
from enum import IntEnum
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import bridge
import combat_replay
import practice_burst
import review


class Verb(IntEnum):
    PLAY_CARD = 0
    SELECT_CARD = 1
    CONFIRM_SELECTION = 2
    USE_POTION = 3
    END_TURN = 4


class BurstTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.root / "frames/s"
        folder.mkdir(parents=True)
        self.raw = [b"h" * 64 + bytes([i]) for i in range(8)]
        self.first = folder / "00006-Combat.bin"
        self.first.write_bytes(self.raw[0])
        self.next = folder / "00007-Combat.bin"
        self.next.write_bytes(self.raw[3])
        self.log = self.root / "decisions-test.jsonl"
        self.log.write_text(json.dumps(dict(game="s", step=0, kind="Combat", chosen=-1)))

        schema = NS(G=NS(IN_COMBAT=0, TOTAL_FLOOR=1, COMBAT_ROUND=2, SEL_COUNT=3),
                    Table=NS(ACTIONS=0), ActionCol=NS(VERB=0), Kind=NS(CARD_SELECT=4), Verb=Verb)
        self.turns = {}
        self.forced = {}

        def decode(raw):
            i = raw[-1]
            verb = {4: Verb.SELECT_CARD, 5: Verb.SELECT_CARD, 6: Verb.CONFIRM_SELECTION,
                    7: Verb.USE_POTION}.get(i, Verb.PLAY_CARD)
            verb = self.forced.get(i, verb)
            count = 1 if i in self.forced else 4
            return NS(payload=raw, gvals=[1, 2, self.turns.get(i, 1), i - 4], step_id=i, n_actions=count,
                      kind=4 if 4 <= i <= 6 else 0, table=lambda _: [[verb]] * count)

        self.actions = [dict(floor=2, session="s", serial=n, seq=i + 1, round=1, verb="play_card")
                        for i, n in enumerate((6, 6, 6, 7))]
        attempt = dict(actions=self.actions, floor=2, attempt="last", won=True, end=dict(won=True, hp=20))
        steps = [dict(step=i, seq=i + 1, substep=0, phase="action", turn=1, action=i,
                      frame=base64.b64encode(raw).decode()) for i, raw in enumerate(self.raw[:4])]
        # Shared serials cannot prove their own boundaries via normal digest verification.
        digests = [dict(serial=6, session="s", bodySha="shared")] * 3
        self.baseline = dict(ok=True, combatStarted=True, combatFinished=True, combatWon=True,
                             finalSnapshot=dict(hp=20), stepsRecorded=4, stepsConsumed=4, hostSteps=4,
                             stepFrames=steps, frameDigests=digests)
        self.enterContext(patch.multiple(review, ADVISOR=self.root, search_game=lambda: self.root,
                                         RecordingBackend=lambda _: NS(schema=schema, decode=decode, vocab=lambda: None)))
        self.enterContext(patch.multiple(bridge, _load_combat_context=lambda *_: ({}, attempt, "save"),
                                         _resolve_combat_engine=lambda _: (), _extract_event_choice_keys=lambda *_: [],
                                         _extract_disabled_melted=lambda *_: []))
        self.client = self.enterContext(patch.object(combat_replay, "CombatReplayClient"))
        self.replay = self.client.return_value.__enter__.return_value.run_baseline
        self.replay.return_value = self.baseline, 0

    def call(self, **changes):
        args = dict(run_path=self.root / "sample.run", floor=2, session="s", serial=6, seq=3,
                    attempt_id="last", flags=7)
        return practice_burst.verified_prefix(**{**args, **changes})

    def test_only_missing_actions_before_target_and_target_body_hash(self):
        for seq in (2, 3):
            records, expected = self.call(seq=seq)
            self.assertEqual(records, [dict(raw=self.raw[i], chosen=i) for i in range(seq - 1)])
            self.assertEqual(expected, hashlib.sha256(self.raw[seq - 1][64:]).hexdigest())
            self.assertEqual(self.replay.call_args.kwargs["flags"], 7)
            self.assertTrue(self.replay.call_args.kwargs["capture_frames"])

    def _unobserved_opening(self):
        self.first.unlink()
        self.log.write_text("")
        for a in self.actions[:3]:
            a.update(serial=0, session="abandoned")
        self.baseline["frameDigests"] = [dict(serial=7, session="s", seq=4,
            bodySha=hashlib.sha256(self.raw[3][64:]).hexdigest())]

    def test_opening_uses_later_scan_for_verification_only(self):
        self._unobserved_opening()
        for seq in (1, 2, 3):
            records, expected = self.call(seq=seq, serial=7)
            self.assertEqual(records, [dict(raw=self.raw[i], chosen=i) for i in range(seq - 1)])
            self.assertEqual(expected, hashlib.sha256(self.raw[seq - 1][64:]).hexdigest())
        self.assertEqual(self.replay.call_args.kwargs["flags"], 7)
        self.forced[0] = Verb.PLAY_CARD
        self.assertEqual(self.call(seq=3, serial=7)[0], [dict(raw=self.raw[1], chosen=1)])
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.call(seq=1, serial=7)

    def test_opening_rejects_wrong_boundary_stale_history_and_missing_proof(self):
        self._unobserved_opening()
        for change in [dict(serial=6), dict(session="abandoned"), dict(attempt_id="old")]:
            with self.assertRaises(ValueError):
                self.call(**dict(dict(seq=1, serial=7), **change))
        with patch.dict(self.actions[3], serial=0), self.assertRaisesRegex(ValueError, "没有可核对"):
            self.call(seq=2, serial=7)
        with patch.dict(self.actions[1], verb="choice_result"), self.assertRaisesRegex(ValueError, "选牌"):
            self.call(seq=2, serial=7)
        with patch.object(bridge, "_extract_event_choice_keys", return_value=["FIGHT"]), self.assertRaisesRegex(
                ValueError, "事件"):
            self.call(seq=1, serial=7)
        self.first.write_bytes(self.raw[1])
        with self.assertRaisesRegex(ValueError, "已有战斗"):
            self.call(seq=1, serial=7)
        self.client.assert_not_called()
        self.first.unlink()
        self.next.write_bytes(self.raw[2])
        with self.assertRaises(ValueError):
            self.call(seq=1, serial=7)

    def test_missing_inputs_between_observations_replay_from_the_last_scan(self):
        for action in self.actions[1:3]:
            action.update(serial=0, session="")
        self.assertEqual(self.call(seq=3)[0], [dict(raw=self.raw[i], chosen=i) for i in (0, 1)])
        self.next.write_bytes(self.raw[2])
        with self.assertRaisesRegex(ValueError, "前后的局面"):
            self.call(seq=2)

    def test_invalid_location_or_missing_decision_does_not_launch_host(self):
        for change in (dict(attempt_id="other"), dict(floor=4), dict(session="other"), dict(serial=7),
                       dict(seq=1), dict(seq=4), dict(seq=5), dict(flags=None)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.call(**change)
        with patch.dict(self.actions[1], serial=5), self.assertRaises(ValueError):
            self.call()
        self.log.write_text("")
        with self.assertRaises(ValueError):
            self.call()
        self.client.assert_not_called()

    def test_auto_end_turn_does_not_advance_the_next_turn_advisor_history(self):
        self.first = self.first.rename(self.first.with_name("00006-Combat-auto.bin"))
        self.log.write_text("")
        self.actions[0]["verb"] = "end_turn"
        self.forced[0] = Verb.END_TURN
        for i in range(1, 4):
            self.turns[i] = 2
            self.actions[i]["round"] = self.baseline["stepFrames"][i]["turn"] = 2
        for seq in (2, 3):
            records, sha = self.call(seq=seq)
            self.assertEqual(records, [dict(raw=self.raw[i], chosen=i) for i in range(1, seq - 1)])
            self.assertEqual(sha, hashlib.sha256(self.raw[seq - 1][64:]).hexdigest())
        self.forced[0] = Verb.PLAY_CARD
        with self.assertRaisesRegex(ValueError, "动作不符"):
            self.call()
        self.forced.clear()
        with self.assertRaisesRegex(ValueError, "唯一"):
            self.call()

    def test_counter_lag_requires_exact_next_scan_and_preserves_recorded_observation(self):
        recorded = self.raw[0][:64] + b"lag" + self.raw[0][-1:]
        self.first.write_bytes(recorded)
        with patch.object(combat_replay, "_classify_relic_counter_diff", return_value="transient"):
            self.assertEqual(self.call(seq=2)[0], [dict(raw=recorded, chosen=0)])
            self.next.write_bytes(recorded)
            with self.assertRaises(ValueError):
                self.call()
            self.next.write_bytes(self.raw[3])
            self.actions[-1]["serial"] = 8
            self.next.rename(self.next.with_name("00008-Combat.bin"))
            with self.assertRaises(ValueError):
                self.call()

    def test_each_boundary_and_explicit_recorded_choice_must_match(self):
        for path in (self.first, self.next):
            original = path.read_bytes()
            path.write_bytes(original[:-1] + b"x" + original[-1:])
            with self.assertRaisesRegex(ValueError, "前后的局面"):
                self.call()
            path.write_bytes(original)
        self.log.write_text(json.dumps(dict(game="s", step=0, kind="Combat", chosen=1)))
        with self.assertRaisesRegex(ValueError, "第一手"):
            self.call()

    def test_no_prefix_when_host_cannot_verify_all_actions(self):
        for change in (dict(stepsConsumed=3), dict(stepMismatches=["bad"]), dict(stepFrames=[])):
            with self.subTest(change=change), patch.dict(self.baseline, change), self.assertRaises(ValueError):
                self.call()

    def test_final_group_requires_verified_outcome_and_hp(self):
        self.actions.pop()
        self.baseline["stepFrames"].pop()
        self.baseline.update(stepsRecorded=3, stepsConsumed=3, hostSteps=3)
        self.assertEqual(len(self.call()[0]), 2)
        for change in (dict(combatWon=False), dict(finalSnapshot={}), dict(finalSnapshot=dict(hp=19))):
            with self.subTest(change=change), patch.dict(self.baseline, change), self.assertRaises(ValueError):
                self.call()

    def _replace_with_choice(self, offset, serial):
        """One committed choice owns two picks and one manual confirmation."""
        self.actions[offset].update(serial=serial, verb="choice_result", data=dict(combatCards=[{}, {}]))
        steps = self.baseline["stepFrames"]
        steps[offset:offset + 1] = [
            dict(seq=offset + 1, substep=i, phase=phase, turn=1, action=i,
                 frame=base64.b64encode(self.raw[4 + i]).decode())
            for i, phase in enumerate(("pick", "pick", "confirm"))
        ]
        for i, step in enumerate(steps):
            step["step"] = i
        self.baseline["hostSteps"] = len(steps)

    def test_multi_pick_before_burst_needs_all_picks_in_order(self):
        self._replace_with_choice(0, 5)
        self.first.write_bytes(self.raw[1])
        self.log.write_text(json.dumps(dict(game="s", step=1, kind="Combat", chosen=1)))
        records, expected = self.call()
        self.assertEqual(records, [dict(raw=self.raw[1], chosen=1)])
        self.assertEqual(expected, hashlib.sha256(self.raw[2][64:]).hexdigest())
        steps = self.baseline["stepFrames"]
        for change in (dict(frame=steps[0]["frame"]), dict(seq=2), dict(phase="confirm"),
                       dict(substep=0), dict(step=4)):
            with self.subTest(change=change), patch.dict(steps[1], change), self.assertRaises(ValueError):
                self.call()
        self.assertEqual(len(steps), 6)

    def test_shared_confirmation_does_not_repeat_prior_picks(self):
        self._replace_with_choice(0, 6)
        self.first.write_bytes(self.raw[6])
        self.log.write_text(json.dumps(dict(game="s", step=6, kind="Combat", chosen=2)))
        records, expected = self.call()
        self.assertEqual(records, [dict(raw=self.raw[6], chosen=2), dict(raw=self.raw[1], chosen=1)])
        self.assertEqual(expected, hashlib.sha256(self.raw[2][64:]).hexdigest())

    def test_burst_ending_at_multi_pick_compares_the_first_pick(self):
        self._replace_with_choice(3, 9)
        self.next.write_bytes(self.raw[4])
        for serial, raw in ((8, self.raw[5]), (9, self.raw[6])):
            (self.next.parent / f"{serial:05d}-CardSelect.bin").write_bytes(raw)
        self.assertEqual(len(self.call()[0]), 2)
        self.next.write_bytes(self.raw[6])
        with self.assertRaisesRegex(ValueError, "前后的局面"):
            self.call()

    def test_no_handoff_at_automatic_potion_or_unanchored_choice(self):
        self._replace_with_choice(1, 6)
        with self.assertRaisesRegex(ValueError, "选牌"):
            self.call()
        self.actions[0].update(verb="choice_result", queuedFromPick=0)
        self.actions[1].update(verb="use_potion")
        with self.assertRaisesRegex(ValueError, "排队药水"):
            self.call(seq=2)
        self.client.assert_not_called()

    def test_prior_queued_potion_requires_verified_frames_but_does_not_shift_prefix(self):
        # The choice and potion share scan 4. Scan 5 proves the separate post-use state.
        steps = self.baseline["stepFrames"]
        self.actions[:0] = [dict(self.actions[0], serial=n) for n in (4, 4, 5)]
        self.actions[1]["verb"] = "use_potion"
        steps[:0] = [dict(steps[0], frame=base64.b64encode(self.raw[i]).decode()) for i in (4, 7, 3)]
        for seq, (action, step) in enumerate(zip(self.actions, steps), 1):
            action["seq"] = step["seq"] = seq
        self._replace_with_choice(0, 4)
        self.baseline.update(stepsRecorded=7, stepsConsumed=7)
        hashes = []
        for n, i in enumerate((4, 5, 6, 3), 2):
            (self.first.parent / f"{n:05d}-{'CardSelect' if n < 5 else 'Combat'}.bin").write_bytes(self.raw[i])
            hashes.append(hashlib.sha256(self.raw[i][64:]).hexdigest())
            self.baseline["frameDigests"].append(dict(session="s", serial=n, seq=1 if n < 5 else 3,
                                                      bodySha=hashes[-1]))
        self.actions[0].update(queuedFromPick=1, queuedFrameHashes=hashes)
        records, expected = self.call(seq=6)
        self.assertEqual(records, [dict(raw=self.raw[i], chosen=i) for i in (0, 1)])
        self.assertEqual(expected, hashlib.sha256(self.raw[2][64:]).hexdigest())
        hashes[1] = "wrong"
        with self.assertRaisesRegex(ValueError, "逐帧核实"):
            self.call(seq=6)
