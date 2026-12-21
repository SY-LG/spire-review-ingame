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


if __name__ == "__main__":
    unittest.main()
