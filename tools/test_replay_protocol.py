"""Replay frames use the official Advisor encoding without a second refusal protocol."""
import io
import json
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
from room_replay import DEATH, ReplayProcess, decode_response, disabled_melted_slots


class ReplayProtocolTests(unittest.TestCase):
    def test_only_an_explicit_terminal_death_is_scored(self):
        self.assertIs(decode_response(dict(frame=None, death=True, error=None)), DEATH)
        for data in (dict(frame=None), dict(frame=None, death=1), dict(death=True),
                     dict(frame=None, death=True, error="aborted"), dict(frame="AQID", death=True)):
            self.assertIsNone(decode_response(data))

    def test_only_certified_melted_owned_disabled_slots_are_restored(self):
        ns = SimpleNamespace
        schema = ns(RelicCol=ns(POS=0, ZONE=1, FLAGS=2, STATUS=3, RELIC_ID=4),
                    RelicFlag=ns(WAX=2, MELTED=4), G=ns(TOTAL_FLOOR=0), Table=ns(RELICS=0),
                    ItemZone=ns(OWNED=1))
        vocab = ns(name=lambda cat, i: {4: "Disabled", 2: "Normal", 10: "ITEM"}[i])
        data = [[0, 1, 6, 4, 10], [1, 1, 6, 2, 10], [2, 1, 2, 4, 10],
                [3, 1, 4, 4, 10], [4, 0, 6, 4, 10]]
        entry = ns(kind=8, gvals=[25], relic_digest="digest", table=lambda _: data)
        trace = [(1, entry, 0)]
        def slots(floor=25, kind=8, digest="digest"):
            start = ns(kind=kind, gvals=[floor], relic_digest=digest)
            return disabled_melted_slots(start, trace, schema, vocab)
        self.assertEqual(slots(), (dict(pos=0, id="ITEM"),))
        self.assertFalse(slots(floor=26))
        self.assertFalse(slots(kind=4))
        self.assertFalse(slots(digest="other"))
        self.assertFalse(slots(digest=None))

    def test_melted_status_is_scoped_to_one_request(self):
        replay = ReplayProcess(Path("unused"))
        replay.process = SimpleNamespace(stdin=io.StringIO())
        replay.messages = Queue()
        slots = [dict(pos=3, id="ITEM")]
        for status in (slots, []):
            replay.messages.put(json.dumps({"frame": "AQID"}))
            replay.request(Path("test.save"), [1], 0, 0, 5, status)
        sent = [json.loads(line)["disabledMelted"] for line in replay.process.stdin.getvalue().splitlines()]
        self.assertEqual(sent, [slots, []])

    def test_returned_frame_and_evidence_pass_through_unchanged(self):
        replay = ReplayProcess(Path("unused"))
        replay.process = SimpleNamespace(stdin=io.StringIO())
        replay.messages = Queue()
        replay.messages.put(json.dumps({"frame": "AQID", "evidence": {"digest": "test"}, "error": None}))
        self.assertEqual(replay.request(Path("test.save"), [], 0), b"\x01\x02\x03")
        self.assertEqual(replay.evidence, {"digest": "test"})

    def test_missing_checkpoint_probe_still_returns_no_frame(self):
        replay = ReplayProcess(Path("unused"))
        replay.process = SimpleNamespace(stdin=io.StringIO())
        replay.messages = Queue()
        replay.messages.put(json.dumps({"error": "File not found", "frame": None}))
        self.assertIsNone(replay.request(Path("missing.save"), [], 0))


if __name__ == "__main__":
    unittest.main()
