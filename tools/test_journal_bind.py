"""The journal must prove an action even when Advisor chose a different row."""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import review
import combat_steps
import journal_timeline as jt
import run_journal
from choice_flow import resolve_choices
from journal_bind import certify_frame, match_action, match_combat_input, match_target, verify_state


backend = review.RecordingBackend(review.search_game())
s, v = backend.schema, backend.vocab()
T = s.Table
CARD = {"id": "ABRASIVE", "upgrade": 0}
UPGRADED = dict(CARD, upgrade=1)


class BindTests(unittest.TestCase):
    def setUp(self):
        self.tables = {t: [] for t in T}
        self.g = defaultdict(int, {s.G.N_SEATS: 1, s.G.TOTAL_FLOOR: 9, s.G.ACT_INDEX: 0})
        self.frame = SimpleNamespace(gvals=self.g, kind=s.Kind.REWARD, table=self.tables.__getitem__,
                                     payload=b"recorded", relic_digest="A" * 64)
        self.state = dict(act=0, floor=9, hp=55, maxHp=72, gold=100, deck=[CARD, CARD],
                          relics=dict(digest=self.frame.relic_digest, ids=["ANCHOR"], counters=[-1]),
                          potions=[dict(slot=1, id="ATTACK_POTION")])
        self.add(T.SEATS, s.SeatCol, HP=55, MAX_HP=72, GOLD=100, DECK_COUNT=2, POTION_SLOTS=3)
        self.add(T.CARDS, s.CardCol, ZONE=s.Zone.DECK, CARD_ID=v.id("card", CARD["id"]), COUNT=2)
        self.add(T.RELICS, s.RelicCol, ZONE=s.ItemZone.OWNED, RELIC_ID=v.id("relic", "ANCHOR"), COUNTER=-1)
        self.add(T.POTIONS, s.PotionCol, ZONE=s.ItemZone.OWNED, SLOT=1,
                 POTION_ID=v.id("potion", "ATTACK_POTION"))

    def add(self, table, cols, **values):
        row = np.zeros(s.N_COLS[table], dtype="<i4")
        for key, value in values.items():
            row[getattr(cols, key)] = value
        self.tables[table].append(row)
        return len(self.tables[table]) - 1

    def action(self, verb, table=-1, index=-1):
        return self.add(T.ACTIONS, s.ActionCol, VERB=verb, SRC_TABLE=table, SRC_ROW=index)

    def option(self, kind, category, key, **values):
        opts = dict(KIND=kind, KEY_ID=v.id(category, key) if category else 0, REF_TABLE=-1, REF_ROW=-1)
        opts.update(values)
        return self.action(s.Verb.CHOOSE_OPTION, T.OPTIONS, self.add(T.OPTIONS, s.OptionCol, **opts))

    def bind(self, verb="CHOOSE_OPTION", **data):
        event = dict(type="action", kind=self.frame.kind.name.replace("_", ""), verb=verb,
                     data=data, before=self.state, floor=9, act=0, chosen=999)
        return match_action(event, self.frame, s, v)

    def test_identity_includes_owned_slots_and_counts(self):
        self.assertTrue(verify_state(self.state, self.frame, s, v))
        relics = self.state["relics"]
        for key, value in (("deck", [CARD, UPGRADED]), ("deck", [CARD]), ("act", 1),
                           ("floor", 10), ("act", False), ("hp", 56), ("maxHp", 73), ("gold", 101),
                           ("potions", [dict(slot=0, id="ATTACK_POTION")]),
                           ("potions", self.state["potions"] * 2), ("relics", None),
                           ("relics", dict(relics, digest="0" * 64)),
                           ("relics", dict(relics, ids=["AKABEKO"])),
                           ("relics", dict(relics, counters=[3]))):
            with self.subTest(key=key, value=value):
                self.assertFalse(verify_state({**self.state, key: value}, self.frame, s, v))
        self.g[s.G.N_SEATS] = 2
        self.assertFalse(verify_state(self.state, self.frame, s, v))

    def test_only_attach_to_raw_observation_without_host_certificate(self):
        self.frame.relic_digest = "B" * 64
        self.assertIs(certify_frame(self.state, self.frame, backend, v), self.frame)
        self.assertFalse(verify_state(self.state, self.frame, s, v))
        del self.frame.relic_digest
        self.assertFalse(verify_state(self.state, self.frame, s, v))
        certified = certify_frame(self.state, self.frame, backend, v)
        self.assertTrue(verify_state(self.state, certified, s, v))
        self.tables[T.RELICS][0][s.RelicCol.RELIC_ID] = v.id("relic", "AKABEKO")
        self.assertIs(certify_frame(self.state, self.frame, backend, v), self.frame)

    def test_unknown_model_uses_official_id_and_preserves_multiplicity(self):
        self.tables[T.CARDS][0][s.CardCol.CARD_ID] = 1
        self.state["deck"] = [dict(CARD, id="NEW_CARD")] * 2
        self.assertTrue(verify_state(self.state, self.frame, s, v))
        self.state["deck"] = [dict(CARD, id="")] * 2
        self.assertFalse(verify_state(self.state, self.frame, s, v))

    def test_reward_index_distinguishes_duplicates_but_does_not_override_amount(self):
        for i in (1, 3):
            self.option(s.OptionKind.REWARD_ITEM, "enum:RewardType", "Gold", POS=i, AMOUNT=20)
        self.assertIsNone(self.bind(type="gold", amount=20))
        self.assertEqual(self.bind(type="gold", amount=20, pos=3), 1)
        self.assertIsNone(self.bind(type="gold", amount=21, pos=3))
        self.assertIsNone(self.bind(type="card", pos=3))
        self.state["gold"] += 1
        self.assertIsNone(self.bind(type="gold", amount=20, pos=3))

    def test_offer_reference_must_be_valid_and_not_owned(self):
        self.option(s.OptionKind.REWARD_ITEM, "enum:RewardType", "Potion", REF_TABLE=T.POTIONS, REF_ROW=0)
        self.assertIsNone(self.bind(type="potion", id="ATTACK_POTION"))
        index = self.add(T.POTIONS, s.PotionCol, ZONE=s.ItemZone.OFFER,
                         POTION_ID=v.id("potion", "ATTACK_POTION"))
        option = self.tables[T.OPTIONS][0]
        option[s.OptionCol.REF_ROW] = -1
        self.assertIsNone(self.bind(type="potion", id="ATTACK_POTION"))
        option[s.OptionCol.REF_ROW] = index
        self.assertEqual(self.bind(type="potion", id="ATTACK_POTION"), 0)
        option[s.OptionCol.FLAGS] = s.OptionFlag.LOCKED
        self.assertIsNone(self.bind(type="potion", id="ATTACK_POTION"))

    def test_special_card_uses_exact_offered_level_and_position(self):
        card = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.OFFER, CARD_ID=v.id("card", CARD["id"]), UPGRADE_LEVEL=1)
        self.option(s.OptionKind.REWARD_ITEM, "enum:RewardType", "SpecialCard", POS=2,
                    REF_TABLE=T.CARDS, REF_ROW=card)
        item = dict(type="specialcard", id=CARD["id"], pos=2, cards=[])
        self.assertEqual(self.bind(**item), 0)
        self.assertEqual(jt._bound_special_card(self.frame, 0, item, s, v), [UPGRADED])
        self.assertEqual(item["cards"], [])
        self.assertFalse(jt._bound_special_card(self.frame, 0, dict(item, pos=4), s, v))
        self.assertEqual(self.bind(**dict(item, cards=[UPGRADED])), 0)
        for bad in ([CARD], [dict(UPGRADED, upgrade=True)], [UPGRADED, CARD], None):
            self.assertIsNone(self.bind(**dict(item, cards=bad)))
        self.assertIsNone(self.bind(**dict(item, pos=1)))

    def test_skip_reroll_and_duplicate_card_slots(self):
        self.frame.kind = s.Kind.CARD_REWARD
        for name in ("REROLL", "SKIP"):
            self.option(s.OptionKind.CARD_REWARD_ALT, "card_reward_alt", name)
        for i in range(2):
            row = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.OFFER, COUNT=1, POS=i,
                           CARD_ID=v.id("card", CARD["id"]))
            self.action(s.Verb.PICK_OFFER_CARD, T.CARDS, row)
        self.assertEqual(self.bind("SKIP", type="card", skipped=True), 1)
        self.assertEqual(self.bind("SKIP", type="card", alternative="SKIP", skipped=True,
                                   cards=[], slot=-1, offers=[CARD, CARD]), 1)
        self.assertEqual(self.bind(type="card", alternative="REROLL"), 0)
        self.assertIsNone(self.bind("SKIP", type="card", skipped=True, alternative="REROLL"))
        self.assertIsNone(self.bind("SKIP", type="card", skipped=True, cards=[CARD]))
        self.assertIsNone(self.bind("SKIP", type="card", skipped=True, offers=[]))
        self.assertIsNone(self.bind("PICK_OFFER_CARD", type="card", id="OTHER", cards=[CARD], slot=0))
        self.assertIsNone(self.bind("PICK_OFFER_CARD", type="card", cards=[CARD]))
        self.assertEqual(self.bind("PICK_OFFER_CARD", type="card", cards=[CARD], slot=1,
                                   offers=[CARD, CARD]), 3)
        self.assertIsNone(self.bind("PICK_OFFER_CARD", type="card", cards=[CARD], slot=1,
                                    offers=[UPGRADED, CARD]))
        self.assertIsNone(self.bind("PICK_OFFER_CARD", type="card", cards=[UPGRADED], slot=0))

    def test_canonical_skip_and_skip_alternative_together_are_ambiguous(self):
        self.frame.kind = s.Kind.CARD_REWARD
        self.action(s.Verb.SKIP)
        self.assertEqual(self.bind("SKIP", type="card", alternative="SKIP", skipped=True), 0)
        self.option(s.OptionKind.CARD_REWARD_ALT, "card_reward_alt", "SKIP")
        self.assertIsNone(self.bind("SKIP", type="card", alternative="SKIP", skipped=True))

    def test_shop_identity_price_and_stock(self):
        self.frame.kind = s.Kind.SHOP
        index = self.add(T.RELICS, s.RelicCol, ZONE=s.ItemZone.OFFER, RELIC_ID=v.id("relic", "AKABEKO"))
        flags = s.OptionFlag.AFFORDABLE | s.OptionFlag.STOCKED
        self.option(s.OptionKind.SHOP_ENTRY, "shop_section", "RELIC", POS=7, PRICE=80, FLAGS=flags,
                    REF_TABLE=T.RELICS, REF_ROW=index)
        self.assertEqual(self.bind(id="AKABEKO", pos=7, price=80), 0)
        self.assertIsNone(self.bind(id="ANCHOR", pos=7, price=80))
        self.assertIsNone(self.bind(id="AKABEKO", pos=7, price=81))
        self.tables[T.OPTIONS][0][s.OptionCol.FLAGS] = s.OptionFlag.AFFORDABLE
        self.assertIsNone(self.bind(id="AKABEKO", pos=7, price=80))

    def test_event_dialogue_and_ancient_relic_option(self):
        self.frame.kind = s.Kind.EVENT
        self.g[s.G.EVENT_ID] = v.id("event", "DARV")
        self.option(s.OptionKind.EVENT_OPTION, "event_option_key", "DARV.dialogue", POS=0)
        idx = self.add(T.RELICS, s.RelicCol, ZONE=s.ItemZone.OFFER, RELIC_ID=v.id("relic", "AKABEKO"))
        self.option(s.OptionKind.EVENT_OPTION, "event_option_key", "RELIC_OPTION", POS=1,
                    REF_TABLE=T.RELICS, REF_ROW=idx)
        self.assertEqual(self.bind(eventId="DARV", id="DARV.dialogue.2", pos=0), 0)
        self.assertIsNone(self.bind(eventId="ABYSSAL_BATHS", id="DARV.dialogue.2", pos=0))
        self.assertEqual(self.bind(eventId="DARV", id="new", relicId="AKABEKO", pos=1), 1)
        self.assertIsNone(self.bind(eventId="DARV", id="new", relicId="ANCHOR", pos=1))

    def test_relic_reference_needs_owner_offer_history_and_gain(self):
        self.frame.kind = s.Kind.EVENT
        self.g[s.G.EVENT_ID] = v.id("event", "DARV")
        token = v.id("relic", "AKABEKO")
        idx = self.add(T.RELICS, s.RelicCol, ZONE=s.ItemZone.OFFER, POS=1, RELIC_ID=token)
        self.option(s.OptionKind.EVENT_OPTION, "event_option_key", "RELIC_OPTION", POS=1,
                    REF_OFF=0, REF_CNT=1)
        self.add(T.REFS, s.RefCol, OWNER_TABLE=T.OPTIONS, OWNER_ROW=0, CATEGORY=s.RefCategory.RELIC,
                 VOCAB_ID=token, ENT_TABLE=T.RELICS, ENT_ROW=idx)
        data = dict(eventId="DARV", id="localized", pos=1, historyKey="AKABEKO.title", relicId=None)
        event = dict(type="action", kind="EVENT", verb="CHOOSE_OPTION", data=data, floor=9, act=0,
                     before=self.state, after=dict(relics=dict(ids=["ANCHOR", "AKABEKO"])))
        self.assertEqual(match_action(event, self.frame, s, v), 0)
        for k, value in (("historyKey", "ANCHOR.title"), ("pos", 0), ("relicId", "ANCHOR")):
            self.assertIsNone(match_action(dict(event, data={**data, k: value}), self.frame, s, v))
        self.assertIsNone(match_action(dict(event, after=self.state), self.frame, s, v))
        for table, col, bad in [(T.REFS, s.RefCol.OWNER_ROW, 1), (T.REFS, s.RefCol.VOCAB_ID, 1),
                                (T.REFS, s.RefCol.CATEGORY, 0), (T.REFS, s.RefCol.ENT_ROW, -1),
                                (T.OPTIONS, s.OptionCol.REF_OFF, -1), (T.RELICS, s.RelicCol.POS, 0),
                                (T.RELICS, s.RelicCol.SEAT, 1), (T.RELICS, s.RelicCol.ZONE, s.ItemZone.OWNED)]:
            row = self.tables[table][-1]
            previous, row[col] = row[col], bad
            self.assertIsNone(match_action(event, self.frame, s, v), str(col))
            row[col] = previous
        self.tables[T.REFS].append(self.tables[T.REFS][0].copy())
        self.tables[T.OPTIONS][0][s.OptionCol.REF_CNT] = 2
        self.assertIsNone(match_action(event, self.frame, s, v))

    def test_travel_and_discard_by_actual_slot(self):
        self.frame.kind = s.Kind.MAP
        self.action(s.Verb.DISCARD_POTION, T.POTIONS, 0)
        dest = self.add(T.MAP_NODES, s.MapNodeCol, ROW=3, COL=2, STATE=s.MapNodeState.REACHABLE)
        self.action(s.Verb.TRAVEL, T.MAP_NODES, dest)
        self.assertEqual(self.bind("DISCARD_POTION", id="ATTACK_POTION", slot=1), 0)
        self.assertIsNone(self.bind("DISCARD_POTION", id="ATTACK_POTION", slot=0))
        self.assertEqual(self.bind("TRAVEL", row=3, col=2), 1)
        self.tables[T.MAP_NODES][dest][s.MapNodeCol.STATE] = s.MapNodeState.VISITED
        self.assertIsNone(self.bind("TRAVEL", row=3, col=2))

    def test_cross_screen_potion_needs_unique_target(self):
        self.action(s.Verb.DISCARD_POTION, T.POTIONS, 0)
        self.action(s.Verb.USE_POTION, T.POTIONS, 0)
        event = dict(type="action", kind="POTION", verb="USE_POTION", floor=9, act=0,
                     data=dict(id="ATTACK_POTION", slot=1), before=self.state)
        self.assertEqual(match_action(event, self.frame, s, v), 1)
        self.action(s.Verb.USE_POTION, T.POTIONS, 0)
        self.assertIsNone(match_action(event, self.frame, s, v))

    def test_bundle_matches_only_its_own_group(self):
        self.frame.kind = s.Kind.BUNDLE
        for i in (0, 1):
            self.add(T.CARDS, s.CardCol, ZONE=s.Zone.OFFER, COUNT=1, AUX=i,
                     CARD_ID=v.id("card", CARD["id"]), UPGRADE_LEVEL=i)
            self.option(s.OptionKind.BUNDLE, None, None, GROUP=i, POS=i)
        self.assertEqual(self.bind(pos=1, cards=[UPGRADED]), 1)
        self.assertIsNone(self.bind(pos=1, cards=[CARD, UPGRADED]))

    def test_child_selection_counts_before_confirmation(self):
        self.frame.kind = s.Kind.CARD_SELECT
        self.g[s.G.SEL_MAX] = 2
        self.g[s.G.SEL_MIN] = 1
        idx = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.CHOICE, COUNT=2, CARD_ID=v.id("card", CARD["id"]))
        self.action(s.Verb.CANCEL)
        self.action(s.Verb.CONFIRM_SELECTION)
        self.action(s.Verb.SELECT_CARD, T.CARDS, idx)
        targets = [dict(CARD, deckIndex=7), dict(CARD, deckIndex=2)]
        self.assertEqual(match_target(targets, self.frame, s, v), 2)
        self.tables[T.CARDS][idx][s.CardCol.SEL_COUNT] = 1
        self.assertIsNone(match_target(targets, self.frame, s, v))
        self.g[s.G.SEL_COUNT] = 1
        self.assertEqual(match_target(targets, self.frame, s, v), 2)
        self.assertIsNone(match_target([UPGRADED], self.frame, s, v))
        self.tables[T.CARDS][idx][s.CardCol.SEL_COUNT] = self.g[s.G.SEL_COUNT] = 2
        self.assertEqual(match_target(targets, self.frame, s, v), 1)
        self.add(T.CARDS, s.CardCol, ZONE=s.Zone.CHOICE, COUNT=1, CARD_ID=v.id("card", CARD["id"]))
        self.assertIsNone(match_target(targets, self.frame, s, v))

    def test_split_stacks_require_one_recorded_increment_and_full_confirmation(self):
        from journal_bind import match_target_path
        self.frame.kind = s.Kind.CARD_SELECT
        self.g[s.G.SEL_MAX] = 2
        for enchant in (0, 7):
            index = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.CHOICE, COUNT=2, ENCHANT_ID=enchant,
                             CARD_ID=v.id("card", CARD["id"]))
            self.action(s.Verb.SELECT_CARD, T.CARDS, index)
        confirm = self.action(s.Verb.CONFIRM_SELECTION)
        self.action(s.Verb.CANCEL)
        targets = [dict(CARD, deckIndex=0), dict(CARD, deckIndex=1)]

        def snapshot():
            tables = deepcopy(self.tables)
            return SimpleNamespace(gvals=self.g.copy(), kind=self.frame.kind, table=tables.__getitem__,
                                   relic_digest=self.frame.relic_digest, n_actions=len(tables[T.ACTIONS]))

        first = snapshot()
        self.g[s.G.SEL_COUNT] = self.tables[T.CARDS][index][s.CardCol.SEL_COUNT] = 1
        second = snapshot()
        self.g[s.G.SEL_COUNT] = 2
        self.tables[T.CARDS][index - 1][s.CardCol.SEL_COUNT] = 1
        last = snapshot()
        frames = [first, second, last]
        self.assertIsNone(match_target(targets, first, s, v))
        self.assertEqual(match_target_path(targets, frames, s, v), [1, 0, confirm])
        self.assertIsNone(match_target_path(targets, [first, last], s, v))
        self.assertIsNone(match_target_path([UPGRADED, CARD], frames, s, v))
        plan = SimpleNamespace(children={}, frames={1: {}, 2: dict(prev_action=1),
                                                    3: dict(prev_action=0), 4: dict(prev_action=confirm)})
        available = {i: (frame,) for i, frame in enumerate(frames, 1)}
        event = dict(before=self.state, after=self.state, data=dict(cards=targets))
        def bind_path():
            plan.children.clear()
            jt._bind_split_stacks(plan, available, event, list(plan.frames), s, v)
            return plan.children
        self.assertEqual(bind_path(), {1: 1, 2: 0, 3: confirm})
        for attr in (dict(prev_action=0), dict(peek=True), dict(prev_action=None)):
            plan.frames[2] = attr
            self.assertFalse(bind_path())
        plan.frames[2] = dict(prev_action=1)
        second.relic_digest = None
        self.assertFalse(bind_path())
        second.relic_digest = first.relic_digest
        second.table(T.SEATS)[0][s.SeatCol.GOLD] += 1
        self.assertFalse(bind_path())
        second.table(T.SEATS)[0][s.SeatCol.GOLD] -= 1
        for column, value in [(s.CardCol.ENCHANT_ID, 8), (s.CardCol.SEL_COUNT, 2),
                              (s.CardCol.COUNT, 0), (s.CardCol.LINK_ROW, 3)]:
            with self.subTest(column=column):
                other = snapshot()
                other.table(T.CARDS)[index][column] = value
                self.assertIsNone(match_target_path(targets, [first, second, other], s, v))
        last.table(T.ACTIONS)[confirm][s.ActionCol.VERB] = s.Verb.CANCEL
        self.assertIsNone(match_target_path(targets, frames, s, v))

    def test_event_transform_checks_gains_survivors_and_committed_deck_positions(self):
        from journal_bind import verify_selection_state

        self.frame.kind = s.Kind.CARD_SELECT
        self.g[s.G.KIND_SUB] = s.CardSelectSub.DECK_TRANSFORM
        self.tables[T.SEATS][0][s.SeatCol.DECK_COUNT] = 5
        gain = dict(id="DOUBT", upgrade=0)
        other = dict(id="ANGER", upgrade=0)
        for card in (UPGRADED, other, gain):
            self.add(T.CARDS, s.CardCol, ZONE=s.Zone.DECK, CARD_ID=v.id("card", card["id"]),
                     UPGRADE_LEVEL=card["upgrade"], COUNT=1)
        before = dict(self.state, deck=[CARD, UPGRADED, CARD, other])
        after = dict(self.state, deck=[UPGRADED, other, gain, other, UPGRADED])
        targets = [dict(CARD, deckIndex=i) for i in (0, 2)]
        event = dict(kind="EVENT", verb="CHOOSE_OPTION", before=before, after=after, data=dict(cards=targets))
        original = deepcopy(event)
        self.assertTrue(verify_selection_state(event, self.frame, s, v))
        self.assertEqual(event, original)
        for pos in (-1, True, None, 0, 1, 3, 4):
            data = dict(cards=[targets[0], dict(CARD, deckIndex=pos)])
            self.assertFalse(verify_selection_state(dict(event, data=data), self.frame, s, v))
        for deck in ([other, UPGRADED, gain, other, CARD], [UPGRADED, other, other, gain, CARD],
                     [UPGRADED, other, gain, CARD], [UPGRADED, other, dict(gain, upgrade=1), other, CARD]):
            self.assertFalse(verify_selection_state(dict(event, after=dict(after, deck=deck)), self.frame, s, v))
        self.assertFalse(verify_selection_state(dict(event, kind="REST"), self.frame, s, v))
        self.assertFalse(verify_selection_state(dict(event, before=dict(before, hp=54)), self.frame, s, v))
        self.g[s.G.KIND_SUB] = s.CardSelectSub.DECK_REMOVAL
        self.assertFalse(verify_selection_state(event, self.frame, s, v))

    def test_relic_award_preceding_selection_requires_both_receipts(self):
        from journal_bind import verify_selection_state
        before = deepcopy(self.state)
        before["relics"] = dict(ids=[], counters=[], digest="B" * 64)
        after = dict(self.state, deck=[UPGRADED, CARD])
        event = dict(before=before, after=after, data=dict(relicId="ANCHOR"))
        self.assertFalse(verify_state(before, self.frame, s, v))
        self.assertFalse(verify_state(after, self.frame, s, v))
        self.assertTrue(verify_selection_state(event, self.frame, s, v))
        self.assertFalse(verify_selection_state(dict(event, data={}), self.frame, s, v))
        self.assertFalse(verify_selection_state(dict(event, data=dict(relicId="OTHER")), self.frame, s, v))
        after["relics"]["counters"] = [1]
        self.assertFalse(verify_selection_state(event, self.frame, s, v))

    def room(self, nested=False):
        # Display serials have gaps. Only journal order defines the receipt.
        self.action(s.Verb.CHOOSE_OPTION)
        entries, available = [], {}

        def add(t, **fields):
            entries.append(dict(stream="s", type=t, floor=9, act=0, seq=len(entries)+1, schema=1, **fields))

        def frame(sn, name, previous=-1):
            tables = deepcopy(self.tables)
            tables[T.ACTIONS] = np.asarray(tables[T.ACTIONS], dtype="<i4")
            obs = SimpleNamespace(episode_id=1, vocab_hash=42, gvals=self.g.copy(), kind=getattr(s.Kind, name),
                                  table=tables.__getitem__, n_actions=len(tables[T.ACTIONS]),
                                  payload=bytes(s.GLOBAL_OFFSET) + bytes([sn]), relic_digest="A"*64)
            add("frame", session="room", serial=sn, sha="A"*64, kind=name.replace("_", ""),
                prev_action=previous, peek=False)
            available["room", sn] = (obs, None)

        add("start")
        frame(7, "EVENT")
        after = deepcopy(self.state)
        if nested:
            frame(11, "REWARD")
            add("action", kind="REWARD", verb="CHOOSE_OPTION", id=2, capturedThrough=3, data={})
            frame(16, "REWARD")
            after["gold"] += 1
        else:
            self.g[s.G.SEL_MIN] = self.g[s.G.SEL_MAX] = 2
            row = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.CHOICE, COUNT=2, CARD_ID=v.id("card", CARD["id"]))
            self.action(s.Verb.SELECT_CARD, T.CARDS, row)
            frame(11, "CARD_SELECT", 0)
            self.tables[T.CARDS][row][s.CardCol.SEL_COUNT] = self.g[s.G.SEL_COUNT] = 1
            frame(16, "CARD_SELECT", 1)
            after["deck"] += [CARD, CARD]
            self.tables[T.CARDS].pop()
            self.tables[T.CARDS][0][s.CardCol.COUNT] = 4
            self.tables[T.SEATS][0][s.SeatCol.DECK_COUNT] = 4
        add("action", kind="EVENT", verb="CHOOSE_OPTION", id=1, capturedThrough=2,
            data=dict(cards=[]), before=self.state, after=after)
        self.tables[T.SEATS][0][s.SeatCol.GOLD] = after["gold"]
        frame(23, "EVENT", 1)
        frame(42, "MAP")
        plan = run_journal.Journal(entries, Path("unused"))
        plan.bindings["room", 7] = plan.actions[0], 0
        if nested:
            child = plan.actions[1]
            plan.bindings["room", 11] = child, 0
            plan.sources[run_journal.identity(child)] = "room", 11
        return plan, available

    def test_grid_accepts_verified_duplicate_gains_and_preserves_original(self):
        plan, available = self.room()
        jt._room_outcomes(plan, available, s, v)
        self.assertEqual(plan.children, {("room", 11): 1, ("room", 16): 1})
        self.assertEqual(plan.actions[0]["data"]["cards"], [])

    def test_grid_gains_must_agree_with_prior_target_order(self):
        self.frame.kind = s.Kind.CARD_SELECT
        self.g[s.G.SEL_MIN] = self.g[s.G.SEL_MAX] = 2
        self.g[s.G.SEL_COUNT] = 1
        for level in (0, 1):
            row = self.add(T.CARDS, s.CardCol, ZONE=s.Zone.CHOICE, COUNT=1, CARD_ID=v.id("card", CARD["id"]),
                           UPGRADE_LEVEL=level, SEL_COUNT=level)
            self.action(s.Verb.SELECT_CARD, T.CARDS, row)
        self.assertEqual(match_target([UPGRADED, CARD], self.frame, s, v, ordered=True), 0)
        self.assertIsNone(match_target([CARD, UPGRADED], self.frame, s, v, ordered=True))

    def test_grid_rejects_stale_inputs_and_partial_selection_without_guessing(self):
        plan, available = self.room()
        for bad in [None, -1, 0, True]:
            plan.frames["room", 23]["prev_action"] = bad
            jt._room_outcomes(plan, available, s, v)
            self.assertEqual(plan.children, {})
        plan.frames["room", 23]["prev_action"] = 1
        available["room", 16][0].gvals[s.G.SEL_COUNT] = 0
        jt._room_outcomes(plan, available, s, v)
        self.assertEqual(plan.children, {})

    def test_grid_rejects_non_append_and_conflicting_final_state(self):
        plan, available = self.room()
        plan.actions[0]["after"]["gold"] += 10
        jt._room_outcomes(plan, available, s, v)
        self.assertFalse(plan.children)
        plan.actions[0]["after"]["gold"] -= 10
        plan.actions[0]["before"]["deck"] = [UPGRADED, CARD]
        jt._room_outcomes(plan, available, s, v)
        self.assertFalse(plan.children)

    def test_nested_commit_waits_for_real_receipt_and_preserves_cancel(self):
        plan, available = self.room(nested=True)
        jt._room_outcomes(plan, available, s, v)
        records = [(sn, obs.kind.name, False, obs, {}, 0 if sn == 7 else -1)
                   for (_, sn), (obs, _) in available.items()]

        def flow(rows, previews=()):
            return resolve_choices(rows, s, lambda *_: False, previews, journal=plan, session="room")[7]
        self.assertEqual(flow(records).end, 23)
        self.assertEqual(flow(records, {7}).status, "cancelled")
        self.assertEqual(flow(records[:3]).status, "incomplete")

    def test_nested_commit_never_seeks_a_later_matching_result(self):
        plan, available = self.room(nested=True)
        available["room", 23][0].table(T.SEATS)[0][s.SeatCol.GOLD] -= 1
        jt._room_outcomes(plan, available, s, v)
        self.assertIsNone(plan.settlements["room", 7])

    def test_reward_receipts_and_skips_belong_to_the_opening_room(self):
        for kind in ("SHOP", "REST"):
            for taken in (True, False):
                with self.subTest(kind=kind, taken=taken):
                    plan, available = self.room(nested=True)
                    for sn in (7, 23):
                        available["room", sn][0].kind = getattr(s.Kind, kind)
                        plan.frames["room", sn]["kind"] = kind
                    plan.actions[0]["kind"] = kind
                    if not taken:
                        entries = [e for e in plan.events if e.get("id") != 2]
                        plan = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(entries, 1)], Path("unused"))
                        plan.bindings["room", 7] = plan.actions[0], 0
                    jt._room_outcomes(plan, available, s, v)
                    self.assertEqual(plan.settlements["room", 7], 23)
                    available["room", 23][0].table(T.SEATS)[0][s.SeatCol.GOLD] -= 1
                    jt._room_outcomes(plan, available, s, v)
                    self.assertIsNone(plan.settlements["room", 7])

    def test_adjacent_commit_uses_only_its_own_verified_replay_observation(self):
        plan, available = self.room(nested=True)
        first = dict(plan.actions[0], after=self.state)
        second = dict(first, id=2, capturedThrough=3, after=plan.actions[0]["after"])
        entries = [*plan.events[:2], first, second, plan.frames["room", 23]]
        journal = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(entries, 1)], Path("unused"))
        key, recovered = ("room", 7), ("room", 100)
        first, second = journal.actions
        journal.bindings[key] = first, 0
        journal.bindings[recovered] = second, 0
        journal.sources[run_journal.identity(second)] = recovered
        journal.frames[recovered] = dict(journal.frames[key], serial=100, _order=2.5)
        journal.order[recovered] = 2.5
        available[recovered] = available[key]

        def result():
            jt._room_outcomes(journal, available, s, v)
            return journal.settlements[key]

        self.assertIsNone(result())
        journal.synthetic[recovered] = "A" * 64
        self.assertEqual(result(), 100)
        records = [(sn, "EVENT", False, available["room", sn][0], {}, -1 if sn == 23 else 0)
                   for sn in (7, 100, 23)]
        flows = resolve_choices(records, s, lambda *_: False, journal=journal, session="room")
        self.assertEqual([flows[sn].end for sn in (7, 100)], [100, 23])
        jt.verify_results(journal, records, flows, "room", s, v)
        self.assertFalse(journal.blocked)
        journal.order[recovered] = 1.5
        self.assertIsNone(result())
        journal.order[recovered] = 2.5
        second["before"] = second["after"]
        self.assertIsNone(result())
        second["before"] = self.state
        journal.frames[recovered]["stream"] = "other"
        self.assertIsNone(result())

    def test_receipt_cannot_cross_an_event_page_or_end_inside_a_reward(self):
        for which, kind in ((16, s.Kind.EVENT), (23, s.Kind.REWARD)):
            plan, available = self.room(nested=True)
            available["room", which][0].kind = kind
            jt._room_outcomes(plan, available, s, v)
            self.assertIsNone(plan.settlements["room", 7])

    def test_delayed_bundle_receipt_must_name_its_parent_and_match_the_final_state(self):
        plan, available = self.room(nested=True)
        parent, child = plan.actions
        available["room", 11][0].kind = s.Kind.BUNDLE
        bundle = dict(child, parent=parent["id"], kind="BUNDLE", after=parent["after"])

        def settlement(*extra):
            rows = [*plan.events[:2], dict(plan.frames["room", 11], kind="BUNDLE"),
                    parent, *extra, plan.frames["room", 23]]
            j = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(rows, 1)], Path("unused"))
            j.bindings["room", 7] = j.actions[0], 0
            if extra:
                j.sources[run_journal.identity(j.actions[1])] = "room", 11
            jt._room_outcomes(j, available, s, v)
            return j.settlements["room", 7]

        self.assertEqual(settlement(bundle), 23)
        self.assertIsNone(settlement())
        self.assertIsNone(settlement(dict(bundle, parent=42)))
        self.assertIsNone(settlement(dict(bundle, after=self.state)))
        self.assertIsNone(settlement(dict(bundle, capturedThrough=4)))

    def test_skipping_every_reward_still_requires_the_verified_event_return(self):
        plan, available = self.room(nested=True)
        rows = [*plan.events[:3], plan.actions[0], plan.frames["room", 23]]
        j = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(rows, 1)], Path("unused"))
        j.bindings["room", 7] = j.actions[0], 0
        jt._room_outcomes(j, available, s, v)
        self.assertEqual(j.settlements["room", 7], 23)
        available["room", 23][0].table(T.SEATS)[0][s.SeatCol.HP] -= 1
        jt._room_outcomes(j, available, s, v)
        self.assertIsNone(j.settlements["room", 7])

    def test_event_combat_requires_the_adjacent_matching_begin_in_either_order(self):
        plan, available = self.room(nested=True)
        before, after = (available["room", n][0] for n in (7, 23))
        after.kind = s.Kind.COMBAT
        after.gvals[s.G.IN_COMBAT] = 1
        records = [(7, "EVENT", False, before, {}, 0), (23, "COMBAT", False, after, {}, -1)]
        event = plan.actions[0]
        begin = dict(type="combat_begin", state=deepcopy(event["after"]), attempt="fight",
                     stream="s", act=0, floor=9, schema=1)
        self.assertFalse(verify_state(event["after"], after, s, v))

        def blocked(*middle):
            rows = [*plan.events[:2], *middle, dict(plan.frames["room", 23], kind="COMBAT")]
            journal = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(rows, 1)], Path("unused"))
            journal.bindings["room", 7] = journal.actions[0], 0
            jt._room_outcomes(journal, available, s, v)
            flows = resolve_choices(records, s, lambda *_: False, journal=journal, session="room")
            jt.verify_results(journal, records, flows, "room", s, v)
            return ("room", 7) in journal.blocked

        self.assertFalse(blocked(event, begin))
        self.assertFalse(blocked(begin, event))
        self.assertTrue(blocked(event))
        self.assertTrue(blocked(event, dict(begin, state=self.state)))
        self.assertTrue(blocked(event, dict(begin, floor=10)))
        self.assertTrue(blocked(event, begin, dict(begin, attempt="again")))
        self.assertTrue(blocked(event, plan.frames["room", 11], begin))
        after.table(T.SEATS)[0][s.SeatCol.HP] -= 1
        self.assertTrue(blocked(event, begin))

    def combat_start(self):
        """The unchanged receipt was written before a potion and two relic effects."""
        self.state["relicStatuses"] = ["Normal"]
        self.tables[T.RELICS][0][s.RelicCol.STATUS] = v.id("enum:RelicStatus", "Normal")
        self.g[s.G.EVENT_ID] = v.id("event", "DARV")
        self.option(s.OptionKind.EVENT_OPTION, "event_option_key", "DARV.dialogue", POS=0)
        self.option(s.OptionKind.EVENT_OPTION, "event_option_key", "DARV.dialogue", POS=1)
        before = SimpleNamespace(kind=s.Kind.EVENT, episode_id=1, vocab_hash=42, gvals=self.g.copy(),
                                 table=deepcopy(self.tables).__getitem__, n_actions=2, relic_digest="A"*64)
        self.tables[T.ACTIONS].clear()
        self.add(T.ACTIONS, s.ActionCol, VERB=s.Verb.END_TURN, SRC_TABLE=-1, SRC_ROW=-1, TGT_ROW=-1)
        self.g[s.G.IN_COMBAT] = self.g[s.G.COMBAT_ROUND] = 1
        self.add(T.POTIONS, s.PotionCol, ZONE=s.ItemZone.OWNED, SLOT=0,
                 POTION_ID=v.id("potion", "ATTACK_POTION"))
        self.tables[T.RELICS][0][s.RelicCol.COUNTER] = 0
        self.tables[T.RELICS][0][s.RelicCol.STATUS] = v.id("enum:RelicStatus", "Active")
        after = SimpleNamespace(kind=s.Kind.COMBAT, episode_id=1, vocab_hash=42, gvals=self.g,
                                table=self.tables.__getitem__, n_actions=1, payload=bytes(s.GLOBAL_OFFSET) + b"fight")
        opening = deepcopy(self.state)
        opening["potions"].insert(0, dict(slot=0, id="ATTACK_POTION"))
        opening["relics"]["counters"] = [0]
        opening["relicStatuses"] = ["Active"]
        common = dict(schema=1, stream="s", act=0, floor=9)
        obs = dict(common, type="frame", session="room", sha="A"*64, peek=False)
        rows = [dict(common, type="start"),
                dict(obs, serial=7, kind="EVENT"),
                dict(common, type="action", id=1, kind="EVENT", verb="CHOOSE_OPTION", capturedThrough=2,
                     before=self.state, after=deepcopy(self.state), session="room", serial=7,
                     data=dict(eventId="DARV", id="DARV.dialogue.2", pos=1)),
                dict(common, type="combat_begin", state=opening, attempt="fight"),
                dict(obs, serial=23, kind="COMBAT", prev_action=1)]
        start = dict(attempt="fight", act=0, floor=9, hp=55, maxHp=72, gold=100,
                     relicEvidence=deepcopy(opening["relics"]))
        action = dict(attempt="fight", seq=1, session="room", serial=23, act=0, floor=9, round=1,
                      hp=55, energy=0, block=0, verb="end_turn")
        attempt = dict(attempt="fight", begin=start, actions=[action])
        replay = SimpleNamespace(floors={}, _locate=Mock(return_value=("save", [2])), _native=Mock(return_value=after))

        def check(log=True, host=True):
            journal = run_journal.Journal([dict(e, seq=i) for i, e in enumerate(rows, 1)], Path("unused"))
            available = {("room", 7): (before, (None, 7, "EVENT", False)),
                         ("room", 23): (after, (None, 23, "COMBAT", False))}
            with patch.object(jt, "_decode", return_value=available):
                jt.prepare(journal, {}, backend, [Path("room")], replay=replay if host else None,
                           model=lambda: backend, combat_log={9: [attempt]} if log else None)
            self.assertFalse(replay.floors)
            return journal.settlements["room", 7]

        return check, rows, attempt, replay, after

    def test_combat_effects_require_the_exact_first_native_frame(self):
        check, rows, _, replay, after = self.combat_start()
        original = deepcopy(rows)
        self.assertIsNone(check(log=False))
        self.assertIsNone(check(host=False))
        self.assertEqual(check(), 23)
        replay._native.assert_called_once_with(backend, "save", [2, 1])
        self.assertEqual(rows, original)
        replay._native.return_value = SimpleNamespace(**{**vars(after), "payload": after.payload + b"x"})
        self.assertIsNone(check())
        replay._native.return_value = None
        self.assertIsNone(check())
        replay._native.side_effect = RuntimeError("host unavailable")
        self.assertIsNone(check())
        replay._locate.return_value = None
        self.assertIsNone(check())

    def test_combat_effects_reject_wrong_branch_or_first_input(self):
        check, rows, attempt, replay, _ = self.combat_start()
        for entry, changes in (
            (rows[-1], dict(prev_action=0)), (rows[-1], dict(peek=True)),
            (attempt, dict(attempt="other")), (attempt["begin"], dict(relicEvidence={})),
            (attempt["begin"], dict(hp=54)), (attempt["actions"][0], dict(seq=2)),
            (attempt["actions"][0], dict(serial=24)), (attempt["actions"][0], dict(round=2)),
            (attempt["actions"][0], dict(energy=3)), (attempt, dict(actions=attempt["actions"]*2)),
        ):
            with self.subTest(changes=changes), patch.dict(entry, changes):
                self.assertIsNone(check())
        rows[2], rows[3] = rows[3], rows[2]
        self.assertIsNone(check())
        replay._native.assert_not_called()

    def test_combat_effects_fail_closed_on_unexplained_state_changes(self):
        check, rows, attempt, replay, _ = self.combat_start()
        opening = rows[3]["state"]
        for changes in (dict(gold=99), dict(deck=[CARD, UPGRADED]), dict(potions=[]),
                        dict(potions=opening["potions"]*2), dict(relicStatuses=["Disabled"]),
                        dict(relicStatuses=[]), dict(relics=None)):
            with self.subTest(changes=changes), patch.dict(opening, changes):
                self.assertIsNone(check())
        for changes in (dict(ids=["AKABEKO"]), dict(counters=[1]), dict(digest="B"*64)):
            relics = dict(opening["relics"], **changes)
            with patch.dict(opening, relics=relics), patch.dict(attempt["begin"], relicEvidence=relics):
                self.assertIsNone(check())
        with patch.dict(rows[2]["after"], potions=[]):
            self.assertIsNone(check())
        replay._native.assert_not_called()

    def test_nested_commit_needs_all_inputs_and_the_same_visit(self):
        plan, available = self.room(nested=True)
        sources, plan.sources = plan.sources, {}
        jt._room_outcomes(plan, available, s, v)
        self.assertIsNone(plan.settlements["room", 7])
        plan.sources = sources
        available["room", 16][0].episode_id = 2
        jt._room_outcomes(plan, available, s, v)
        self.assertIsNone(plan.settlements["room", 7])

    def test_crystal_tool_cell_and_remaining_clicks(self):
        self.frame.kind = s.Kind.CRYSTAL
        self.g[s.G.CRYSTAL_DIVINATIONS] = 4
        idx = self.add(T.CELLS, s.CellCol, X=3, Y=5, HIDDEN=1)
        for tool in ("Small", "Big"):
            self.add(T.ACTIONS, s.ActionCol, VERB=s.Verb.CRYSTAL_CLICK, SRC_TABLE=T.CELLS, SRC_ROW=idx,
                     AUX=v.id("enum:CrystalSphereToolType", tool))
        self.assertEqual(self.bind("CRYSTAL_CLICK", x=3, y=5, tool="Big", divinations=4), 1)
        self.assertIsNone(self.bind("CRYSTAL_CLICK", x=3, y=5, tool="Big", divinations=3))
        self.tables[T.CELLS][idx][s.CellCol.HIDDEN] = 0
        self.assertIsNone(self.bind("CRYSTAL_CLICK", x=3, y=5, tool="Big", divinations=4))

    def test_card_target_never_authorizes_a_separate_confirm_prompt(self):
        self.frame.kind = s.Kind.CONFIRM
        self.option(s.OptionKind.CONFIRM_CHOICE, "confirm_key", "NO", POS=0)
        self.assertIsNone(match_target([], self.frame, s, v))
        self.option(s.OptionKind.CONFIRM_CHOICE, "confirm_key", "YES", POS=1)
        self.assertIsNone(match_target([CARD], self.frame, s, v))

    def test_combat_hand_position_enemy_position_and_pre_spend_state(self):
        self.frame.kind = s.Kind.COMBAT
        self.g[s.G.IN_COMBAT] = self.g[s.G.COMBAT_ROUND] = 1
        self.tables[T.SEATS][0][s.SeatCol.ENERGY] = 3
        self.tables[T.SEATS][0][s.SeatCol.BLOCK] = 2
        for pos in range(2):
            self.add(T.CREATURES, s.CreatureCol, KIND=s.CreatureKind.ENEMY, POS=pos,
                     MODEL_ID=v.id("monster", "TOADPOLE"))
        for pos in range(2):
            index = self.add(T.CARDS, s.CardCol, POS=pos, ZONE=s.Zone.HAND, COUNT=1,
                             CARD_ID=v.id("card", CARD["id"]))
            for target in range(2):
                self.add(T.ACTIONS, s.ActionCol, VERB=s.Verb.PLAY_CARD, SRC_TABLE=T.CARDS,
                         SRC_ROW=index, TGT_ROW=target)
        key = "session", 7
        data = dict(cardId=CARD["id"], handPos=1, upgradeLevel=0, targetEnemyPos=1, targetModel="TOADPOLE")
        action = dict(session=key[0], serial=key[1], floor=9, act=0, round=1, verb="play_card", hp=55,
                      preEnergy=3, preBlock=2, energy=2, block=2, data=data)
        attempt = dict(attempt="live", actions=[action])
        journal = SimpleNamespace(frames={key: {}}, order={key: 4, ("combat_begin", "live"): 2}, conflicts=set())
        combat_steps.bind_inputs(journal, {9: [attempt]}, backend)
        original = dict(chosen=1, chosen_label="incorrect")
        log, picked = combat_steps.recorded_action(journal, key, self.frame, original, 1)
        self.assertEqual((picked, log), (3, dict(chosen=3)))
        self.assertEqual(journal.conflicts, {key})
        self.assertEqual(original["chosen"], 1)
        for changes in (dict(preBlock=1), dict(preEnergy=2), dict(round=2), dict(hp=56),
                        dict(data=dict(data, targetModel="other")), dict(data=dict(data, handPos=-1))):
            self.assertIsNone(match_combat_input(dict(action, **changes), self.frame, s, v))
        attempt["actions"].append(dict(action))
        combat_steps.bind_inputs(journal, {9: [attempt]}, backend)
        self.assertEqual(combat_steps.recorded_action(journal, key, self.frame, original, 1), ({}, -1))

    def test_combat_self_potion_and_end_turn(self):
        self.frame.kind = s.Kind.COMBAT
        self.g[s.G.IN_COMBAT] = self.g[s.G.COMBAT_ROUND] = 1
        self.add(T.CREATURES, s.CreatureCol, KIND=s.CreatureKind.PLAYER, MODEL_ID=v.id("character", "REGENT"))
        self.add(T.ACTIONS, s.ActionCol, VERB=s.Verb.USE_POTION, SRC_TABLE=T.POTIONS, SRC_ROW=0, TGT_ROW=0)
        self.add(T.ACTIONS, s.ActionCol, VERB=s.Verb.END_TURN, SRC_TABLE=-1, SRC_ROW=-1, TGT_ROW=-1)
        data = dict(slot=1, potionId="ATTACK_POTION", targetCombatId=0, targetEnemyPos=-1, targetModel="REGENT")
        action = dict(floor=9, act=0, round=1, hp=55, energy=0, block=0, verb="use_potion", data=data)
        self.assertEqual(match_combat_input(action, self.frame, s, v), 0)
        data["slot"] = 0
        self.assertIsNone(match_combat_input(action, self.frame, s, v))
        self.assertEqual(match_combat_input(dict(action, verb="end_turn", data=None), self.frame, s, v), 1)


if __name__ == "__main__":
    unittest.main()
