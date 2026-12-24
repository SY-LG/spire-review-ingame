"""Decision-time sampling and the observed curve must be independent."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review
import review_nodes
import room_replay


def estimate(simulate, legal=(0, 1)):
    return review.finish_scores(room_replay.paired_estimates("run:1", legal, simulate))


class SamplingTests(unittest.TestCase):
    def test_room_simulation_finishes_rewards_and_does_not_reopen_a_skipped_offer(self):
        kinds = SimpleNamespace(CARD_SELECT=1, CONFIRM=2, CARD_REWARD=3, BUNDLE=4, CRYSTAL=5, REWARD=6,
                                EVENT=8, SHOP=9, MAP=10, REST=11)
        schema = SimpleNamespace(Kind=kinds, H=SimpleNamespace(HOST_US=14), G=SimpleNamespace(IN_COMBAT=0))
        backend = Mock(schema=schema)
        replay = object.__new__(room_replay.RoomReplay)

        def frame(kind):
            return SimpleNamespace(kind=kind, n_actions=2, gvals=[0], relic_digest="r",
                                   payload=bytes(60) + bytes([kind]))

        replay._native = Mock(side_effect=[frame(k) for k in (5, 6, 3, 6, 8)])
        rooms = (kinds.EVENT, kinds.REST, kinds.SHOP)
        backend.evaluate.side_effect = lambda *args: dict(model="test", pwin=.78 if args[1][-1] in rooms else .25,
                                                          actions=[dict(row=1), dict(row=0)])
        with (patch.object(room_replay, "complete_layout", return_value=True),
              patch.object(room_replay, "public_key", return_value=b"same menu")):
            args = backend, "save", [], 1, 42, None, "test", 9, "DEFECT", "test", {}
            opening = frame(kinds.EVENT)
            score, path = replay._score_branch(*args, opening)
            self.assertEqual(replay._native.call_args.args[2], [1, 1, 1, 1, 0])
            for room in rooms:
                with self.subTest(room=room):
                    replay._native.side_effect = [frame(kinds.REWARD), frame(kinds.REWARD), frame(room)]
                    settled, direct = replay._score_branch(*args, frame(room))
                    self.assertEqual((settled, len(direct)), (.78, 3))
                    replay._native.side_effect = [frame(kinds.REWARD), None]
                    self.assertIsNone(replay._score_branch(*args, frame(room)))
            replay._native.side_effect = [frame(6)]
            picked, child = replay._score_branch(*args, frame(kinds.CARD_REWARD))
            self.assertEqual((picked, len(child)), (.25, 1))
            replay._native.side_effect = [frame(7)]
            self.assertIsNone(replay._score_branch(*args, opening))
            schema.Table = SimpleNamespace(ACTIONS=1)
            schema.ActionCol = SimpleNamespace(VERB=0)
            schema.Verb = SimpleNamespace(CANCEL=3)
            menu = frame(kinds.CARD_SELECT)
            menu.table = lambda _: {(1, 0): 3}
            replay._native.side_effect = [menu, opening]
            with patch.object(room_replay, "exact_public_match", return_value=True):
                self.assertIsNone(replay._score_branch(*args, opening))
        self.assertEqual((score, len(path)), (.78, 5))

    def test_death_counts_as_zero_without_hiding_other_estimates(self):
        status, scores = estimate(lambda i, seed: (room_replay.DEATH if i else .126, []))
        self.assertEqual(status, "stable")
        self.assertEqual(scores, {0: [.126] * 4, 1: [0.] * 4})
        self.assertEqual([v.death_samples for v in scores.values()], [0, 4])
        self.assertEqual(estimate(lambda i, seed: (room_replay.DEATH, []) if i else None), ("failed", {}))

    def test_mixed_deaths_do_not_label_a_model_zero_as_death(self):
        n = 0
        def simulate(i, seed):
            nonlocal n
            if not i:
                return 0., []
            n += 1
            return (room_replay.DEATH if n % 2 else .6), []

        _, scores = estimate(simulate)
        self.assertEqual(scores[0].death_samples, 0)
        self.assertEqual(scores[1].death_samples, len(scores[1]) // 2)
        self.assertAlmostEqual(room_replay.fmean(scores[1]), .3)

    def test_terminal_branch_never_asks_model_for_missing_frame(self):
        replay = object.__new__(room_replay.RoomReplay)
        replay._native = Mock(side_effect=[room_replay.DEATH, None])
        backend = Mock()
        args = (backend, "save", [], 1, 42, None, "context", 1, "REGENT", "test", {}, None)
        self.assertEqual(replay._score_branch(*args), (room_replay.DEATH, []))
        self.assertIsNone(replay._score_branch(*args))
        backend.evaluate.assert_not_called()

    def test_gold_gain_requires_complete_equal_positive_samples(self):
        self.assertEqual(room_replay.consistent_gold_gain([15] * 4, 4), 15)
        for changes in ([0] * 4, [-15] * 4, [15, 14, 15, 15], [15] * 3, [None] * 4, []):
            with self.subTest(changes=changes):
                self.assertIsNone(room_replay.consistent_gold_gain(changes, 4))
        self.assertIsNone(room_replay.consistent_gold_gain([], 0))

    def test_identical_trajectories_stop_and_preserve_ties(self):
        status, scores = estimate(lambda i, seed: (0.7, i))
        self.assertEqual(status, "stable")
        self.assertEqual(scores, {0: [0.7] * 4, 1: [0.7] * 4})

    def test_seeds_paired_across_all_actions_and_reproducible(self):
        draws = []

        def simulate(i, seed):
            draws.append((i, seed))
            return (0.4 if seed % 2 else 0.8) + i * 0.01, seed

        status, scores = estimate(simulate, (3, 0, 1))
        self.assertEqual(status, "stable")
        self.assertEqual(len(scores[0]), 8)
        for n in range(0, len(draws), 3):
            self.assertEqual(len(set(seed for i, seed in draws[n:n+3])), 1)
        original = list(draws)
        draws.clear()
        estimate(simulate, (3, 0, 1))
        self.assertEqual(original, draws)
        self.assertEqual(len(set(seed for _, seed in draws)), 8)

    def test_opposing_draws_cannot_be_ranked_by_hindsight(self):
        counts = [0, 0]

        def simulate(i, seed):
            counts[i] += 1
            return (0.8 if (counts[i] + i) % 2 else 0.4) + i * .001, seed

        status, scores = estimate(simulate)
        self.assertEqual(status, "uncertain")
        self.assertEqual(counts, [32, 32])
        self.assertAlmostEqual(max(map(room_replay.fmean, scores.values())), .601)

    def test_late_failure_invalidates_entire_comparison(self):
        count = 0

        def simulate(i, seed):
            nonlocal count
            count += 1
            return None if count == 12 else (.5, seed)

        self.assertEqual(estimate(simulate), ("failed", {}))
        self.assertEqual(count, 12)

    def test_first_four_samples_are_not_enough_for_changing_trajectories(self):
        status, scores = estimate(lambda i, seed: (.6 + .1 * i, seed))
        self.assertEqual((status, len(scores[0])), ("stable", 8))

    def test_check_all_challengers_not_only_player(self):
        status = room_replay.comparison_status(
            {0: [.2] * 8, 1: [.71, .78] * 4, 2: [.78, .70] * 4}, False)
        self.assertEqual(status, "uncertain")

    def test_unclear_winner_but_player_is_consistently_behind(self):
        scores = {1: [.84] * 32, 2: [.875] * 32, 3: [.88, .869] * 16}
        self.assertEqual(room_replay.comparison_status(scores, False), "uncertain")
        self.assertAlmostEqual(room_replay.conservative_loss(scores, 1), .034)
        self.assertIsNone(room_replay.conservative_loss(scores, 2))
        self.assertIsNone(room_replay.conservative_loss(scores, 3))

    def test_conservative_loss_discounts_noise_and_requires_both_halves(self):
        scores = {1: [.6] * 32, 2: [.8, .7] * 16, 3: [.7, .8] * 16}
        loss = room_replay.conservative_loss(scores, 1)
        self.assertAlmostEqual(loss, .15 - 3.25 * room_replay.stdev(scores[2]) / 32**.5)
        split = {1: [.6] * 32, 2: [.59] * 16 + [.8] * 16, 3: [.8] * 16 + [.59] * 16}
        self.assertIsNone(room_replay.conservative_loss(split, 1))
        self.assertIsNone(room_replay.conservative_loss(scores, 9))
        scores[2].pop()
        self.assertIsNone(room_replay.conservative_loss(scores, 1))

    def test_visible_bundle_uses_one_legal_continuation_and_reuses_only_identical_peeks(self):
        kinds = SimpleNamespace(CARD_SELECT=1, CONFIRM=2, CARD_REWARD=3, BUNDLE=4, CRYSTAL=5, REWARD=6,
                                EVENT=8, SHOP=9, MAP=10, REST=11)
        schema = SimpleNamespace(Kind=kinds, H=SimpleNamespace(HOST_US=14), G=SimpleNamespace(IN_COMBAT=0))
        backend = Mock(schema=schema)
        backend.evaluate.side_effect = [
            {"model": "test", "actions": [{"row": 0, "banned": True}, {"row": 1}]},
            {"model": "test", "pwin": .78},
            {"model": "test", "pwin": .74},
        ]
        replay = object.__new__(room_replay.RoomReplay)
        def frame(kind, timing, state):
            return SimpleNamespace(kind=kind, n_actions=2, gvals=[0], relic_digest="r",
                                   payload=bytes(56) + timing.to_bytes(4, "little") + bytes([state]))
        replay._native = Mock(side_effect=[frame(4, 1, 1), frame(8, 1, 2),
                                           frame(4, 2, 1), frame(8, 2, 2),
                                           frame(4, 3, 1), frame(8, 3, 3)])
        cache = {}
        with patch.object(room_replay, "complete_layout", return_value=True):
            results = [replay._score_branch(backend, "save", [5], 2, seed, None,
                                            "context", 50, "DEFECT", "test", cache, frame(8, 0, 0))
                       for seed in (1, 2, 3)]
        self.assertEqual([x[0] for x in results], [.78, .78, .74])
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(backend.evaluate.call_count, 3)
        self.assertEqual(replay._native.call_args.args[2], [5, 2, 1])
        self.assertEqual(replay._native.call_args.kwargs, {"fork": 1, "seed": 3})


class TimelineTests(unittest.TestCase):
    def test_conservative_loss_belongs_to_source_not_later_decision(self):
        before = dict(id="first", model="m", kind="EVENT", pwin=.84,
                      comparison="conservative", conservative_loss=.034, session="s")
        after = dict(session="s", model="m", pwin=.79, conservative_loss=.13)
        point = review_nodes._point(before, after, "A", "choice")
        self.assertEqual((point["comparison"], point["conservative_loss"]), ("conservative", .034))
        self.assertEqual(point["pwin"], .79)

    def test_curve_never_uses_simulated_mean_even_for_ancients(self):
        for kind in ("EVENT", "CARDREWARD", "BUNDLE", "SHOP"):
            with self.subTest(kind=kind):
                before = dict(id="opening", session="s", model="m", kind=kind, pwin=.85,
                              ancient=kind == "EVENT", comparison="stable", actual_win=.80,
                              estimates=[dict(label="A", played=True, win=.83),
                                         dict(label="B", played=False, win=.81)])
                after = dict(session="s", model="m", pwin=.79)
                point = review_nodes._point(before, after, "A", "choice")
                self.assertEqual(point["pwin"], .80)
                self.assertEqual(point["choice_results"][0]["win"], .83)
                self.assertEqual(point["comparison"], "stable")
                self.assertEqual(point["review_before"], .85)

    def test_reward_label_keeps_only_gains_and_tooltip_keeps_full_cost(self):
        before = dict(id="opening", session="s", model="m", kind="EVENT", pwin=.85,
                      relic_state=["retained", "spent"])
        after = dict(session="s", model="m", pwin=.79, relic_state=["retained", "A", "B"])
        point = review_nodes._point(before, after, "trade", "choice")
        self.assertEqual(point["rewards_label"], "A、B")
        self.assertIn("spent", str(point["effects"]))

    def test_missing_scores_never_substitute_actual_for_expectation(self):
        before = dict(id="opening", session="s", model="m", kind="CARDREWARD", pwin=.85,
                      card_options=[dict(label="A", played=True), dict(label="B", played=False)])
        point = review_nodes._point(before, dict(session="s", model="m", pwin=.79), "A", "choice")
        self.assertEqual(point["pwin"], .79)
        self.assertEqual([item["win"] for item in point["choice_results"]], [None, None])


if __name__ == "__main__":
    unittest.main()
