"""CI-safe synthetic unit tests for tools/verify_practice_runs.py (P1-A & P1-B regression coverage)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import verify_practice_runs as vpr
import practice_verify


class _FakeSchema:
    class G:
        TOTAL_FLOOR = 0
        IN_COMBAT = 1
        COMBAT_ROUND = 2

    class Table:
        ACTIONS = 0
        POTIONS = 1

    class ActionCol:
        VERB = 0
        SRC_ROW = 1

    class PotionCol:
        POTION_ID = 0
        SLOT = 1

    class Verb:
        _NAMES = {5: "DISCARD_POTION", 11: "CHOOSE_OPTION", 13: "PROCEED", 14: "OPEN_CHEST"}

        def __init__(self, v: int):
            self.name = self._NAMES[v]

    class Kind:
        _NAMES = {1: "MAP", 2: "COMBAT", 4: "REWARD", 7: "SHOP", 9: "TREASURE"}

        def __init__(self, v: int):
            self.name = self._NAMES[v]


class _FakeVocab:
    def name(self, cat: str, idx: int) -> str:
        return {("potion", 42): "CLARITY"}.get((cat, idx), "")


class _FakeBackend:
    def __init__(self):
        self.schema = _FakeSchema()

    def vocab(self):
        return _FakeVocab()


class _FakeFrame:
    def __init__(
        self,
        floor: int,
        kind: int,
        ep: int = 1,
        actions: list[list[int]] | None = None,
        potions: list[list[int]] | None = None,
        in_combat: int = 0,
        combat_round: int = 0,
    ):
        self.gvals = [floor, in_combat, combat_round]
        self.kind = kind
        self.episode_id = ep
        self._actions = actions or []
        self._potions = potions or []
        self.n_actions = len(self._actions)

    def table(self, t: int):
        return self._potions if t == _FakeSchema.Table.POTIONS else self._actions


def _make_save_json(act: int, floor: int, finished: bool = False) -> str:
    visited = floor if finished else max(0, floor - 1)
    return json.dumps({
        "current_act_index": act,
        "map_point_history": [[{} for _ in range(visited)]],
        "pre_finished_room": {"type": "combat"} if finished else None,
    })


def _write_minimal_run(root: Path, name: str = "1700000000.run") -> tuple[Path, Path, Path]:
    run_path = root / name
    run_path.write_text(
        json.dumps({"players": [{"character": "CHARACTER.DEFECT"}], "game_mode": "standard", "seed": "S1"}),
        encoding="utf-8",
    )
    ckpt_dir = root / "ckpts"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    ckpt_file = ckpt_dir / "act-01-room-05-room-entry-aaa.save"
    ckpt_file.write_text(_make_save_json(0, 5, finished=False), encoding="utf-8")
    sess_dir = root / "frames" / "sess-1"
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / "00100-Treasure.bin").write_bytes(b"")
    return run_path, ckpt_dir, sess_dir


# Hand-built observations for validator unit tests, never a production recording source.
def _load_reward_records_for_run(reward_log_path: Path | None, run: dict) -> list[dict[str, Any]]:
    """Load all reward-actions.jsonl records matching run (seed, start_time) once per run."""
    if reward_log_path is None or not reward_log_path.is_file():
        return []
    seed = str(run.get("seed") or "")
    start = run.get("start_time")
    out: list[dict[str, Any]] = []
    with reward_log_path.open("r", encoding="utf-8-sig") as stream:
        for raw in stream:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("type") == "frame":
                continue
            rec_seed = rec.get("seed") if "seed" in rec else rec.get("Seed")
            if seed and rec_seed != seed:
                continue
            rec_start = rec.get("start") if "start" in rec else rec.get("Started")
            if start is not None and rec_start not in (None, 0, start):
                continue
            out.append(rec)
    return out


def _fixture_recording(path, run, root, backend):
    sessions = vpr.review.find_sessions(run, path, root)
    advisor = {}
    for folder in sessions:
        entries = vpr.review.frame_files(folder)
        logs = vpr.review.picked_actions(root.parent, [folder])
        advisor[folder.name] = logs, list(vpr.review.recorded_decisions(
            folder, entries, backend, logs, vocab=backend.vocab())), {}
    actions = vpr.review.OUTPUT / "combat-actions.jsonl"
    claims = _load_reward_records_for_run(vpr.review.OUTPUT / "reward-actions.jsonl", run)
    return SimpleNamespace(sessions=sessions, advisor=advisor, ledger=SimpleNamespace(claims=claims),
                           by_floor=practice_verify.combat_actions.load(actions, run) if actions.is_file() else {})


class VerifyPracticeRunsTests(unittest.TestCase):
    def setUp(self):
        self._ci_tmp = tempfile.TemporaryDirectory()
        self._ci_root = Path(self._ci_tmp.name)
        self._out_dir = self._ci_root / "output"
        self._adv_dir = self._ci_root / "advisor"
        self._out_dir.mkdir(parents=True, exist_ok=True)
        self._adv_dir.mkdir(parents=True, exist_ok=True)
        self._out_patch = mock.patch.object(vpr.review, "OUTPUT", self._out_dir)
        self._adv_patch = mock.patch.object(vpr.review, "ADVISOR", self._adv_dir)
        self._out_patch.start()
        self._adv_patch.start()
        self.enterContext(mock.patch.object(practice_verify, "Recording", _fixture_recording))

    def tearDown(self):
        self._adv_patch.stop()
        self._out_patch.stop()
        self._ci_tmp.cleanup()

    def test_p1a_catches_bad_handoff_session_and_serial(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            bad_spec = {
                "ok": True,
                "kind": "room",
                "floor": 5,
                "checkpointPath": str(ckpt_file),
                "advisorSession": "bad",
                "advisorSerial": -123,
                "expectedState": {"floor": 5, "deckCount": 10},
            }
            out_json = root / "report.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=bad_spec):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "FAIL")
            self.assertEqual(rep["verified"], {})
            self.assertEqual(rep["handoffFailed"].get("TREASURE"), 1)

    def test_p1a_catches_wrong_valid_frame_on_same_floor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            wrong_frame_spec = {
                "ok": True,
                "kind": "room",
                "floor": 5,
                "checkpointPath": str(ckpt_file),
                "advisorSession": "sess-1",
                "advisorSerial": 101,  # Wrong serial on same floor (requested 100)
                "expectedState": {"floor": 5},
            }
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=wrong_frame_spec):
                res = vpr.verify_run(run_path, _FakeBackend(), frames_root=root / "frames", archive_dir=ckpt_dir)
            self.assertEqual(res["verified"], {})
            self.assertEqual(res["handoff_failed"].get("TREASURE"), 1)
            self.assertTrue(any("101" in e and "100" in e for e in res["handoff_errors"]))

    def test_p1b_returns_no_data_exit_code_2_on_empty_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_json = root / "nodata.json"
            rc = vpr.run_cli(
                ["--char", "NONEXISTENT_CHAR", "--out", str(out_json)],
                backend=_FakeBackend(),
                history_roots=[root],
            )
            self.assertEqual(rc, 2)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "NO_DATA")
            self.assertEqual(rep["exitCode"], 2)

    def test_p1b_missing_checkpoint_path_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            bad_ckpt_spec = {
                "ok": True,
                "kind": "room",
                "floor": 5,
                "checkpointPath": str(root / "does-not-exist.save"),
                "advisorSession": "sess-1",
                "advisorSerial": 100,
                "expectedState": {"floor": 5},
            }
            fake_prefix = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=bad_ckpt_spec), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(fake_prefix, None)):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_pass_with_verified_and_allowed_rejection_returns_0(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            good_spec = {
                "ok": True,
                "kind": "room",
                "floor": 5,
                "checkpointPath": str(ckpt_file),
                "advisorSession": "sess-1",
                "advisorSerial": 100,
                "expectedState": {"floor": 5},
            }
            rej_spec = {"ok": False, "error": "第 6 层前序卡牌奖励包含重随操作，当前版本暂不支持。"}
            fake_prefix = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            out_json = root / "ok.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(
                     vpr.review,
                     "recorded_decisions",
                     return_value=[
                         (100, None, False, _FakeFrame(5, 9), True, 0),
                         (101, None, False, _FakeFrame(6, 7), True, 0),
                     ],
                 ), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_spec, rej_spec]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(fake_prefix, None)):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "PASS")
            self.assertEqual(rep["verified"].get("TREASURE"), 1)
            self.assertEqual(rep["rejected"].get("SHOP"), 1)
            self.assertEqual(rep["invariantFailed"], {})
            self.assertEqual(rep["handoffFailed"], {})

    def test_all_rejected_with_unknown_reason_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            unknown_rej = {"ok": False, "error": "完全未知的异常拒绝"}
            out_json = root / "allrej.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=unknown_rej):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "FAIL")
            self.assertEqual(len(rep["unexpectedRejections"]), 1)

    def test_wrong_floor_checkpoint_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            wrong_ckpt = ckpt_dir / "act-01-room-09-room-entry-bbb.save"
            wrong_ckpt.write_text(_make_save_json(0, 9, finished=False), encoding="utf-8")
            bad_spec = {
                "ok": True,
                "kind": "room",
                "act": 0,
                "floor": 5,
                "postRoom": False,
                "checkpointPath": str(wrong_ckpt),
                "advisorSession": "sess-1",
                "advisorSerial": 100,
                "expectedState": {"floor": 5},
            }
            fake_prefix = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=bad_spec), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(fake_prefix, None)):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_emptied_advisor_prefix_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "expectedState": {"floor": 5},
            }
            spec_101 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "expectedState": {"floor": 5},
            }
            # Frame 101 has prior logged frame 100 on floor 5, but prefix extractor erroneously returns empty prefix=[]!
            prefix_100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            prefix_101_empty = {"targetSerial": 101, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                     (sess_dir / "00101-Treasure.bin", 101, "TREASURE", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 9), True, 0),
                     (101, None, False, _FakeFrame(5, 9), True, 2),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(prefix_100, None), (prefix_101_empty, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_emptied_treasure_room_prefix_steps_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            # Frame 100: TREASURE OPEN_CHEST (verb=14); Frame 101: MAP, but spec returns empty roomPrefixSteps=[] (missing TreasureOpen)!
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101_empty = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "MAP", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value={}), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                     (sess_dir / "00101-Map.bin", 101, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 9, actions=[[14]]), True, 0),
                     (101, None, False, _FakeFrame(5, 1, actions=[[11]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101_empty]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_missing_post_reward_discard_potion_step_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            fin_ckpt = ckpt_dir / "act-01-room-05-finished-room-fin.save"
            fin_ckpt.write_text(_make_save_json(0, 5, finished=True), encoding="utf-8")
            # Frame 100: REWARD DISCARD_POTION (verb=5); Frame 101: REWARD target, but spec omits DiscardPotion!
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101_missing_dp = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [{"kind": "RewardClaim"}], "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value={}), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Reward.bin", 100, "REWARD", False),
                     (sess_dir / "00101-Reward.bin", 101, "REWARD", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 4, actions=[[5]]), True, 0),
                     (101, None, False, _FakeFrame(5, 4, actions=[[11]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101_missing_dp]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_combat_turn_start_stale_map_serial_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            good_treasure = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            bad_turn_spec = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 99,
                "combat": {
                    "targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart",
                    "advisorSession": "sess-1", "advisorSerial": 99, "prefixActions": [],
                },
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p99_map = {"targetSerial": 99, "targetKind": "MAP", "floor": 5, "character": "DEFECT", "prefix": []}
            fake_combat_by_floor = {
                5: [{"attempt": "a1", "actions": [{"seq": 1, "round": 1, "verb": "use_potion", "session": "sess-1", "serial": 99}]}]
            }
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_treasure, bad_turn_spec]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p99_map, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_reversed_treasure_steps_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            # Frame 100: TREASURE OPEN_CHEST (14), Frame 101: TREASURE DISCARD_POTION (5), Frame 102: MAP (1)
            # Reversed roomPrefixSteps: DiscardPotion BEFORE TreasureOpen -> MUST FAIL!
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_102_reversed = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                "roomPrefixSteps": [
                    {"kind": "DiscardPotion", "label": "CLARITY", "index": 0},
                    {"kind": "TreasureOpen"},
                ],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            p102 = {
                "targetSerial": 102, "targetKind": "MAP", "floor": 5, "character": "DEFECT",
                "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
            }
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                     (sess_dir / "00101-Treasure.bin", 101, "TREASURE", False),
                     (sess_dir / "00102-Map.bin", 102, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 9, actions=[[14, 0]]), True, 0),
                     (101, None, False, _FakeFrame(5, 9, actions=[[5, 0]], potions=[[42, 0]]), True, 0),
                     (102, None, False, _FakeFrame(5, 1, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101, spec_102_reversed]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None), (p102, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_combat_turn_start_wrong_round_serial_and_emptied_prefix_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            fake_combat_by_floor = {
                5: [{
                    "attempt": "a1",
                    "actions": [
                        {"seq": 1, "round": 1, "verb": "play_card", "session": "sess-1", "serial": 200},
                        {"seq": 2, "round": 1, "verb": "end_turn", "session": "sess-1", "serial": 201},
                        {"seq": 3, "round": 2, "verb": "play_card", "session": "sess-1", "serial": 202},
                    ],
                }]
            }
            good_treasure = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            # Turn 1: drops advisor handoff (should FAIL, not degrade!)
            t1_dropped_ho = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "", "advisorSerial": 0,
                "combat": {"targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart", "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            # Turn 2: replaces serial 202 with turn-1 serial 200 AND empties prefixActions -> MUST FAIL!
            t2_corrupted = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 200,
                "combat": {"targetTurn": 2, "targetSeq": 3, "boundaryKind": "TurnStart", "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p200_combat = {"targetSerial": 200, "targetKind": "COMBAT", "floor": 5, "character": "DEFECT", "prefix": []}
            out_json = root / "turn_fail.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_treasure, t1_dropped_ho, t2_corrupted]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p200_combat, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["invariantFailed"].get("COMBAT_TURN"), 1)
            self.assertEqual(rep["handoffFailed"].get("COMBAT_TURN"), 2)

    def test_combat_turn_start_pending_choice_passes_and_no_advisor_is_degraded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            fake_combat_by_floor = {
                5: [{
                    "attempt": "a1",
                    "actions": [
                        {"seq": 1, "round": 1, "verb": "use_potion", "session": "", "serial": 0},
                        {"seq": 2, "round": 2, "verb": "choice_result", "session": "sess-1", "serial": 205},
                    ],
                }]
            }
            good_treasure = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            # Turn 1 has no Advisor serial in source -> classified as DEGRADED (not verified, not fail)
            t1_degraded = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "", "advisorSerial": 0,
                "combat": {"targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart", "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            # Turn 2 begins with choice_result -> PendingChoice + CARD_SELECT -> VERIFIED!
            t2_pending = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 205,
                "combat": {
                    "targetTurn": 2, "targetSeq": 2, "boundaryKind": "PendingChoice",
                    "advisorSession": "sess-1", "advisorSerial": 205,
                    "prefixActions": [{"seq": 1, "round": 1, "verb": "use_potion"}],
                },
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p205 = {"targetSerial": 205, "targetKind": "CARD_SELECT", "floor": 5, "character": "DEFECT", "prefix": []}
            out_json = root / "deg_ok.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Treasure.bin", 100, "TREASURE", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 9), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_treasure, t1_degraded, t2_pending]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p205, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["verified"].get("COMBAT_TURN"), 1)
            self.assertEqual(rep["degraded"].get("COMBAT_TURN"), 1)
            self.assertEqual(rep["handoffFailed"], {})
            self.assertEqual(rep["invariantFailed"], {})

    def test_extra_inserted_room_step_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            # Frame 101 expects only [TreasureOpen], but spec inserts an extra bogus DiscardPotion!
            spec_101_extra = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [{"kind": "TreasureOpen"}, {"kind": "DiscardPotion", "index": 0}],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "MAP", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                     (sess_dir / "00101-Map.bin", 101, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 9, actions=[[14]]), True, 0),
                     (101, None, False, _FakeFrame(5, 1, actions=[[11]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101_extra]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_combat_per_action_unmappable_frame_accepted_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            # Frame 100 is COMBAT, but combat-actions.jsonl has no matching action for sess-1:100.
            # If build_practice_spec erroneously returns ok=True, Verify MUST FAIL!
            bad_combat_spec = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "combat": {"targetTurn": 1, "targetSeq": 0, "boundaryKind": "BeforeAction", "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "COMBAT", "floor": 5, "character": "DEFECT", "prefix": []}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00100-Combat.bin", 100, "COMBAT", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[(100, None, False, _FakeFrame(5, 2), True, 0)]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", return_value=bad_combat_spec), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(p100, None)):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_wrong_discard_potion_id_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            fin_ckpt = ckpt_dir / "act-01-room-05-finished-room-fin.save"
            fin_ckpt.write_text(_make_save_json(0, 5, finished=True), encoding="utf-8")
            # Frame 100 discards CLARITY (id=42, slot=0), but spec claims WRONG_POTION -> MUST FAIL!
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101_wrong_pot = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [{"kind": "DiscardPotion", "label": "WRONG_POTION", "index": 0}],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Reward.bin", 100, "REWARD", False),
                     (sess_dir / "00101-Reward.bin", 101, "REWARD", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 4, actions=[[5, 0]], potions=[[42, 0]]), True, 0),
                     (101, None, False, _FakeFrame(5, 4, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101_wrong_pot]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_combat_turn_start_stale_previous_round_frame_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            # Round 2 action reuses round-1 end_turn serial 101 (COMBAT_ROUND=1 on frame 101!)
            fake_combat_by_floor = {
                5: [{
                    "attempt": "a1",
                    "actions": [
                        {"seq": 1, "round": 1, "verb": "end_turn", "session": "sess-1", "serial": 101},
                        {"seq": 2, "round": 2, "verb": "play_card", "session": "sess-1", "serial": 101},
                    ],
                }]
            }
            good_t1 = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "combat": {"targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart", "advisorSession": "sess-1", "advisorSerial": 101, "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            # Turn 2 keeps stale round-1 serial 101 instead of degrading -> MUST FAIL!
            bad_t2 = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "combat": {
                    "targetTurn": 2, "targetSeq": 2, "boundaryKind": "TurnStart",
                    "advisorSession": "sess-1", "advisorSerial": 101,
                    "prefixActions": [{"seq": 1, "round": 1, "verb": "end_turn"}],
                },
                "expectedState": {"floor": 5},
            }
            p101 = {"targetSerial": 101, "targetKind": "COMBAT", "floor": 5, "character": "DEFECT", "prefix": []}
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00101-Combat.bin", 101, "COMBAT", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (101, None, False, _FakeFrame(5, 2, in_combat=1, combat_round=1), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_t1, good_t1, bad_t2]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(p101, None)):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def test_tampered_rest_upgrade_card_fails_with_exit_code_1(self):
        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Table:
                ACTIONS = 0
                OPTIONS = 1
                CARDS = 2
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
            class OptionCol:
                KEY_ID = 0
            class CardCol:
                CARD_ID = 0
                UPGRADE_LEVEL = 1
                ZONE = 2
                SEL_COUNT = 3
            class Zone:
                CHOICE = 9
            class Verb:
                _NAMES = {11: "CHOOSE_OPTION", 15: "CONFIRM_SELECTION"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]
            class Kind:
                _NAMES = {1: "MAP", 8: "REST", 10: "CARD_SELECT"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]

        class _Vocab:
            def name(self, cat: str, idx: int) -> str:
                return {("rest_option", 1): "SMITH", ("card", 7): "STRIKE"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema()
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor: int, kind: int, tables: dict[int, list[list[int]]]):
                self.gvals = [floor, 0, 0]
                self.kind = kind
                self.episode_id = 1
                self._tables = tables
                self.n_actions = len(tables.get(0, []))
            def table(self, t: int):
                return self._tables.get(t, [])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            f_rest = _Frame(5, 8, {0: [[11, 0]], 1: [[1]]})
            f_cs = _Frame(5, 10, {0: [[15, -1]], 2: [[7, 0, 9, 1]]})
            f_map = _Frame(5, 1, {0: [[11, 0]]})
            spec_rest = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_map_tampered = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                "roomPrefixSteps": [{
                    "kind": "RestOption", "label": "SMITH", "index": 0,
                    "cards": [{"id": "WRONG_CARD", "upgrade": 0}], "subLabel": "WRONG_CARD", "subUpgrade": 0,
                }],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REST", "floor": 5, "character": "DEFECT", "prefix": []}
            p102 = {
                "targetSerial": 102, "targetKind": "MAP", "floor": 5, "character": "DEFECT",
                "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
            }
            out_json = root / "rest_bad.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Rest.bin", 100, "REST", False),
                     (sess_dir / "00101-CardSelect.bin", 101, "CARD_SELECT", False),
                     (sess_dir / "00102-Map.bin", 102, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, f_rest, True, 0),
                     (101, None, False, f_cs, True, 0),
                     (102, None, False, f_map, True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_rest, spec_map_tampered]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p102, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_Backend())
            self.assertEqual(rc, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["invariantFailed"].get("MAP"), 1)

    def test_tampered_treasure_skip_or_relic_fails_with_exit_code_1(self):
        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Table:
                ACTIONS = 0
                OPTIONS = 1
                RELICS = 2
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
            class OptionCol:
                REF_TABLE = 0
                REF_ROW = 1
            class RelicCol:
                RELIC_ID = 0
            class Verb:
                _NAMES = {11: "CHOOSE_OPTION", 14: "OPEN_CHEST"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]
            class Kind:
                _NAMES = {1: "MAP", 9: "TREASURE"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]

        class _Vocab:
            def name(self, cat: str, idx: int) -> str:
                return {("relic", 5): "BAG_OF_MARBLES"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema()
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor: int, kind: int, tables: dict[int, list[list[int]]]):
                self.gvals = [floor, 0, 0]
                self.kind = kind
                self.episode_id = 1
                self._tables = tables
                self.n_actions = len(tables.get(0, []))
            def table(self, t: int):
                return self._tables.get(t, [])

        for bad_step in (
            {"kind": "TreasureOpen", "label": "", "index": -1, "skip": True},
            {"kind": "TreasureOpen", "label": "WRONG_RELIC", "index": -1, "skip": False},
        ):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
                ckpt_file = next(ckpt_dir.glob("*.save"))
                f_open = _Frame(5, 9, {0: [[14, -1]]})
                f_pick = _Frame(5, 9, {0: [[11, 0]], 1: [[2, 0]], 2: [[5]]})
                f_map = _Frame(5, 1, {0: [[11, 0]]})
                spec_100 = {
                    "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                    "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                    "roomPrefixSteps": [], "expectedState": {"floor": 5},
                }
                spec_101 = {
                    "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                    "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                    "roomPrefixSteps": [], "expectedState": {"floor": 5},
                }
                spec_map_bad = {
                    "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                    "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                    "roomPrefixSteps": [bad_step], "expectedState": {"floor": 5},
                }
                p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
                p101 = {"targetSerial": 101, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
                p102 = {
                    "targetSerial": 102, "targetKind": "MAP", "floor": 5, "character": "DEFECT",
                    "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
                }
                with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                     mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                     mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                     mock.patch.object(vpr.review, "frame_files", return_value=[
                         (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                         (sess_dir / "00101-Treasure.bin", 101, "TREASURE", False),
                         (sess_dir / "00102-Map.bin", 102, "MAP", False),
                     ]), \
                     mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                     mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                         (100, None, False, f_open, True, 0),
                         (101, None, False, f_pick, True, 0),
                         (102, None, False, f_map, True, 0),
                     ]), \
                     mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101, spec_map_bad]), \
                     mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None), (p102, None)]):
                    rc = vpr.run_cli(["--run", str(run_path)], backend=_Backend())
                self.assertEqual(rc, 1)

    def test_tampered_shop_removal_card_fails_with_exit_code_1(self):
        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Table:
                ACTIONS = 0
                CARDS = 2
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
            class CardCol:
                CARD_ID = 0
                UPGRADE_LEVEL = 1
                ZONE = 2
                SEL_COUNT = 3
            class Zone:
                CHOICE = 9
            class Verb:
                _NAMES = {11: "CHOOSE_OPTION", 15: "CONFIRM_SELECTION"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]
            class Kind:
                _NAMES = {1: "MAP", 7: "SHOP", 10: "CARD_SELECT"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]

        class _Vocab:
            def name(self, cat: str, idx: int) -> str:
                return {("card", 9): "DEFEND"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema()
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor: int, kind: int, tables: dict[int, list[list[int]]]):
                self.gvals = [floor, 0, 0]
                self.kind = kind
                self.episode_id = 1
                self._tables = tables
                self.n_actions = len(tables.get(0, []))
            def table(self, t: int):
                return self._tables.get(t, [])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            f_shop = _Frame(5, 7, {0: [[11, 2]]})
            f_cs = _Frame(5, 10, {0: [[15, -1]], 2: [[9, 1, 9, 1]]})
            f_map = _Frame(5, 1, {0: [[11, 0]]})
            spec_shop = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_map_bad = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                "roomPrefixSteps": [{
                    "kind": "ShopRemoval", "label": "MerchantCardRemovalEntry", "index": 2,
                    "subLabel": "DEFEND", "subUpgrade": 0,  # Wrong upgrade level (expected 1)
                }],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "SHOP", "floor": 5, "character": "DEFECT", "prefix": []}
            p102 = {
                "targetSerial": 102, "targetKind": "MAP", "floor": 5, "character": "DEFECT",
                "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
            }
            with mock.patch("shop_branches.removal_purchase", return_value=True), \
                 mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Shop.bin", 100, "SHOP", False),
                     (sess_dir / "00101-CardSelect.bin", 101, "CARD_SELECT", False),
                     (sess_dir / "00102-Map.bin", 102, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, f_shop, True, 0),
                     (101, None, False, f_cs, True, 0),
                     (102, None, False, f_map, True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_shop, spec_map_bad]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p102, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_Backend())
            self.assertEqual(rc, 1)

    def test_auto_gold_reward_claims_included_in_room_history_and_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            rlog = self._out_dir / "reward-actions.jsonl"
            rlog.write_text(
                "\n".join([
                    json.dumps({"seed": "S1", "floor": 5, "session": "sess-1", "seq": 1, "open_frame": 101, "card_frame": 0, "type": "gold", "amount": 30}),
                    json.dumps({"seed": "S1", "floor": 5, "session": "sess-1", "seq": 2, "open_frame": 102, "card_frame": 0, "type": "gold", "amount": 10}),
                ]),
                encoding="utf-8",
            )
            # Frame 100: TREASURE OPEN_CHEST (non-auto); 101 & 102: auto REWARD gold claims; 103: MAP (non-auto).
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_103_map = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 103,
                "roomPrefixSteps": [
                    {"kind": "TreasureOpen", "label": "", "index": -1, "skip": False},
                    {"kind": "RewardClaim", "label": "GoldReward", "rewardId": ""},
                    {"kind": "RewardClaim", "label": "GoldReward", "rewardId": ""},
                ],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "TREASURE", "floor": 5, "character": "DEFECT", "prefix": []}
            # Advisor prefix intentionally skips auto frames 101 & 102!
            p103 = {"targetSerial": 103, "targetKind": "MAP", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            out_json = root / "auto_ok.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Treasure.bin", 100, "TREASURE", False),
                     (sess_dir / "00101-Reward-auto.bin", 101, "REWARD", True),
                     (sess_dir / "00102-Reward-auto.bin", 102, "REWARD", True),
                     (sess_dir / "00103-Map.bin", 103, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 9, actions=[[14, 0]]), True, 0),
                     (101, None, True, _FakeFrame(5, 4, actions=[[11, 0]]), False, -1),
                     (102, None, True, _FakeFrame(5, 4, actions=[[11, 0]]), False, -1),
                     (103, None, False, _FakeFrame(5, 1, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_103_map]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p103, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["verified"].get("MAP"), 1)
            self.assertEqual(rep["invariantFailed"], {})
            self.assertEqual(rep["handoffFailed"], {})

    def test_combat_turn_start_valid_replay_burst_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            fake_combat_by_floor = {
                5: [{
                    "attempt": "a1",
                    "actions": [
                        {"seq": 1, "round": 1, "verb": "end_turn", "session": "sess-1", "serial": 101},
                        {"seq": 2, "round": 2, "verb": "play_card", "session": "sess-1", "serial": 101},
                    ],
                }]
            }
            good_per_action = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "combat": {"targetTurn": 1, "targetSeq": 1, "boundaryKind": "BeforeAction", "advisorSession": "sess-1", "advisorSerial": 101, "replayBurst": False, "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            good_t1 = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "combat": {"targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart", "advisorSession": "sess-1", "advisorSerial": 101, "replayBurst": False, "prefixActions": []},
                "expectedState": {"floor": 5},
            }
            # Turn 2 shares round-1 serial 101 WITH replayBurst=True -> MUST PASS!
            good_t2_burst = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "combat": {
                    "targetTurn": 2, "targetSeq": 2, "boundaryKind": "TurnStart",
                    "advisorSession": "sess-1", "advisorSerial": 101, "replayBurst": True,
                    "prefixActions": [{"seq": 1, "round": 1, "verb": "end_turn"}],
                },
                "expectedState": {"floor": 5},
            }
            p101 = {"targetSerial": 101, "targetKind": "COMBAT", "floor": 5, "character": "DEFECT", "prefix": []}
            out_json = root / "burst_ok.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00101-Combat.bin", 101, "COMBAT", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (101, None, False, _FakeFrame(5, 2, in_combat=1, combat_round=1), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[good_per_action, good_t1, good_t2_burst]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(p101, None)):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["verified"].get("COMBAT_TURN"), 2)
            self.assertEqual(rep["degraded"], {})
            self.assertEqual(rep["handoffFailed"], {})

    def test_missing_room_use_potion_fails_with_exit_code_1(self):
        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Table:
                ACTIONS = 0
                POTIONS = 1
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
            class PotionCol:
                POTION_ID = 0
                SLOT = 1
            class Verb:
                _NAMES = {6: "USE_POTION", 11: "CHOOSE_OPTION"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]
            class Kind:
                _NAMES = {1: "MAP", 8: "REST"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]

        class _Vocab:
            def name(self, cat: str, idx: int) -> str:
                return {("potion", 77): "FRUIT_JUICE"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema()
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor: int, kind: int, actions: list[list[int]], potions: list[list[int]] | None = None):
                self.gvals = [floor, 0, 0]
                self.kind = kind
                self.episode_id = 1
                self._actions = actions
                self._potions = potions or []
                self.n_actions = len(actions)
            def table(self, t: int):
                return self._potions if t == _Schema.Table.POTIONS else self._actions

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            # Frame 100: REST USE_POTION (FRUIT_JUICE, slot=1); Frame 101: REST HEAL; Frame 102: MAP missing UsePotion!
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_102_missing = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False, "openMap": True,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                "roomPrefixSteps": [{"kind": "RestOption", "index": 0}],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REST", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "REST", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            p102 = {
                "targetSerial": 102, "targetKind": "MAP", "floor": 5, "character": "DEFECT",
                "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
            }
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Rest.bin", 100, "REST", False),
                     (sess_dir / "00101-Rest.bin", 101, "REST", False),
                     (sess_dir / "00102-Map.bin", 102, "MAP", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _Frame(5, 8, actions=[[6, 0]], potions=[[77, 1]]), True, 0),
                     (101, None, False, _Frame(5, 8, actions=[[11, 0]]), True, 0),
                     (102, None, False, _Frame(5, 1, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101, spec_102_missing]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None), (p102, None)]):
                rc = vpr.run_cli(["--run", str(run_path)], backend=_Backend())
            self.assertEqual(rc, 1)

    def test_special_card_reward_matches_in_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            fin_ckpt = ckpt_dir / "act-01-room-05-finished-room-fin.save"
            fin_ckpt.write_text(_make_save_json(0, 5, finished=True), encoding="utf-8")
            (self._out_dir / "reward-actions.jsonl").write_text(
                json.dumps({
                    "seed": "S1", "floor": 5, "session": "sess-1", "seq": 1,
                    "open_frame": 100, "card_frame": 0, "type": "special_card",
                    "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": 1}],
                }) + "\n",
                encoding="utf-8",
            )
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [{
                    "kind": "RewardClaim", "label": "SpecialCardReward",
                    "rewardId": "EQUILIBRIUM", "subLabel": "EQUILIBRIUM", "subUpgrade": 1,
                }],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            out_json = root / "sc_ok.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Reward.bin", 100, "REWARD", False),
                     (sess_dir / "00101-Reward.bin", 101, "REWARD", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 4, actions=[[11, 0]]), True, 0),
                     (101, None, False, _FakeFrame(5, 4, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["verified"].get("REWARD"), 2)
            self.assertEqual(rep["invariantFailed"], {})

    def test_special_card_reward_wrong_upgrade_fails_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            fin_ckpt = ckpt_dir / "act-01-room-05-finished-room-fin.save"
            fin_ckpt.write_text(_make_save_json(0, 5, finished=True), encoding="utf-8")
            (self._out_dir / "reward-actions.jsonl").write_text(
                json.dumps({
                    "seed": "S1", "floor": 5, "session": "sess-1", "seq": 1,
                    "open_frame": 100, "card_frame": 0, "type": "special_card",
                    "id": "EQUILIBRIUM", "cards": [{"id": "EQUILIBRIUM", "upgrade": 1}],
                }) + "\n",
                encoding="utf-8",
            )
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_101_bad_upg = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": True,
                "checkpointPath": str(fin_ckpt), "advisorSession": "sess-1", "advisorSerial": 101,
                "roomPrefixSteps": [{
                    "kind": "RewardClaim", "label": "SpecialCardReward",
                    "rewardId": "EQUILIBRIUM", "subLabel": "EQUILIBRIUM", "subUpgrade": 0,
                }],
                "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": []}
            p101 = {"targetSerial": 101, "targetKind": "REWARD", "floor": 5, "character": "DEFECT", "prefix": [{"serial": 100, "chosen": 0}]}
            out_json = root / "sc_bad_upg.json"
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Reward.bin", 100, "REWARD", False),
                     (sess_dir / "00101-Reward.bin", 101, "REWARD", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, _FakeFrame(5, 4, actions=[[11, 0]]), True, 0),
                     (101, None, False, _FakeFrame(5, 4, actions=[[11, 0]]), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_101_bad_upg]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p101, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            self.assertEqual(rc, 1)

    def _run_rest_intermediate_case(self, room_prefix_steps: list[dict], out_name: str):
        class _Schema:
            class G:
                TOTAL_FLOOR = 0
                IN_COMBAT = 1
                COMBAT_ROUND = 2
            class Table:
                ACTIONS = 0
                OPTIONS = 1
                CARDS = 2
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
            class OptionCol:
                KEY_ID = 0
            class CardCol:
                CARD_ID = 0
                UPGRADE_LEVEL = 1
                ZONE = 2
                SEL_COUNT = 3
            class Zone:
                CHOICE = 9
            class Verb:
                _NAMES = {11: "CHOOSE_OPTION", 15: "CONFIRM_SELECTION"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]
            class Kind:
                _NAMES = {1: "MAP", 8: "REST", 10: "CARD_SELECT"}
                def __init__(self, v: int):
                    self.name = self._NAMES[v]

        class _Vocab:
            def name(self, cat: str, idx: int) -> str:
                return {("rest_option", 1): "SMITH", ("card", 7): "STRIKE"}.get((cat, idx), "")

        class _Backend:
            schema = _Schema()
            def vocab(self):
                return _Vocab()

        class _Frame:
            def __init__(self, floor: int, kind: int, tables: dict[int, list[list[int]]]):
                self.gvals = [floor, 0, 0]
                self.kind = kind
                self.episode_id = 1
                self._tables = tables
                self.n_actions = len(tables.get(0, []))
            def table(self, t: int):
                return self._tables.get(t, [])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            f_rest_1 = _Frame(5, 8, {0: [[11, 0]], 1: [[1]]})
            f_cs = _Frame(5, 10, {0: [[15, -1]], 2: [[7, 0, 9, 1]]})
            f_rest_2 = _Frame(5, 8, {0: [[11, 0]], 1: [[1]]})
            spec_100 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 100,
                "roomPrefixSteps": [], "expectedState": {"floor": 5},
            }
            spec_102 = {
                "ok": True, "kind": "room", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 102,
                "roomPrefixSteps": room_prefix_steps, "expectedState": {"floor": 5},
            }
            p100 = {"targetSerial": 100, "targetKind": "REST", "floor": 5, "character": "DEFECT", "prefix": []}
            p102 = {
                "targetSerial": 102, "targetKind": "REST", "floor": 5, "character": "DEFECT",
                "prefix": [{"serial": 100, "chosen": 0}, {"serial": 101, "chosen": 0}],
            }
            out_json = root / out_name
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[
                     (sess_dir / "00100-Rest.bin", 100, "REST", False),
                     (sess_dir / "00101-CardSelect.bin", 101, "CARD_SELECT", False),
                     (sess_dir / "00102-Rest.bin", 102, "REST", False),
                 ]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (100, None, False, f_rest_1, True, 0),
                     (101, None, False, f_cs, True, 0),
                     (102, None, False, f_rest_2, True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_100, spec_102]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", side_effect=[(p100, None), (p102, None)]):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_Backend())
            return rc, json.loads(out_json.read_text(encoding="utf-8"))

    def test_rest_intermediate_node_passes(self):
        rc, rep = self._run_rest_intermediate_case(
            [{
                "kind": "RestOption", "label": "SMITH", "index": 0,
                "cards": [{"id": "STRIKE", "upgrade": 0}], "subLabel": "STRIKE", "subUpgrade": 0,
            }],
            "rest_mid_ok.json",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(rep["verified"].get("REST"), 2)
        self.assertEqual(rep["invariantFailed"], {})

    def test_rest_intermediate_node_missing_rest_option_fails(self):
        rc, rep = self._run_rest_intermediate_case([], "rest_mid_missing.json")
        self.assertEqual(rc, 1)
        self.assertEqual(rep["invariantFailed"].get("REST"), 1)

    def _run_gap_anchor_turn_case(self, replay_burst: bool, anchor_sess: str, anchor_ser: int, out_name: str):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_path, ckpt_dir, sess_dir = _write_minimal_run(root)
            ckpt_file = next(ckpt_dir.glob("*.save"))
            (self._out_dir / "combat-actions.jsonl").write_text("", encoding="utf-8")
            fake_combat_by_floor = {
                5: [{
                    "attempt": "a1",
                    "begin": {"session": "sess-1", "serial": 91},
                    "actions": [
                        {"seq": 1, "round": 1, "verb": "use_potion", "session": "", "serial": 0},
                        {"seq": 2, "round": 1, "verb": "play_card", "session": "sess-1", "serial": 91},
                    ],
                }]
            }
            spec_91 = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "sess-1", "advisorSerial": 91,
                "combat": {
                    "targetTurn": 1, "targetSeq": 2, "boundaryKind": "BeforeAction",
                    "advisorSession": "sess-1", "advisorSerial": 91, "replayBurst": False,
                    "prefixActions": [{"seq": 1, "round": 1, "verb": "use_potion"}],
                },
                "expectedState": {"floor": 5},
            }
            spec_turn = {
                "ok": True, "kind": "combat", "act": 0, "floor": 5, "postRoom": False,
                "checkpointPath": str(ckpt_file), "advisorSession": "", "advisorSerial": 0,
                "combat": {
                    "targetTurn": 1, "targetSeq": 1, "boundaryKind": "TurnStart",
                    "advisorSession": "", "advisorSerial": 0,
                    "replayBurst": replay_burst,
                    "replayAnchorSession": anchor_sess,
                    "replayAnchorSerial": anchor_ser,
                    "prefixActions": [],
                },
                "expectedState": {"floor": 5},
            }
            p91 = {"targetSerial": 91, "targetKind": "COMBAT", "floor": 5, "character": "DEFECT", "prefix": []}
            out_json = root / out_name
            with mock.patch.object(practice_verify.combat_actions, "unsupported_run_reason", return_value=""), \
                 mock.patch.object(practice_verify.combat_actions, "load", return_value=fake_combat_by_floor), \
                 mock.patch.object(practice_verify.room_replay, "archive_for", return_value=ckpt_dir), \
                 mock.patch.object(vpr.review, "find_sessions", return_value=[sess_dir]), \
                 mock.patch.object(vpr.review, "frame_files", return_value=[(sess_dir / "00091-Combat.bin", 91, "COMBAT", False)]), \
                 mock.patch.object(vpr.review, "picked_actions", return_value={}), \
                 mock.patch.object(vpr.review, "recorded_decisions", return_value=[
                     (91, None, False, _FakeFrame(5, 2, in_combat=1, combat_round=1), True, 0),
                 ]), \
                 mock.patch.object(practice_verify.practice_spec, "build_practice_spec", side_effect=[spec_91, spec_turn]), \
                 mock.patch.object(practice_verify.practice_advisor, "extract_floor_prefix", return_value=(p91, None)):
                rc = vpr.run_cli(["--run", str(run_path), "--out", str(out_json)], backend=_FakeBackend())
            return rc, json.loads(out_json.read_text(encoding="utf-8"))

    def test_combat_turn_start_gap_anchor_passes_as_verified(self):
        rc, rep = self._run_gap_anchor_turn_case(True, "sess-1", 91, "gap_ok.json")
        self.assertEqual(rc, 0)
        self.assertEqual(rep["verified"].get("COMBAT_TURN"), 1)
        self.assertEqual(rep["degraded"], {})
        self.assertEqual(rep["handoffFailed"], {})

    def test_combat_turn_start_gap_anchor_wrong_or_missing_fails(self):
        rc_wrong, rep_wrong = self._run_gap_anchor_turn_case(True, "sess-1", 92, "gap_wrong.json")
        self.assertEqual(rc_wrong, 1)
        self.assertEqual(rep_wrong["handoffFailed"].get("COMBAT_TURN"), 1)

        rc_missing, rep_missing = self._run_gap_anchor_turn_case(False, "", 0, "gap_missing.json")
        self.assertEqual(rc_missing, 1)
        self.assertEqual(rep_missing["handoffFailed"].get("COMBAT_TURN"), 1)


if __name__ == "__main__":
    unittest.main()
