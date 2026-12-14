"""Negative controls for the regression gate. No game, model or recordings needed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import unittest

from perf_probe import canonical
from perf_trial import choice_times, record_choices
from perf_suite import check_snapshot, trace, summarize


class SuiteTests(unittest.TestCase):
    def test_trace_keeps_duplicate_draws_and_detects_equal_mean_wrong_draws(self):
        a = ["_score_branch", .05, ["floor:4", 17, [], 3, 345], [.75, [[1, "frame", "relic"]]]]
        b = ["_score_branch", .12, ["floor:4", 17, [], 3, 789], [.25, [[1, "frame", "relic"]]]]
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "events-1.jsonl"

            def write(*rows):
                path.write_text("".join(canonical(row) + "\n" for row in rows), encoding="utf-8")
                return trace(folder)

            reference = write(a, b)
            a[1] = 1.7
            self.assertEqual(reference, write(b, a))
            self.assertNotEqual(reference, write(a, a, b))
            a[3][0], b[3][0] = .25, .75
            self.assertNotEqual(reference, write(a, b))
            a[3][0], b[3][0] = .75, .25
            b[3][1][0][2] = "other"
            self.assertNotEqual(reference, write(a, b))

    def test_snapshot_detects_modified_and_added_sources(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            bridge = folder / "SpireReviewInGame/bridge"
            bridge.mkdir(parents=True)
            script = bridge / "progressive.py"
            script.write_bytes(b"initial")
            manifest = hashlib.sha256(b"initial").hexdigest() + "  SpireReviewInGame/bridge/progressive.py"
            (folder / "SHA256SUMS").write_text(manifest, encoding="ascii")
            self.assertEqual(check_snapshot(folder), bridge)
            script.write_bytes(b"different")
            with self.assertRaises(ValueError):
                check_snapshot(folder)
            script.write_bytes(b"initial")
            (bridge / "shadow.py").touch()
            with self.assertRaises(ValueError):
                check_snapshot(folder)

    def test_choices_timed_at_first_final_estimate_not_earlier_recorded_value(self):
        p = dict(review_kind="choice", review_source="session:2", pwin=.45, review_before=.5,
                 choice_results=[{"win": .4}, {"win": None}])
        report = {"points": [p]}
        history = {}
        record_choices(report, 1, history)
        self.assertFalse(history)
        p["choice_results"][1]["win"] = .55
        record_choices(report, 3, history)
        p["choice_results"][1]["win"] = .57
        record_choices(report, 6, history)
        record_choices(report, 7, history)
        report["points"].append(dict(p, review_source="other:9"))
        self.assertEqual(choice_times(report, 13, history), dict(count=2, first=6, half=6, all=13))

    def test_median_and_partial_results_cannot_claim_acceptance(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            rows = [dict(mode=mode, elapsed=seconds, run="test", first=1, cpu_percent=10,
                         peak_mib=400, game_open=False, errors=[])
                    for mode, times in [("A", [10, 11, 12]), ("B", [4, 6, 100])]
                    for seconds in times]
            summarize(rows, out, "AB", ["test"], 3)
            result = (out / "summary.md").read_text("utf-8")
            self.assertIn("+45.5%", result)
            self.assertIn("仅供初测", result)
            self.assertNotIn("达到 30%", result)
            self.assertEqual(json.loads((out / "results.json").read_text("utf-8")), rows)
