"""Synthetic Advisor frames exercise generic replay checks without a run or model."""
import base64
import hashlib
import io
import json
import struct
from pathlib import Path
from queue import Queue
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_replay
import review
import reward_actions
import room_replay

sys.path.insert(0, str(review.search_game() / "server"))
import branch_frames
from spire import schema as s
from spire.proto import parse_frame


VOCAB = NS(name=lambda category, i: f"ITEM_{i}" if category == "relic"
           else {1: "Normal", 2: "Active", 3: "Disabled"}.get(i))
DIGEST = "A" * 64


def frame(status=1, counter=3, *, item=7, pos=0, flags=0, zone=s.ItemZone.OWNED,
          floor=31, combat=False, digest=DIGEST, duplicate=False, gold=50):
    header = np.zeros(s.DATA_OFFSET // 4, dtype="<i4")
    header[s.H.MAGIC] = s.FRAME_MAGIC
    header[s.H.SCHEMA_VERSION] = s.SCHEMA_VERSION
    header[s.H.MSG_TYPE] = s.MsgType.OBS
    header[s.H.N_TABLES] = s.N_TABLES
    header[s.H.GLOBAL_LEN] = s.GLOBAL_LEN
    template = NS(payload=header.tobytes(), header=header, directory=[(0, 0, 0, s.DATA_OFFSET)])
    tables = {k: np.zeros((0, s.N_COLS[k]), dtype="<i4") for k in s.Table}
    seats = tables[s.Table.SEATS] = np.zeros((1, s.N_COLS[s.Table.SEATS]), dtype="<i4")
    seats[0, s.SeatCol.GOLD] = gold
    col = s.RelicCol
    rows = tables[s.Table.RELICS] = np.zeros((2 if duplicate else 1, s.N_COLS[s.Table.RELICS]), dtype="<i4")
    rows[:, [col.POS, col.ZONE, col.RELIC_ID, col.COUNTER, col.STATUS, col.FLAGS]] = (
        pos, zone, item, counter, status, flags)
    values = {s.G.KIND: s.Kind.COMBAT if combat else s.Kind.REWARD, s.G.TOTAL_FLOOR: floor,
              s.G.N_SEATS: 1, s.G.IN_COMBAT: int(combat)}
    raw = branch_frames.pack(template, tables, globals_=values)
    return reward_actions.DecisionFrame(parse_frame(raw, verify_hashes=True), digest, "unused")


class RoomTests(unittest.TestCase):
    def test_disabled_without_counter_requires_identical_certified_entry(self):
        for item in (7, 29):
            host, recorded = frame(1, -1, item=item), frame(3, -1, item=item)
            self.assertEqual(room_replay.counter_activation_states(host, recorded, s, VOCAB),
                             (dict(pos=0, id=f"ITEM_{item}", counter=-1, was="Normal",
                                   status="Disabled", digest=DIGEST),))
            self.assertFalse(room_replay.counter_activation_states(recorded, host, s, VOCAB))
            self.assertFalse(room_replay.exact_public_match(host, recorded, s))
        for args in (dict(counter=-2), dict(counter=0), dict(counter=3), dict(duplicate=True),
                     dict(combat=True), dict(zone=s.ItemZone.OFFER), dict(flags=s.RelicFlag.USED_UP),
                     dict(flags=s.RelicFlag.MELTED), dict(digest=None)):
            values = dict({"counter": -1}, **args)
            self.assertFalse(room_replay.counter_activation_states(frame(1, **values), frame(3, **values), s, VOCAB))
        for recorded in (frame(3, -1, gold=49), frame(3, -1, digest="B" * 64), frame(3, -1, item=23),
                         frame(3, -1, pos=1), frame(3, 0), frame(2, -1)):
            self.assertFalse(room_replay.counter_activation_states(frame(1, -1), recorded, s, VOCAB))

    def test_both_activation_directions_with_unrelated_ids_and_counts(self):
        for item, counter, was, status in [(7, 3, 2, 1), (29, 0, 1, 2)]:
            host = frame(was, counter, item=item)
            observed = frame(status, counter, item=item)
            states = room_replay.counter_activation_states(host, observed, s, VOCAB)
            self.assertEqual(states, (dict(pos=0, id=f"ITEM_{item}", counter=counter,
                                           was=VOCAB.name("", was), status=VOCAB.name("", status),
                                           digest=DIGEST),))
            self.assertFalse(room_replay.exact_public_match(host, observed, s))
            self.assertEqual(host.table(s.Table.RELICS)[0, s.RelicCol.STATUS], was)

    def test_reject_other_fields_missing_evidence_and_unsupported_states(self):
        for entry in (None, frame(), frame(2, digest=None), frame(2, digest="B" * 64), frame(2, floor=32),
                      frame(2, pos=1), frame(2, item=9), frame(2, counter=4), frame(2, gold=52),
                      frame(2, duplicate=True), frame(3), frame(99)):
            self.assertFalse(room_replay.counter_activation_states(frame(), entry, s, VOCAB))
        for args in (dict(combat=True), dict(counter=-1), dict(zone=s.ItemZone.OFFER),
                     dict(flags=s.RelicFlag.USED_UP), dict(flags=s.RelicFlag.WAX | s.RelicFlag.MELTED)):
            self.assertFalse(room_replay.counter_activation_states(frame(**args), frame(2, **args), s, VOCAB))

    def test_no_evidence_borrowed_from_later_visits(self):
        first = frame(2, digest=None)
        trace = [(1, frame(2, floor=30), 1), (2, first, 1), (3, frame(2), 0)]
        self.assertIs(room_replay.room_entry(frame(), trace, s), first)

    def test_duplicate_slot_cannot_be_certified(self):
        raw = frame(duplicate=True).frame
        evidence = dict(ids=["ITEM_7", "ITEM_7"], counters=[3, 3], digest=DIGEST)
        self.assertIs(reward_actions.certified_frame(raw, evidence, NS(schema=s), VOCAB), raw)

    def test_hints_scoped_to_one_native_request(self):
        process = room_replay.ReplayProcess(Path("unused"))
        process.process = NS(stdin=io.StringIO())
        process.messages = Queue()
        states = room_replay.counter_activation_states(frame(), frame(2), s, VOCAB)
        for hints in (states, ()):
            process.messages.put('{"frame": "AQID"}')
            process.request(Path("sample.save"), [1], 0, 0, 123, counter_states=hints)
        sent = [json.loads(row)["counterStates"] for row in process.process.stdin.getvalue().splitlines()]
        self.assertEqual(sent, [list(states), []])


def combat_counters(*items, owner=0, status="Normal", flags=0, combat=True, gold=50, variable=None):
    """Encode owned relics with real ids and printed variables from the installed catalog."""
    catalog = combat_replay._counter_catalog()
    vocab = catalog.vocab
    base = frame(combat=combat, gold=gold)
    tables = {t: base.table(t) for t in s.Table}
    rows = tables[s.Table.RELICS] = np.zeros((len(items), s.N_COLS[s.Table.RELICS]), dtype="<i4")
    variables = []
    for i, (name, value) in enumerate(items):
        token = vocab.id("relic", name)
        start = len(variables)
        for key, var in catalog.entry("relic", token)["vars"].items():
            amount = var["base"] if variable is None else variable
            variables.append([s.Table.RELICS, i + owner, -1, vocab.id("var_name", key), amount, amount, amount, 0])
        rows[i] = [0, s.ItemZone.OWNED, i, token, value, vocab.id("enum:RelicStatus", status), flags,
                   start if len(variables) > start else -1, len(variables) - start]
    tables[s.Table.VARS] = np.asarray(variables, dtype="<i4").reshape(-1, s.N_COLS[s.Table.VARS])
    data = bytearray(branch_frames.pack(base, tables))
    struct.pack_into("<i", data, s.H.VOCAB_HASH * 4, vocab.hash)
    struct.pack_into("<i", data, s.H.CATALOG_HASH * 4, catalog.hash)
    return bytes(data)


class CombatTests(unittest.TestCase):
    def test_only_full_interval_and_zero_are_interchangeable(self):
        verify = combat_replay.verified_combat_frame
        for interval, names in (
                (2, "LASTING_CANDY PAELS_WING"),
                (3, "HAPPY_FLOWER KUNAI KUSARIGAMA LETTER_OPENER ORNAMENTAL_FAN PENDULUM SHURIKEN TOY_BOX"),
                (4, "IRON_CLUB POLLINOUS_CORE"), (5, "BOOK_OF_FIVE_RINGS FAKE_HAPPY_FLOWER JOSS_PAPER"),
                (10, "GALACTIC_DUST NUNCHAKU PEN_NIB TUNING_FORK")):
            for name in names.split():
                with self.subTest(relic=name):
                    zero = combat_counters((name, 0))
                    full = combat_counters((name, interval))
                    self.assertTrue(verify(zero, full))
                    self.assertTrue(verify(full, zero))
                    for wrong in (-1, interval - 1, interval + 1, interval * 2):
                        self.assertFalse(verify(zero, combat_counters((name, wrong))))
                    self.assertFalse(verify(combat_counters((name, 1)), full))
                    # Live observations still use the original direction and counter.
                    self.assertEqual(combat_replay._classify_relic_counter_diff(zero, full), "transient")
                    self.assertIsNone(combat_replay._classify_relic_counter_diff(full, zero))
                    self.assertEqual(parse_frame(full).table(s.Table.RELICS)[0, s.RelicCol.COUNTER], interval)

    def test_limits_countdowns_and_single_use_thresholds_are_not_cycles(self):
        for name, amount in (("POCKETWATCH", 3), ("VELVET_CHOKER", 6), ("STONE_CALENDAR", 7),
                             ("METRONOME", 7), ("PAELS_TOOTH", 5), ("WINGED_BOOTS", 3), ("GIRYA", 3)):
            with self.subTest(relic=name):
                self.assertFalse(combat_replay.verified_combat_frame(
                    combat_counters((name, 0)), combat_counters((name, amount))))

    def test_reset_requires_trusted_identity_and_unchanged_non_counter_fields(self):
        verify = combat_replay.verified_combat_frame
        empty, full = ("KUSARIGAMA", 0), ("KUSARIGAMA", 3)
        for kw in (dict(combat=False), dict(owner=1), dict(flags=s.RelicFlag.USED_UP),
                   dict(status="Disabled"), dict(variable=4)):
            self.assertFalse(verify(combat_counters(empty, **kw), combat_counters(full, **kw)))
        for other in (combat_counters(full, gold=51), combat_counters(full, status="Active"),
                      combat_counters(("KUNAI", 3)), combat_counters(full, flags=s.RelicFlag.WAX)):
            self.assertFalse(verify(combat_counters(empty), other, next_match=True))
        for field in (s.H.VOCAB_HASH, s.H.CATALOG_HASH):
            blobs = [bytearray(combat_counters(item)) for item in (empty, full)]
            for data in blobs:
                struct.pack_into("<i", data, field * 4, 0)
            self.assertFalse(verify(*map(bytes, blobs)))
        host, recorded = combat_counters(empty), combat_counters(full)
        with patch.object(combat_replay, "_counter_catalog", return_value=None):
            self.assertFalse(verify(host, recorded))
            self.assertTrue(verify(host, recorded, next_match=True))
        both = combat_counters(full, ("PEN_NIB", 10))
        self.assertTrue(verify(combat_counters(empty, ("PEN_NIB", 0)), both))
        self.assertFalse(verify(combat_counters(empty, ("PEN_NIB", 0)),
                                combat_counters(full, ("PEN_NIB", 9))))

    def test_consecutive_resets_need_no_later_scan_but_cannot_certify_other_differences(self):
        digests, steps, files = [], [], {}
        for i, (name, count) in enumerate((("PEN_NIB", 9), ("KUSARIGAMA", 3), ("HAPPY_FLOWER", 3)), 1):
            host = combat_counters((name, 0))
            files["s", i] = Mock(read_bytes=Mock(return_value=combat_counters((name, count))))
            digests.append(dict(seq=i, session="s", serial=i, bodySha=hashlib.sha256(host[64:]).hexdigest()))
            steps.append(dict(frame=base64.b64encode(host).decode()))
        result = combat_replay.verify_frame_digests(digests, None, steps, files=files)
        self.assertEqual((result["matched"], result["trigger_resets"], result["transient_relic"]), (0, 2, 2))
        self.assertEqual([e["serial"] for e in result["mismatched"]], [1])
        required = {("s", 3): (3, digests[-1]["bodySha"])}
        result = combat_replay.verify_frame_digests(digests[1:], None, steps, files=files, required=required)
        self.assertEqual([e["serial"] for e in result["mismatched"]], [3])

    def test_lag_requires_convergence_or_terminal_evidence(self):
        host = frame(counter=0, combat=True).payload
        delayed = frame(counter=3, combat=True).payload
        verify = combat_replay.verified_combat_frame
        self.assertTrue(verify(host, host))
        self.assertFalse(verify(host, delayed))
        self.assertTrue(verify(host, delayed, next_match=True))
        self.assertTrue(verify(host, delayed, end_relic_verified=True))
        self.assertFalse(verify(delayed, host, next_match=True))
        for change in (dict(item=2), dict(status=2), dict(gold=51), dict(pos=1)):
            self.assertFalse(verify(host, frame(combat=True, **change).payload, next_match=True))
        bad = bytearray(delayed)
        bad[s.DIR_OFFSET + (int(s.Table.RELICS) * s.DIR_STRIDE + 4) * 4] ^= 1
        self.assertFalse(verify(host, bad, next_match=True))
        self.assertFalse(verify(bytes(64), bytes(64), next_match=True))

    def test_a_tolerated_melted_counter_is_not_a_witness(self):
        digests, steps = [], []
        with TemporaryDirectory() as root:
            session = Path(root) / "s"
            session.mkdir()
            for n, flags in enumerate((0, s.RelicFlag.WAX | s.RelicFlag.MELTED), 1):
                host = frame(counter=0, combat=True, flags=flags).payload
                delayed = frame(combat=True, flags=flags).payload
                (session / f"{n:05d}-sample.bin").write_bytes(delayed)
                digests.append(dict(seq=n, session="s", serial=n, bodySha=hashlib.sha256(host[64:]).hexdigest()))
                steps.append(dict(frame=base64.b64encode(host).decode()))
            result = combat_replay.verify_frame_digests(digests, Path(root), steps)
            self.assertEqual(result["matched"], 1)
            self.assertEqual([e["serial"] for e in result["mismatched"]], [1])

    def test_automatic_peeks_do_not_advance_action_or_model_history(self):
        tracker = Mock()
        model = Mock()
        model.make_trackers.return_value = NS(history=tracker, cycle=None)
        model.tok.encode_batch.return_value = NS(samples=[object()])
        raw = base64.b64encode(frame(combat=True).payload).decode()
        steps = [dict(turn=1, frame=raw, action=i) for i in (5, 0, 3)]
        with patch.dict(sys.modules, {"infer": NS(_snapshot_cycle=None)}):
            contexts = combat_replay.build_turn_contexts(NS(model=model), steps,
                                                         capture_steps={1, 2}, peek_steps={1})
        self.assertEqual([v["prev_action"] for v in contexts.values()], [5, 5])
        self.assertEqual(contexts[1]["ux_steps"], contexts[2]["ux_steps"])
        self.assertEqual(tracker.observe.call_count, 2)
        self.assertEqual(tracker.record.call_count, 2)


if __name__ == "__main__":
    unittest.main()
