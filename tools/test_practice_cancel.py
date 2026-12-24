"""Practice fast-forward must use the same completed choices as the review timeline."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_choice_flow import Backend, record, s
import practice_spec
import review


def shop(serial, state, *, removal=False, deck_count=2, leaving=False):
    rec = record(serial, "SHOP", state, "PROCEED" if leaving else "CHOOSE_OPTION")
    frame = rec[3]
    actions = frame.table(s.Table.ACTIONS)
    actions[0, s.ActionCol.SRC_TABLE] = s.Table.OPTIONS
    options = np.zeros((1, s.N_COLS[s.Table.OPTIONS]), dtype="<i4")
    options[0, s.OptionCol.KEY_ID] = 1 if removal else 2
    options[0, s.OptionCol.REF_TABLE] = s.Table.CARDS
    options[0, s.OptionCol.REF_ROW] = 1
    cards = np.zeros((2, s.N_COLS[s.Table.CARDS]), dtype="<i4")
    cards[:, s.CardCol.CARD_ID] = [3, 4]
    cards[:, s.CardCol.ZONE] = [s.Zone.DECK, s.Zone.OFFER]
    cards[:, s.CardCol.COUNT] = [deck_count, 1]
    cards[0, s.CardCol.UPGRADE_LEVEL] = 1
    tables = {s.Table.CARDS: cards, s.Table.OPTIONS: options}
    frame.table = lambda key, default=frame.table: tables[key] if key in tables else default(key)
    return rec


class PracticeCancellationTests(unittest.TestCase):
    def prefix(self, records, bindings=None):
        backend = Backend()
        names = {1: "CARD_REMOVAL", 2: "SHOP_CARD", 3: "STRIKE", 4: "DEFEND"}
        backend.vocab = lambda: SimpleNamespace(name=lambda category, key: names[key])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "session").mkdir()
            ledger = review.reward_actions.load(root / "reward-actions.jsonl", {})
            if bindings is not None:
                ledger.journal = SimpleNamespace(bindings=bindings, settlements={})
            with (patch.object(review, "frame_files", return_value=[1]),
                  patch.object(review, "picked_actions", return_value={}),
                  patch.object(review, "recorded_decisions", return_value=iter(records)) as scan):
                result = practice_spec._room_prefix_steps(
                    {}, 16, "session", records[-1][0], frames_root=root, backend=backend,
                    ledger=ledger)
                self.assertIsNotNone(scan.call_args.kwargs["ledger"])
                return result

    def test_repeated_cancel_uses_target_as_return_evidence_without_replaying_it(self):
        records = [record(1, "REST", "fire"), record(2, "CARDSELECT", "upgrade", "CANCEL"),
                   record(3, "REST", "fire"), record(4, "CARDSELECT", "upgrade", "CANCEL"),
                   record(5, "REST", "fire", automatic=True), record(6, "REST", "fire")]
        self.assertEqual(self.prefix(records), ([], ""))

    def test_completed_rest_or_unverified_return_still_blocks(self):
        for records in (
            [record(1, "REST", "fire"), record(2, "REST", "rested")],
            [record(1, "REST", "fire"), record(2, "CARDSELECT", "upgrade", "CANCEL"),
             record(3, "REST", "fire", evidence="changed")],
            [record(1, "REST", "fire", evidence=None), record(2, "CARDSELECT", "upgrade", "CANCEL"),
             record(3, "REST", "fire", evidence=None)],
        ):
            steps, error = self.prefix(records)
            self.assertEqual(steps, [])
            self.assertTrue(error)

    def test_shop_cancel_keeps_purchase_then_replays_only_confirmed_removal(self):
        records = [shop(1, "entry"), shop(2, "purchased", removal=True),
                   record(3, "CARDSELECT", "menu", "CANCEL"), shop(4, "purchased", removal=True)]
        steps, error = self.prefix(records)
        self.assertEqual(error, "")
        self.assertEqual([step["label"] for step in steps], ["DEFEND"])
        records.extend([record(5, "CARDSELECT", "menu", "SELECT_CARD"),
                        record(6, "CONFIRM", "confirm", "CANCEL"),
                        record(7, "CARDSELECT", "menu", "SELECT_CARD"),
                        record(8, "CONFIRM", "confirm", "CONFIRM_SELECTION"),
                        shop(9, "removed", leaving=True, deck_count=1)])
        steps, error = self.prefix(records)
        self.assertEqual(error, "")
        self.assertEqual([step["kind"] for step in steps], ["ShopBuy", "ShopRemoval"])
        self.assertEqual((steps[-1]["subLabel"], steps[-1]["subUpgrade"]), ("STRIKE", 1))

    def test_uncertain_removal_never_creates_empty_card_pick(self):
        steps, error = self.prefix([shop(1, "entry", removal=True),
                                   record(2, "CARDSELECT", "menu", "SELECT_CARD"),
                                   shop(3, "unchanged", leaving=True)])
        self.assertEqual(steps, [])
        self.assertIn("移除", error)

    def test_journal_shop_uses_inventory_position_and_exact_targets(self):
        cards = [dict(id="STRIKE", upgrade=1, deckIndex=7)]
        bindings = {
            ("session", 1): (dict(kind="SHOP", verb="CHOOSE_OPTION",
                                  data=dict(pos=5, price=74, id="DEFEND", cards=[])), 0),
            ("session", 2): (dict(kind="SHOP", verb="CHOOSE_OPTION",
                                  data=dict(pos=10, price=75, id="CARD_REMOVAL", cards=cards)), 0),
        }
        steps, error = self.prefix([shop(1, "entry"), shop(2, "bought", removal=True), shop(3, "removed")],
                                    bindings)
        self.assertFalse(error)
        self.assertEqual([(x["kind"], x["index"], x["price"]) for x in steps],
                         [("ShopBuy", 5, 74), ("ShopRemoval", 10, 75)])
        self.assertEqual(steps[1]["cards"], cards)

    def test_journal_event_without_history_uses_native_identity(self):
        bindings = {("session", 1): (dict(kind="EVENT", verb="CHOOSE_OPTION", data=dict(
            id="BUTTON", pos=2, historyKey=None, eventId="TRIAL", relicId="R", cards=[])), 0)}
        records = [record(1, "EVENT", "start"), record(2, "EVENT", "next")]
        steps, error = self.prefix(records, bindings)
        self.assertFalse(error)
        self.assertEqual(steps, [dict(kind="EventChoose", label="BUTTON", index=2, eventId="TRIAL",
                                      eventRelicId="R", historyKey=None, cards=[])])
        self.assertTrue(self.prefix(records, {})[1])

    def test_potion_use_requires_owned_slot_and_matching_commit(self):
        first = record(1, "SHOP", "shop", "USE_POTION")
        records = [first, shop(2, "after")]
        self.assertIn("药水来源", self.prefix(records, {})[1])
        frame = first[3]
        row = frame.table(s.Table.ACTIONS)[0]
        row[s.ActionCol.SRC_TABLE], row[s.ActionCol.SRC_ROW] = s.Table.POTIONS, 0
        potions = np.zeros((1, s.N_COLS[s.Table.POTIONS]), dtype="<i4")
        potions[0, s.PotionCol.ZONE] = s.ItemZone.OWNED
        frame.table = lambda key, default=frame.table: potions if key == s.Table.POTIONS else default(key)
        self.assertIn("日志", self.prefix(records, {})[1])
        event = dict(floor=16, kind="POTION", verb="USE_POTION", data=dict(id="HEAL", slot=0))
        bindings = {("session", 1): (event, 0)}
        self.assertEqual(self.prefix(records, bindings), ([dict(kind="UsePotion", label="HEAL", index=0)], ""))
        event["data"]["slot"] = 1
        self.assertIn("日志", self.prefix(records, bindings)[1])

    def test_nested_event_cancel_does_not_erase_prior_completed_stage(self):
        steps, error = self.prefix([record(1, "EVENT", "start"), record(2, "EVENT", "branch"),
                                    record(3, "EVENT", "detail", "CANCEL"), record(4, "EVENT", "branch")])
        self.assertEqual(error, "")
        self.assertEqual([step["kind"] for step in steps], ["EventChoose"])


if __name__ == "__main__":
    unittest.main()
