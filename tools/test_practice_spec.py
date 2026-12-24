"""Unit tests for practice_spec.py (PracticeLaunchSpec builder)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

BRIDGE = Path(__file__).resolve().parent.parent / "SpireReviewInGame" / "bridge"
if str(BRIDGE) not in sys.path:
    sys.path.insert(0, str(BRIDGE))

import practice_spec


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _make_run(seed: str = "SEED123", start_time: int = 1700000000, *, game_mode: str = "standard", event_keys: list[str] | None = None) -> dict:
    floor_entry = {"player_stats": [{"event_choices": [{"title": {"key": k}} for k in (event_keys or [])]}]}
    return {
        "seed": seed,
        "start_time": start_time,
        "game_mode": game_mode,
        "ascension": 10,
        "players": [{"character": "IRONCLAD"}],
        "map_point_history": [[{}, floor_entry]],
    }


def _make_save(act: int, visited_count: int, *, finished: bool = False) -> dict:
    save = {
        "current_act_index": act,
        "map_point_history": [[{} for _ in range(visited_count)]],
        "players": [{"relics": []}],
    }
    if finished:
        save["pre_finished_room"] = {"room_type": "Monster"}
    return save


class PracticeSpecTests(unittest.TestCase):
    def test_unobserved_input_keeps_real_attempt_and_separate_history_boundary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run = _write_json(root / "run.json", _make_run())
        _write_json(root / "act-01-room-02-room-entry-test.save", _make_save(0, 1))
        base = dict(schema=1, attempt="final", combat=1, seed="SEED123", start=1700000000, act=0, floor=2, hp=70)
        records = [dict(base, type="combat_begin", session="prior", serial=90)]
        for seq, verb in enumerate(["use_potion", "play_card", "end_turn"], 1):
            records.append(dict(base, type="action", seq=seq, round=1, verb=verb, data={},
                                session="prior" if seq < 3 else "current", serial=0 if seq < 3 else 91))
        log = root / "actions.jsonl"
        log.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
        folder = root / "frames" / "current"
        folder.mkdir(parents=True)
        proof = folder / "00091-Combat.bin"
        proof.write_bytes(b"for verification only")

        def launch(**kwargs):
            return practice_spec.build_practice_spec(run, kind="combat", floor=2, actions_path=log,
                                                     archive_dir=root, frames_root=folder.parent, **kwargs)

        for seq in (0, 1, 2):
            with mock.patch.object(practice_spec, "_extract_frame_combat_summary") as read:
                spec = launch(target_seq=seq, attempt_id="final" if seq else "")
                read.assert_not_called()
            self.assertTrue(spec["ok"], spec)
            combat = spec["combat"]
            self.assertEqual((combat["advisorSession"], combat["advisorSerial"]), ("", 0))
            self.assertEqual((combat["replayAnchorSession"], combat["replayAnchorSerial"]), ("current", 91))
            self.assertEqual(combat["boundaryKind"], "BeforeAction" if seq else "TurnStart")
            self.assertTrue(combat["replayBurst"])
            self.assertEqual([a["seq"] for a in combat["prefixActions"]], [1] if seq == 2 else [])
        self.assertFalse(launch(target_seq=1, attempt_id="previous")["ok"])
        self.assertFalse(launch(target_seq=1, turn=2)["ok"])
        proof.unlink()
        self.assertFalse(launch(target_seq=1)["ok"])
        self.assertTrue(launch()["combat"]["advisorError"])

    def test_room_entry_and_finished_room_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run())
            ckpt_dir = root / "ckpts"
            # Floor 2 room-entry has 1 visited room; floor 2 finished-room has 2 visited rooms
            entry_save = _write_json(ckpt_dir / "act-01-room-02-room-entry-aaa.save", _make_save(0, 1, finished=False))
            fin_save = _write_json(ckpt_dir / "act-01-room-02-finished-room-bbb.save", _make_save(0, 2, finished=True))

            spec_entry = practice_spec.build_practice_spec(run_path, kind="room", floor=2, post_room=False, archive_dir=ckpt_dir)
            self.assertTrue(spec_entry["ok"])
            self.assertEqual(Path(spec_entry["checkpointPath"]), entry_save)
            self.assertFalse(spec_entry["postRoom"])

            spec_fin = practice_spec.build_practice_spec(run_path, kind="room", floor=2, post_room=True, archive_dir=ckpt_dir)
            self.assertTrue(spec_fin["ok"])
            self.assertEqual(Path(spec_fin["checkpointPath"]), fin_save)
            self.assertTrue(spec_fin["postRoom"])

            spec_missing = practice_spec.build_practice_spec(run_path, kind="room", floor=5, post_room=False, archive_dir=ckpt_dir)
            self.assertFalse(spec_missing["ok"])
            self.assertIn("缺少", spec_missing["error"])

    def test_unsupported_mode_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run(game_mode="blitz"))
            ckpt_dir = root / "ckpts"
            _write_json(ckpt_dir / "act-01-room-01-room-entry-aaa.save", _make_save(0, 0, finished=False))
            spec = practice_spec.build_practice_spec(run_path, kind="room", floor=1, archive_dir=ckpt_dir)
            self.assertFalse(spec["ok"])
            self.assertIn("Blitz", spec["error"])

    def test_combat_slicing_by_turn_step_and_seq_with_event_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run(event_keys=["EV.FIGHT_OPTION"]))
            ckpt_dir = root / "ckpts"
            _write_json(ckpt_dir / "act-01-room-02-room-entry-aaa.save", _make_save(0, 1, finished=False))

            actions_log = root / "combat-actions.jsonl"
            records = [
                {"schema": 1, "type": "combat_begin", "attempt": "att1", "combat": 1, "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "hp": 70},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 1, "verb": "play_card", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70, "preEnergy": 3, "preBlock": 0, "data": {"cardId": "STRIKE"}},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 2, "verb": "choice_result", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70, "data": {"indexes": [0]}},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 3, "verb": "end_turn", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 4, "verb": "play_card", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 2, "hp": 64, "preEnergy": 3, "preBlock": 0, "data": {"cardId": "DEFEND"}},
            ]
            actions_log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            # Turn 2 start -> prefix has seq 1..3
            spec_t2 = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=2, step=0, archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertTrue(spec_t2["ok"])
            self.assertEqual(len(spec_t2["eventPrefixSteps"]), 1)
            self.assertEqual(spec_t2["eventPrefixSteps"][0]["label"], "EV.FIGHT_OPTION")
            self.assertEqual(spec_t2["combat"]["attemptId"], "att1")
            self.assertEqual(spec_t2["combat"]["boundaryKind"], "TurnStart")
            self.assertEqual([a["seq"] for a in spec_t2["combat"]["prefixActions"]], [1, 2, 3])
            self.assertEqual(spec_t2["expectedState"]["hp"], 64)
            self.assertEqual(spec_t2["expectedState"]["energy"], 3)

            # Target PendingChoice by seq=2 -> prefix has only seq 1
            spec_choice = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, target_seq=2, archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertTrue(spec_choice["ok"])
            self.assertEqual(spec_choice["combat"]["boundaryKind"], "PendingChoice")
            self.assertEqual([a["seq"] for a in spec_choice["combat"]["prefixActions"]], [1])

            # Missing combat actions when turn > 1 -> explicit failure
            spec_missing = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=2, archive_dir=ckpt_dir, actions_path=root / "none.jsonl"
            )
            self.assertFalse(spec_missing["ok"])
            self.assertIn("combat-actions.jsonl", spec_missing["error"])

    def test_combat_advisor_session_serial_mapping_and_mid_reward_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run())
            ckpt_dir = root / "ckpts"
            _write_json(ckpt_dir / "act-01-room-02-room-entry-aaa.save", _make_save(0, 1, finished=False))
            _write_json(ckpt_dir / "act-01-room-02-finished-room-bbb.save", _make_save(0, 2, finished=True))

            # Two fast actions share serial=101 -> frame 101 maps right before seq 1
            actions_log = root / "combat-actions.jsonl"
            records = [
                {"schema": 1, "type": "combat_begin", "attempt": "att1", "combat": 1, "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "hp": 70, "session": "s1", "serial": 100},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 1, "verb": "play_card", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70, "preEnergy": 3, "preBlock": 0, "session": "s1", "serial": 101, "data": {"cardId": "STRIKE"}},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 2, "verb": "play_card", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70, "preEnergy": 2, "preBlock": 0, "session": "s1", "serial": 101, "data": {"cardId": "DEFEND"}},
                {"schema": 1, "type": "action", "attempt": "att1", "combat": 1, "seq": 3, "verb": "choice_result", "seed": "SEED123", "start": 1700000000, "act": 0, "floor": 2, "round": 1, "hp": 70, "session": "s1", "serial": 102, "data": {"indexes": [0]}},
            ]
            actions_log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            spec_burst = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=1, advisor_session="s1", advisor_serial=101,
                archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertTrue(spec_burst["ok"])
            self.assertEqual(spec_burst["combat"]["targetSeq"], 1)
            self.assertEqual(spec_burst["combat"]["boundaryKind"], "BeforeAction")
            self.assertEqual(spec_burst["combat"]["prefixActions"], [])
            self.assertFalse(spec_burst["combat"]["replayBurst"])
            second = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=1, target_seq=2,
                advisor_session="s1", advisor_serial=101, archive_dir=ckpt_dir, actions_path=actions_log,
            )
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["combat"]["targetSeq"], 2)
            self.assertEqual([a["seq"] for a in second["combat"]["prefixActions"]], [1])
            self.assertTrue(second["combat"]["replayBurst"])
            self.assertEqual(second["expectedState"]["energy"], 2)
            for wrong in ({"advisor_session": "another"}, {"advisor_serial": 102}, {"turn": 2}):
                identity = dict(advisor_session="s1", advisor_serial=101, turn=1)
                identity.update(wrong)
                invalid = practice_spec.build_practice_spec(
                    run_path, kind="combat", floor=2, target_seq=2, **identity,
                    archive_dir=ckpt_dir, actions_path=actions_log,
                )
                self.assertFalse(invalid["ok"])

            spec_pending = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=1, advisor_session="s1", advisor_serial=102,
                archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertTrue(spec_pending["ok"])
            self.assertEqual(spec_pending["combat"]["targetSeq"], 3)
            self.assertTrue(spec_pending["combat"]["advisorError"])
            self.assertEqual(spec_pending["advisorSerial"], 0)
            self.assertEqual(spec_pending["combat"]["boundaryKind"], "PendingChoice")
            self.assertEqual([a["seq"] for a in spec_pending["combat"]["prefixActions"]], [1, 2])

            spec_unmapped = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=1, advisor_session="other_sess", advisor_serial=999,
                archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertFalse(spec_unmapped["ok"])
            self.assertIn("无法精确映射", spec_unmapped["error"])

            # Same session & same round but non-matching serial (e.g. 100 vs 101) must NOT fuzzy-match forward
            spec_gap = practice_spec.build_practice_spec(
                run_path, kind="combat", floor=2, turn=1, advisor_session="s1", advisor_serial=100,
                archive_dir=ckpt_dir, actions_path=actions_log
            )
            self.assertFalse(spec_gap["ok"])
            self.assertIn("无法精确映射", spec_gap["error"])

            # Mid-reward prefix from reward-actions.jsonl (real snake_case format)
            reward_log = root / "reward-actions.jsonl"
            r_recs = [
                {"seq": 1, "seed": "SEED123", "start": 1700000000, "floor": 2, "type": "gold", "amount": 28, "session": "s1", "open_frame": 200, "time": 1},
                {"seq": 2, "seed": "SEED123", "start": 1700000000, "floor": 2, "type": "card", "id": "HOLOGRAM", "session": "s1", "open_frame": 202, "card_frame": 203, "time": 2, "cards": [{"id": "HOLOGRAM", "upgrade": 0}]},
                {"seq": 3, "seed": "SEED123", "start": 1700000000, "floor": 2, "type": "card", "id": "DEFRAGMENT", "session": "s1", "open_frame": 205, "card_frame": 206, "time": 3, "cards": [{"id": "DEFRAGMENT", "upgrade": 0}]},
            ]
            reward_log.write_text("\n".join(json.dumps(dict(r, instance="test")) for r in r_recs) + "\n", encoding="utf-8")

            # Create matching target frame file for s1:206 so post_room frame existence check passes
            frames_dir = root / "frames"
            (frames_dir / "s1").mkdir(parents=True, exist_ok=True)
            (frames_dir / "s1" / "00206-CardReward.bin").write_bytes(b"")

            # Target review_source is card_frame=206 (DEFRAGMENT's open_frame=205 < 206, must NOT consume DEFRAGMENT itself)
            with mock.patch.object(practice_spec, "_extract_frame_room_summary", return_value={}):
                spec_card_rw = practice_spec.build_practice_spec(
                    run_path, kind="room", floor=2, post_room=True, review_source="s1:206", review_category="card",
                    archive_dir=ckpt_dir, reward_log_path=reward_log, frames_root=frames_dir
                )
            self.assertTrue(spec_card_rw["ok"])
            self.assertEqual([s["kind"] for s in spec_card_rw["roomPrefixSteps"]], ["RewardClaim", "RewardClaim", "OpenCardReward"])
            self.assertEqual(spec_card_rw["roomPrefixSteps"][0]["label"], "GoldReward")
            self.assertEqual(spec_card_rw["roomPrefixSteps"][0]["amount"], 28)
            self.assertEqual(spec_card_rw["roomPrefixSteps"][1]["label"], "CardReward")
            self.assertEqual(spec_card_rw["roomPrefixSteps"][1]["subLabel"], "HOLOGRAM")
            self.assertEqual(len(spec_card_rw["checkpointHash"]), 64)

            # Missing session on post_room=True must also be explicitly rejected (regression)
            spec_post_missing = practice_spec.build_practice_spec(
                run_path, kind="room", floor=2, post_room=True, review_source="missing:101", review_category="card",
                archive_dir=ckpt_dir, reward_log_path=reward_log, frames_root=frames_dir
            )
            self.assertFalse(spec_post_missing["ok"])
            self.assertIn("missing", spec_post_missing["error"])

    def test_melted_relic_missing_frame_explicitly_rejected_and_room_summary_populated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run())
            ckpt_dir = root / "ckpts"
            # Save with melted wax relic but no recorded frames -> must fail explicitly
            melted_save = _make_save(0, 1, finished=False)
            melted_save["players"][0]["relics"] = [{
                "id": "RELIC.BLOOD_VIAL",
                "props": {"bools": [{"name": "IsWax", "value": True}, {"name": "IsMelted", "value": True}]},
            }]
            _write_json(ckpt_dir / "act-01-room-02-room-entry-melted.save", melted_save)

            spec_fail = practice_spec.build_practice_spec(
                run_path, kind="room", floor=2, archive_dir=ckpt_dir, frames_root=root / "empty-frames"
            )
            self.assertFalse(spec_fail["ok"])
            self.assertIn("熔化蜡制遗物", spec_fail["error"])

            # Normal save on floor 3 populates full out-of-combat expectedState summary
            normal_save = _make_save(0, 2, finished=False)
            normal_save["players"][0].update({
                "current_hp": 62,
                "max_hp": 75,
                "gold": 120,
                "deck": [{}, {}, {}],
                "relics": [{"id": "RELIC.CRACKED_CORE"}],
                "potions": [{"id": "POTION.FIRE_POTION"}],
            })
            _write_json(ckpt_dir / "act-01-room-03-room-entry-norm.save", normal_save)
            spec_ok = practice_spec.build_practice_spec(
                run_path, kind="room", floor=3, archive_dir=ckpt_dir, frames_root=root / "empty-frames"
            )
            self.assertTrue(spec_ok["ok"])
            exp = spec_ok["expectedState"]
            self.assertEqual(exp["hp"], 62)
            self.assertEqual(exp["maxHp"], 75)
            self.assertEqual(exp["gold"], 120)
            self.assertEqual(exp["deckCount"], 3)
            self.assertEqual(exp["relicCount"], 1)
            self.assertEqual(exp["potions"], ["FIRE_POTION"])

            # Floor 1 A10 room-entry save without .bin frame omits pre-entry HP (Ascension entry HP loss)
            f1_save = _make_save(0, 0, finished=False)
            f1_save["players"][0].update({"current_hp": 66, "max_hp": 66, "gold": 99})
            _write_json(ckpt_dir / "act-01-room-01-room-entry-f1.save", f1_save)
            spec_f1 = practice_spec.build_practice_spec(
                run_path, kind="room", floor=1, archive_dir=ckpt_dir, frames_root=root / "empty-frames"
            )
            self.assertTrue(spec_f1["ok"])
            self.assertNotIn("hp", spec_f1["expectedState"])
            self.assertEqual(spec_f1["expectedState"]["maxHp"], 66)

    def test_missing_session_and_rerolled_or_multipick_reward_explicitly_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_path = _write_json(root / "run.json", _make_run())
            ckpt_dir = root / "ckpts"
            _write_json(ckpt_dir / "act-01-room-02-room-entry-aaa.save", _make_save(0, 1, finished=False))
            _write_json(ckpt_dir / "act-01-room-02-finished-room-bbb.save", _make_save(0, 2, finished=True))

            # Explicit review_source with missing session directory must fail instead of returning ok=True
            spec_no_sess = practice_spec.build_practice_spec(
                run_path, kind="room", floor=2, post_room=False, review_source="nonexistent-sess:123",
                archive_dir=ckpt_dir, frames_root=root / "empty-frames"
            )
            self.assertFalse(spec_no_sess["ok"])
            self.assertIn("nonexistent-sess", spec_no_sess["error"])

            # Create matching target frame file for s1:205 in reroll/multipick tests
            frames_dir = root / "frames"
            (frames_dir / "s1").mkdir(parents=True, exist_ok=True)
            (frames_dir / "s1" / "00205-CardReward.bin").write_bytes(b"")

            # Rerolled prior reward must fail explicitly
            rw_reroll = root / "rw_reroll.jsonl"
            rw_reroll.write_text(
                json.dumps({"instance": "test", "time": 1, "seq": 1, "seed": "SEED123", "start": 1700000000, "floor": 2, "type": "card", "rerolled": True, "session": "s1", "open_frame": 200, "card_frame": 201, "cards": [{"id": "STRIKE", "upgrade": 0}]}) + "\n",
                encoding="utf-8",
            )
            spec_rr = practice_spec.build_practice_spec(
                run_path, kind="room", floor=2, post_room=True, review_source="s1:205", review_category="card",
                archive_dir=ckpt_dir, reward_log_path=rw_reroll, frames_root=frames_dir
            )
            self.assertFalse(spec_rr["ok"])
            self.assertIn("重随", spec_rr["error"])

            # Multi-card prior reward must fail explicitly
            rw_multi = root / "rw_multi.jsonl"
            rw_multi.write_text(
                json.dumps({"instance": "test", "time": 1, "seq": 1, "seed": "SEED123", "start": 1700000000, "floor": 2, "type": "card", "rerolled": False, "session": "s1", "open_frame": 200, "card_frame": 201, "cards": [{"id": "STRIKE", "upgrade": 0}, {"id": "DEFEND", "upgrade": 0}]}) + "\n",
                encoding="utf-8",
            )
            spec_mp = practice_spec.build_practice_spec(
                run_path, kind="room", floor=2, post_room=True, review_source="s1:205", review_category="card",
                archive_dir=ckpt_dir, reward_log_path=rw_multi, frames_root=frames_dir
            )
            self.assertFalse(spec_mp["ok"])
            self.assertIn("多选", spec_mp["error"])

    def test_extract_reward_prefix_merges_discard_potion_in_serial_order(self):
        from types import SimpleNamespace
        from unittest import mock

        class _Schema:
            class G:
                TOTAL_FLOOR = 0
            class Kind:
                MAP = 1
                REWARD = 4
                CARD_REWARD = 5
            class Table:
                ACTIONS = 0
                POTIONS = 1
            class ActionCol:
                VERB = 0
                SRC_TABLE = 1
                SRC_ROW = 2
            class PotionCol:
                POTION_ID = 0
                SLOT = 1
                ZONE = 2
            class ItemZone:
                OWNED = 1
            class Verb:
                DISCARD_POTION = 5
                USE_POTION = 6
                CHOOSE_OPTION = 11

        class _Vocab:
            def name(self, cat, idx):
                return {("potion", 42): "CLARITY", ("potion", 77): "FRUIT_JUICE"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor, kind, ep=1, actions=None, potions=None):
                self.gvals = [floor]
                self.kind = kind
                self.episode_id = ep
                self._actions = actions or []
                self._potions = potions or []
                self.n_actions = len(self._actions)
            def table(self, t):
                return self._actions if t == _Schema.Table.ACTIONS else self._potions

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sess_dir = root / "frames" / "sess-1"
            sess_dir.mkdir(parents=True, exist_ok=True)
            ledger = SimpleNamespace(claims=[
                {"floor": 7, "session": "sess-1", "open_frame": 720, "card_frame": 0, "type": "gold", "amount": 20},
                {"floor": 7, "session": "sess-1", "open_frame": 723, "card_frame": 724, "type": "card", "cards": [{"id": "SPUR", "upgrade": 0}]},
                {"floor": 7, "session": "sess-1", "open_frame": 726, "card_frame": 0, "type": "potion", "id": "TOUCH_OF_INSANITY"},
            ])
            entries = [
                (sess_dir / "00725-Reward.bin", 725, "REWARD", False),
                (sess_dir / "00726-Reward.bin", 726, "REWARD", False),
                (sess_dir / "00727-Reward.bin", 727, "REWARD", False),
            ]
            stream = [
                (725, None, False, _Frame(7, _Schema.Kind.REWARD, actions=[[5, 1, 0]], potions=[[42, 0, 1]]), True, 0),
                (726, None, False, _Frame(7, _Schema.Kind.REWARD, actions=[[6, 1, 0]], potions=[[77, 1, 1]]), True, 0),
                (727, None, False, _Frame(7, _Schema.Kind.REWARD, actions=[[11, 0, 0]]), True, 0),
            ]
            with mock.patch.object(practice_spec.review, "frame_files", return_value=entries), \
                 mock.patch.object(practice_spec.review, "picked_actions", return_value={}), \
                 mock.patch.object(practice_spec.review, "recorded_decisions", return_value=stream):
                steps = practice_spec._extract_reward_prefix_steps(
                    ledger, 7, "sess-1", 727, "reward", frames_root=root / "frames", backend=_Backend()
                )
            self.assertEqual(
                [(s["kind"], s.get("label"), s.get("index")) for s in steps],
                [
                    ("RewardClaim", "GoldReward", -1),
                    ("RewardClaim", "CardReward", -1),
                    ("DiscardPotion", "CLARITY", 0),
                    ("UsePotion", "FRUIT_JUICE", 1),
                    ("RewardClaim", "PotionReward", -1),
                ],
            )

    def test_validate_turn_start_advisor_frame_rejects_stale_and_auto(self):
        from unittest import mock

        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Kind:
                MAP = 1
                COMBAT = 2

        class _Frame:
            def __init__(self, floor, kind, in_combat=1, combat_round=1):
                self.gvals = [floor, in_combat, combat_round]
                self.kind = kind

        class _Backend:
            schema = _Schema
            def __init__(self, mapping):
                self._mapping = mapping
            def decode(self, raw: bytes):
                return self._mapping[raw]

        with tempfile.TemporaryDirectory() as td:
            frames_root = Path(td)
            sess_dir = frames_root / "sess-1"
            sess_dir.mkdir(parents=True, exist_ok=True)
            f_map = sess_dir / "00894-Map.bin"
            f_auto = sess_dir / "00895-Combat-auto.bin"
            f_combat = sess_dir / "00896-Combat.bin"
            f_prev_round = sess_dir / "00898-Combat.bin"
            for f, b in [(f_map, b"map"), (f_auto, b"auto"), (f_combat, b"combat"), (f_prev_round, b"prev")]:
                f.write_bytes(b)
            entries = [
                (f_map, 894, "MAP", False),
                (f_auto, 895, "COMBAT", True),
                (f_combat, 896, "COMBAT", False),
                (f_prev_round, 898, "COMBAT", False),
            ]
            be = _Backend({
                b"map": _Frame(48, 1, in_combat=0, combat_round=0),
                b"auto": _Frame(49, 2, in_combat=1, combat_round=1),
                b"combat": _Frame(49, 2, in_combat=1, combat_round=4),
                b"prev": _Frame(49, 2, in_combat=1, combat_round=3),
            })
            with mock.patch.object(practice_spec.review, "frame_files", return_value=entries):
                self.assertIsNone(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 894, 49, target_turn=1, backend=be))
                self.assertIsNone(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 895, 49, target_turn=1, backend=be))
                self.assertIsNone(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 898, 49, target_turn=4, backend=be))
                self.assertEqual(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 896, 49, target_turn=4, backend=be), f_combat)
                # target_turn=0 (shared_with_prefix / ReplayBurst) permits previous-round combat frame,
                # while still rejecting prior-floor MAP and -auto.bin frames.
                self.assertEqual(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 898, 49, target_turn=0, backend=be), f_prev_round)
                self.assertIsNone(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 894, 49, target_turn=0, backend=be))
                self.assertIsNone(practice_spec._validate_turn_start_advisor_frame(frames_root, "sess-1", 895, 49, target_turn=0, backend=be))

    def test_special_card_reward_extraction_and_matching(self):
        from types import SimpleNamespace
        import reward_actions

        ledger = SimpleNamespace(claims=[{
            "floor": 20, "session": "s1", "open_frame": 20779, "card_frame": 0,
            "type": "special_card", "id": "EQUILIBRIUM",
            "cards": [{"id": "EQUILIBRIUM", "upgrade": 1}],
        }])
        steps = practice_spec._extract_reward_prefix_steps(ledger, 20, "s1", 20780, "reward")
        self.assertEqual(len(steps), 1)
        self.assertEqual(
            (steps[0]["kind"], steps[0]["label"], steps[0]["rewardId"], steps[0]["subLabel"], steps[0]["subUpgrade"]),
            ("RewardClaim", "SpecialCardReward", "EQUILIBRIUM", "EQUILIBRIUM", 1),
        )

        # Verify reward_actions.RewardLedger.labels + _matches for both "SpecialCard" and "special_card" enum names.
        rl = reward_actions.RewardLedger({}, [{
            "floor": 20, "session": "s1", "seq": 1, "instance": "i1",
            "type": "special_card", "id": "EQUILIBRIUM",
            "cards": [{"id": "EQUILIBRIUM", "upgrade": 1}],
        }])
        labels = rl.labels({"card": {"EQUILIBRIUM": "均衡"}})
        self.assertEqual(labels[0]["label"], "领取卡牌「均衡+」")

        class _Arr:
            def __init__(self, rows):
                self._rows = rows
            def __getitem__(self, idx):
                return self._rows[idx]
            def __len__(self):
                return len(self._rows)

        class _Schema:
            class Kind:
                CARD_REWARD = 5
                REWARD = 4
            class Table:
                OPTIONS = 1
                CARDS = 2
            class ActionCol:
                VERB = 0
                SRC_TABLE = 1
                SRC_ROW = 2
            class OptionCol:
                KIND = 0
                KEY_ID = 1
                REF_TABLE = 2
                REF_ROW = 3
            class OptionKind:
                REWARD_ITEM = 10
            class CardCol:
                CARD_ID = 0
                UPGRADE_LEVEL = 1
            class Verb:
                CHOOSE_OPTION = 11

        class _Vocab:
            def __init__(self, enum_name):
                self._enum_name = enum_name
            def name(self, cat, idx):
                if cat == "enum:RewardType":
                    return self._enum_name
                if cat == "card" and idx == 77:
                    return "EQUILIBRIUM"
                return ""

        class _Frame:
            kind = _Schema.Kind.REWARD
            def table(self, t):
                if t == _Schema.Table.OPTIONS:
                    return _Arr([[_Schema.OptionKind.REWARD_ITEM, 1, _Schema.Table.CARDS, 0]])
                if t == _Schema.Table.CARDS:
                    return _Arr([[77, 1]])
                return _Arr([])

        import numpy as np
        act = np.array([_Schema.Verb.CHOOSE_OPTION, _Schema.Table.OPTIONS, 0])
        item_ok = {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": 1}]}
        item_bad_upg = {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": 0}]}
        item_bad_id = {"type": "special_card", "id": "STRIKE", "cards": [{"id": "STRIKE", "upgrade": 1}]}
        for enum_name in ("SpecialCard", "special_card"):
            voc = _Vocab(enum_name)
            self.assertTrue(reward_actions._matches(_Frame(), act, item_ok, _Schema, voc))
            self.assertFalse(reward_actions._matches(_Frame(), act, item_bad_upg, _Schema, voc))
            self.assertFalse(reward_actions._matches(_Frame(), act, item_bad_id, _Schema, voc))

    def test_reward_step_rejects_invalid_special_card_identity(self):
        invalid_items = [
            {"type": "special_card", "id": "", "cards": [{"id": "", "upgrade": 0}]},
            {"type": "special_card", "cards": [{"id": "EQUILIBRIUM", "upgrade": 0}]},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": []},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "STRIKE", "upgrade": 1}]},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM"}]},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": None}]},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": -1}]},
            {"type": "special_card", "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": True}]},
        ]
        for item in invalid_items:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    practice_spec._reward_step(item, 20)


if __name__ == "__main__":
    unittest.main()
