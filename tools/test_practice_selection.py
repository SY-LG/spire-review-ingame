"""A committed choice can correspond to many Advisor observations."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import practice_spec as practice


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "frames/s1"
        self.folder.mkdir(parents=True)
        self.run = self.root / "game.run"
        self.run.write_text(json.dumps(dict(seed="seed", start_time=1, players=[dict(character="REGENT")])))
        save = dict(map_point_history=[[{}]], current_act_index=0, players=[dict(relics=[])])
        (self.root / "02-room-entry-test.save").write_text(json.dumps(save))
        self.frames = {}
        g = NS(IN_COMBAT=0, TOTAL_FLOOR=1, COMBAT_ROUND=2, KIND_SUB=3, PROMPT_KEY=4,
               PROMPT_SOURCE_CAT=5, PROMPT_SOURCE_ID=6, SEL_MIN=7, SEL_MAX=8, SEL_COUNT=9)
        schema = NS(G=g, Kind=NS(CARD_SELECT=1), GLOBAL_OFFSET=64,
                    CardCol=NS(SEAT=0, ZONE=1, POS=2, CARD_ID=3, UPGRADE_LEVEL=4, SEL_COUNT=5),
                    Verb=NS(SELECT_CARD=7), Table=NS(ACTIONS=0, CARDS=1), ActionCol=NS(VERB=0))
        self.backend = NS(schema=schema, decode=self.frames.__getitem__)
        self.enterContext(patch.object(practice, "_load_recording_backend", return_value=self.backend))
        self.enterContext(patch.object(practice, "_extract_frame_combat_summary", return_value={}))

    def record(self, n, count, chosen=0, *, prompt=12, automatic=False):
        raw = bytes(64) + bytes([n, count])
        path = self.folder / (f"{n:05d}-CardSelect" + ("-auto" if automatic else "") + ".bin")
        path.write_bytes(raw)
        rows = [[0, 1, i, 100+i, 0, int(i < count)] for i in range(7)]
        self.frames[raw] = NS(
            kind=1, step_id=n, episode_id=4, n_actions=8-count,
            gvals=[1, 2, 1, 5, prompt, 0, 0, 0, 7, count],
            table=lambda index: rows if index else [[7]] * 7 + [[9]],
        )
        if not automatic:
            with (self.root / "decisions-test.jsonl").open("a") as log:
                print(json.dumps(dict(game="s1", step=n, kind="CARD_SELECT", chosen=chosen)), file=log)
        return raw

    def launch(self, serial, **target):
        action = dict(seq=1, round=1, session="s1", serial=serial, verb="choice_result")
        attempt = dict(actions=[action], attempt="a", begin={})
        with patch.object(practice.combat_actions, "load", return_value={2: [attempt]}):
            spec = practice.build_practice_spec(self.run, kind="combat", floor=2, archive_dir=self.root,
                                                frames_root=self.folder.parent, **target)
        self.assertTrue(spec["ok"], spec)
        self.assertEqual(spec["combat"]["boundaryKind"], "PendingChoice")
        self.assertEqual(spec["combat"]["prefixActions"], [])
        return spec

    def test_turn_start_and_exact_confirm_restart_with_zero_picks(self):
        opening = self.record(10, 0)
        for count in range(1, 7):
            self.record(10 + count, count)
        for args in ({}, dict(advisor_session="s1", advisor_serial=16)):
            t = self.launch(16, **args)
            self.assertEqual(t["advisorSerial"], 10)
            self.assertEqual(t["combat"]["advisorSerial"], 10)
            self.assertEqual(t["combat"]["choiceBodySha"], hashlib.sha256(opening[64:]).hexdigest())

    def test_verified_uncheck_does_not_leak_future_selections(self):
        self.record(10, 0)
        self.record(11, 1)
        self.record(12, 2, chosen=-1)
        raw = self.record(13, 1)
        self.assertEqual(self.launch(13)["advisorSerial"], 10)
        for serial in (10, 11, 12):
            spec = self.launch(13, advisor_session="s1", advisor_serial=serial)
            self.assertEqual(spec["advisorSerial"], 10)
            self.assertEqual(spec["combat"]["targetSeq"], 1)
        self.frames[raw].table(1)[0][3] += 1
        self.assertEqual(self.launch(13)["advisorSerial"], 0)

    def test_single_pick_auto_confirm_rewinds_to_the_manual_prompt(self):
        self.record(10, 0)
        self.record(11, 1, automatic=True)
        self.assertEqual(self.launch(11)["advisorSerial"], 10)
        self.assertEqual(self.launch(11, advisor_session="s1", advisor_serial=10)["advisorSerial"], 10)

    def test_unrelated_click_cannot_jump_to_next_selection(self):
        self.record(9, 0, prompt=42)
        self.record(10, 0)
        self.record(11, 1)
        actions = [dict(seq=1, round=1, session="s1", serial=11, verb="choice_result")]
        with patch.object(practice.combat_actions, "load", return_value={2: [dict(actions=actions)]}):
            spec = practice.build_practice_spec(self.run, kind="combat", floor=2, archive_dir=self.root,
                                                frames_root=self.folder.parent, advisor_session="s1", advisor_serial=9)
        self.assertFalse(spec["ok"])
        self.assertIn("无法精确映射", spec["error"])

    def test_discontinuous_or_different_prompt_keeps_manual_practice_only(self):
        self.record(10, 0)
        self.record(11, 1, prompt=42)
        self.record(13, 2)
        for n in (11, 13):
            t = self.launch(n, advisor_session="s1", advisor_serial=n)
            self.assertEqual(t["advisorSerial"], 0)
            self.assertEqual(t["combat"]["advisorSerial"], 0)
            self.assertTrue(t["combat"]["advisorError"])


if __name__ == "__main__":
    unittest.main()
