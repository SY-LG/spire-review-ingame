"""Unit tests for practice_advisor prefix extraction, OBS remapping, and TCP RPC replay."""
from __future__ import annotations

from pathlib import Path
import base64
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent / "SpireReviewInGame" / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import practice_advisor


def _make_obs_frame(episode: int, step: int, payload: bytes = b"\xAA\xBB\xCC\xDD") -> bytes:
    # u32[0]=magic, u32[1]=version(1), u32[2]=schema(1), u32[3]=vocab_hash, u32[4]=catalog_hash,
    # u32[5]=episode_id (offset 20), u32[6]=step_id (offset 24)
    return struct.pack("<7I", 0x424F5343, 1, 1, 0x11223344, 0x55667788, episode, step) + payload


class _FakeSchema:
    class G:
        TOTAL_FLOOR = 0

    class Table:
        SEATS = 0

    class SeatCol:
        CHARACTER_ID = 0

    class Kind:
        _NAMES = {1: "COMBAT", 2: "SHOP", 3: "EVENT", 4: "REWARD", 5: "MAP"}

        def __init__(self, v: int):
            self.name = self._NAMES.get(v, f"KIND_{v}")


class _FakeVocab:
    def name(self, category: str, idx: int) -> str:
        return {1: "DEFECT", 2: "FOOL"}.get(idx, "UNKNOWN")


class _FakeFrame:
    def __init__(self, floor: int, kind: int, ep: int, step: int, n_actions: int, char_id: int = 1):
        self.gvals = [floor]
        self.kind = kind
        self.episode_id = ep
        self.step_id = step
        self.n_actions = n_actions
        self.tables = {0: {(0, 0): char_id}}


class _FakeBackend:
    def __init__(self, _mod):
        self.schema = _FakeSchema()

    def vocab(self):
        return _FakeVocab()


class _FakeTcpClient:
    def __init__(self, responses: list[dict], calls_log: list[tuple[dict, bytes]]):
        self._responses = list(responses)
        self._calls = calls_log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def set_timeout(self, _t: float):
        pass

    def call(self, header: dict, frame_bytes: bytes = b"") -> dict:
        self._calls.append((dict(header), bytes(frame_bytes)))
        if not self._responses:
            raise AssertionError(f"Unexpected call: {header}")
        return self._responses.pop(0)


