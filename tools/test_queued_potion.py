"""Use only synthetic, anonymous decisions in the portable regression suite."""
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_replay as cr


class QueuedPotionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "sample"
        self.folder.mkdir()
        self.digests = []
        self.actions = [
            dict(seq=1, verb="choice_result", serial=12, data={"combatCards": [{}, {}]}),
            dict(seq=2, verb="use_potion", serial=12, data={"slot": 1, "potionId": "A"}),
            dict(seq=3, verb="play_card", serial=13, data={}),
        ]
        for action in self.actions:
            action.update(floor=4, round=2, session="sample")
        self.states = {}
        for i in range(4):
            raw = bytes(64) + bytes([i])
            (self.folder / f"{10+i:05d}-test.bin").write_bytes(raw)
            self.digests.append(dict(seq=1 if i<3 else 3, serial=10+i, session="sample",
                                     bodySha=hashlib.sha256(raw[64:]).hexdigest()))
            rows = [[0, 1, 1, 9, 4 if i else 0]] if i < 3 else []
            self.states[raw] = NS(kind=3 if i < 3 else 2, gvals=[1, 4, 2, i], table=lambda _, r=rows: r)
        schema = NS(PotionCol=NS(SEAT=0, ZONE=1, SLOT=2, POTION_ID=3, FLAGS=4),
                    G=NS(IN_COMBAT=0, TOTAL_FLOOR=1, COMBAT_ROUND=2, SEL_COUNT=3),
                    Kind=NS(COMBAT=2, CARD_SELECT=3), Table=NS(POTIONS=0),
                    ItemZone=NS(OWNED=1), PotionFlag=NS(QUEUED=4))
        def parse(raw, *, verify_hashes):
            self.assertTrue(verify_hashes)
            return self.states[raw]
        decoder = NS(schema=schema, parse=parse, vocab=lambda: NS(name=lambda category, index: "A"))
        self.enterContext(patch.object(cr.review, "search_game", return_value=self.root))
        self.enterContext(patch.object(cr.review, "RecordingBackend", return_value=decoder))

    def prepare(self):
        return cr.prepare_queued_potions({"actions": self.actions}, self.root)

    def verify(self, attempt):
        base = dict(ok=True, combatStarted=True, combatFinished=True, stepsRecorded=3, stepsConsumed=3,
                    combatWon=True, frameDigests=self.digests)
        return cr.verify_baseline(base, attempt=dict(attempt, won=True), frames_root=self.root)

    def test_potion_queued_after_first_pick(self):
        attempt = self.prepare()
        self.assertEqual(attempt["actions"][0]["queuedFromPick"], 1)
        self.assertNotIn("queuedFromPick", self.actions[0])
        gate = self.verify(attempt)
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["l3"]["matched"], 4)

    def test_independent_use_unchanged(self):
        self.actions[1]["serial"] = 14
        self.assertIs(self.prepare()["actions"], self.actions)

    def test_no_queue_evidence(self):
        for frame in list(self.states.values())[:3]:
            frame.table(0)[0][4] = 0
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_queue_cancelled(self):
        list(self.states.values())[2].table(0)[0][4] = 0
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_wrong_slot(self):
        self.actions[1]["data"]["slot"] = 0
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_missing_following_boundary(self):
        attempt = self.prepare()
        (self.folder / "00013-test.bin").unlink()
        self.assertFalse(self.verify(attempt)["ok"])
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_shared_following_boundary(self):
        self.digests.append(dict(self.digests[-1],seq=4))
        self.assertFalse(self.verify(self.prepare())["ok"])

    def test_changed_pick(self):
        self.digests[1]["bodySha"] = "0" * 64
        self.assertFalse(self.verify(self.prepare())["ok"])

    def test_wrong_action_for_confirmation(self):
        self.digests[2]["seq"] = 2
        self.assertFalse(self.verify(self.prepare())["ok"])

    def test_no_digests(self):
        self.digests.clear()
        self.assertFalse(self.verify(self.prepare())["ok"])

    def test_stale_begin_cannot_replace_a_required_potion_frame(self):
        attempt = self.prepare()
        attempt["begin"] = dict(session="sample", serial=10)
        gate = self.verify(attempt)
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["l3"]["skipped_stale"], 1)
