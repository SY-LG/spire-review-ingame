"""Unit tests for P5a combat visible-state fingerprinting and cache identity."""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "SpireReviewInGame" / "bridge"))

import combat_diff  # noqa: E402


def _base_snap():
    return {
        "hp": 50,
        "maxHp": 70,
        "block": 8,
        "energy": 0,
        "gold": 120,
        "stars": 0,
        "orbCapacity": 0,
        "orbs": [],
        "powers": [{"id": "STRENGTH", "amount": 2}],
        "relicEvidence": {"digest": "relic-sha-1"},
        "potions": ["FIRE_POTION", ""],
        "allies": [],
        "enemies": [
            {
                "slot": "slot0",
                "model": "JAW_WORM",
                "hp": 30,
                "maxHp": 44,
                "block": 0,
                "alive": True,
                "powers": [],
                "intents": [{"type": "Attack", "name": "SingleAttackIntent"}],
            }
        ],
        "drawPile": [
            {"card": "STRIKE", "level": 0, "cost": 1, "enchant": "", "enchantAmount": 0, "vars": {"Damage": 6}},
            {"card": "DEFEND", "level": 0, "cost": 1, "enchant": "", "enchantAmount": 0, "vars": {"Block": 5}},
        ],
        "hand": [],
        "discardPile": [
            {"card": "STRIKE", "level": 0, "cost": 1, "enchant": "", "enchantAmount": 0, "vars": {"Damage": 6}},
            {"card": "DEFEND", "level": 0, "cost": 1, "enchant": "", "enchantAmount": 0, "vars": {"Block": 5}},
        ],
        "exhaustPile": [],
        "deck": [
            {"card": "STRIKE", "level": 0, "cost": 1, "enchant": "", "enchantAmount": 0, "vars": {"Damage": 6}},
        ],
    }