class PracticeAdvisorTests(unittest.TestCase):
    def test_remap_obs_header_preserves_other_fields(self):
        raw = _make_obs_frame(episode=6, step=47, payload=b"hello-world")
        remapped = practice_advisor.remap_obs_header(raw, live_episode=99, live_step=3)
        fields = struct.unpack_from("<7I", remapped, 0)
        self.assertEqual(fields[:5], (0x424F5343, 1, 1, 0x11223344, 0x55667788))
        self.assertEqual(fields[5], 99)
        self.assertEqual(fields[6], 3)
        self.assertEqual(remapped[28:], b"hello-world")

    def test_remap_obs_header_rejects_bad_version_or_short(self):
        with self.assertRaises(ValueError):
            practice_advisor.remap_obs_header(b"short", 1, 1)
        bad_ver = struct.pack("<7I", 0x424F5343, 2, 1, 0, 0, 1, 1)
        with self.assertRaises(ValueError):
            practice_advisor.remap_obs_header(bad_ver, 1, 1)

    def _run_extract(
        self,
        records: list[tuple],
        floor: int,
        target_serial: int,
        *,
        extra_entries: list[tuple[int, bool]] | None = None,
        picked_logs: dict | None = None,
        burst: bool = False,
    ):
        with tempfile.TemporaryDirectory() as td:
            adv_dir = Path(td)
            sess = "test-sess-1"
            folder = adv_dir / "frames" / sess
            folder.mkdir(parents=True)
            for serial, auto, frame, _actual, _chosen in records:
                fname = f"{serial:05d}-{'Combat-auto' if auto else 'Combat'}.bin"
                p = folder / fname
                p.write_bytes(_make_obs_frame(frame.episode_id, frame.step_id))
            for serial, auto in (extra_entries or ()):
                fname = f"{serial:05d}-{'Combat-auto' if auto else 'Combat'}.bin"
                p = folder / fname
                p.write_bytes(b"CORRUPT")

            with mock.patch.object(practice_advisor.review, "RecordingBackend", _FakeBackend), \
                 mock.patch.object(practice_advisor.review, "picked_actions", return_value=picked_logs or {}), \
                 mock.patch.object(
                     practice_advisor.review,
                     "recorded_decisions",
                     return_value=[(s, None, a, f, act, ch) for s, a, f, act, ch in records],
                 ):
                return practice_advisor.extract_floor_prefix(
                    sess, floor, target_serial, advisor_dir=adv_dir, advisor_mod=adv_dir, burst=burst
                )

    def test_extract_skips_auto_and_keeps_valid_floor_prefix(self):
        records = [
            (10, False, _FakeFrame(floor=1, kind=1, ep=6, step=3, n_actions=5), True, 2),
            (11, False, _FakeFrame(floor=2, kind=1, ep=6, step=4, n_actions=6), True, 5),
            (12, True,  _FakeFrame(floor=2, kind=1, ep=6, step=5, n_actions=6), False, -1),  # -auto skipped
            (13, False, _FakeFrame(floor=2, kind=1, ep=6, step=5, n_actions=6), True, 1),
            (14, False, _FakeFrame(floor=2, kind=1, ep=6, step=6, n_actions=6), True, 2),    # target
        ]
        res, err = self._run_extract(records, floor=2, target_serial=14)
        self.assertIsNone(err)
        assert res is not None
        self.assertEqual([x["serial"] for x in res["prefix"]], [11, 13])
        self.assertEqual([x["chosen"] for x in res["prefix"]], [5, 1])

    def test_extract_preserves_chosen_minus_one_for_official_reset(self):
        # Reviewer P0-B Category 3: chosen=-1 in prefix must be preserved (NOT silently dropped)
        # so the next step receives prev_action=-1 and matches official server trackers_reset.
        records = [
            (5499, False, _FakeFrame(floor=22, kind=2, ep=6, step=268, n_actions=10), True, 4),
            (5500, False, _FakeFrame(floor=22, kind=2, ep=6, step=269, n_actions=10), True, -1),
            (5501, False, _FakeFrame(floor=22, kind=2, ep=6, step=270, n_actions=10), True, 8),
        ]
        res, err = self._run_extract(records, floor=22, target_serial=5501)
        self.assertIsNone(err)
        assert res is not None
        self.assertEqual([x["serial"] for x in res["prefix"]], [5499, 5500])
        self.assertEqual([x["chosen"] for x in res["prefix"]], [4, -1])

    def test_auto_anchor_only_for_a_forced_input_before_a_verified_burst(self):
        rows = [
            (20, False, _FakeFrame(floor=2, kind=1, ep=6, step=9, n_actions=4), True, 2),
            (21, True, _FakeFrame(floor=2, kind=1, ep=6, step=10, n_actions=1), False, -1),
        ]
        self.assertIsNone(self._run_extract(rows, 2, 21)[0])
        extracted, err = self._run_extract(rows, 2, 21, burst=True)
        self.assertIsNone(err)
        self.assertTrue(extracted["targetAutomatic"])
        self.assertEqual([item["serial"] for item in extracted["prefix"]], [20])
        rows[-1][2].n_actions = 2
        self.assertIsNone(self._run_extract(rows, 2, 21, burst=True)[0])
        rows[-1][2].n_actions = 1
        rows[-1][2].kind = 5
        self.assertIsNone(self._run_extract(rows, 2, 21, burst=True)[0])

    def test_rebuild_allows_expected_trackers_reset_after_chosen_minus_one(self):
        calls: list[tuple[dict, bytes]] = []
        extracted = {
            "character": "SILENT",
            "episodeId": 1,
            "floor": 44,
            "targetSerial": 2304,
            "targetKind": "COMBAT",
            "prefix": [
                {"serial": 2302, "step_id": 10, "kind": "COMBAT", "chosen": -1, "raw": _make_obs_frame(1, 10)},
                {"serial": 2303, "step_id": 11, "kind": "COMBAT", "chosen": 2, "raw": _make_obs_frame(1, 11)},
            ],
        }
        responses = [
            {"ok": True, "selection_mode": "auto", "model_character": "SILENT", "model_file": "SILENT.pt"},
            {"ok": True},  # reset
            {"ok": True, "model_file": "SILENT.pt", "trackers_reset": True},  # step 1 (initial)
            {"ok": True, "model_file": "SILENT.pt", "trackers_reset": True},  # step 2 (expected reset after prev_action=-1)
        ]
        with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)):
            out = practice_advisor.rebuild_advisor_context(
                host="127.0.0.1",
                port=47800,
                practice_game="practice-cat3",
                live_episode=5,
                character="SILENT",
                advisor_session="sess-44",
                floor=44,
                target_serial=2304,
                client_factory=lambda **kw: _FakeTcpClient(responses, calls),
            )
        self.assertTrue(out["ok"], out)
        self.assertEqual(calls[3][0]["prev_action"], -1)
        self.assertEqual(calls[3][0]["prev_step_id"], 1)
        self.assertEqual(out["lastAction"], 2)
        self.assertEqual(out["lastStepId"], 2)

    def test_extract_skips_same_floor_unlogged_map_peek_and_rescan(self):
        # Real session 70afe703-1 floor 4 pattern:
        # 38 (SHOP step=29, logged buy potion) -> 39 (MAP peek) -> 40 (SHOP step=29 unlogged re-scan) -> 41 (SHOP target).
        records = [
            (38, False, _FakeFrame(floor=4, kind=2, ep=1, step=29, n_actions=12), True, 7),   # SHOP buy potion
            (39, False, _FakeFrame(floor=4, kind=5, ep=1, step=30, n_actions=3), False, -1),  # MAP peek
            (40, False, _FakeFrame(floor=4, kind=2, ep=1, step=29, n_actions=12), False, -1), # SHOP post-map re-scan
            (41, False, _FakeFrame(floor=4, kind=2, ep=1, step=30, n_actions=7), True, 5),    # SHOP target
        ]
        res, err = self._run_extract(records, floor=4, target_serial=41)
        self.assertIsNone(err)
        assert res is not None
        self.assertEqual([x["serial"] for x in res["prefix"]], [38])
        self.assertEqual([x["chosen"] for x in res["prefix"]], [7])

    def test_extract_rejects_unlogged_non_auto_frame_fail_closed(self):
        # Reviewer P0-B case: unlogged non-auto Ask Event peek=False must NOT be silently dropped.
        records = [
            (5183, False, _FakeFrame(floor=1, kind=3, ep=6, step=1, n_actions=4), False, -1),
            (5184, False, _FakeFrame(floor=1, kind=3, ep=6, step=2, n_actions=4), True, 0),
        ]
        res, err = self._run_extract(records, floor=1, target_serial=5184)
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("5183", err or "")

    def test_rebuild_rejects_manual_character_mismatch_before_reset_or_infer(self):
        calls: list[tuple[dict, bytes]] = []
        responses = [{"ok": True, "selection_mode": "manual", "model_character": "IRONCLAD", "model_file": "IRONCLAD.pt"}]
        out = practice_advisor.rebuild_advisor_context(
            host="127.0.0.1",
            port=47800,
            practice_game="practice-abc",
            live_episode=9,
            character="DEFECT",
            zero_prefix=True,
            client_factory=lambda **kw: _FakeTcpClient(responses, calls),
        )
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["op"], "hello")

    def test_rebuild_auto_mode_switches_model_before_reset_and_infer(self):
        calls: list[tuple[dict, bytes]] = []
        responses = [
            {"ok": True, "selection_mode": "auto", "model_character": "NECROBINDER", "model_file": "NECRO.pt"},
            {"ok": True, "selection_mode": "auto", "model_character": "DEFECT", "model_file": "DEFECT.pt", "reset_flags": 0},
            {"ok": True},  # reset
        ]
        out = practice_advisor.rebuild_advisor_context(
            host="127.0.0.1",
            port=47800,
            practice_game="practice-auto1",
            live_episode=7,
            character="DEFECT",
            zero_prefix=True,
            client_factory=lambda **kw: _FakeTcpClient(responses, calls),
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual([c[0]["op"] for c in calls], ["hello", "select_model", "reset"])
        self.assertEqual(calls[1][0]["model"], "auto")
        self.assertEqual(calls[1][0]["character"], "DEFECT")
        self.assertEqual(out["modelFile"], "DEFECT.pt")
        self.assertEqual(out["modelCharacter"], "DEFECT")

    def test_rebuild_replays_remapped_prefix_and_checks_trackers_reset(self):
        calls: list[tuple[dict, bytes]] = []
        extracted = {
            "character": "FOOL",
            "episodeId": 6,
            "floor": 2,
            "targetSerial": 5194,
            "targetKind": "COMBAT",
            "prefix": [
                {"serial": 5189, "step_id": 4, "kind": "COMBAT", "chosen": 5, "raw": _make_obs_frame(6, 4)},
                {"serial": 5190, "step_id": 5, "kind": "COMBAT", "chosen": 1, "raw": _make_obs_frame(6, 5)},
            ],
        }
        responses = [
            {"ok": True, "model_character": "FOOL", "model_file": "FOOL.pt", "reset_flags": 0},
            {"ok": True},  # reset
            {"ok": True, "model_file": "FOOL.pt", "trackers_reset": True},   # step 1 (initial)
            {"ok": True, "model_file": "FOOL.pt", "trackers_reset": False},  # step 2 (must not reset)
        ]
        with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)):
            out = practice_advisor.rebuild_advisor_context(
                host="127.0.0.1",
                port=47800,
                practice_game="practice-sess1",
                live_episode=99,
                character="FOOL",
                advisor_session="375ff44d-6",
                floor=2,
                target_serial=5194,
                client_factory=lambda **kw: _FakeTcpClient(responses, calls),
            )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["prefixCount"], 2)
        self.assertEqual(out["lastAction"], 1)
        self.assertEqual(out["lastStepId"], 2)
        self.assertEqual([c[0]["op"] for c in calls], ["hello", "reset", "infer", "infer"])
        # Verify remapped OBS header offsets 20 & 24 on both infer calls
        self.assertEqual(struct.unpack_from("<II", calls[2][1], 20), (99, 1))
        self.assertEqual(struct.unpack_from("<II", calls[3][1], 20), (99, 2))
        self.assertEqual(calls[3][0]["prev_action"], 5)
        self.assertEqual(calls[3][0]["prev_step_id"], 1)

    def test_rebuild_replays_verified_burst_only_up_to_the_requested_action(self):
        calls = []
        scan = _make_obs_frame(6, 10)
        extracted = dict(character="FOOL", vocabHash=0x11223344, catalogHash=0x55667788,
                         prefix=[dict(raw=scan, chosen=4)])
        extra = [dict(raw=_make_obs_frame(6, 11), chosen=5),
                 dict(raw=_make_obs_frame(6, 12), chosen=2)]
        hello = dict(ok=True, model_character="FOOL", model_file="FOOL.pt", reset_flags=9)
        args = dict(host="127.0.0.1", port=47800, practice_game="practice-s1", live_episode=8,
                    advisor_session="s1", floor=2, target_serial=34,
                    target_seq=9, attempt_id="attempt", run_path=Path("test.run"),
                    client_factory=lambda **kw: _FakeTcpClient([hello] + [dict(ok=True)] * 4, calls))
        with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)), \
                mock.patch("practice_burst.verified_prefix", return_value=(extra, "d"*64)) as verified:
            out = practice_advisor.rebuild_advisor_context(**args)
            verified.assert_called_once_with(Path("test.run"), 2, "s1", 34, 9, "attempt", 9)
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["targetBodySha"], "d"*64)
            self.assertEqual([c[0]["prev_action"] for c in calls if c[0]["op"] == "infer"], [-1, 4, 5])
            self.assertEqual((out["lastStepId"], out["lastAction"]), (3, 2))
            calls.clear()
            verified.side_effect = ValueError("invalid replay")
            rejected = practice_advisor.rebuild_advisor_context(**args)
            self.assertFalse(rejected["ok"])
            self.assertEqual([c[0]["op"] for c in calls], ["hello"])

    def test_verified_first_action_preserves_floor_history_and_excludes_future_scan(self):
        hello = dict(ok=True, model_character="FOOL", model_file="FOOL.pt", reset_flags=9)
        for history in ([], [dict(raw=_make_obs_frame(7, 13), chosen=3)]):
            calls = []
            extracted = dict(character="FOOL", prefix=history, targetAutomatic=False)
            with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)), \
                    mock.patch("practice_burst.verified_prefix", return_value=([], "a" * 64)):
                out = practice_advisor.rebuild_advisor_context(
                    host="offline", port=0, practice_game="practice-first", live_episode=8,
                    advisor_session="s", target_serial=7, floor=2, attempt_id="final",
                    target_seq=1, run_path=Path("test.run"),
                    client_factory=lambda **kw: _FakeTcpClient([hello, dict(ok=True), dict(ok=True)], calls))
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["targetBodySha"], "a" * 64)
            self.assertEqual(out["prefixCount"], len(history))
            self.assertEqual([c[0]["op"] for c in calls], ["hello", "reset"] + ["infer"] * len(history))
            self.assertEqual(out["lastAction"], 3 if history else -1)

    def test_handoff_after_auto_peek_needs_target_proof_but_no_synthetic_decision(self):
        calls = []
        hello = dict(ok=True, model_character="FOOL", model_file="FOOL.pt", reset_flags=9)
        args = dict(host="offline", port=0, practice_game="practice-auto", live_episode=8,
                    advisor_session="s1", floor=2, target_serial=34,
                    target_seq=9, attempt_id="attempt", run_path=Path("test.run"),
                    client_factory=lambda **kw: _FakeTcpClient([hello, dict(ok=True), dict(ok=True)], calls))
        for peek, sha, expected in ((True, "e"*64, True), (True, "", False), (False, "e"*64, False)):
            calls.clear()
            extracted = dict(character="FOOL", targetAutomatic=peek,
                             prefix=[dict(raw=_make_obs_frame(6, 9), chosen=3)])
            with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)) as read, \
                    mock.patch("practice_burst.verified_prefix", return_value=([], sha)):
                result = practice_advisor.rebuild_advisor_context(**args)
                self.assertTrue(read.call_args.kwargs["burst"])
                self.assertEqual(result["ok"], expected, result)
                if expected:
                    self.assertEqual(result["targetBodySha"], sha)
                    self.assertEqual((result["prefixCount"], result["lastAction"]), (1, 3))
                    self.assertEqual([request["op"] for request, _ in calls], ["hello", "reset", "infer"])
                else:
                    self.assertEqual([request["op"] for request, _ in calls], ["hello"])

    def test_rebuild_aborts_on_unexpected_trackers_reset_and_cleans_up(self):
        calls: list[tuple[dict, bytes]] = []
        extracted = {
            "character": "FOOL",
            "episodeId": 6,
            "floor": 2,
            "targetSerial": 5194,
            "targetKind": "COMBAT",
            "prefix": [
                {"serial": 5189, "step_id": 4, "kind": "COMBAT", "chosen": 5, "raw": _make_obs_frame(6, 4)},
                {"serial": 5190, "step_id": 5, "kind": "COMBAT", "chosen": 1, "raw": _make_obs_frame(6, 5)},
            ],
        }
        responses = [
            {"ok": True, "model_character": "FOOL", "model_file": "FOOL.pt"},
            {"ok": True},  # reset
            {"ok": True, "model_file": "FOOL.pt", "trackers_reset": True},
            {"ok": True, "model_file": "FOOL.pt", "trackers_reset": True},  # unexpected reset on step 2!
            {"ok": True},  # cleanup reset
        ]
        with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)):
            out = practice_advisor.rebuild_advisor_context(
                host="127.0.0.1",
                port=47800,
                practice_game="practice-sess2",
                live_episode=99,
                character="FOOL",
                advisor_session="375ff44d-6",
                floor=2,
                target_serial=5194,
                client_factory=lambda **kw: _FakeTcpClient(responses, calls),
            )
        self.assertFalse(out["ok"])
        self.assertEqual(calls[-1][0]["op"], "reset")
        self.assertEqual(calls[-1][0]["game"], "practice-sess2")

    def test_extract_rejects_missing_frame_step_id_gap_regression(self):
        # CI-safe synthetic regression mirroring 375ff44d-5 floor 42 missing #4883 (step 802):
        # 4882 (step 801) -> [4883 missing] -> 4884 (step 803) -> 4885 (target, step 804).
        records = [
            (4882, False, _FakeFrame(floor=42, kind=4, ep=5, step=801, n_actions=6), True, 3),
            (4884, False, _FakeFrame(floor=42, kind=4, ep=5, step=803, n_actions=6), True, 4),
            (4885, False, _FakeFrame(floor=42, kind=4, ep=5, step=804, n_actions=6), True, 3),
        ]
        res, err = self._run_extract(records, floor=42, target_serial=4885)
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("step_id 不连续", err or "")

    def test_extract_rejects_step_id_gap_before_target(self):
        records = [
            (4882, False, _FakeFrame(floor=42, kind=4, ep=5, step=801, n_actions=6), True, 3),
            (4885, False, _FakeFrame(floor=42, kind=4, ep=5, step=803, n_actions=6), True, 3),
        ]
        res, err = self._run_extract(records, floor=42, target_serial=4885)
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("目标帧 step_id 不连续", err or "")

    def test_extract_rejects_corrupt_undecodable_frame_in_floor(self):
        # Frame #12 exists on disk in entries, but recorded_decisions skipped it due to decode failure.
        records = [
            (10, False, _FakeFrame(floor=1, kind=5, ep=1, step=5, n_actions=3), True, 1),
            (11, False, _FakeFrame(floor=2, kind=1, ep=1, step=6, n_actions=5), True, 2),
            (13, False, _FakeFrame(floor=2, kind=1, ep=1, step=7, n_actions=5), True, 1),
        ]
        res, err = self._run_extract(records, floor=2, target_serial=13, extra_entries=[(12, False)])
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("#12", err or "")
        res, err = self._run_extract(records, floor=2, target_serial=13, extra_entries=[(12, True)])
        self.assertIsNone(err)
        self.assertIsNotNone(res)

    def test_extract_rejects_missing_floor_first_frame_when_prefix_non_empty(self):
        # CI-safe synthetic regression mirroring DEFECT #4885 missing floor-42 first frame #4848 (step 746)
        # while prefix is still non-empty (steps 747, 748 -> target 749).
        records = [
            (4847, False, _FakeFrame(floor=41, kind=5, ep=5, step=745, n_actions=3), True, 1),
            # 4848 (floor 42, step 746) missing!
            (4849, False, _FakeFrame(floor=42, kind=1, ep=5, step=747, n_actions=6), True, 2),
            (4850, False, _FakeFrame(floor=42, kind=1, ep=5, step=748, n_actions=6), True, 1),
            (4851, False, _FakeFrame(floor=42, kind=4, ep=5, step=749, n_actions=6), True, 3),
        ]
        res, err = self._run_extract(records, floor=42, target_serial=4851)
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("首帧", err or "")

    def test_extract_rejects_consecutive_missing_floor_opening_frames(self):
        # Consecutive missing frames at floor start (steps 746 and 747 both missing) with non-empty prefix.
        records = [
            (4847, False, _FakeFrame(floor=41, kind=5, ep=5, step=745, n_actions=3), True, 1),
            (4850, False, _FakeFrame(floor=42, kind=1, ep=5, step=748, n_actions=6), True, 1),
            (4851, False, _FakeFrame(floor=42, kind=4, ep=5, step=749, n_actions=6), True, 3),
        ]
        logs = {
            ("test-sess-1", 746, "COMBAT"): [{"step": 746, "chosen": 0}],
            ("test-sess-1", 747, "COMBAT"): [{"step": 747, "chosen": 2}],
        }
        res, err = self._run_extract(records, floor=42, target_serial=4851, picked_logs=logs)
        self.assertIsNone(res)
        self.assertIsNotNone(err)

    def test_extract_rejects_reverse_decision_log_missing_first_floor_frame(self):
        # Floor 1 step 1 is present in decisions log, but its .bin is missing; target is step 2 (no prior floor).
        records = [
            (2, False, _FakeFrame(floor=1, kind=3, ep=1, step=2, n_actions=4), True, 1),
        ]
        logs = {("test-sess-1", 1, "EVENT"): [{"step": 1, "chosen": 0}]}
        res, err = self._run_extract(records, floor=1, target_serial=2, picked_logs=logs)
        self.assertIsNone(res)
        self.assertIsNotNone(err)
        self.assertIn("step=1", err or "")

    def test_rebuild_rejects_vocab_hash_mismatch(self):
        calls: list[tuple[dict, bytes]] = []
        extracted = {
            "character": "DEFECT",
            "episodeId": 1,
            "floor": 5,
            "targetSerial": 4126,
            "targetKind": "SHOP",
            "vocabHash": 0x11223344,
            "catalogHash": 0x55667788,
            "prefix": [],
        }
        responses = [{
            "ok": True,
            "selection_mode": "auto",
            "model_character": "DEFECT",
            "model_file": "DEFECT.pt",
            "vocab_hash": "0x99999999",
            "catalog_hash": "0x55667788",
        }]
        with mock.patch.object(practice_advisor, "extract_floor_prefix", return_value=(extracted, None)):
            out = practice_advisor.rebuild_advisor_context(
                host="127.0.0.1",
                port=47800,
                practice_game="practice-vh",
                live_episode=2,
                character="DEFECT",
                advisor_session="sess",
                floor=5,
                target_serial=4126,
                client_factory=lambda **kw: _FakeTcpClient(responses, calls),
            )
        self.assertFalse(out["ok"])
        self.assertIn("词表哈希不一致", out["error"])

    def test_recovery_replays_original_then_practice_actions_and_rejects_drift(self):
        prefix = [dict(raw=_make_obs_frame(52, 47), chosen=2)]
        history = [dict(frame=base64.b64encode(_make_obs_frame(9, step)).decode(), chosen=action)
                   for step, action in [(2, 3), (3, 0)]]
        digest = practice_advisor._prefix_digest(prefix, "a", 1)
        hello = dict(ok=True, model_character="DEFECT", model_file="a", reset_flags=1,
                     vocab_hash=0x11223344, catalog_hash=0x55667788)
        def rebuild(rows, model="a", flags=1, reset=False):
            calls = []
            replies = [dict(hello, model_file=model, reset_flags=flags), {"ok": True},
                       {"ok": True}, {"ok": True, "trackers_reset": reset}, {"ok": True}]
            with (mock.patch.object(practice_advisor, "extract_floor_prefix",
                                    return_value=(dict(prefix=list(prefix), character="DEFECT"), "")),
                  mock.patch.object(practice_advisor.review, "RecordingBackend") as backend):
                backend.return_value.decode.return_value.n_actions = 4
                result = practice_advisor.rebuild_advisor_context(
                    host="localhost", port=1234, practice_game="practice-new", live_episode=9, advisor_mod=Path("."),
                    character="DEFECT", client_factory=lambda **kw: _FakeTcpClient(replies, calls),
                    recovery=dict(prefix=digest, history=rows))
            return result, calls
        result, calls = rebuild(history)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["lastAction"], result["lastStepId"]), (0, 3))
        self.assertEqual([h["prev_action"] for h, _ in calls[2:]], [-1, 2, 3])
        self.assertEqual([struct.unpack_from("<II", b, 20) for _, b in calls[2:]], [(9, 1), (9, 2), (9, 3)])
        for rows in ([], history[1:], [history[0], history[0]], [dict(history[0], chosen=True)],
                     [dict(history[0], chosen=4)], [dict(history[0], frame="invalid")]):
            res, calls = rebuild(rows)
            self.assertFalse(res["ok"])
            self.assertEqual(len(calls), 1)
        for changes in (dict(model="b"), dict(flags=2), dict(reset=True)):
            self.assertFalse(rebuild(history, **changes)[0]["ok"])

    def test_reset_practice_game_rejects_non_practice_slot(self):
        out = practice_advisor.reset_practice_game(host="127.0.0.1", port=47800, practice_game="official-1")
        self.assertFalse(out["ok"])


if __name__ == "__main__":
    unittest.main()
