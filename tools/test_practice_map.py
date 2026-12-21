"""Practice launches for curve anchors and route choices on the same map."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import numpy as np
import unittest
from unittest import mock

BRIDGE = Path(__file__).resolve().parents[1] / "SpireReviewInGame" / "bridge"
if str(BRIDGE) not in sys.path:
    sys.path.insert(0, str(BRIDGE))
import practice_spec
import practice_routes

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_choice_flow import Backend, record, s


def table(frame, key, *rows):
    data = np.zeros((len(rows), s.N_COLS[key]), dtype="<i4")
    for i, values in enumerate(rows):
        for col, val in values.items():
            data[i, col] = val
    frame.table = lambda t, orig=frame.table: data if t == key else orig(t)
    return data


class MapBackend(Backend):
    def vocab(self):
        return self

    def name(self, category, key):
        return {1: "SMITH", 2: "CARD_A", 3: "CARD_B", 4: "RELIC_A", 5: "POTION_A",
                6: "COOK", 7: "HEAL", 8: "Active", 9: "Normal"}[key]


class PracticeMapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "run.json"
        self.run.write_text('{"seed":"test", "start_time":1}', encoding="utf-8")
        self.entry = self.root / "act-01-room-02-room-entry-aaa.save"
        coord = dict(row=1, col=5)
        save = dict(current_act_index=0, map_point_history=[[{}]], visited_map_coords=[coord])
        self.entry.write_text(json.dumps(save), encoding="utf-8")
        self.finished = self.root / "act-01-room-02-finished-room-bbb.save"
        self.finished.write_text(json.dumps(dict(save, map_point_history=[[{}, {}]],
                                                 pre_finished_room={"room_type": "monster"})), encoding="utf-8")
        (self.root / "session").mkdir()
        (self.root / "session" / "00023-Map.bin").write_bytes(b"map")
        self.rewards = self.root / "rewards.jsonl"
        identity = dict(seed="test", start=1, session="session")
        claim = dict(identity, instance="test", time=1, seq=1, act=0, floor=2, type="gold", amount=13, open_frame=22)
        frame = dict(identity, type="frame", serial=23, sha=hashlib.sha256(b"map").hexdigest().upper())
        # Duplicated writes describe a single transaction.
        self.rewards.write_text("\n".join(map(json.dumps, [frame, claim, claim])), encoding="utf-8")
        self.records = [record(22, "REWARD", "gold", floor=2, automatic=True),
                        record(23, "MAP", "map", "TRAVEL", floor=2)]
        self.frame = self.records[-1][3]
        self.frame.gvals.update({s.G.CUR_ROW: 1, s.G.CUR_COL: 5, s.G.LAST_WON_TOTAL_FLOOR: 2})
        self.backend = MapBackend()
        self.backend.decode = lambda payload: self.frame
        c = s.MapNodeCol
        table(self.frame, s.Table.MAP_NODES,
              {c.COL: 5, c.ROW: 1, c.STATE: s.MapNodeState.CURRENT},
              {c.COL: 4, c.ROW: 2, c.STATE: s.MapNodeState.REACHABLE},
              {c.COL: 6, c.ROW: 2, c.STATE: s.MapNodeState.REACHABLE})
        a = s.ActionCol
        table(self.frame, s.Table.ACTIONS, *[{a.VERB: s.Verb.TRAVEL, a.SRC_TABLE: s.Table.MAP_NODES, a.SRC_ROW: i}
                                             for i in (1, 2)])
        table(self.frame, s.Table.SEATS, {s.SeatCol.DECK_COUNT: 2, s.SeatCol.GOLD: 112})
        table(self.frame, s.Table.CARDS, {s.CardCol.ZONE: s.Zone.DECK, s.CardCol.CARD_ID: 2, s.CardCol.COUNT: 2})
        table(self.frame, s.Table.RELICS, {s.RelicCol.ZONE: s.ItemZone.OWNED, s.RelicCol.RELIC_ID: 4})

    def launch(self, **kwargs):
        with (mock.patch.object(practice_spec, "_load_recording_backend", return_value=self.backend),
              mock.patch.object(practice_spec.review, "recorded_decisions", return_value=self.records),
              mock.patch.object(practice_spec.review, "picked_actions", return_value={})):
            return practice_spec.build_practice_spec(
                self.run, kind="room", floor=2, review_source="session:23", frames_root=self.root,
                archive_dir=self.root, reward_log_path=self.rewards, **kwargs)

    def test_map_anchor_and_route_replay_the_same_rewards_from_finished_save(self):
        anchor = self.launch()
        route = self.launch(post_room=True, review_category="route")
        self.assertTrue(anchor["ok"], anchor)
        self.assertEqual(anchor, route)
        self.assertTrue(anchor["postRoom"])
        self.assertEqual(Path(anchor["checkpointPath"]), self.finished)
        self.assertEqual([(s["label"], s["amount"]) for s in anchor["roomPrefixSteps"]], [("GoldReward", 13)])
        self.assertTrue(route["openMap"])
        state = anchor["expectedState"]
        self.assertEqual(state["gold"], 112)
        self.assertEqual(state["deck"], [dict(id="CARD_A", upgrade=0)] * 2)
        self.assertEqual(state["relics"], ["RELIC_A"])
        self.assertEqual(state["mapChoices"], [dict(x=4, y=2), dict(x=6, y=2)])

    def test_finished_event_does_not_claim_rewards_again(self):
        self.frame.gvals[s.G.LAST_WON_TOTAL_FLOOR] = 1
        save = json.loads(self.finished.read_text())
        save["pre_finished_room"]["room_type"] = "event"
        self.finished.write_text(json.dumps(save))
        spec = self.launch(review_category="route")
        self.assertTrue(spec["postRoom"])
        self.assertEqual(spec["roomPrefixSteps"], [])

    def test_rewards_keep_earlier_potion_discard_and_ignore_combat(self):
        fight = record(20, "CARDSELECT", "combat", "SELECT_CARD", floor=2)
        fight[3].gvals[s.G.IN_COMBAT] = 1
        discard = record(21, "REWARD", "discard", "DISCARD_POTION", floor=2)
        discard[3].table(s.Table.ACTIONS)[0, s.ActionCol.SRC_TABLE] = s.Table.POTIONS
        c = s.PotionCol
        table(discard[3], s.Table.POTIONS, {c.ZONE: s.ItemZone.OWNED, c.SLOT: 1, c.POTION_ID: 5})
        self.records[:0] = [fight, discard]
        spec = self.launch(review_category="route")
        self.assertTrue(spec["ok"], spec)
        self.assertEqual(spec["roomPrefixSteps"][0], dict(kind="DiscardPotion", index=1, label="POTION_A"))
        self.assertEqual(spec["roomPrefixSteps"][1]["label"], "GoldReward")
        del self.records[2]
        self.assertFalse(self.launch(review_category="route")["ok"])

    def test_reject_wrong_save_act_coordinate_and_recording(self):
        original = json.loads(self.finished.read_text())
        for change in [dict(current_act_index=1), dict(visited_map_coords=[dict(col=1, row=5)])]:
            self.finished.write_text(json.dumps(dict(original, **change)))
            self.assertFalse(self.launch()["ok"])
        self.finished.write_text(json.dumps(original))
        (self.root / "session" / "00023-Map.bin").write_bytes(b"unrelated")
        self.assertFalse(self.launch(review_category="route")["ok"])

    def test_reject_partial_map_or_deck(self):
        self.frame.table(s.Table.SEATS)[0, s.SeatCol.DECK_COUNT] += 1
        self.assertFalse(self.launch()["ok"])
        self.frame.table(s.Table.SEATS)[0, s.SeatCol.DECK_COUNT] -= 1
        self.frame.table(s.Table.ACTIONS)[1, s.ActionCol.SRC_ROW] = 1
        self.assertFalse(self.launch()["ok"])

    def test_missing_finished_save_never_uses_combat_entry(self):
        self.finished.unlink()
        result = self.launch()
        self.assertFalse(result["ok"])
        self.assertIn("房间完成后", result["error"])

    def test_noncombat_map_and_nonmap_targets_keep_their_entry(self):
        self.finished.unlink()
        for kind, last_won in ((s.Kind.MAP, 1), (s.Kind.SHOP, 2)):
            with self.subTest(kind=kind, last_won=last_won), \
                    mock.patch.object(practice_spec, "_room_prefix_steps",
                                      return_value=([], "")) as room_steps:
                self.frame.kind = kind
                self.frame.gvals[s.G.LAST_WON_TOTAL_FLOOR] = last_won
                result = (self.launch(post_room=True, review_category="route") if kind == s.Kind.MAP
                          else self.launch())
                self.assertTrue(result["ok"], result)
                self.assertFalse(result["postRoom"])
                self.assertEqual(Path(result["checkpointPath"]), self.entry)
                room_steps.assert_called_once()

    def test_reject_map_from_another_floor_or_in_combat(self):
        for floor, combat in ((3, 0), (2, 1)):
            self.frame.gvals.update({s.G.TOTAL_FLOOR: floor, s.G.IN_COMBAT: combat})
            self.assertFalse(self.launch(review_category="route", post_room=True)["ok"])
        self.frame.kind = s.Kind.SHOP
        self.assertFalse(self.launch(review_category="route")["ok"])

    def test_upgrade_uses_last_confirmation_and_exact_deck_change(self):
        before = record(1, "REST", "fire")[3]
        table(before, s.Table.OPTIONS, {s.OptionCol.KEY_ID: 1})
        first = record(2, "CARDSELECT", "preview", "SELECT_CARD")
        final = record(3, "CARDSELECT", "confirmed", "CONFIRM_SELECTION")
        c = s.CardCol
        for rec, card in [(first, 3), (final, 2)]:
            rec[3].gvals[s.G.SEL_COUNT] = 1
            table(rec[3], s.Table.CARDS, {c.ZONE: s.Zone.CHOICE, c.CARD_ID: card, c.SEL_COUNT: 1, c.COUNT: 1})
        pick = practice_routes.confirmed_cards([first, final], 1, 4, s, self.backend)
        self.assertEqual(pick["subLabel"], "CARD_A")
        table(before, s.Table.SEATS, {s.SeatCol.DECK_COUNT: 2})
        table(before, s.Table.CARDS, {c.ZONE: s.Zone.DECK, c.CARD_ID: 2, c.COUNT: 2})
        with self.assertRaises(ValueError):
            practice_routes.rest_step(before, 0, self.frame, pick, s, self.backend)
        table(self.frame, s.Table.CARDS, *[{c.ZONE: s.Zone.DECK, c.CARD_ID: 2, c.COUNT: 1, c.UPGRADE_LEVEL: i}
                                          for i in (0, 1)])
        self.assertEqual(practice_routes.rest_step(before, 0, self.frame, pick, s, self.backend)["label"], "SMITH")

    def test_mid_rest_replays_only_completed_options_and_checks_target(self):
        self.records = [record(21 + i, "REST", label, floor=2) for i, label in enumerate(["a", "b", "c"])]
        a, o = s.ActionCol, s.OptionCol
        for rec, key in zip(self.records, [7, 7, 1]):
            frame = rec[3]
            table(frame, s.Table.OPTIONS, {o.KEY_ID: key})
            table(frame, s.Table.ACTIONS, {a.VERB: s.Verb.CHOOSE_OPTION, a.SRC_TABLE: s.Table.OPTIONS},
                  {a.VERB: s.Verb.PROCEED})
        self.frame = self.records[-1][3]
        first = self.records[0][3]
        first.relic_digest = "d" * 64
        table(first, s.Table.SEATS, {s.SeatCol.DECK_COUNT: 1, s.SeatCol.HP: 12})
        table(first, s.Table.CARDS, {s.CardCol.ZONE: s.Zone.DECK, s.CardCol.CARD_ID: 3, s.CardCol.COUNT: 1})
        r = s.RelicCol
        relic = {r.ZONE: s.ItemZone.OWNED, r.RELIC_ID: 4, r.POS: 0, r.COUNTER: 3, r.STATUS: 8}
        table(first, s.Table.RELICS, relic)
        table(self.frame, s.Table.RELICS, {**relic, r.STATUS: 9})
        table(self.frame, s.Table.SEATS, {s.SeatCol.DECK_COUNT: 1, s.SeatCol.HP: 54})
        table(self.frame, s.Table.CARDS, {s.CardCol.ZONE: s.Zone.DECK, s.CardCol.CARD_ID: 3, s.CardCol.COUNT: 1})
        stats = dict(rest_site_choices=["HEAL", "HEAL", "SMITH"])
        with mock.patch.object(practice_routes, "floor_stats", return_value=stats):
            result = self.launch(review_category="rest")
            self.assertTrue(result["ok"], result)
            self.assertFalse(result["openMap"] or result["postRoom"])
            self.assertEqual(Path(result["checkpointPath"]), self.entry)
            self.assertEqual([step["label"] for step in result["roomPrefixSteps"]], ["HEAL", "HEAL"])
            entry = result["roomPrefixSteps"][0]["restEntry"]
            self.assertEqual(entry["relicDigest"], first.relic_digest)
            self.assertEqual(entry["hp"], 12)
            self.assertEqual(entry["counterStates"], [dict(id="RELIC_A", counter=3, pos=0, status="Active")])
            self.assertNotIn("restEntry", result["roomPrefixSteps"][1])
            for flag in (s.RelicFlag.MELTED, s.RelicFlag.USED_UP):
                first.table(s.Table.RELICS)[0, r.FLAGS] = flag
                self.assertFalse(practice_routes.entry_counters(first, s, self.backend))
            state = result["expectedState"]
            self.assertEqual(state["restBodySha"], hashlib.sha256(self.frame.payload[s.GLOBAL_OFFSET:]).hexdigest())
            self.assertEqual((state["restOptions"], state["restCanProceed"], state["hp"]), (["SMITH"], True, 54))
            self.assertEqual(state["deck"], [dict(id="CARD_B", upgrade=0)])
            stats["rest_site_choices"][0] = "COOK"
            self.assertFalse(self.launch()["ok"])
            stats["rest_site_choices"][0] = "HEAL"
            self.records.pop(1)
            self.assertFalse(self.launch()["ok"])

    def test_cooking_two_identical_copies_requires_count_and_exact_removal(self):
        start = record(1, "REST", "menu")[3]
        confirm = record(2, "CARDSELECT", "done", "CONFIRM_SELECTION")
        c = s.CardCol
        table(start, s.Table.OPTIONS, {s.OptionCol.KEY_ID: 6})
        table(start, s.Table.SEATS, {s.SeatCol.DECK_COUNT: 4})
        table(start, s.Table.CARDS, {c.ZONE: s.Zone.DECK, c.CARD_ID: 2, c.COUNT: 4})
        confirm[3].gvals[s.G.SEL_COUNT] = 2
        marked = table(confirm[3], s.Table.CARDS, {c.ZONE: s.Zone.CHOICE, c.CARD_ID: 2, c.COUNT: 4, c.SEL_COUNT: 2})
        pick = practice_routes.confirmed_cards([confirm], 1, 3, s, self.backend)
        self.assertEqual(pick["cards"], [dict(id="CARD_A", upgrade=0)] * 2)
        self.assertEqual(practice_routes.rest_step(start, 0, self.frame, pick, s, self.backend)["label"], "COOK")
        self.frame.table(s.Table.CARDS)[0, c.CARD_ID] = 3
        with self.assertRaises(ValueError):
            practice_routes.rest_step(start, 0, self.frame, pick, s, self.backend)
        for count, selected in ((1, 2), (4, 1), (4, 3)):
            marked[0, c.COUNT], marked[0, c.SEL_COUNT] = count, selected
            with self.assertRaises(ValueError):
                practice_routes.confirmed_cards([confirm], 1, 3, s, self.backend)

    def test_open_chest_on_its_own_cannot_explain_a_missing_relic_claim(self):
        opening = record(1, "EVENT", "chest", "OPEN_CHEST", automatic=True)
        opening[3].kind = s.Kind.TREASURE
        empty = practice_routes.treasure_step([opening], {"gold_gained": 0}, s, self.backend)
        self.assertEqual((empty["label"], empty["skip"]), ("", False))
        stats = dict(relic_choices=[dict(choice="RELIC.RELIC_A", was_picked=True)])
        with self.assertRaises(ValueError):
            practice_routes.treasure_step([opening], stats, s, self.backend)
        choice = record(2, "EVENT", "reward")
        choice[3].kind = s.Kind.TREASURE
        choice[3].table(s.Table.ACTIONS)[0, s.ActionCol.SRC_TABLE] = s.Table.OPTIONS
        table(choice[3], s.Table.OPTIONS, {s.OptionCol.REF_TABLE: s.Table.RELICS, s.OptionCol.REF_ROW: 0})
        table(choice[3], s.Table.RELICS, {s.RelicCol.RELIC_ID: 4})
        result = practice_routes.treasure_step([opening, choice], stats, s, self.backend)
        self.assertEqual(result["label"], "RELIC_A")


if __name__ == "__main__":
    unittest.main()
