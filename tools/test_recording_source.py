"""Run the actual bridge entry point with synthetic, isolated local data."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BRIDGE = Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"
sys.path.insert(0, str(BRIDGE))
import recording_source as recordings


class RecordingSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "SpireReview"
        self.root.mkdir()
        self.run = dict(seed="TEST", start_time=789, win=False, players=[dict(character="IRONCLAD")])
        self.path = self.home / "SlayTheSpire2/steam/1/saves/history/789.run"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.run), encoding="utf8")
        self.name = recordings.report_name(self.path)
        self.journal = self.root / "run-journal.jsonl"
        self.old = self.root / "reward-actions.jsonl"
        self.frame = dict(seed="TEST", start=789, type="frame", session="abcdef00-1", serial=1, sha="A" * 64)

    def source(self):
        return recordings.Index(self.root).identify(self.path, self.run)

    def cache(self, folder, fmt):
        file = self.root / "reports" / folder / self.name
        file.parent.mkdir(parents=True, exist_ok=True)
        report = dict(cache_format=fmt, saved_at="2026-12-12", points=[], model=["test"],
                      decisions=[dict(pwin=.4, model="test")], warnings=[], title=f"report {fmt}")
        file.write_text(json.dumps(report), encoding="utf8")
        return file

    def cli(self, *args, error=None):
        out = self.home / "result.json"
        out.unlink(missing_ok=True)
        env = dict(os.environ, LOCALAPPDATA=str(self.home), APPDATA=str(self.home), PYTHONIOENCODING="utf-8")
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", BRIDGE / "bridge.py",
                                 *args, "--output", out], env=env, cwd=BRIDGE, timeout=30,
                                capture_output=True, encoding="utf-8")
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            self.assertFalse(out.exists())
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(out.read_bytes())

    def test_frozen_tree_is_self_contained_and_intact(self):
        folder = recordings.frozen_path()
        self.assertEqual(len(list(folder.glob("*.py"))), 31)
        with patch.object(recordings, "FROZEN_HASH", "invalid"), self.assertRaisesRegex(RuntimeError, "0.14.3"):
            recordings.frozen_path()

    def test_list_includes_older_profiles_and_structured_character_and_outcome(self):
        history = self.home / "SlayTheSpire2/steam/1/modded/profile2/saves/history"
        history.mkdir(parents=True)
        for n in range(45):
            path = history / f"{n}.run"
            path.write_text(json.dumps(dict(self.run, start_time=n + 900, win=True,
                                            was_abandoned=n == 0, players=[dict(character="CHARACTER.SILENT")])))
            os.utime(path, (1800000000 + n, 1800000000 + n))
        os.utime(self.path, (1700000000, 1700000000))
        for n, invalid in enumerate(("[123]", "{", "null", "{}", '{"win":false,"players":[null]}')):
            (history / f"broken{n}.run").write_text(invalid)
        result = self.cli("list")
        rows = result["runs"]
        self.assertEqual(len(rows), 46)
        self.assertEqual([Path(r["path"]).stem for r in rows[:-1]], [str(i) for i in reversed(range(45))])
        self.assertEqual(rows[-1]["path"], str(self.path))
        self.assertEqual(rows[0]["character"], "SILENT")
        self.assertEqual(result["characters"][rows[0]["character"]], "静默猎手")
        self.assertEqual([r["outcome"] for r in (rows[0], rows[-2], rows[-1])], ["won", "abandoned", "lost"])
        self.assertEqual([r["result"] for r in (rows[0], rows[-2], rows[-1])], ["通关", "弃局", "未通关"])

    def test_custom_character_keeps_its_id_and_has_one_display_name(self):
        self.run["players"][0]["character"] = "CHARACTER.PILOT-PILOT"
        self.path.write_text(json.dumps(self.run), encoding="utf8")
        result = self.cli("list")
        row = result["runs"][0]
        self.assertEqual(row["character"], "PILOT-PILOT")
        self.assertEqual(result["characters"][row["character"]], "Pilot")
        self.assertTrue(row["title"].startswith("Pilot  A"))

    def test_shared_files_and_other_runs_do_not_imply_a_generation(self):
        (self.root / "combat-actions.jsonl").write_text(json.dumps(self.frame))
        (self.root / "checkpoints").mkdir()
        self.old.write_text("\n".join(json.dumps(row) for row in (
            dict(self.frame, start=790), dict(self.frame, seed="OTHER"), dict(seed="TEST", start=789))))
        self.assertFalse(self.source().engine)
        row = self.cli("list")["runs"][0]
        self.assertFalse(row["captured"])
        self.assertIn("无法确认", row["unsupported_reason"])
        self.cli("analyze", "--run", self.path, error="无法确认录制版本")

    def test_exact_legacy_actions_without_a_cached_report(self):
        self.old.write_text(json.dumps(self.frame))
        self.assertEqual(self.source().engine, recordings.LEGACY)
        self.cli("analyze", "--run", self.path, error="旧版 Advisor 录制画面")

    def test_saved_reports_survive_without_original_frames(self):
        for fmt, folder in [(12, ""), (13, ""), (17, ""), (22, "battle-inventory"), (22, "legacy-0143")]:
            with self.subTest(fmt=fmt, folder=folder):
                file = self.cache(folder, fmt)
                before = file.read_bytes()
                row = self.cli("list")["runs"][0]
                self.assertEqual((row["analysis_engine"], row["saved_format"], row["saved_bucket"]),
                                 (recordings.LEGACY, fmt, folder or "original"))
                report = self.cli("analyze", "--run", self.path, "--progressive",
                                  "--preview", self.home / "peek", "--priority", self.home / "focus")
                self.assertTrue(report["from_cache"])
                self.assertEqual(report["cache_format"], fmt)
                self.cli("analyze", "--run", self.path, "--refresh", error="旧版 Advisor 录制画面")
                self.assertEqual(before, file.read_bytes())

    def test_unrelated_or_malformed_reports_cannot_route_a_run(self):
        self.cache("", 23)
        self.cache("battle-inventory", 12)
        self.cache("legacy-0143", 22).write_text('{"cache_format":22}')
        self.assertFalse(self.source().engine)
        self.cache("", 12)
        self.path.write_text(json.dumps(dict(self.run, ascension=1)))
        self.assertFalse(self.source().engine)

    def test_marker_survives_total_log_loss_and_beats_all_legacy_data(self):
        self.old.write_text(json.dumps(self.frame))
        original = self.cache("", 12)
        self.cache("legacy-0143", 22)
        marker = recordings.marker(self.root, "TEST", 789)
        self.assertEqual(marker.name, "789-" + hashlib.sha256(b"TEST").hexdigest()[:16].upper() + ".journal")
        marker.parent.mkdir()
        marker.touch()  # An interrupted marker write is still evidence of the new recorder.
        row = self.cli("list")["runs"][0]
        self.assertEqual((row["analysis_engine"], row["saved_format"]), (recordings.CURRENT, 0))
        self.cli("analyze", "--run", self.path, error="缺少 0.15")
        self.assertTrue(original.is_file())

    def test_journal_fragments_never_retry_using_legacy(self):
        old = self.cache("battle-inventory", 22)
        before = old.read_bytes()
        event = dict(seed="TEST", start=789, type="start", seq=1, stream="abc", schema=1)
        end = dict(event, type="end", seq=3, won=False)
        for lines, error in [([end], "缺少开局"), ([event], "结束记录"), ([event, end], "序号"),
                             ([dict(event, schema=9)], "格式"), (['{"seed":"TEST","start":789,'], "损坏")]:
            with self.subTest(error=error):
                self.journal.write_text("\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines))
                self.assertEqual(self.source().engine, recordings.CURRENT)
                self.cli("analyze", "--run", self.path, error=error)
                self.assertEqual(old.read_bytes(), before)

    def test_shared_directory_resolves_by_format_and_current_has_priority(self):
        self.cache("legacy-0143", 22)
        self.cache("battle-inventory", 23)
        self.assertEqual(self.source().engine, recordings.CURRENT)
        self.cache("journal-0150", 23)
        self.assertEqual(self.source().bucket, "journal-0150")
        self.cli("analyze", "--run", self.path, "--refresh", error="缺少 0.15")
        self.assertEqual(self.source().format, 23)

    def test_single_card_report_precedes_summed_report_without_replacing_it(self):
        old = self.cache("journal-0150", 23)
        before = old.read_bytes()
        self.assertEqual(self.cli("analyze", "--run", self.path)["cache_format"], 23)
        self.cli("analyze", "--run", self.path, "--progressive", "--deep", "any",
                 "--preview", self.home / "peek", "--priority", self.home / "focus", error="单张手牌")
        self.cache("journal-0150/24", 24)
        row = self.cli("list")["runs"][0]
        self.assertEqual((row["analysis_engine"], row["saved_bucket"], row["saved_format"]),
                         (recordings.CURRENT, "journal-0150/24", 24))
        report = self.cli("analyze", "--run", self.path)
        self.assertTrue(report["from_cache"])
        self.assertEqual(report["title"], "report 24")
        self.assertEqual(before, old.read_bytes())


if __name__ == "__main__":
    unittest.main()
