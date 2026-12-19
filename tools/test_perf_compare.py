"""Adversarial checks on hand-calculated examples, independent of game data."""
from copy import deepcopy
from math import nextafter
import unittest

if __package__:
    from .perf_compare import choice_ranking, compare_reports, validate_report
else:
    from perf_compare import choice_ranking, compare_reports, validate_report


def report():
    # Went from 75% to 87.5% in play. The best operation was worth 75%,
    # the chosen operation 62.5%, and its selected card only 50%.
    start = dict(id="s:3", floor=12, serial=3, session="s", continuity="s",
                 model="test", top=[], pwin=.75, combat=False, chosen="锻造",
                 choice_status="completed", choice_result="s:4")
    end = dict(id="s:4", floor=12, serial=4, session="s", continuity="s",
               model="test", top=[], pwin=.875, combat=False, chosen="")
    targets = [
        dict(action=1, label="防御", played=False, ai=True, win=.625, replay_samples=4),
        dict(action=2, label="打击", played=True, ai=False, win=.5, replay_samples=4),
    ]
    choices = [
        dict(action=2, label="休息", played=False, win=.75, replay_samples=4),
        dict(action=0, label="锻造", played=True, win=.625, replay_samples=4,
             targets=targets, target_count=5, target_comparison="stable", conditional=False,
             target_loss=.125),
    ]
    choice = dict(end, id="s:3/result/choice", review_source="s:3", stage="升级了打击",
                  review_kind="choice", review_before=.75, comparison="stable", choice_results=choices)
    return dict(decisions=[start, end], model=["test"], points=[choice],
                battles=[], warnings=[], saved_at="earlier")


class ExactComparisonTests(unittest.TestCase):
    def test_only_save_time_ignored(self):
        a = report()
        b = dict(a, saved_at="later")
        self.assertFalse(compare_reports(a, b))
        self.assertTrue(compare_reports(a, dict(b, warnings=["重放失败"])))
        self.assertTrue(compare_reports(a, dict(b, from_cache=True)))

    def test_single_ulp_reports_target_and_floor(self):
        a = report()
        b = deepcopy(a)
        b["points"][0]["choice_results"][1]["targets"][1]["win"] = nextafter(.5, 1)
        errors = compare_reports(a, b)
        self.assertEqual(len(errors), 1)
        for text in ("第 12 层", "锻造", "打击", "win", "0.5000000000000001"):
            self.assertIn(text, errors[0])

    def test_bool_int_mismatch_and_reordered_arrays(self):
        a, b = report(), report()
        b["decisions"][0]["combat"] = 0
        self.assertTrue(compare_reports(a, b))
        b = report()
        b["points"][0]["choice_results"].reverse()
        self.assertTrue(compare_reports(a, b))
        self.assertTrue(validate_report(b))


class IndependentTests(unittest.TestCase):
    def setUp(self):
        self.data = report()
        self.point = self.data["points"][0]
        self.options = self.point["choice_results"]
        self.played = self.options[1]

    def test_expected_loss_not_actual_change(self):
        self.assertEqual(validate_report(self.data), [])
        self.assertEqual(choice_ranking(self.data), [("s:3/result/choice", .25)])
        self.point["pwin"] = .125
        self.assertEqual(choice_ranking(self.data), [("s:3/result/choice", .25)])

    def test_conditional_child_uses_own_baseline(self):
        self.played.update(conditional=True, win=.375)
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data)[0][1], .5)
        self.played["conditional"] = False
        self.assertTrue(validate_report(self.data))

    def test_invalid_shared_result_even_if_identical(self):
        self.played["target_loss"] = .25
        self.assertFalse(compare_reports(self.data, deepcopy(self.data)))
        self.assertIn("选牌损失", validate_report(self.data)[0])

    def test_invalid_target_and_sample_data(self):
        mutations = [
            dict(win=1.1), dict(win=float("nan")), dict(action=1),
            dict(ai=True), dict(played=False), dict(replay_samples=8),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                invalid = report()
                invalid["points"][0]["choice_results"][1]["targets"][1].update(mutation)
                self.assertTrue(validate_report(invalid))

    def test_uncompared_target_never_invents_loss(self):
        self.played["targets"] = self.played["targets"][:1]
        self.played["targets"][0]["played"] = True
        self.played.update(target_loss=None, target_comparison="uncompared")
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data)[0][1], .125)
        self.played["target_loss"] = 0
        self.assertTrue(validate_report(self.data))

    def test_conservative_margin_requires_evidence(self):
        self.options[0]["replay_samples"] = 32
        self.options.insert(1, dict(action=1, label="其他", played=False, win=.75, replay_samples=32))
        self.played.update(replay_samples=32, conditional=True)
        self.point.update(comparison="conservative", conservative_loss=.0625)
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data)[0][1], .1875)
        self.point["conservative_loss"] = .25
        self.assertTrue(validate_report(self.data))

    def test_source_and_actual_frame_required(self):
        self.data["decisions"][0]["choice_result"] = "s:2"
        self.assertTrue(validate_report(self.data))
        missing_frame = report()
        missing_frame["decisions"].pop()
        self.assertTrue(validate_report(missing_frame))
        self.assertTrue(validate_report({}))
        self.assertTrue(validate_report(dict(report(), replay_failure="timeout")))

    def test_route_link_and_ties_in_ranking(self):
        options = [dict(label="左", win=.75, played=False), dict(label="右", win=.5, played=True)]
        source = self.data["decisions"][0]
        source["route_options"] = deepcopy(options)
        route = dict(source, id="s:3/result/route", review_kind="route", review_before=.75,
                     review_source="s:3", pwin=.5, choice_results=options)
        self.data["points"].insert(0, route)
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data), [(route["id"], .25), (self.point["id"], .25)])
        route["pwin"] = .75
        self.assertIn("路线胜率", validate_report(self.data)[0])
        options[0]["played"] = True
        self.assertIn("地图决策", validate_report(self.data)[0])

    def test_marked_failure_not_ranked(self):
        self.point.update(replay_status="房间重放失败", comparison="failed", choice_results=[])
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data), [])

    def test_ordinary_combat_transition(self):
        self.data["decisions"].extend([
            dict(id="s:5", session="s", serial=5, floor=13, combat=True, pwin=.75,
                 action_after_pwin=.50, top=[], model="test"),
            dict(id="s:6", session="s", serial=6, floor=13, combat=True, pwin=.50,
                 top=[], model="test"),
        ])
        self.assertFalse(validate_report(self.data))
        self.assertEqual(choice_ranking(self.data), [(self.point["id"], .25)])

    def test_reconstructed_step_requires_the_correct_anchor_and_sequence(self):
        first = dict(id="s:8", session="s", serial=8, floor=8, combat=True, combat_seq=3,
                     pwin=.75, top=[], model="test")
        extra = dict(first, id="s:8/action/4", combat_seq=4, reconstructed=True, pwin=.7)
        self.data["decisions"].extend([first, extra])
        self.assertEqual(validate_report(self.data), [])
        extra["id"] = "s:8/action/3"
        self.assertTrue(validate_report(self.data))
        extra.update(id="s:8/action/5", combat_seq=5)
        self.assertTrue(validate_report(self.data))


if __name__ == "__main__":
    unittest.main()
