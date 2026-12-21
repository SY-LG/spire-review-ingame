"""Check the combat bar roster against the local game and Advisor."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SpireReviewInGame/bridge"))
import review


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate combat relic key: {key}")
        result[key] = value
    return result


class CombatRelicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((ROOT / "data/combat_relics.json").read_text(encoding="utf-8"),
                              object_pairs_hook=unique_keys)
        cls.groups = cls.data["groups"]
        cls.relics = cls.data["relics"]

    def test_current_vocabulary_and_titles(self):
        mod = review.search_game()
        self.assertIsNotNone(mod, "Set SPIRE_REVIEW_GAME to the game directory")
        vocab = json.loads((mod / "vocab/vocab.json").read_text(encoding="utf-8-sig"))
        ids = set(vocab["categories"]["relic"]["entries"]) - {"<PAD>", "<UNK>"}
        self.assertSetEqual(ids, set(self.relics), "Review added and removed relic IDs")
        # The game has additional titles for variants without independent IDs.
        names = review.game_choice_titles(mod.parents[1])["relic"]
        for key, row in self.relics.items():
            with self.subTest(relic=key):
                self.assertEqual(row["name"], names[key])

    def test_display_rules(self):
        for key, row in self.relics.items():
            with self.subTest(relic=key):
                group = self.groups[row["group"]]
                self.assertIsInstance(group["show"], bool)
                self.assertTrue(row["reason"].strip())
                self.assertEqual(bool(row.get("status", group.get("status"))), group["show"])
                if "gate" in row:
                    self.assertTrue(group["show"])
                    self.assertIn(row["gate"], self.data["gates"])
                if row["group"] == "timed":
                    self.assertGreater(row["turn"], 0)
                    self.assertIn(row["phase"], {"start", "end"})
                else:
                    self.assertNotIn("turn", row)
                    self.assertNotIn("phase", row)
                if row.get("beforeTurn"):
                    self.assertEqual(row["group"], "open")
                    self.assertNotIn("lastDraw", row)
                if row.get("requiresActive"):
                    self.assertIn(row["group"], ("once", "repeat"))
                self.assertEqual("dimAt" in row, "dimHint" in row)
                if "dimAt" in row:
                    self.assertGreater(row["dimAt"], 0)
                    self.assertTrue(row["dimHint"].strip())

    def test_finite_draw_windows_do_not_include_recurring_draws_or_mixed_effects(self):
        self.assertEqual({k: r["lastDraw"] for k, r in self.relics.items() if "lastDraw" in r},
                         {"RING_OF_THE_SNAKE": 1, "BAG_OF_PREPARATION": 1,
                          "BIG_MUSHROOM": 1, "RING_OF_THE_DRAKE": 3})
        self.assertEqual(self.relics["FUR_COAT"]["group"], "repeat")

    def test_trigger_timing_and_membership_are_separate(self):
        for key in ("VAJRA", "ANCHOR", "HORN_CLEAT", "CAPTAINS_WHEEL"):
            group = self.groups[self.relics[key]["group"]]
            self.assertTrue(group["show"])
            self.assertIn("已触发", group["status"])
        for key in ("VAJRA", "ANCHOR"):
            self.assertEqual(self.relics[key]["group"], "open")
        for key, turn in (("HORN_CLEAT", 2), ("CAPTAINS_WHEEL", 3)):
            row = self.relics[key]
            self.assertEqual((row["group"], row["turn"], row["phase"]), ("timed", turn, "start"))

    def test_visibility_does_not_require_a_counter(self):
        for key, expected in (("PEN_NIB", "count"), ("STURDY_CLAMP", "passive"),
                              ("DEMON_TONGUE", "turn")):
            self.assertEqual(self.relics[key]["group"], expected)
            self.assertTrue(self.groups[expected]["show"])
        for key in ("MEAL_TICKET", "SILVER_CRUCIBLE"):
            self.assertFalse(self.groups[self.relics[key]["group"]]["show"])

    def test_victory_heals_always_show_without_enabling_other_end_rewards(self):
        for key, amount in (("BURNING_BLOOD", 6), ("BLACK_BLOOD", 12)):
            row = self.relics[key]
            self.assertTrue(self.groups[row["group"]]["show"])
            self.assertNotIn("gate", row)
            self.assertEqual(row["status"], f"胜利后 +{amount}")
        self.assertFalse(self.groups["end"]["show"])

    def test_half_health_changes_brightness_without_filtering_either_relic(self):
        ids = {key for key, row in self.relics.items() if row.get("halfHealth")}
        self.assertEqual(ids, {"MEAT_ON_THE_BONE", "RED_SKULL"})
        for key in ids:
            row = self.relics[key]
            self.assertTrue(self.groups[row["group"]]["show"])
            self.assertNotIn("gate", row)

    def test_criteria_for_other_decision_relics(self):
        for key, gate in (("MEAT_ON_THE_BONE", None), ("LAVA_LAMP", None),
                          ("BYRDPIP", "evolving"), ("DRAGON_FRUIT", "gold"), ("BOWLER_HAT", "gold")):
            row = self.relics[key]
            self.assertTrue(self.groups[row["group"]]["show"])
            self.assertEqual(row.get("gate"), gate)
