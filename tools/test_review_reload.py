"""A reload replaces only the branch proven superseded by recorded state."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review
import saved_reports


def row(session, serial, state, *, kind="EVENT", floor=4, step=None, chosen="choose", combat=False, round=0):
    return dict(id=f"{session}:{serial}", session=session, step=step or serial,
                act=1, floor=floor, won=1, combat=combat, round=round, kind=kind,
                chosen=chosen, state_fingerprint=state, hp=50, model="model", pwin=.8,
                choice_results=[], choice_source="", gold=100)


class ReloadTests(unittest.TestCase):
    def test_report_round_trip_preserves_hand_values_and_only_current_sections(self):
        start = row("x", 1, "before", floor=1, combat=True, round=1)
        end = dict(row("x", 2, "after", floor=1, combat=True, round=1), pwin=.5)
        result = review.assemble_report({}, Path("test.run"), [], [], [start, end], [])
        self.assertEqual(set(result), {"title", "result", "date", "version", "character", "points",
                                      "history", "decisions", "battles", "warnings", "rewards",
                                      "live_results", "reconstructed_steps", "model", "sessions",
                                      "combat_actions", "unvalued_actions"})
        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            saved_reports.save(path, result)
            data = saved_reports.load(path)
        self.assertTrue(data["from_cache"])
        self.assertEqual(data["decisions"][0]["action_after_pwin"], .5)
        self.assertEqual(data["decisions"][0]["pwin"], .8)

    def test_choice_failures_precede_other_warnings_and_exclude_room_anchors(self):
        first = row("a", 1, "entered", floor=25)
        first.update(choice_status="completed", decision_verb="CHOOSE_OPTION", choice_result="a:2",
                     replay_status="选择前的遗物状态或局面未与录像对齐，备选未估值")
        after = row("a", 2, "result", floor=25, chosen="")
        report = review.assemble_report({}, Path("test.run"), [], [], [first, after], ["A", "B"])
        self.assertIn("1 个选择", report["warnings"][0])
        self.assertIn("第 25 层", report["warnings"][0])
        self.assertIn("损失排行", report["warnings"][0])
        self.assertIn("A", report["warnings"])
        self.assertEqual(review.alternative_warning(report["points"], set()), "")
        self.assertEqual(review.alternative_warning(report["points"], {"a:1"}), report["warnings"][0])

    def test_missing_estimates_only_count_failed_decisions_once(self):
        point = dict(review_source="a:2", review_kind="choice", choice_results=[], floor=8)
        failed = dict(point, replay_status="对齐失败")
        route = dict(point, review_kind="route", review_source="a:1", floor=3,
                     choice_results=[dict(win=.4), dict(win=None)])
        uncertain = dict(point, comparison="uncertain", choice_results=[dict(win=.4), dict(win=.4)])
        self.assertFalse(review.alternative_warning([uncertain, dict(failed, review_kind="shop")]))
        self.assertIn("1 个选择", review.alternative_warning([point, failed]))
        msg = review.alternative_warning([failed, route, failed])
        self.assertIn("2 个选择", msg)
        self.assertIn("第 3 层", msg)
        self.assertIn("1 个选择", review.alternative_warning([failed, route], {"a:2"}))

    def test_superseded_failure_is_not_counted(self):
        abandoned = row("a", 1, "start")
        abandoned.update(choice_status="completed", decision_verb="CHOOSE_OPTION",
                         replay_status="对齐失败", choice_result="a:2")
        after = row("a", 2, "result", chosen="")
        resumed = row("b", 3, "start", step=1)
        report = review.assemble_report({}, Path("test.run"), [], [], [abandoned, after, resumed], [])
        self.assertFalse(any("损失排行" in message for message in report["warnings"]))

    def test_superseded_incomplete_choice_does_not_leave_warning(self):
        abandoned = row("a", 1, "start")
        abandoned.update(choice_status="incomplete", replay_status="missing choice result")
        resumed = row("b", 2, "start", step=1)
        report = review.assemble_report({}, Path("test.run"), [], [], [abandoned, resumed], [])
        self.assertEqual([r["id"] for r in report["decisions"]], ["b:2"])
        self.assertFalse(any("missing choice result" in message for message in report["warnings"]))

    def test_result_boundary_does_not_report_superseded_outgoing_choice(self):
        purchase = row("a", 1, "shop", kind="SHOP")
        boundary = row("a", 2, "after-buy", kind="SHOP")
        boundary.update(choice_status="incomplete", replay_status="missing choice result")
        resumed = row("b", 3, "after-buy", kind="SHOP", step=1)
        report = review.assemble_report({}, Path("test.run"), [], [], [purchase, boundary, resumed], [])
        self.assertTrue(report["decisions"][1]["path_boundary"])
        self.assertFalse(any("missing choice result" in message for message in report["warnings"]))

    def test_event_reload_discards_old_choice_and_map_but_preserves_previous_floor(self):
        rows = [row("a", 1, "earlier", floor=3), row("a", 2, "start"),
                row("a", 3, "sword"), row("a", 4, "map", kind="MAP", chosen=""),
                row("b", 5, "start", step=1), row("b", 6, "dive", step=2)]
        result, _ = review.review_path(rows)
        self.assertEqual([r["id"] for r in result], ["a:1", "b:5", "b:6"])
        self.assertTrue(result[1]["room_reloaded"])
        self.assertNotEqual(result[0]["continuity"], result[1]["continuity"])

    def test_resume_after_purchase_preserves_purchase(self):
        rows = [row("a", 1, "shop", kind="SHOP"), row("a", 2, "after-buy", kind="SHOP"),
                row("b", 3, "after-buy", kind="SHOP", step=1)]
        result, _ = review.review_path(rows)
        self.assertEqual([r["id"] for r in result], ["a:1", "a:2", "b:3"])
        self.assertEqual(result[1]["chosen"], "")

    def test_preserved_purchase_still_has_its_result_in_timeline(self):
        from review_nodes import timeline

        purchase = row("a", 1, "shop", kind="SHOP", chosen="purchase A")
        purchase.update(shop_purchase=True, decision_verb="CHOOSE_OPTION",
                        choice_status="completed", choice_result="a:2")
        result = row("a", 2, "after-buy", kind="SHOP", chosen="purchase B")
        result.update(gold=90, shop_purchase=True, decision_verb="CHOOSE_OPTION")
        resumed = row("b", 3, "after-buy", kind="SHOP", step=1, chosen="leave")
        resumed.update(gold=90, decision_verb="PROCEED")
        path, _ = review.review_path([purchase, result, resumed])
        points, _ = timeline(path, [])
        choices = [p for p in points if p.get("review_kind") == "choice"]
        self.assertEqual([p["review_label"] for p in choices], ["purchase A"])
        self.assertEqual((choices[0]["gold_before"], choices[0]["gold_after"]), (100, 90))

    def test_purchase_result_is_the_shop_screen_before_potion_input(self):
        from review_nodes import timeline
        purchase = dict(row("s", 1, "purchase", kind="SHOP", chosen="买药水"),
                        shop_purchase=True, choice_status="completed", choice_result="s:2",
                        decision_verb="CHOOSE_OPTION", estimates=[dict(win=.4), dict(win=.6)])
        for verb in ("USE_POTION", "DISCARD_POTION"):
            with self.subTest(verb=verb):
                potion = dict(row("s", 2, "potion", kind="POTION"), decision_verb=verb,
                              screen_kind="SHOP", gold=50, pwin=.6)
                leave = dict(row("s", 3, "exit", kind="SHOP"), decision_verb="PROCEED",
                             gold=50, pwin=.7)
                travel = dict(row("s", 4, "map", kind="MAP"), decision_verb="TRAVEL", gold=50)
                points, _ = timeline([purchase, potion, leave, travel], [])
                choice, = [x for x in points if x.get("review_kind") == "choice"]
                self.assertEqual((choice["review_source"], choice["gold_after"], choice["pwin"]),
                                 ("s:1", 50, .6))
                self.assertEqual(choice["choice_results"], purchase["estimates"])
                shop, = [x for x in points if x.get("review_kind") == "shop"]
                self.assertEqual(shop["shop_purchases"], ["买药水"])
                self.assertEqual(potion["kind"], "POTION")
                for other in ("EVENT", "REST", None):
                    potion["screen_kind"] = other
                    points, _ = timeline([purchase, potion, leave, travel], [])
                    self.assertFalse(any(x.get("review_kind") == "choice" for x in points))

    def test_shop_summary_uses_entry_balance_but_exit_action_win_rate(self):
        from review_nodes import timeline

        rows = []
        for i, (kind, balance, verb) in enumerate([
            ("SHOP", 514, "CHOOSE_OPTION"), ("SHOP", 414, "CHOOSE_OPTION"),
            ("SHOP", 339, "PROCEED"), ("MAP", 339, ""), ("SHOP", 339, "CHOOSE_OPTION"),
            ("SHOP", 261, "CHOOSE_OPTION"), ("SHOP", 225, "PROCEED"), ("MAP", 225, "TRAVEL")
        ]):
            item = row("s", i, str(i), kind=kind, chosen=str(i) if verb else "")
            item.update(gold=balance, pwin=1 - .01 * i, decision_verb=verb)
            if verb == "CHOOSE_OPTION":
                item.update(shop_purchase=True, choice_status="completed", choice_result=f"s:{i + 1}")
            rows.append(item)
        points, _ = timeline(rows, [])
        summary, = [p for p in points if p.get("review_kind") == "shop"]
        self.assertEqual((summary["gold_before"], summary["gold_after"]), (514, 225))
        self.assertEqual(summary["review_before"], rows[-2]["pwin"])
        self.assertEqual(summary["shop_purchases"], ["0", "1", "4", "5"])
        self.assertEqual([(p["gold_before"], p["gold_after"]) for p in points
                          if p.get("review_kind") == "choice"],
                         [(514, 414), (414, 339), (339, 261), (261, 225)])

    def test_map_preview_same_session_is_not_reload(self):
        rows = [row("a", 1, "shop", kind="SHOP"), row("a", 2, "map", kind="MAP"),
                row("a", 3, "shop", kind="SHOP")]
        self.assertEqual(len(review.review_path(rows)[0]), 3)

    def test_different_state_same_floor_is_not_proof(self):
        for state in (None, "different"):
            rows = [row("a", 1, "start"), row("b", 2, state, step=1)]
            self.assertEqual(len(review.review_path(rows)[0]), 2)

    def test_same_fingerprint_at_other_floor_is_not_merged(self):
        rows = [row("a", 1, "same", floor=4), row("b", 2, "same", floor=5, step=1)]
        self.assertEqual(len(review.review_path(rows)[0]), 2)

    def test_repeated_reload_keeps_only_final_branch(self):
        rows = [row("a", 1, "start"), row("a", 2, "result-a"),
                row("b", 3, "start", step=1), row("b", 4, "result-b", step=2),
                row("c", 5, "start", step=1), row("c", 6, "result-c", step=2)]
        self.assertEqual([r["id"] for r in review.review_path(rows)[0]], ["c:5", "c:6"])

    def test_campfire_restart_uses_state_not_choice_text(self):
        rows = [row("a", 1, "rest", kind="REST", chosen="arbitrary A"),
                row("a", 2, "rest-result", kind="REST"),
                row("b", 3, "rest", kind="REST", chosen="arbitrary B", step=1)]
        self.assertEqual([r["id"] for r in review.review_path(rows)[0]], ["b:3"])

    def test_combat_restart_still_works(self):
        rows = [row("a", 1, None, combat=True, round=1), row("a", 2, None, combat=True, round=2),
                row("b", 3, None, combat=True, round=1, step=1)]
        result, restarted = review.review_path(rows)
        self.assertEqual([r["id"] for r in result], ["b:3"])
        self.assertEqual(restarted, [4])


if __name__ == "__main__":
    unittest.main()
