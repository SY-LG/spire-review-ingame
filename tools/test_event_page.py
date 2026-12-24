"""Event descriptions can contain a number drawn again on every checkpoint load."""
import hashlib
import io
import json
from pathlib import Path
from queue import Queue
from types import SimpleNamespace as NS
import sys
import unittest
from unittest.mock import Mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import replay_desktop
import review
import room_replay as replay
from reward_actions import DecisionFrame

sys.path.insert(0, str(review.search_game() / "server"))
import branch_frames
from spire import schema as s
from spire.proto import parse_frame


VOCAB = NS(name=lambda category, token: f"{category}_{token}")


def event(value, *, page=11, digest="A" * 64, cost=5, token=17, count=2,
          flags=s.VarFlag.LOCSTRING, target=-1, second=None, seat=0, shown_only=False, status=None, counter=3):
    header = np.zeros(s.DATA_OFFSET // 4, dtype="<i4")
    header[s.H.MAGIC] = s.FRAME_MAGIC
    header[s.H.SCHEMA_VERSION] = s.SCHEMA_VERSION
    header[s.H.MSG_TYPE] = s.MsgType.OBS
    header[s.H.N_TABLES] = s.N_TABLES
    header[s.H.GLOBAL_LEN] = s.GLOBAL_LEN
    template = NS(payload=header.tobytes(), header=header, directory=[(0, 0, 0, s.DATA_OFFSET)])
    tables = {k: np.zeros((0, s.N_COLS[k]), dtype="<i4") for k in s.Table}
    if status is not None:
        r = s.RelicCol
        relics = tables[s.Table.RELICS] = np.zeros((1, s.N_COLS[s.Table.RELICS]), dtype="<i4")
        relics[0, [r.ZONE, r.RELIC_ID, r.STATUS, r.COUNTER]] = s.ItemZone.OWNED, 9, status, counter
    o, v = s.OptionCol, s.VarCol
    opts = tables[s.Table.OPTIONS] = np.zeros((count, s.N_COLS[s.Table.OPTIONS]), dtype="<i4")
    variables = tables[s.Table.VARS] = np.zeros((count, s.N_COLS[s.Table.VARS]), dtype="<i4")
    for i in range(count):
        opts[i, [o.KIND, o.POS, o.SEAT, o.VAR_OFF, o.VAR_CNT, o.PRICE]] = s.OptionKind.EVENT_OPTION, i, seat, i, 1, cost
        number = second if second is not None and i == 1 else value
        variables[i, [v.OWNER_TABLE, v.OWNER_ROW, v.TARGET_ROW, v.VAR_ID]] = s.Table.OPTIONS, i, target, token
        variables[i, [v.SHOWN, v.BASE, v.ENCHANTED, v.FLAGS]] = number, 0 if shown_only else number, number, flags
    g = {s.G.KIND: s.Kind.EVENT, s.G.EVENT_ID: 7, s.G.EVENT_PAGE_KEY: page, s.G.N_SEATS: 1}
    raw = branch_frames.pack(template, tables, globals_=g)
    return DecisionFrame(parse_frame(raw, verify_hashes=True), digest, hashlib.sha256(raw).hexdigest().upper())


class EventPageTests(unittest.TestCase):
    def test_shared_number_requires_variation_even_if_first_load_matches(self):
        entry = event(84)
        for first in (event(84), event(77)):
            before = bytes(first.payload)
            hint = replay.event_page_number(first, entry, s, VOCAB, lambda: event(51))
            self.assertEqual(hint, dict(eventId="event_7", pageKey="event_page_11", key="var_name_17",
                                        value=84, digest=entry.relic_digest,
                                        bodySha=hashlib.sha256(entry.payload[s.GLOBAL_OFFSET:]).hexdigest().upper()))
            self.assertEqual(first.payload, before)
        self.assertIsNone(replay.event_page_number(event(77), entry, s, VOCAB, lambda: event(77)))
        self.assertIsNone(replay.event_page_number(event(84), entry, s, VOCAB, lambda: event(84)))
        self.assertTrue(replay.event_page_number(event(77), entry, s, VOCAB, Mock(side_effect=[event(77), event(51)])))

    def test_reject_any_other_difference_or_missing_evidence(self):
        entry = event(84)
        for bad in (None, event(77, page=12), event(77, digest=None), event(77, digest="B" * 64),
                    event(77, cost=6), event(77, second=18), event(77, shown_only=True), event(77, token=23)):
            self.assertIsNone(replay.event_page_number(bad, entry, s, VOCAB, lambda: event(51)))
            self.assertIsNone(replay.event_page_number(event(51), entry, s, VOCAB, lambda: bad))
        for invalid in (dict(token=1), dict(page=0), dict(count=1), dict(flags=0), dict(target=1),
                        dict(seat=1), dict(shown_only=True), dict(digest=None)):
            with self.subTest(invalid=invalid):
                self.assertIsNone(replay.event_page_number(event(7, **invalid), event(8, **invalid), s, VOCAB,
                                                           lambda: event(9, **invalid)))

    def test_locate_requires_original_recording_and_rechecks_native_body(self):
        entry = event(84)
        body = hashlib.sha256(entry.payload[s.GLOBAL_OFFSET:]).hexdigest().upper()
        host = replay.RoomReplay({})
        backend = NS(schema=s, vocab=lambda: VOCAB)
        key = "room", 3
        plan = NS(frames={key: dict(bodySha=body)}, synthetic={}, checkpoints=lambda *_: [Path("one.save")])
        host.ledger = NS(journal=plan)
        host._trace = Mock(return_value=[(3, entry, 0)])

        def locate(restored):
            host._native = Mock(side_effect=[event(77), event(51), restored])
            return host._locate(backend, entry, dict(serial=3, kind="EVENT"), Path("room"), (), {})

        start, prefix = locate(event(84))
        self.assertEqual((start.page_number["value"], prefix), (84, []))
        self.assertIsNone(locate(event(84, cost=9)))
        self.assertIsNone(locate(None))
        plan.frames[key]["bodySha"] = "0" * 64
        self.assertIsNone(locate(event(84)))
        plan.frames[key]["bodySha"] = body
        plan.synthetic[key] = entry.relic_digest
        self.assertIsNone(locate(event(84)))
        self.assertEqual(host._native.call_count, 1)

    def test_locate_joint_display_changes_requires_consistent_reloads(self):
        entry = event(84, status=1)
        body = hashlib.sha256(entry.payload[s.GLOBAL_OFFSET:]).hexdigest().upper()
        host = replay.RoomReplay({})
        vocab = NS(name=lambda k, i: {1: "Normal", 2: "Active"}.get(i) if k == "enum:RelicStatus" else f"{k}_{i}")
        key = "room", 3
        plan = NS(frames={key: dict(bodySha=body)}, synthetic={}, checkpoints=lambda *_: [Path("one.save")])
        host.ledger = NS(journal=plan)
        host._trace = Mock(return_value=[(3, entry, 0)])

        def locate(second, restored=entry):
            host._native = Mock(side_effect=[event(77, status=2), second, restored])
            return host._locate(NS(schema=s, vocab=lambda: vocab), entry, dict(serial=3, kind="EVENT"),
                                Path("room"), (), {})

        start, prefix = locate(event(51, status=2))
        self.assertEqual((start.page_number["value"], start.counter_states[0]["status"], prefix), (84, "Normal", []))
        for bad in (event(51, status=1), event(51, status=2, counter=4), event(51, status=2, cost=6),
                    event(51, status=2, digest=None), event(51, status=2, second=25)):
            self.assertIsNone(locate(bad))
        self.assertIsNone(locate(event(51, status=2), event(84, status=2)))
        plan.frames[key]["bodySha"] = "0" * 64
        self.assertIsNone(locate(event(51, status=2)))
        plan.synthetic[key] = True
        self.assertIsNone(locate(event(51, status=2)))

    def test_request_does_not_reuse_number_from_previous_save(self):
        process = replay.ReplayProcess(Path("unused"))
        process.process = NS(stdin=io.StringIO())
        process.messages = Queue()
        desktop = replay_desktop.DesktopReplay(Path("unused"))
        desktop.job, desktop.pipe = object(), Mock()
        desktop.pipe.receive.return_value = dict(frame="AQID")
        hint = replay.event_page_number(event(77), event(84), s, VOCAB, lambda: event(51))
        for value in (hint, None):
            process.messages.put('{"frame":"AQID"}')
            process.request(Path("one.save"), [1], 0, page_number=value)
            desktop.request(Path("one.save"), [1], 0, page_number=value)
        sent = [json.loads(row)["pageNumber"] for row in process.process.stdin.getvalue().splitlines()]
        self.assertEqual(sent, [hint, None])
        self.assertEqual([call.args[0][-1] for call in desktop.pipe.send.call_args_list], sent)
