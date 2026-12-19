"""Single-card stages, including guards against accidental multi-select analysis."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import progressive
import single_target
import room_replay
import review


class SingleTargetTests(unittest.TestCase):
    def test_only_new_required_deck_selections(self):
        s = NS(Kind=NS(CARD_SELECT=1), G=NS(IN_COMBAT=0, SEL_MIN=1, SEL_MAX=2, SEL_COUNT=3, KIND_SUB=4),
               CardSelectSub=NS(DECK_UPGRADE=7, DECK_REMOVAL=10, DECK_TRANSFORM=8, DECK_ENCHANT=9, DECK_GENERIC=11),
               Table=NS(ACTIONS=0), ActionCol=NS(VERB=0), Verb=NS(SELECT_CARD=7))
        frame = NS(kind=1, table=lambda _: [[9], [7], [7], [8]])
        for sub in range(7, 12):
            frame.gvals = [0, 1, 1, 0, sub]
            self.assertEqual(single_target.options(frame, s), [1, 2])
        for state in ([0,2,2,0,7], [0,3,3,0,10], [0,2,2,1,7], [0,0,1,0,9],
                      [0,1,1,1,7], [1,1,1,0,7], [0,1,1,0,3]):
            frame.gvals = state
            self.assertFalse(single_target.options(frame, s))

    def test_policy_ignores_cancel_and_banned_rows(self):
        r = dict(actions=[dict(row=3),dict(row=1,banned=True),dict(row=2),dict(row=0)])
        self.assertEqual(single_target.policy(r, [0, 1, 2]), 2)
        self.assertIsNone(single_target.policy(r, [1]))

    def test_ai_priority_and_win_rank_differ(self):
        names = {1:"A", 2:"B", 3:"C"}
        scores = {1:[.71]*4, 2:[.69]*4, 3:[.73]*4}
        data = single_target.summarize(scores, 1, 2, names, "stable", None, False)
        self.assertAlmostEqual(data["target_loss"], .02)
        self.assertEqual([t["label"] for t in data["targets"]], ["C","A","B"])
        self.assertTrue(data["targets"][-1]["ai"])
        self.assertTrue(data["targets"][1]["played"])
        self.assertIsNone(single_target.summarize(scores, None, 2, names, "stable", None, False)["target_loss"])

    def test_same_as_ai_and_random_target_uncertainty(self):
        data = single_target.summarize({1:[.6]*4}, 1, 1, {1:"A",2:"B"}, "stable", None, False)
        self.assertEqual(data["target_comparison"], "uncompared")
        self.assertIsNone(data["target_loss"])
        scores = {1:[.4,.8]*16, 2:[.8,.4]*16}
        data = single_target.summarize(scores, 1, 2, {1:"A",2:"B"}, "uncertain", None, True)
        self.assertIsNone(data["target_loss"])
        self.assertTrue(data["conditional"])

    def test_shared_seed_schedule_covers_parent(self):
        draws = []
        def sim(i, seed):
            draws.append(seed)
            return .5, ()
        status, values = review.finish_scores(room_replay.paired_estimates("a", [1,2], sim, 16))
        self.assertEqual((status,len(values[1])),("stable",16))
        self.assertEqual(draws[::2], draws[1::2])

    def test_shared_draws_extend_only_once_and_never_select_with_hindsight(self):
        calls, cards = set(), set()
        def simulate(i, seed):
            self.assertNotIn((i, seed), calls)
            calls.add((i, seed))
            return (.8 if i == 1 else .7), seed
        def child(i, card, seed, conditional):
            self.assertFalse(conditional)
            self.assertEqual((i, card), (1, 5))
            self.assertIn((i, seed), calls)
            self.assertNotIn(seed, cards)
            cards.add(seed)
            return (.9 if len(cards)%2 else .7), seed
        def plan(i):
            return (3, 5, {3:"AI",5:"actual"}, [3,5], False) if i == 1 else None
        state, scores, details = review.finish_scores(
            room_replay.staged_estimates("test",[1,2],simulate,plan,child))
        self.assertEqual(state,"stable")
        self.assertEqual((len(cards), len(calls)), (32,64))
        self.assertEqual(scores[1],[.8]*32)
        self.assertEqual(details[1]["target_comparison"],"uncertain")
        self.assertIsNone(details[1]["target_loss"])

    def test_death_stays_with_the_target_that_died(self):
        def plan(i):
            return (0, 1, {0: "AI", 1: "actual"}, [0, 1], False) if i == 1 else None
        status, scores, details = review.finish_scores(room_replay.staged_estimates(
            "death", [1, 2], lambda i, seed: (room_replay.DEATH if i == 1 else .4, ()),
            plan, lambda *args: (.6, ())))
        self.assertEqual(status, "stable")
        self.assertEqual(scores[1], [.6] * 4)
        self.assertEqual(scores[1].death_samples, 0)
        self.assertEqual([(t["action"], t["death_samples"]) for t in details[1]["targets"]],
                         [(1, 0), (0, 4)])

    def test_revealed_menu_cannot_raise_parent(self):
        def simulate(i, seed):
            return (.7 if i == 1 else .75), ()
        def plan(i):
            return (0, 1, {0:"A",1:"B"}, [0,1], True) if i == 1 else None
        def child(i, card, seed, conditional):
            self.assertTrue(conditional)
            return (.90 if card == 0 else .87), ()
        status, scores, details = review.finish_scores(
            room_replay.staged_estimates("random", [1,2],simulate,plan,child))
        self.assertEqual(status,"stable")
        self.assertEqual(scores[1],[.7]*4)
        self.assertAlmostEqual(details[1]["target_loss"],.03)
        self.assertTrue(details[1]["conditional"])

    def test_failed_target_cannot_leave_partial_winner(self):
        plan = lambda i: (0,1,{0:"A",1:"B"},[0,1],False)
        result = review.finish_scores(room_replay.staged_estimates(
            "failure",[0],lambda i,seed: (.8,()),plan,lambda *args:None))
        self.assertEqual(result,("failed",{},{}))

    def test_player_can_beat_policy_and_improve_operation(self):
        def plan(i):
            return (0,1,{0:"AI",1:"actual"},[0,1],False) if i == 1 else None
        status, scores, details = review.finish_scores(room_replay.staged_estimates(
            "upgrade",[1,2],lambda i,seed: (.70+i*.01,()),plan,lambda *args:(.8,())))
        self.assertEqual(scores[1],[.8]*4)
        self.assertEqual(details[1]["target_loss"],0)
        self.assertEqual(status,"stable")

    def test_deep_merge_is_local_and_rejects_mismatch(self):
        initial = [dict(label="升级", played=True, target_count=2, targets=[dict(played=True,action=1)])]
        point = dict(review_source="s:2", pwin=.6, review_before=.7, model="m",
                     choice_results=initial, comparison="stable")
        old = dict(points=[point, {"id":"other"}], from_cache=True)
        origin = dict(id="s:2", model="m", actual_win=.6, pwin=.7, comparison="stable")
        deep = [dict(initial[0], targets=[dict(played=True,action=1),dict(played=False,action=2)])]
        result = progressive.merge_deep(old,point,origin,deep)
        self.assertIs(result["points"][1],old["points"][1])
        self.assertIs(result["points"][0]["initial"]["choice_results"], initial)
        self.assertEqual(result["points"][0]["pwin"], .6)
        self.assertNotIn("initial",point)
        for changed, rows in ((dict(origin,model="x"),deep),(dict(origin,actual_win=.64),deep),
                              (origin,initial),(origin,[])):
            with self.assertRaises(RuntimeError):
                progressive.merge_deep(old,point,changed,rows)


if __name__ == "__main__":
    unittest.main()
