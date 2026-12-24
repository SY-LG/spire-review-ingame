"""Checks for full-fight valuations, independent of the game and model files."""
import base64
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import post_combat as post


class PostCombatTests(unittest.TestCase):
    def setUp(self):
        self.run = dict(win=False, was_abandoned=False, seed="test", start_time=123,
                        players=[{}], map_point_history=[[{}, {}]])
        rec = dict(floor=2, act=0, attempt="A", seed="test", start=123)
        self.attempt = dict(rec, begin=rec, end=dict(rec, won=True, hp=15), won=True)
        self.opening = bytes(64) + b"opening"
        self.engine = Mock()
        self.engine.infer.return_value = dict(ok=True, model="m", reset_flags=134216475, pwin=.65)
        self.observed = post.Observations(self.engine, "m")
        self.observed.infer(frame_bytes=self.opening)
        self.reward = base64.b64encode(b"unclaimed").decode()
        self.player = dict(combatWon=True, combatFinished=True, finalSnapshot=dict(hp=15),
                           openingDigest=hashlib.sha256(b"opening").hexdigest().upper(),
                           stepFrames=[dict(action=8, turn=1, frame="player")], resolvedHostActions=[8],
                           rewardFrame=self.reward)
        self.ai = dict(combatWon=True, combatFinished=True, finalSnapshot=dict(hp=12),
                       turns=[dict(turn=1, actions=[dict(row=9)])], modelSteps=1, rewardFrame=self.reward)
        self.schema = SimpleNamespace(Kind=SimpleNamespace(REWARD=4), Table=SimpleNamespace(SEATS=1),
                                      G=SimpleNamespace(IN_COMBAT=0, TOTAL_FLOOR=1),
                                      SeatCol=SimpleNamespace(HP=0))
        self.frame = SimpleNamespace(kind=4, gvals=[0, 2], table=Mock(side_effect=[{(0, 0): 15}, {(0, 0): 12}]))
        self.enterContext(patch.dict(sys.modules, {
            "spire": SimpleNamespace(schema=self.schema),
            "spire.proto": SimpleNamespace(parse_frame=lambda raw, verify_hashes: self.frame)
        }))
        self.build = self.enterContext(patch.object(post.combat_replay, "build_turn_contexts",
            side_effect=lambda engine, frames, capture_steps: {1: frames[0]["action"]}))
        self.enterContext(patch.object(post.combat_replay, "install_context", side_effect=lambda e, g, c: c))
        self.cleanup = self.enterContext(patch.object(post.combat_replay, "cleanup_context"))

    def compare(self):
        return post.compare(self.run, 2, self.attempt, None, self.player, self.ai, self.observed)

    def test_estimates_use_independent_histories_and_first_reward(self):
        self.assertEqual(self.compare(), dict(player=.65, ai=.65, victory=False, attempt="A"))
        self.assertEqual(self.cleanup.call_count, 2)
        calls = self.engine.infer.call_args_list[1:]
        self.assertEqual([c.kwargs["prev_action"] for c in calls], [8, 9])
        self.assertTrue(all(c.kwargs["frame_bytes"] == b"unclaimed" and c.kwargs["peek"] for c in calls))
        self.assertNotEqual(calls[0].kwargs["game"], calls[1].kwargs["game"])

    def test_reject_mismatched_opening_incomplete_actions_and_unknown_death(self):
        for replay, change in [(self.player, dict(openingDigest="different")),
                               (self.ai, dict(modelSteps=2)), (self.ai, dict(combatFinished=False)),
                               (self.player, dict(rewardFrame=None)), (self.ai, dict(combatWon=False)),
                               (self.attempt, dict(end=None))]:
            with self.subTest(change=change), patch.dict(replay, change), self.assertRaises(ValueError):
                self.frame.table.side_effect = [{(0, 0): 15}, {(0, 0): 12}]
                self.compare()

    def test_no_substitute_for_reward_or_correct_floor_hp_and_model(self):
        for kind, floor, hp in [(1, 2, 15), (4, 3, 15), (4, 2, 10)]:
            self.frame.kind = kind
            self.frame.gvals[1] = floor
            self.frame.table.side_effect = [{(0, 0): hp}]
            with self.assertRaises(ValueError):
                self.compare()
        self.build.assert_not_called()
        self.frame.table.side_effect = [{(0, 0): 15}]
        self.engine.infer.return_value["model"] = "other"
        with self.assertRaises(ValueError):
            self.compare()
        self.cleanup.assert_called_once()

    def test_confirmed_death_is_zero_even_when_ai_wins(self):
        self.run.update(killed_by_encounter="ENCOUNTER.X")
        self.run["map_point_history"][0][1].update(rooms=[dict(model_id="ENCOUNTER.X")],
                                                  player_stats=[dict(current_hp=0)])
        self.attempt.update(won=False)
        self.attempt["end"].update(won=False, hp=0)
        self.player.update(combatWon=False, finalSnapshot=dict(hp=0), rewardFrame=None)
        self.frame.table.side_effect = [{(0, 0): 12}]
        self.assertEqual(self.compare()["player"], 0)
        self.build.assert_called_once()
        self.ai.update(combatWon=False, finalSnapshot=dict(hp=0), rewardFrame=None)
        self.assertEqual(self.compare()["ai"], 0)
        self.run.update(was_abandoned=True)
        with self.assertRaises(ValueError):
            self.compare()

    def test_only_confirmed_final_victory_skips_reward_estimates(self):
        self.run.update(win=True)
        with self.assertRaises(ValueError):
            self.compare()
        self.run["map_point_history"][0][1].update(map_point_type="boss",
            rooms=[dict(model_id="ENCOUNTER.X", room_type="boss")], player_stats=[dict(current_hp=15)])
        self.assertEqual(self.compare(), dict(attempt="A", player=1., ai=1., victory=True))
        self.build.assert_not_called()
        self.run["map_point_history"].append([{}])
        self.assertFalse(self.compare()["victory"])

    def test_missing_estimate_cannot_be_reused(self):
        ok = dict(attempt="A", victory=False, player=0., ai=.98)
        self.assertTrue(post.reusable(ok))
        for bad in (None, {}, dict(ok, error="missing"), dict(ok, ai=float("nan")), dict(ok, player=False)):
            self.assertFalse(post.reusable(bad))
