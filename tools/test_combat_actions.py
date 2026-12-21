"""Unit tests for committed combat action log parsing and unsupported mode guards."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SpireReviewInGame" / "bridge"))

import combat_actions  # noqa: E402


class ModeGuardTests(unittest.TestCase):
    def test_standard_singleplayer_allowed(self):
        run = {"game_mode": "standard", "ascension": 10, "modifiers": [], "players": [{"character": "IRONCLAD"}]}
        self.assertEqual(combat_actions.unsupported_run_reason(run), "")

    def test_blitz_daily_dread_blocked(self):
        for mode in ("blitz", "daily", "dread", "custom"):
            reason = combat_actions.unsupported_run_reason({"game_mode": mode, "players": [{}]})
            self.assertTrue(reason, f"expected {mode} to be blocked")

    def test_modifiers_and_multiplayer_blocked(self):
        self.assertTrue(combat_actions.unsupported_run_reason({"game_mode": "standard", "modifiers": ["DRAFT"], "players": [{}]}))
        self.assertTrue(combat_actions.unsupported_run_reason({"game_mode": "standard", "players": [{}, {}]}))

    def test_custom_seed_only_allowed_at_a10(self):
        self.assertEqual(
            combat_actions.unsupported_run_reason({"game_mode": "standard", "custom": True, "ascension": 10, "players": [{}]}),
            "",
        )
        self.assertTrue(
            combat_actions.unsupported_run_reason({"game_mode": "standard", "custom": True, "ascension": 5, "players": [{}]})
        )


class CombatActionLedgerTests(unittest.TestCase):
    def test_relic_signals_do_not_create_actions_or_cross_attempts(self):
        common = dict(schema=2, seed="S", start=123, floor=7, session="s")
        records = [
            dict(common, type="combat_begin", attempt="a"),
            dict(common, type="relic_bar", attempt="a", serial=10, events=[dict(id="ANCHOR", pos=0, turn=1)]),
            dict(common, type="combat_begin", attempt="b", relicStart=dict(entries=[])),
            dict(common, type="action", attempt="b", serial=15, seq=1),
            dict(common, type="relic_bar", attempt="b", serial=16, events=[dict(id="HORN_CLEAT", pos=1, turn=2)]),
        ]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "combat-actions.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
            first, last = combat_actions.load(path, {"seed": "S", "start_time": 123})[7]
        self.assertEqual(first["actions"], [])
        self.assertEqual(last["actions"], [records[3]])
        self.assertEqual(last["relic_frames"], [records[4]])

    def test_groups_by_floor_and_separates_sl_attempts(self):
        run = {"seed": "SEED123", "start_time": 1000}
        rows = [
            {"type": "combat_begin", "attempt": "att-1", "combat": 1, "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "relicEvidence": {"digest": "abc"}},
            {"type": "action", "attempt": "att-1", "combat": 1, "seq": 2, "verb": "end_turn", "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "round": 1},
            {"type": "action", "attempt": "att-1", "combat": 1, "seq": 1, "verb": "play_card", "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "round": 1, "data": {"cardId": "STRIKE", "targetSlot": "slot0"}},
            # Player SL'd and retried floor 2
            {"type": "combat_begin", "attempt": "att-2", "combat": 1, "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "relicEvidence": {"digest": "abc"}},
            {"type": "action", "attempt": "att-2", "combat": 1, "seq": 1, "verb": "play_card", "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "round": 1, "data": {"cardId": "DREDGE"}},
            {"type": "action", "attempt": "att-2", "combat": 1, "seq": 2, "verb": "choice_result", "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "round": 1, "data": {"choiceType": "CombatCard", "combatCards": [{"cardId": "A", "pile": "discard", "pilePos": 0}, {"cardId": "B", "pile": "discard", "pilePos": 1}]}},
            {"type": "combat_end", "attempt": "att-2", "combat": 1, "won": True, "seed": "SEED123", "start": 1000, "act": 0, "floor": 2, "round": 1, "hp": 50},
            # Unrelated run should be ignored
            {"type": "combat_begin", "attempt": "other", "combat": 1, "seed": "OTHER", "start": 2000, "act": 0, "floor": 2},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "combat-actions.jsonl"
            ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            by_floor = combat_actions.load(ledger, run)

        self.assertEqual(list(by_floor.keys()), [2])
        self.assertEqual(len(by_floor[2]), 2)
        first, second = by_floor[2]
        self.assertEqual([a["verb"] for a in first["actions"]], ["play_card", "end_turn"])
        self.assertFalse(first["won"])
        self.assertTrue(second["won"])
        self.assertEqual(combat_actions.final_attempt(by_floor[2])["attempt"], "att-2")
        self.assertEqual(len(second["actions"][1]["data"]["combatCards"]), 2)


if __name__ == "__main__":
    unittest.main()
