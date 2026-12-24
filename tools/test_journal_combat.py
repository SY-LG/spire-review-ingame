"""A discarded attempt, a future save and a reused serial must not enter combat replay."""
from hashlib import sha256
import json
from pathlib import Path
import pickle
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import bridge
import combat_actions
import combat_replay
import combat_steps
import review
import room_replay
import run_journal


class JournalCombatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.enterContext(patch.multiple(review, OUTPUT=self.root, ADVISOR=self.root / "advisor"))
        self.enterContext(patch.object(room_replay, "archive_for", return_value=self.archive))
        self.run = dict(seed="seed", start_time=100, players=[{}], win=True)
        self.run_path = self.root / "synthetic.run"
        self.run_path.write_text(json.dumps(self.run), encoding="utf-8")

        def save(name):
            path = self.archive / f"act-01-room-02-room-entry-{name}.save"
            path.write_text(json.dumps(dict(current_act_index=0, map_point_history=[[{}]], name=name)),
                            encoding="utf-8")
            return path

        self.good = save("good")
        discarded = save("discard")
        future = save("future")
        checkpoint = sha256(self.good.read_bytes()).hexdigest()

        self.mirror = self.root / "observations/reloaded/3.bin"
        self.mirror.parent.mkdir(parents=True)
        self.raw = bytes(64) + b"verified frame"
        self.mirror.write_bytes(self.raw)
        self.stale = review.ADVISOR / "frames/session/00007-Combat.bin"
        self.stale.parent.mkdir(parents=True)
        self.stale.write_bytes(bytes(64) + b"other branch")

        self.events = []

        def record(stream, seq, event_type, **fields):
            self.events.append(dict(schema=1, seed="seed", start=100, act=0, floor=2, stream=stream,
                                    seq=seq, type=event_type, **fields))

        record("initial", 1, "start")
        record("initial", 2, "save", checkpoint=checkpoint, through=1)
        record("initial", 3, "combat_begin", attempt="discard")
        record("initial", 4, "frame", session="session", serial=7, kind="COMBAT",
               peek=False, sha=sha256(self.stale.read_bytes()).hexdigest())
        record("initial", 5, "save", checkpoint=sha256(discarded.read_bytes()).hexdigest(), through=4)
        record("reloaded", 1, "load", checkpoint=checkpoint, through=1, parentStream="initial")
        record("reloaded", 2, "combat_begin", attempt="live")
        record("reloaded", 3, "frame", session="session", serial=7, kind="COMBAT", peek=False,
               sha=sha256(self.raw).hexdigest())
        record("reloaded", 4, "save", checkpoint=sha256(future.read_bytes()).hexdigest(), through=3)
        record("reloaded", 5, "combat_end", attempt="live", won=True)
        record("reloaded", 6, "end", won=True)
        self.write("run-journal.jsonl", self.events)
        self.actions = []
        # The last writer is *not* the attempt on the selected save branch.
        for attempt in ("live", "discard"):
            common = dict(seed="seed", start=100, floor=2, act=0, attempt=attempt, session="session")
            self.actions.extend([dict(common, type="combat_begin", serial=0),
                                 dict(common, type="action", seq=1, serial=7, verb="end_turn", round=1),
                                 dict(common, type="combat_end", serial=7, won=True, hp=30)])
        self.write("combat-actions.jsonl", self.actions)

    def write(self, name, rows):
        (self.root / name).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def context(self):
        return bridge._load_combat_context(self.run_path, 2)

    def test_checkpoint_and_attempt_follow_branch_and_combat_start(self):
        _, attempt, save = self.context()
        self.assertEqual(attempt["attempt"], "live")
        self.assertEqual(save, self.good)
        self.assertEqual(attempt["_frame_entries"]["session"], [(self.mirror, 7, "COMBAT", False)])
        self.assertEqual(attempt["_frame_files"], {("session", 7): self.mirror})
        self.good.write_bytes(self.good.read_bytes() + b" ")
        with self.assertRaisesRegex(RuntimeError, "进房存档"):
            self.context()

    def test_no_fallback_to_other_branch_when_live_attempt_or_end_missing(self):
        for subset in (self.actions[3:], self.actions[:2] + self.actions[3:]):
            self.write("combat-actions.jsonl", subset)
            with self.assertRaisesRegex(RuntimeError, "第 2 层"):
                self.context()

    def test_verification_uses_mirror_even_without_any_advisor_directory(self):
        self.stale.unlink()
        _, attempt, _ = self.context()
        digest = dict(session="session", serial=7, seq=1, bodySha=sha256(self.raw[64:]).hexdigest())
        baseline = dict(ok=True, combatStarted=True, combatFinished=True, combatWon=True,
                        stepsRecorded=1, stepsConsumed=1, finalSnapshot=dict(hp=30), frameDigests=[digest])
        result = combat_replay.verify_baseline(baseline, attempt=attempt, frames_root=None)
        self.assertTrue(result["ok"])
        self.assertEqual(result["l3"]["matched"], 1)
        digest["bodySha"] = "0" * 64
        self.assertFalse(combat_replay.verify_baseline(baseline, attempt=attempt, frames_root=None)["ok"])

    def test_unverified_file_never_replaces_a_missing_mirror(self):
        self.mirror.write_bytes(b"corrupt")
        _, attempt, _ = self.context()
        self.assertEqual(attempt["_frame_files"], {})
        result = combat_replay.verify_frame_digests(
            [dict(session="session", serial=7, seq=1, bodySha=sha256(self.stale.read_bytes()[64:]).hexdigest())],
            review.ADVISOR / "frames", files=attempt["_frame_files"])
        self.assertEqual((result["checked"], result["missing"]), (0, 1))

    def test_missing_actions_visible_in_preview_and_no_advisor_only_fight(self):
        journal = run_journal.load(self.root, self.run)
        ledger = journal.filter_combat(combat_actions.load(self.root / "combat-actions.jsonl", self.run))
        preview = combat_steps.preview(ledger, [], None, journal=journal)
        self.assertEqual([(r["combat_attempt"], r["observation"]) for r in preview], [("live", "action_only")])
        rows = [dict(combat=True, floor=2, id="stale"), dict(combat=False, floor=2, id="keep")]
        self.assertEqual(combat_steps.preview({}, rows, None, journal=journal), rows[1:])
        self.assertTrue(any("主线战斗操作" in warning for warning in journal.warnings))

    def test_duplicate_serial_excluded_instead_of_picking_one(self):
        entries = {"session": [(self.mirror, 7, "COMBAT", False), (self.stale, 7, "COMBAT", False)]}
        self.assertEqual(combat_replay.index_frames(entries), {})

    def test_completely_unobserved_fight_precedes_its_journal_only_rewards(self):
        journal = run_journal.load(self.root, self.run)
        ledger = journal.filter_combat(combat_actions.load(self.root / "combat-actions.jsonl", self.run))
        start = journal.order["combat_begin", "live"]
        journal.actions = [dict(stream="reloaded", seq=7, _capture=start - 1),
                           dict(stream="reloaded", seq=8, _capture=start + 1)]
        rows = [dict(combat=False, floor=2, id="event", journal_id="reloaded/7"),
                dict(combat=False, floor=2, id="reward", journal_id="reloaded/8")]
        preview = combat_steps.preview(ledger, rows, None, journal=journal)
        self.assertEqual([r["id"] for r in preview], ["event", "combat/live/action/1", "reward"])
        self.assertEqual(len(rows), 2)

    def test_parallel_workers_can_deserialize_the_bound_journal(self):
        journal = run_journal.load(self.root, self.run)
        ledger = journal.filter_combat(combat_actions.load(self.root / "combat-actions.jsonl", self.run))
        combat_steps.bind_inputs(journal, ledger, review.RecordingBackend(review.search_game()))
        restored = pickle.loads(pickle.dumps(journal))
        self.assertEqual(restored.combat_inputs["session", 7][0]["attempt"], "live")


if __name__ == "__main__":
    unittest.main()
