"""Verify save cursors, action identity and incomplete room reporting without a game installation."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import journal_timeline as jt
import review
import run_journal as j


class JournalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = dict(seed="TEST", start_time=121, win=False)
        self.path = self.root / "run-journal.jsonl"
        self.save = self.root / "verified.save"
        self.save.write_bytes(b"after victory")
        self.sha = hashlib.sha256(self.save.read_bytes()).hexdigest().upper()
        self.records = []
        self.stream = "first"
        self.add("start")

    def add(self, event, **fields):
        n = sum(e["stream"] == self.stream for e in self.records) + 1
        item = dict(schema=1, seed="TEST", start=121, act=0, floor=7,
                    type=event, stream=self.stream, seq=n, **fields)
        self.records.append(item)
        return item

    def action(self, num, **kw):
        return self.add("action", id=num, capturedThrough=self.records[-1]["seq"],
                        kind="CARDREWARD", verb="SKIP", data=dict(type="card", skipped=True), **kw)

    def reload(self, stream, **kw):
        self.stream = stream
        self.add("load", checkpoint=self.sha, **kw)

    def load(self, end=True):
        if end:
            self.add("end", won=False)
        self.path.write_text("".join(json.dumps(e) + "\n" for e in self.records), encoding="utf8")
        return j.load(self.root, self.run)

    def test_async_save_cuts_at_serialization_and_retains_victory(self):
        self.add("combat_begin", attempt="won")
        self.add("combat_end", attempt="won")
        self.action(1)
        self.add("save", checkpoint=self.sha, through=3)
        self.reload("second")
        self.action(1)
        plan = self.load()
        self.assertEqual([e["stream"] for e in plan.actions], ["second"])
        self.assertEqual(plan.discarded, 1)
        self.assertEqual(plan.filter_combat({7: [{"attempt": "won"}, {"attempt": "wrong"}]})[7],
                         [dict(attempt="won")])
        self.assertEqual(plan.checkpoints([self.save]), [self.save])
        self.assertEqual(plan.checkpoints([self.save], ("combat_begin", "won")), [])

    def final_boss(self, hp=8):
        last = dict(map_point_type="boss", rooms=[dict(room_type="boss", model_id="ENCOUNTER.FINAL")],
                    player_stats=[dict(current_hp=hp)])
        self.run.update(win=True, was_abandoned=False, players=[{}], map_point_history=[[{}] * 6 + [last]])
        self.add("combat_begin", attempt="boss")
        self.add("frame", session="first", serial=1, kind="COMBAT", sha=self.sha)
        self.add("frame", session="first", serial=2, kind="CARDSELECT", sha=self.sha)
        ref = dict(attempt="boss", floor=7, act=0, seed="TEST", start=121)
        return {7: [dict(ref, begin=ref, end=dict(ref, won=True, hp=8), won=True, actions=[])]}

    def prepare_boss(self, ledger):
        plan = self.load(False)
        backend = SimpleNamespace(schema=None, vocab=lambda: None)
        jt.prepare(plan, self.run, backend, [], combat_log=plan.filter_combat(ledger))
        return plan

    def test_post_victory_healing_is_verified_and_excluded_before_room_recovery(self):
        earlier = self.action(1)
        ledger = self.final_boss(hp=14)
        self.add("combat_end", attempt="boss", state=dict(hp=8), won=True)
        self.add("frame", session="first", serial=3, kind="REWARD", sha=self.sha)
        self.action(2, serial=0, before=dict(hp=8), after=dict(hp=8)).update(kind="EVENT", verb="CHOOSE_OPTION")
        drink = self.action(3, serial=0, before=dict(hp=8), after=dict(hp=14))
        drink.update(kind="POTION", verb="USE_POTION")
        self.add("end", won=True)
        plan = self.prepare_boss(ledger)
        self.assertEqual(plan.victory["end"]["hp"], 8)
        self.assertEqual(list(plan.frames), [("first", 1), ("first", 2)])
        self.assertEqual([j.identity(e) for e in plan.actions], [j.identity(earlier)])
        self.assertEqual((len(plan.events), len(plan.missing), plan.after_victory), (len(self.records), 1, 2))
        rows = jt.timeline(plan, [], {})
        result = jt.report_summary(plan, dict(points=[], decisions=rows, warnings=[]), True)
        self.assertEqual((result["journal"]["committed"], result["journal"]["after_victory"]), (1, 2))
        with self.assertRaises(j.JournalError):
            jt.report_summary(plan, dict(points=[], decisions=[], warnings=[]), True)
        for change in (dict(before=dict(hp=7)), dict(after=dict(hp=13)), dict(capturedThrough=3)):
            with self.subTest(change=change), patch.dict(drink, change):
                plan = self.prepare_boss(ledger)
                self.assertIsNone(plan.victory)
                self.assertEqual(len(plan.actions), 3)

    def test_finished_boss_reload_needs_the_actual_checkpoint_and_never_revives_the_old_branch(self):
        ledger = self.final_boss()
        folder = self.root / "checkpoints" / ("121-" + hashlib.sha256(b"TEST").hexdigest()[:16].upper())
        folder.mkdir(parents=True)
        save = folder / "act-01-room-07-finished-room-test.save"
        data = dict(start_time=121, rng=dict(seed="TEST"), current_act_index=0, players=[dict(current_hp=8)],
                    map_point_history=self.run["map_point_history"],
                    pre_finished_room=dict(room_type="boss", is_pre_finished=True, encounter_id="ENCOUNTER.FINAL"))
        saved = self.add("save", checkpoint=self.sha, through=4)
        self.add("combat_end", attempt="boss", state=dict(hp=8), won=True)
        self.action(1)
        self.reload("second")
        loaded = self.records[-1]
        self.add("frame", session="second", serial=1, kind="REWARD", sha=self.sha)
        self.add("end", won=True)
        for change in (dict(start_time=122), dict(players=[dict(current_hp=9)]), dict(pre_finished_room=None),
                       dict(rng=dict(seed="OTHER")), dict(current_act_index=1), {}):
            with self.subTest(change=change):
                save.write_text(json.dumps(dict(data, **change)), encoding="utf8")
                loaded["checkpoint"] = saved["checkpoint"] = hashlib.sha256(save.read_bytes()).hexdigest()
                plan = self.prepare_boss(ledger)
                self.assertEqual(bool(plan.victory), not change)
                self.assertEqual(("second", 1) in plan.frames, bool(change))
                self.assertEqual((plan.discarded, plan.after_victory), (1, 0))
                self.assertFalse(plan.actions)
        save.write_bytes(b"changed")
        self.assertIsNone(self.prepare_boss(ledger).victory)

    def test_contradictory_or_missing_boss_end_does_not_hide_any_actions(self):
        ledger = self.final_boss()
        end = self.add("combat_end", attempt="boss", state=dict(hp=8), won=True)
        self.action(1, before=dict(hp=8), after=dict(hp=8))
        self.add("end", won=True)
        for change in (dict(state=dict(hp=7)), dict(won=False), dict(attempt="other"), dict(type="gap"), {}):
            with self.subTest(change=change), patch.dict(end, change):
                plan = self.prepare_boss(ledger if change else {})
                self.assertIsNone(plan.victory)
                self.assertEqual((len(plan.actions), plan.after_victory), (1, 0))
                self.assertTrue(any("无法核实" in text for text in plan.warnings))

    def test_repeated_retries_before_fight_exclude_abandoned_attempts_and_claims(self):
        self.add("save", checkpoint=self.sha, through=1)
        self.add("combat_begin", attempt="abandoned")
        self.action(1)
        self.reload("again")
        self.add("combat_begin", attempt="abandoned2")
        self.action(2)
        self.reload("third")
        self.add("combat_begin", attempt="kept")
        plan = self.load()
        self.assertEqual(plan.discarded, 2)
        self.assertEqual(plan.attempts[7], ["kept"])
        self.assertEqual(plan.filter_combat({7: [dict(attempt="abandoned2")]}), {})
        self.assertTrue(plan.warnings)

    def test_same_bytes_at_different_cursors_require_exact_parent(self):
        self.action(1)
        self.add("save", checkpoint=self.sha, through=2)
        self.action(2)
        self.add("save", checkpoint=self.sha, through=4)
        self.reload("second")
        with self.assertRaisesRegex(j.JournalError, "唯一"):
            self.load()
        self.records[-2].update(parentStream="first", through=2)
        self.assertEqual([e["id"] for e in self.load(False).actions], [1])

    def test_missing_end_sequence_break_and_wrong_run_are_rejected(self):
        with self.assertRaisesRegex(j.JournalError, "结束"):
            self.load(False)
        self.action(2)["seq"] += 1
        with self.assertRaisesRegex(j.JournalError, "序号"):
            self.load()
        with self.assertRaisesRegex(j.JournalError, "缺少"):
            j.load(self.root, dict(seed="another", start_time=121))
        self.assertEqual(j.recorded_runs(self.root), {("TEST", 121)})

    def test_late_checkpoints_and_newer_unrelated_files_cannot_win(self):
        fake = self.root / "newer.save"
        fake.write_bytes(b"abandoned")
        self.add("frame", session="abc", serial=3, sha=self.sha)
        self.add("save", checkpoint=self.sha, through=2)
        self.add("frame", session="abc", serial=4, sha=self.sha)
        self.add("save", checkpoint=hashlib.sha256(fake.read_bytes()).hexdigest(), through=4)
        plan = self.load()
        self.assertEqual(plan.checkpoints([fake, self.save], ("abc", 3)), [self.save])

    def test_rejected_stale_frame_can_be_replaced_only_with_exact_mirror(self):
        self.add("frame", session="abc", serial=3, kind="REST", sha=self.sha, peek=True)
        folder = self.root / "abc"
        folder.mkdir()
        (folder / "3-Rest.bin").write_bytes(b"wrong")
        plan = self.load()
        self.assertFalse(plan.entries(folder))
        mirror = self.root / "observations/first/2.bin"
        mirror.parent.mkdir(parents=True)
        mirror.write_bytes(self.save.read_bytes())
        self.assertEqual(plan.entries(folder), [(mirror, 3, "REST", True)])

    def test_coverage_and_warnings_require_two_complete_outer_options(self):
        plan = self.load()
        single = dict(win=.7, targets=[dict(win=.6), dict(win=.7)])
        for kind in ("choice", "route"):
            for options, status, valued in [
                ([], "", 0), ([single], "", 0), ([single, dict(win=None)], "", 0),
                ([single, dict(win=.5)], "重放中断", 0), ([single, dict(win=0.)], "", 1),
            ]:
                with self.subTest(kind=kind, options=options, status=status):
                    point = dict(review_kind=kind, review_source="s:1", floor=4, choice_results=options,
                                 replay_status=status, comparison="uncertain")
                    points = [point, dict(point, review_kind="action", review_source="s:2")]
                    result = jt.report_summary(plan, dict(points=points, decisions=[], warnings=[]), True)
                    self.assertEqual(result["journal"]["choices"], 1)
                    self.assertEqual(result["journal"]["valued"], valued)
                    self.assertEqual(bool(review.alternative_warning(points)), not valued)
                    self.assertFalse(review.alternative_warning(points, set()))

    def test_missing_skip_survives_as_unvalued_point(self):
        action = self.action(1)
        plan = self.load()
        backend = SimpleNamespace(schema=None, vocab=lambda: None)
        jt.prepare(plan, self.run, backend, [])
        rows = jt.timeline(plan, [], {})
        result = review.assemble_report(self.run, self.root / "121.run", [], [], rows, [],
                                        combat_log={}, journal=plan)
        jt.report_summary(plan, result, True)
        self.assertEqual(result["journal"]["unverified"], 1)
        point, = result["points"]
        self.assertEqual(point["review_label"], "跳过卡牌奖励")
        self.assertEqual(point["review_source"], "action/" + j.identity(action))
        self.assertIsNone(point["pwin"])
        self.assertFalse(point["choice_results"])
        self.assertTrue(point["replay_status"])
        result["decisions"] *= 2
        with self.assertRaises(j.JournalError):
            jt.report_summary(plan, result, True)

    def test_before_cursor_excludes_future_repeated_options(self):
        for sn in (1, 2):
            self.add("frame", session="a", serial=sn, kind="CARDREWARD", sha=self.sha)
        self.action(1, session="a", serial=0)["capturedThrough"] = 2
        plan = self.load()
        frame = SimpleNamespace(gvals=[0])
        backend = SimpleNamespace(schema=SimpleNamespace(G=SimpleNamespace(IN_COMBAT=0)))
        entries = {("a", n): (frame, (None, n, "CARDREWARD", False)) for n in (1, 2)}
        with patch("journal_bind.match_action", return_value=0):
            jt._bind(plan, entries, backend, None)
        self.assertEqual(list(plan.bindings), [("a", 1)])
        actual, picked = jt.action_for(plan, Path("a"), 1, frame, "CARDREWARD",
                                       dict(chosen=1, chosen_label="错误"), 1, backend.schema)
        self.assertEqual(picked, 0)
        self.assertNotIn("chosen_label", actual)
        self.assertIn(("a", 1), plan.conflicts)

    def test_same_target_without_unique_anchor_is_never_guessed(self):
        for sn in (1, 2):
            self.add("frame", session="a", serial=sn, kind="CARDREWARD", sha=self.sha)
        self.action(1)
        plan = self.load()
        backend = SimpleNamespace(schema=SimpleNamespace(G=SimpleNamespace(IN_COMBAT=0)))
        entries = {k: (SimpleNamespace(gvals=[0]), (None, k[1], "CARDREWARD", False)) for k in plan.frames}
        with patch("journal_bind.match_action", return_value=0):
            jt._bind(plan, entries, backend, None)
        self.assertFalse(plan.bindings)
        self.assertEqual(len(plan.missing), 1)

    def test_missing_pair_is_published_atomically_only_after_host_and_next_observation_agree(self):
        import journal_replay
        self.add("frame", session="a", serial=1, kind="REWARD", sha=self.sha)
        prior = self.action(1)
        self.action(2)
        self.action(3)
        self.add("frame", session="a", serial=2, kind="REWARD", sha=self.sha)
        plan = self.load()
        plan.bindings["a", 1] = prior, 0
        plan.sources[j.identity(prior)] = "a", 1
        for e in plan.actions[1:]:
            plan.missing[j.identity(e)] = "no observation"
        def frame(payload):
            return SimpleNamespace(kind=5, episode_id=20, vocab_hash=5, gvals=[0],
                                   payload=bytes(64) + payload, relic_digest="A" * 64)
        observed = {("a", n): (frame(payload), (None, n, "REWARD", False))
                    for n, payload in enumerate((b"start", b"end"), 1)}
        schema = SimpleNamespace(Kind=lambda k: SimpleNamespace(name="CARD_REWARD"),
                                 G=SimpleNamespace(IN_COMBAT=0), H=SimpleNamespace(EPISODE_ID=2), GLOBAL_OFFSET=64)
        def decode(payload):
            return SimpleNamespace(kind=5, payload=payload, episode_id=int.from_bytes(payload[8:12], "little"))
        backend = SimpleNamespace(schema=schema, vocab=lambda: None, decode=decode)
        frames = [None, frame(b"one"), frame(b"two"), frame(b"wrong result")]
        frames[1].episode_id = frames[2].episode_id = 777
        replay = SimpleNamespace(floors={}, _locate=lambda *args: (self.save, []),
                                 _native=lambda backend, file, actions: frames[len(actions)])
        with patch("journal_replay.match_action", return_value=1), patch("journal_replay.verify_state", return_value=True):
            journal_replay.recover(plan, observed, replay, lambda: backend, lambda: None)
            self.assertEqual(len(plan.missing), 2)
            self.assertFalse(plan.synthetic)
            frames[-1] = frame(b"end")
            frames[-1].relic_digest = "F" * 64
            journal_replay.recover(plan, observed, replay, lambda: backend, lambda: None)
            self.assertFalse(plan.synthetic)
            frames[-1] = frame(b"end")
            journal_replay.recover(plan, observed, replay, lambda: backend, lambda: None)
        self.assertFalse(plan.missing)
        self.assertEqual(len(plan.synthetic), 2)
        ordered = sorted(observed, key=plan.order.get)
        self.assertEqual([observed[k][0].payload[64:] for k in ordered], [b"start", b"one", b"two", b"end"])
        for key in plan.synthetic:
            restored, entry = observed[key]
            self.assertEqual(restored.episode_id, 20)
            self.assertEqual(restored.relic_digest, "A" * 64)
            self.assertEqual(restored.payload, entry[0].read_bytes())
        self.assertFalse(replay.floors)

    def test_child_completes_first_without_reversing_the_menu(self):
        self.action(2, parent=1)
        self.action(1)["capturedThrough"] = 1
        self.assertEqual([e["id"] for e in self.load().actions], [1, 2])


if __name__ == "__main__":
    unittest.main()
