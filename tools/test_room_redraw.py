"""A redraw can have the same verified state but a different input cursor."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review
import room_replay as replay
from run_journal import Journal

sys.path.insert(0, str(review.search_game() / "server"))
from spire import schema as s


def screen(kind, state):
    actions = np.zeros((3, s.N_COLS[s.Table.ACTIONS]), dtype="<i4")
    actions[:, s.ActionCol.VERB] = s.Verb.CHOOSE_OPTION, s.Verb.CHOOSE_OPTION, s.Verb.PROCEED
    empty = np.zeros((0, 0), dtype="<i4")
    return NS(kind=kind, vocab_hash=1, catalog_hash=2, relic_digest="R", directory=[],
              gvals={s.G.ACT_INDEX: 0, s.G.ACT_FLOOR: 7, s.G.TOTAL_FLOOR: 7, s.G.IN_COMBAT: 0,
                     s.G.N_SEATS: 1, s.G.EVENT_ID: 0},
              payload=bytes(s.GLOBAL_OFFSET) + bytes([state]) + bytes(32), n_actions=len(actions),
              table=lambda k: actions if k == s.Table.ACTIONS else empty)


def recording(kind=s.Kind.SHOP, *, extra=False, between=(), delayed=False, reload=False):
    events, trace = [], []
    stream, offset = "a", 0

    def add(event, **fields):
        events.append(dict(schema=1, type=event, seq=len(events) + 1 - offset, stream=stream, act=0, floor=7, **fields))

    def observe(serial, state, previous, action):
        add("frame", session="room", serial=serial, sha="A" * 64, prev_action=previous, kind=kind.name)
        trace.append((serial, screen(kind, state), action))

    def commit(serial, captured):
        add("action", id=serial, capturedThrough=captured, session="room", serial=serial,
            kind=kind.name, verb="CHOOSE_OPTION", data={})

    add("start")
    observe(10, 1, -1, 0)
    commit(10, len(events))
    observe(20, 2, 0, -1)
    first = len(events)
    for event in between:
        add(**event)
    if reload:
        stream, offset = "b", len(events)
        add("load", checkpoint=events[-1]["checkpoint"])
    if extra:
        observe(21, 2, -1, -1)
    observe(30, 2, -1, 1)
    commit(30, events[-1]["seq"])
    if delayed:
        commit(40, first)
    observe(50, 3, 1, -1)
    plan = Journal(events, ".")
    plan.bindings["room", 10] = plan.actions[0], 0
    plan.bindings["room", 30] = plan.actions[1], 1
    return plan, trace


class RoomRedrawTests(unittest.TestCase):
    def setUp(self):
        self.host = replay.RoomReplay({})
        self.backend = NS(schema=s, vocab=lambda: None)
        self.file = Path("room.save")
        self.folder = Path("room")
        self.plan, self.trace = recording()
        self.native = screen(s.Kind.SHOP, 2)

    def locate(self, plan, trace, result=None):
        self.host.ledger = NS(journal=plan)
        plan.checkpoints = Mock(return_value=[self.file])
        self.host._trace = Mock(return_value=trace)
        start, target = trace[0][1], trace[-1][1]
        path = {(): start, (0,): screen(start.kind, 2), (0, 1): result or target}
        self.host._native = Mock(side_effect=lambda backend, file, actions: path.get(tuple(actions)))
        return self.host._locate(self.backend, target, dict(serial=50, kind=start.kind.name), self.folder, (), {})

    def test_replay_uses_only_committed_inputs_and_keeps_every_observation(self):
        for kind in (s.Kind.SHOP, s.Kind.EVENT, s.Kind.REST):
            for extra in (False, True):
                with self.subTest(kind=kind, extra=extra):
                    plan, trace = recording(kind, extra=extra)
                    original = list(trace)
                    self.assertEqual(self.locate(plan, trace), (self.file, [0, 1]))
                    self.assertEqual([c.args[2] for c in self.host._native.call_args_list], [[], [0], [0, 1]])
                    self.assertEqual(trace, original)

    def test_result_replay_also_follows_redraw_and_still_checks_exact_outcome(self):
        self.assertIsNone(self.locate(self.plan, self.trace, screen(s.Kind.SHOP, 4)))
        self.host._trace.return_value = [(1, screen(s.Kind.SHOP, 0), 0), *self.trace]
        prefix = [1]
        target = self.trace[-1][1]
        self.host._native = Mock(side_effect=[self.trace[0][1], self.native, target])
        reached = self.host._reach_recorded_result(self.backend, self.file, prefix, target, self.folder,
                                                   (), {}, dict(serial=1, floor=7), 50)
        self.assertIs(reached, target)
        self.assertEqual(prefix, [1, 0, 1])
        wrong = screen(s.Kind.SHOP, 3)
        wrong.relic_digest = "different"
        self.host._native = Mock(side_effect=[self.trace[0][1], self.native, wrong])
        self.assertIsNone(self.host._reach_recorded_result(self.backend, self.file, [1], target, self.folder,
                                                         (), {}, dict(serial=1, floor=7), 50))

    def test_matching_index_alone_does_not_prove_a_redraw(self):
        for frame in (self.native, self.trace[1][1], self.trace[2][1]):
            for change in (dict(payload=frame.payload + b"trailer"), dict(vocab_hash=3),
                           dict(relic_digest=None), dict(relic_digest="other")):
                with self.subTest(change=change), patch.dict(vars(frame), change):
                    self.assertEqual(replay._committed_redraw(self.native, self.trace, 1, s, self.plan, "room"), 1)

    def test_requires_one_bound_action_at_the_exact_input_cursor(self):
        key = "room", 30
        event, _ = self.plan.bindings[key]
        for binding in ({}, {key: (event, 0)}, {("room", 20): (event, 1), key: (event, 1)}):
            with patch.dict(self.plan.bindings, binding, clear=True):
                self.assertIsNone(self.locate(self.plan, self.trace))
        for change in (dict(_capture=event["_capture"] - 1), dict(act=1), dict(floor=8), dict(stream="b")):
            with patch.dict(event, change):
                self.assertIsNone(self.locate(self.plan, self.trace))
        self.assertIsNone(self.locate(*recording(delayed=True)))

    def test_cannot_cross_input_branch_or_unobserved_frame(self):
        for event in (dict(event="combat_end"), dict(event="gap"),
                      dict(event="frame", session="room", serial=22, sha="B" * 64),
                      dict(event="action", id=22, capturedThrough=4, kind="SHOP", verb="CHOOSE_OPTION", data={})):
            with self.subTest(event=event):
                self.assertIsNone(self.locate(*recording(between=[event])))
        save = dict(event="save", through=4, checkpoint="C" * 64)
        self.assertEqual(self.locate(*recording(between=[save])), (self.file, [0, 1]))
        self.assertIsNone(self.locate(*recording(between=[save], reload=True)))
        for change in (dict(stream="b"), dict(prev_action=0), dict(prev_action=None), dict(act=1), dict(floor=8)):
            with patch.dict(self.plan.frames["room", 30], change):
                self.assertIsNone(self.locate(self.plan, self.trace))

    def test_incomplete_or_conflicting_evidence_never_authorizes_a_purchase(self):
        for field in ("children", "blocked", "synthetic"):
            with patch.dict(getattr(self.plan, field), {("room", 20): 1}):
                self.assertIsNone(self.locate(self.plan, self.trace))
        self.plan.conflicts.add(("room", 30))
        self.assertIsNone(self.locate(self.plan, self.trace))
        self.plan.conflicts.clear()
        self.plan.unsafe.add(("a", 7))
        self.assertIsNone(self.locate(self.plan, self.trace))
        self.assertEqual([c.args[2] for c in self.host._native.call_args_list], [[], [0], [0, 2]])

    def test_does_not_replace_recorded_input_or_other_navigation_rules(self):
        for kind in (s.Kind.REWARD, s.Kind.COMBAT):
            plan, trace = recording(kind)
            frame = screen(kind, 2)
            frame.gvals[s.G.IN_COMBAT] = int(kind == s.Kind.COMBAT)
            self.assertEqual(replay._committed_redraw(frame, trace, 1, s, plan, "room"), 1)
        self.assertEqual(replay._committed_redraw(self.native, self.trace, 1, s, None, "room"), 1)
        self.assertEqual(replay._committed_redraw(self.native, self.trace, 1, s, self.plan, "other"), 1)
        self.trace[1] = (20, self.trace[1][1], 2)
        self.assertIsNone(self.locate(self.plan, self.trace))


if __name__ == "__main__":
    unittest.main()