class CombatDiffTests(unittest.TestCase):
    def test_discard_pile_order_ignored_but_draw_pile_order_strict(self):
        p = _base_snap()
        m = copy.deepcopy(p)
        m["discardPile"] = list(reversed(m["discardPile"]))
        is_diff, reasons = combat_diff.diff_post_turn_states(p, m)
        self.assertFalse(is_diff)
        self.assertEqual(reasons, [])

        m2 = copy.deepcopy(p)
        m2["drawPile"] = list(reversed(m2["drawPile"]))
        is_diff2, reasons2 = combat_diff.diff_post_turn_states(p, m2)
        self.assertTrue(is_diff2)
        self.assertEqual(reasons2, ["drawPile_order"])

    def test_card_dynamic_vars_enemy_intent_and_relic_evidence_detected(self):
        p = _base_snap()

        # Scaling card DynamicVars difference (e.g., Claw / Rampage / Ritual Dagger)
        m_var = copy.deepcopy(p)
        m_var["drawPile"][0]["vars"]["Damage"] = 8
        is_diff, reasons = combat_diff.diff_post_turn_states(p, m_var)
        self.assertTrue(is_diff)
        self.assertIn("drawPile", reasons)

        # Enemy intent difference
        m_int = copy.deepcopy(p)
        m_int["enemies"][0]["intents"] = [{"type": "Defend", "name": "DefendIntent"}]
        is_diff, reasons = combat_diff.diff_post_turn_states(p, m_int)
        self.assertTrue(is_diff)
        self.assertIn("enemies", reasons)

        # Hidden relic state via RelicEvidence digest
        m_rel = copy.deepcopy(p)
        m_rel["relicEvidence"] = {"digest": "relic-sha-2"}
        is_diff, reasons = combat_diff.diff_post_turn_states(p, m_rel)
        self.assertTrue(is_diff)
        self.assertIn("relics", reasons)

    def test_lethal_turn_equivalence_ignores_transient_combat_state(self):
        p = _base_snap()
        m = copy.deepcopy(p)
        m["block"] = 99
        m["energy"] = 3
        m["drawPile"] = []
        m["enemies"][0]["hp"] = 0
        m["enemies"][0]["alive"] = False
        is_diff, reasons = combat_diff.diff_post_turn_states(
            p, m, player_ended=True, model_ended=True, player_won=True, model_won=True
        )
        self.assertFalse(is_diff)
        self.assertEqual(reasons, [])

        # Persistent HP difference on lethal turn still counts as a diff
        m["hp"] = 45
        is_diff2, reasons2 = combat_diff.diff_post_turn_states(
            p, m, player_ended=True, model_ended=True, player_won=True, model_won=True
        )
        self.assertTrue(is_diff2)
        self.assertEqual(reasons2, ["hp"])

    def test_cache_identity_isolates_model_turn_and_partial_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            id1 = combat_diff.build_cache_identity(
                run_hash="runA", floor=17, checkpoint_hash="cp1", action_prefix_hash="act1",
                from_turn=1, max_turns=0, model_hash="modelV1", replay_revision=24,
            )
            id2 = combat_diff.build_cache_identity(
                run_hash="runA", floor=17, checkpoint_hash="cp1", action_prefix_hash="act1",
                from_turn=1, max_turns=0, model_hash="modelV2", replay_revision=24,
            )
            combat_diff.save_cached(id1, {"hp": 24}, status="completed", cache_dir=cache_dir)
            self.assertIsNotNone(combat_diff.load_cached(id1, cache_dir=cache_dir))
            self.assertIsNone(combat_diff.load_cached(id2, cache_dir=cache_dir))

            # Partial cache must never be returned as completed hit
            combat_diff.save_cached(id2, {"hp": 20}, status="partial", cache_dir=cache_dir)
            self.assertIsNone(combat_diff.load_cached(id2, cache_dir=cache_dir))

    def test_both_none_snapshots_never_report_equivalent(self):
        is_diff, reasons = combat_diff.diff_post_turn_states(None, None)
        self.assertTrue(is_diff)
        self.assertEqual(reasons, ["missing_snapshot"])

    def test_enemy_intent_damage_and_hits_detected(self):
        p = _base_snap()
        p["enemies"][0]["intents"] = [{"type": "Attack", "name": "MultiAttackIntent", "damage": 6, "hits": 2}]
        m = copy.deepcopy(p)
        m["enemies"][0]["intents"] = [{"type": "Attack", "name": "MultiAttackIntent", "damage": 6, "hits": 3}]
        is_diff, reasons = combat_diff.diff_post_turn_states(p, m)
        self.assertTrue(is_diff)
        self.assertIn("enemies", reasons)

    def test_verify_baseline_rejects_abort_and_unconsumed_actions(self):
        import combat_replay
        aborted = {"ok": True, "abort": "NullReferenceException", "combatStarted": True, "combatFinished": True, "stepsRecorded": 5, "stepsConsumed": 5}
        self.assertFalse(combat_replay.verify_baseline(aborted)["ok"])
        unconsumed = {"ok": True, "abort": None, "combatStarted": True, "combatFinished": True, "stepsRecorded": 5, "stepsConsumed": 3}
        self.assertFalse(combat_replay.verify_baseline(unconsumed)["ok"])
        never_started = {"ok": True, "abort": None, "combatStarted": False, "combatFinished": False, "stepsRecorded": 0, "stepsConsumed": 0}
        self.assertFalse(combat_replay.verify_baseline(never_started)["ok"])

    def test_merge_identical_combat_top_dedupes_and_marks_played(self):
        class _FakeSchema:
            class Table:
                ACTIONS = 0
                CARDS = 1
                VARS = 2
            class Verb:
                PLAY_CARD = 3
                END_TURN = 1
            class ActionCol:
                VERB = 0
                SRC_ROW = 1
                TGT_ROW = 2
            class CardCol:
                CARD_ID = 0
                UPGRADE_LEVEL = 1
                ENERGY_COST = 2
                COST_FLAGS = 3
                STAR_COST = 4
                KEYWORD_BITS = 5
                ENCHANT_ID = 6
                ENCHANT_AMOUNT = 7
                ENCHANT_STATUS = 8
                AFFLICTION_ID = 9
                AFFLICTION_AMOUNT = 10
                REPLAY_COUNT = 11
                HAND_FLAGS = 12
                VAR_OFF = 13
                VAR_CNT = 14

            class VarCol:
                OWNER_TABLE = 0
                OWNER_ROW = 1
                TARGET_ROW = 2
                VAR_ID = 3
                SHOWN = 4
                BASE = 5
                ENCHANTED = 6
                FLAGS = 7

        class _FakeFrame:
            def __init__(self):
                # Two identical Strikes (rows 0, 1) with DIFFERENT OWNER_ROW in Table.VARS,
                # and one upgraded Strike+ (row 2)
                self._cards = [
                    [10, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
                    [10, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1],
                    [10, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 1],
                ]
                self._vars = [
                    [1, 0, -1, 87, 6, 6, 6, 0],  # OWNER_ROW=0
                    [1, 1, -1, 87, 6, 6, 6, 0],  # OWNER_ROW=1 (must still match row 0!)
                    [1, 2, -1, 87, 9, 9, 9, 0],  # OWNER_ROW=2, damage=9
                ]
                self._actions = [
                    [3, 0, 0],  # row 0: Strike #1 -> enemy 0
                    [3, 1, 0],  # row 1: Strike #2 -> enemy 0 (identical to row 0!)
                    [3, 2, 0],  # row 2: Strike+ -> enemy 0 (different upgrade)
                    [1, -1, -1],  # row 3: EndTurn
                ]
            def table(self, t):
                return (self._actions, self._cards, self._vars)[t]

        frame = _FakeFrame()
        alts = [
            {"row": 0, "prob": 0.40, "win": 0.60, "label": "打击 → 史莱姆"},
            {"row": 1, "prob": 0.35, "win": 0.60, "label": "打击 → 史莱姆"},
            {"row": 2, "prob": 0.20, "win": 0.58, "label": "打击+ → 史莱姆"},
            {"row": 3, "prob": 0.05, "win": 0.50, "label": "结束回合"},
        ]
        # Player chose row 1 (identical to AI top-1 row 0)
        top, identical = combat_diff.merge_identical_combat_top(
            frame, _FakeSchema, alts, chosen=1,
            label_for=lambda idx, opt: opt["label"],
            prob_fn=lambda v: v,
            limit=3,
        )
        self.assertTrue(identical)
        self.assertEqual(len(top), 3)
        self.assertEqual(top[0]["label"], "打击 → 史莱姆")
        self.assertAlmostEqual(top[0]["prob"], 0.40, places=5)
        self.assertEqual(top[0]["copy_probs"], [.40, .35])
        self.assertTrue(top[0]["played"])
        self.assertEqual(top[1]["label"], "打击+ → 史莱姆")
        self.assertNotIn("copy_probs", top[1])
        self.assertFalse(top[1]["played"])
        self.assertEqual(top[2]["label"], "结束回合")

        # A lower-ranked copy may occur before the group winner. Its estimate,
        # or the sum of both plays, must never move the group above a better card.
        mixed = [dict(alts[1], prob=.10, win=.31), dict(alts[2], prob=.16),
                 dict(alts[3], prob=.07), dict(alts[0], prob=.11, win=.61),
                 dict(alts[1], prob=.99, banned=True), dict(alts[0], prob=.11)]
        top, identical = combat_diff.merge_identical_combat_top(
            frame, _FakeSchema, mixed, 1, lambda idx, opt: str(idx), lambda v: v, limit=2)
        self.assertFalse(identical)
        self.assertEqual([entry["label"] for entry in top], ["2", "0"])
        self.assertEqual(top[1]["copy_probs"], [.11, .10])
        self.assertEqual((top[1]["prob"], top[1]["win"], top[1]["played"]), (.11, .61, True))

        tied = [dict(alts[1], prob=.16), dict(alts[2], prob=.16), dict(alts[0], prob=None)]
        top, identical = combat_diff.merge_identical_combat_top(
            frame, _FakeSchema, tied, 0, lambda idx, opt: str(idx), lambda v: v)
        self.assertTrue(identical)
        self.assertEqual([entry["label"] for entry in top], ["1", "2"])
        self.assertEqual(top[0]["copy_probs"], [.16, None])

    def test_missing_final_snapshot_marks_turn_unverifiable_not_diff(self):
        class _FakeClient:
            def run_baseline(self, *args, **kwargs):
                return {
                    "ok": True,
                    "combatStarted": True,
                    "combatFinished": True,
                    "combatWon": False,
                    "stepsRecorded": 1,
                    "stepsConsumed": 1,
                    "turnStartSnapshots": {"1": {"hp": 50}},
                    "finalSnapshot": None,
                    "stepFrames": [],
                    "frameDigests": [],
                }, 10.0

            def run_takeover(self, *args, **kwargs):
                return {
                    "ok": True,
                    "combatFinished": True,
                    "stoppedAtTurnLimit": False,
                    "combatWon": False,
                    "finalSnapshot": None,
                    "turns": [{"turn": 1, "actions": []}],
                }, 10.0

        res = combat_diff.analyze_combat_turns(
            Path("dummy.save"),
            [{"round": 1, "verb": "end_turn"}],
            _FakeClient(),
            engine=None,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["diffTurns"], 0)
        self.assertFalse(res["turns"][0]["ok"])
        self.assertEqual(res["turns"][0]["error"], "missing_snapshot")
        self.assertFalse(res["turns"][0]["isDiff"])

    def test_resolve_vocab_dir_prefers_standard_replay_engine_host_vocab(self):
        import bridge
        import review
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = Path(tmp) / "SpireReviewInGame"
            engine_dir = mod_dir / "replay-engine"
            host_vocab = engine_dir / "host" / "vocab"
            advisor_mod = Path(tmp) / "SpireAdvisor"
            advisor_vocab = advisor_mod / "vocab"
            host_vocab.mkdir(parents=True)
            advisor_vocab.mkdir(parents=True)
            orig = review.search_game
            review.search_game = lambda: advisor_mod
            try:
                self.assertEqual(bridge._resolve_vocab_dir(mod_dir, engine_dir), host_vocab)
                self.assertEqual(bridge._resolve_vocab_dir(mod_dir, engine_dir, prefer_advisor=True), advisor_vocab)
            finally:
                review.search_game = orig

    def test_verify_frame_digests_skips_stale_pre_combat_begin_serial(self):
        import hashlib
        import combat_replay
        with tempfile.TemporaryDirectory() as tmp:
            sess_dir = Path(tmp) / "sess-1"
            sess_dir.mkdir(parents=True)
            stale_bin = b"\x00" * 64 + b"map-frame-from-previous-floor"
            good_bin = b"\x00" * 64 + b"combat-turn1-frame"
            (sess_dir / "00894-Map.bin").write_bytes(stale_bin)
            (sess_dir / "00895-Combat.bin").write_bytes(good_bin)
            good_sha = hashlib.sha256(good_bin[64:]).hexdigest()
            l3 = combat_replay.verify_frame_digests(
                [
                    {"seq": 1, "session": "sess-1", "serial": 894, "bodySha": "0" * 64},
                    {"seq": 2, "session": "sess-1", "serial": 895, "bodySha": good_sha},
                ],
                Path(tmp),
                stale_begin_key=("sess-1", 894),
            )
            self.assertEqual(l3["skipped_stale"], 1)
            self.assertEqual(l3["checked"], 1)
            self.assertEqual(l3["matched"], 1)
            self.assertEqual(l3["mismatched"], [])


if __name__ == "__main__":
    unittest.main()
