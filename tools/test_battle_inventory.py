"""The report and both AI transports use the same public pre-action observation."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_replay
import review

decoder = review.RecordingBackend(review.search_game())
s = decoder.schema
c, r, seat = s.CardCol, s.RelicCol, s.SeatCol


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.player = np.zeros(len(seat), dtype=int)
        self.player[[seat.PRIVATE_VISIBLE, seat.SEAT, seat.DRAW_COUNT, seat.DISCARD_COUNT]] = [1, 1, 3, 1]
        self.cards = np.zeros((6, len(c)), dtype=int)
        self.cards[:, c.SEAT] = 1
        self.cards[:, c.ZONE] = [s.Zone.DRAW, s.Zone.DRAW, s.Zone.DISCARD, s.Zone.HAND, s.Zone.CHOICE, s.Zone.DRAW]
        self.cards[:, c.CARD_ID] = 2
        self.cards[:, c.COUNT] = [2, 1, 1, 1, 1, 10]
        self.cards[:, c.POS] = [-1, 0, 3, 0, 0, 0]
        self.cards[5, c.SEAT] = 0
        self.cards[1, [c.UPGRADE_LEVEL, c.ENCHANT_ID, c.ENCHANT_AMOUNT, c.AFFLICTION_ID]] = [2, 2, 3, 2]
        self.cards[1, c.COST_FLAGS] = s.CostFlag.COSTS_X
        self.relics = np.zeros((4, len(r)), dtype=int)
        self.relics[:, r.ZONE] = [s.ItemZone.OWNED, s.ItemZone.OWNED, 0, s.ItemZone.OWNED]
        self.relics[:, r.SEAT] = [1, 1, 1, 0]
        self.relics[:, r.POS] = [1, 0, 2, 0]
        self.relics[:, r.RELIC_ID] = 2
        self.relics[:, r.COUNTER] = [-1, 0, 4, 8]
        self.relics[:, r.STATUS] = 2
        self.relics[0, r.FLAGS] = s.RelicFlag.USED_UP
        self.frame = SimpleNamespace(table={s.Table.CARDS: self.cards, s.Table.RELICS: self.relics}.__getitem__,
                                     gvals={s.G.ROOM_TYPE: decoder.vocab().id("enum:RoomType", "Elite"),
                                            s.G.PLAYER_PHASE: decoder.vocab().id("enum:PlayerTurnPhase", "Play")})

    def read(self):
        return review.combat_inventory(self.frame, s, decoder.vocab(), {}, self.player)

    def test_player_turn_and_phase_are_from_the_selected_observation(self):
        self.frame.gvals[s.G.COMBAT_ROUND] = 1
        self.player[seat.TURN_NUMBER] = 2
        for phase in ("Start", "AutoPrePlay", "Play", "AutoPostPlay", "End"):
            self.frame.gvals[s.G.PLAYER_PHASE] = decoder.vocab().id("enum:PlayerTurnPhase", phase)
            inv = self.read()
            self.assertEqual((inv["playerTurn"], inv["playerPhase"]), (2, phase))
        self.frame.gvals[s.G.PLAYER_PHASE] = 1
        self.assertEqual(self.read()["playerPhase"], "")

    def test_selected_seat_multisets_and_known_positions_only(self):
        inv = self.read()
        top, unknown = inv["draw"]
        self.assertEqual((top["pos"], top["level"], top["count"], top["cost"]), (0, 2, 1, "X"))
        self.assertEqual(top["enchant"]["amount"], 3)
        self.assertTrue(top["affliction"]["id"])
        self.assertEqual(unknown["count"], 2)
        self.assertNotIn("pos", unknown)
        self.assertNotIn("pos", inv["discard"][0])
        self.assertEqual(inv["exhaust"], [])
        self.cards[[0, 1]] = self.cards[[1, 0]]
        self.assertEqual(self.read(), inv)

    def test_unavailable_is_not_zero_and_bad_counts_are_local(self):
        self.player[seat.DRAW_COUNT] = 4
        inv = self.read()
        self.assertIsNone(inv["draw"])
        self.assertEqual(len(inv["discard"]), 1)
        self.player[seat.PRIVATE_VISIBLE] = 0
        self.assertIsNone(self.read())
        self.assertIsNone(review.combat_inventory(self.frame, s, decoder.vocab(), {}, None))

    def test_relic_owner_order_counter_zero_and_separate_frames(self):
        old = self.read()["relics"]
        self.assertEqual([row["pos"] for row in old], [0, 1])
        self.assertTrue(old[1]["used"])
        self.assertIsNone(old[1]["counter"])
        self.relics[1, r.COUNTER] += 1
        self.assertEqual(self.read()["relics"][0]["counter"], 1)
        self.assertEqual(old[0]["counter"], 0)

    def test_room_trigger_and_gold_source_use_only_the_current_player_and_frame(self):
        vocab = decoder.vocab()
        self.cards[0, c.CARD_ID] = vocab.id("card", "HAND_OF_GREED")
        self.relics[1, r.FLAGS] = s.RelicFlag.TRIGGER_ARMED
        self.assertEqual(self.read()["roomType"], "Elite")
        self.assertTrue(self.read()["relics"][0]["armed"])
        for zone in (s.Zone.HAND, s.Zone.PLAY, s.Zone.DRAW, s.Zone.DISCARD):
            self.cards[0, c.ZONE] = zone
            self.assertTrue(self.read()["canGainGold"])
        for zone in (s.Zone.OFFER, s.Zone.CHOICE, s.Zone.PREVIEW, s.Zone.EXHAUST):
            self.cards[0, c.ZONE] = zone
            self.assertFalse(self.read()["canGainGold"])
        self.cards[0, c.ZONE] = s.Zone.HAND
        self.cards[0, c.SEAT] = 0
        self.assertFalse(self.read()["canGainGold"])
        self.cards[0, c.SEAT] = 1
        self.relics[1, r.RELIC_ID] = vocab.id("relic", "ECTOPLASM")
        self.assertFalse(self.read()["canGainGold"])
        self.relics[1, r.FLAGS] = s.RelicFlag.MELTED
        self.assertTrue(self.read()["canGainGold"])

    def test_model_rejects_misaligned_turn_step_choice_and_length(self):
        data = dict(ok=True, modelSteps=1, turns=[dict(turn=2, actions=[dict(row=5)])])
        for trace in [[(0, 1, 5, b"")], [(1, 2, 5, b"")], [(0, 2, 3, b"")], [(0, 2, 5, b"")] * 2]:
            with self.assertRaisesRegex(ValueError, "不符"):
                combat_replay.attach_inventories(data, trace, None)


if __name__ == "__main__":
    unittest.main()
