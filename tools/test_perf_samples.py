"""Small deterministic fixtures for sample-level validation."""
from hashlib import sha256
import unittest

if __package__:
    from .perf_samples import validate_samples
else:
    from perf_samples import validate_samples


def sample(action, n, win, *, card=None, ai=None, separate=False, variant=False):
    origin = "s:9" + (f":target:{action}" if separate else "")
    seed = int.from_bytes(sha256(f"{origin}:{n}".encode()).digest()[:8], "little")
    prefix = [8] if card is None else [8, action]
    first = action if card is None else card
    fork = 1 if card is not None and not separate else None
    key = ["s:floor:5:native:9", 11, prefix, first, seed, fork, card is not None]
    path = [[first, str(n) if variant else "obs", "relic"]]
    if ai is not None:
        path.append([ai, "card", "relic"])
    return ["_score_branch", .001, key, [win, path]]


def row(action, win, n=4, played=False, **fields):
    return dict(action=action, label=str(action), win=win, replay_samples=n, played=played, **fields)


def report(options, state="stable", loss=None):
    return {"points": [dict(review_kind="choice", review_source="s:9", serial=11, floor=5,
                            comparison=state, conservative_loss=loss, choice_results=options)]}


class SampleChecks(unittest.TestCase):
    def setUp(self):
        self.rows = [row(0, .75), row(1, .625, played=True)]
        self.data = report(self.rows)
        self.events = [sample(a, i, value) for i in range(4) for a, value in enumerate((.75, .625))]

    def test_out_of_order_and_missing_or_duplicate_samples(self):
        self.assertFalse(validate_samples(self.data, reversed(self.events)))
        self.assertTrue(validate_samples(self.data, self.events[1:]))
        self.assertTrue(validate_samples(self.data, self.events + self.events[:1]))
        self.events[0][2][4] += 1
        self.assertIn("种子", validate_samples(self.data, self.events)[0])

    def test_four_equal_means_do_not_prove_equal_trajectories(self):
        self.events[0][-1][1][0][2] = "other relic"
        self.assertTrue(validate_samples(self.data, self.events))

    def test_check_native_and_inference_evidence(self):
        other = ["evaluate", .1, ["s:floor:5:native:9", 11, 0, True, "x", "obs"], ["m", .7]]
        self.assertIn("模型", validate_samples(self.data, [other, *self.events])[0])
        native = ["_native", .1, ["save", [8, 0], 1, 12345, []], ["obs", "relic"]]
        self.assertIn("重放", validate_samples(self.data, [native, *self.events])[0])

    def test_shared_menu_inherits_ai_trajectory_and_uses_best_card(self):
        self.rows[1].update(targets=[row(5, .625, played=True, ai=False), row(3, .5, ai=True)],
                            target_comparison="stable", target_count=9, conditional=False, target_loss=0)
        events = [event for i in range(4) for event in (
            sample(0, i, .75), sample(1, i, .5, ai=3), sample(1, i, .625, card=5))]
        self.assertFalse(validate_samples(self.data, events))
        self.rows[1]["win"] = .5
        self.assertIn("均值", validate_samples(self.data, events)[0])
        self.rows[1]["win"] = .625
        self.rows[1]["targets"][1]["action"] = 4
        self.assertIn("AI", validate_samples(self.data, events)[0])

    def test_conditional_menu_independent_seed_and_loss(self):
        self.rows[1].update(targets=[row(1, .75, ai=True), row(3, .5, played=True, ai=False)],
                            target_comparison="stable", target_count=3, conditional=True, target_loss=.25)
        for i in range(4):
            self.events.extend([sample(1, i, .75, card=1, separate=True), sample(1, i, .5, card=3, separate=True)])
        self.assertFalse(validate_samples(self.data, self.events))
        self.rows[1]["target_loss"] = .125
        self.assertTrue(validate_samples(self.data, self.events))
        self.rows[1]["target_loss"] = .25
        self.events[-1][2][4] = self.events[0][2][4]
        self.assertTrue(validate_samples(self.data, self.events))

    def test_only_the_child_needs_more_draws(self):
        for option in self.rows:
            option["replay_samples"] = 8
        self.rows[1].update(targets=[row(5, .625, 8, played=True, ai=False), row(3, .5, 8, ai=True)],
                            target_comparison="stable", target_count=9, conditional=False, target_loss=0)
        events = [event for i in range(8) for event in (
            sample(0, i, .75), sample(1, i, .5, ai=3), sample(1, i, .625, card=5, variant=True))]
        self.assertFalse(validate_samples(self.data, events))
        for event in events:
            event[-1][1][0][1] = "fixed"
        self.assertIn("共同停止", validate_samples(self.data, events)[0])

    def test_32_draw_conservative_gain_and_uncertainty(self):
        # Two tied leaders. Both beat the actual choice by exactly .25 per
        # draw, leaving the fixed .001 margin. Ties cannot establish a winner.
        options = [row(0, .75, 32), row(1, .75, 32), row(2, .5, 32, played=True)]
        events = [sample(a, i, r["win"], variant=True) for i in range(32) for a, r in enumerate(options)]
        self.assertFalse(validate_samples(report(options, "conservative", .249), events))
        self.assertTrue(validate_samples(report(options, "conservative", .248), events))
        options[0]["played"] = True
        self.assertFalse(validate_samples(report(options[:2], "uncertain"),
                                          [e for e in events if e[2][3] < 2]))

    def test_partial_traces_of_abandoned_and_failed_jobs(self):
        self.data["points"][0]["comparison"] = "failed"
        self.assertFalse(validate_samples(self.data, self.events[:1]))
        self.assertFalse(validate_samples({"points": []}, self.events[:1]))


if __name__ == "__main__":
    unittest.main()
