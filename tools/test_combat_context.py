"""Combat details use the selected frame and keep creature ownership/visibility intact."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review

backend = review.RecordingBackend(review.search_game())
s = backend.schema
vocab = backend.vocab()


class Vocab:
    def name(self, category, value):
        return {("monster", 2): "TEST_ENEMY", ("power", 2): "TEST_POWER",
                ("enum:HpDisplay", 2): "Normal", ("enum:HpDisplay", 3): "InfiniteWithoutNumbers",
                ("enum:PowerStackType", 2): "Counter", ("enum:PowerStackType", 3): "None",
                ("enum:IntentType", 2): "Attack", ("enum:IntentType", 3): "Hidden",
                ("enum:IntentType", 4): "Buff", ("enum:IntentType", 5): "StatusCard"}[category, value]


def fixture():
    creatures = np.zeros((3, len(s.CreatureCol)), dtype=int)
    for index, creature in enumerate(creatures):
        creature[s.CreatureCol.KIND] = s.CreatureKind.PLAYER if index == 0 else s.CreatureKind.ENEMY
        creature[s.CreatureCol.MODEL_ID] = 2
        creature[s.CreatureCol.HP_DISPLAY] = 2
        creature[s.CreatureCol.ALIVE] = 1
        creature[s.CreatureCol.HP] = 50 - index
        creature[s.CreatureCol.MAX_HP] = 80
        creature[s.CreatureCol.BLOCK] = index * 3
    powers = np.zeros((4, len(s.PowerCol)), dtype=int)
    for power, owner, amount, visibility in zip(powers, [0, 1, 2, 1], [3, -2, 5, 99], [1, 1, 1, 0]):
        power[s.PowerCol.OWNER_ROW] = owner
        power[s.PowerCol.POWER_ID] = 2
        power[s.PowerCol.AMOUNT] = amount
        power[s.PowerCol.STACK_TYPE] = 2
        power[s.PowerCol.VISIBLE_MASK] = visibility
    intents = np.zeros((3, len(s.IntentCol)), dtype=int)
    for intent, owner, kind in zip(intents, [1, 1, 2], [2, 4, 3]):
        intent[s.IntentCol.OWNER_ROW] = owner
        intent[s.IntentCol.INTENT_TYPE] = kind
        intent[s.IntentCol.HITS] = 2 if kind == 2 else 0
        intent[s.IntentCol.DMG_SEAT0] = 8 if kind == 2 else -1
    seat = np.zeros(len(s.SeatCol), dtype=int)
    seat[s.SeatCol.BLOCK] = 12
    tables = {s.Table.CREATURES: creatures, s.Table.POWERS: powers, s.Table.INTENTS: intents}
    frame = SimpleNamespace(table=tables.__getitem__)
    return frame, seat, tables


class CombatContextTests(unittest.TestCase):
    def test_pre_action_stars_are_not_energy_or_stars_gained_this_turn(self):
        _, seat, _ = fixture()
        seat[s.SeatCol.PRIVATE_VISIBLE] = 1
        seat[s.SeatCol.ENERGY] = 1
        seat[s.SeatCol.STARS_GAINED_TURN] = 5
        for value in (3, 0, 11):
            seat[s.SeatCol.STARS] = value
            self.assertEqual(review.hand_stars(seat, s), value)

    def test_missing_or_hidden_stars_are_unknown(self):
        _, seat, _ = fixture()
        self.assertIsNone(review.hand_stars(None, s))
        seat[s.SeatCol.STARS] = 4
        self.assertIsNone(review.hand_stars(seat, s))
        seat[s.SeatCol.PRIVATE_VISIBLE] = 1
        seat[s.SeatCol.STARS] = -1
        self.assertIsNone(review.hand_stars(seat, s))

    def extract(self, frame, seat):
        return review.combat_context(frame, s, Vocab(),
                                     {"monster": {"TEST_ENEMY": "测试敌人"},
                                      "power": {"TEST_POWER": "测试状态"}, "intent": {"BUFF": "强化"}}, seat)

    def test_each_creature_keeps_own_health_block_buffs_and_intents(self):
        frame, seat, _ = fixture()
        context = self.extract(frame, seat)
        self.assertEqual(context["block"], 12)
        self.assertEqual(context["buffs"], ["测试状态 3"])
        first, second = context["enemies"]
        self.assertEqual((first["health"], first["block"], first["number"]), ("49 / 80", 3, 1))
        self.assertEqual((second["health"], second["block"], second["number"]), ("48 / 80", 6, 2))
        self.assertEqual(first["buffs"], ["测试状态 -2"])
        self.assertEqual(second["buffs"], ["测试状态 5"])
        self.assertEqual(first["intents"], ["攻击 8×2", "强化"])
        self.assertEqual(second["intents"], ["隐藏"])

    def test_hidden_intent_never_exposes_internal_damage(self):
        frame, seat, tables = fixture()
        hidden = tables[s.Table.INTENTS][2]
        hidden[s.IntentCol.HITS] = 9
        hidden[s.IntentCol.DMG_SEAT0] = 99
        self.assertEqual(self.extract(frame, seat)["enemies"][1]["intents"], ["隐藏"])

    def test_next_frame_uses_changed_values_and_missing_damage_is_explicit(self):
        frame, seat, tables = fixture()
        first = self.extract(frame, seat)
        tables[s.Table.CREATURES][1, s.CreatureCol.HP] = 30
        tables[s.Table.CREATURES][1, s.CreatureCol.BLOCK] = 0
        tables[s.Table.POWERS][1, s.PowerCol.AMOUNT] = 1
        tables[s.Table.INTENTS][0, s.IntentCol.DMG_SEAT0] = -1
        second = self.extract(frame, seat)
        self.assertEqual(first["enemies"][0]["health"], "49 / 80")
        self.assertEqual(second["enemies"][0]["health"], "30 / 80")
        self.assertEqual(second["enemies"][0]["block"], 0)
        self.assertEqual(second["enemies"][0]["buffs"], ["测试状态 1"])
        self.assertEqual(second["enemies"][0]["intents"][0], "攻击（数值未记录）")

    def test_no_stack_no_number_dead_enemy_no_attack_hidden_health_not_exposed(self):
        frame, seat, tables = fixture()
        tables[s.Table.POWERS][1, s.PowerCol.STACK_TYPE] = 3
        tables[s.Table.CREATURES][1, s.CreatureCol.ALIVE] = 0
        tables[s.Table.CREATURES][2, s.CreatureCol.HP_DISPLAY] = 3
        enemies = self.extract(frame, seat)["enemies"]
        self.assertEqual(enemies[0]["buffs"], ["测试状态"])
        self.assertEqual(enemies[0]["intents"], [])
        self.assertFalse(enemies[0]["alive"])
        self.assertEqual(enemies[1]["health"], "∞")

    def test_missing_viewer_does_not_claim_no_buffs(self):
        frame, _, _ = fixture()
        context = self.extract(frame, None)
        self.assertIsNone(context["buffs"])
        self.assertIsNone(context["block"])
        self.assertIsNone(context["enemies"][0]["buffs"])

    def test_power_and_intent_names_from_game_localization(self):
        names = review.game_choice_titles(backend.mod.parent.parent)
        self.assertEqual(names["power"]["WEAK_POWER"], "虚弱")
        self.assertEqual(names["intent"]["BUFF"], "强化")
        self.assertEqual(names["monster"]["QUEEN"], "女王")
        self.assertEqual(names["monster"]["SLUDGE_SPINNER"], "淤泥旋螺")


if __name__ == "__main__":
    unittest.main()
