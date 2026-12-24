"""Recorded event choices whose alternative effects can be reconstructed."""
import numpy as np
from spire import schema as s
from spire.proto import card_content_key

from branch_frames import card_extra, collect_tables, deck_change, pack, rows_with_vars, same_room, verified
from shop_branches import KNOWN_OWNED, added_card_effect


FLOWER_PAGES = {
    "INITIAL": (5, "REACH_DEEPER_1", "EXTRACT_CURRENT_PRIZE", "Prize1"),
    "REACH_DEEPER_1": (6, "REACH_DEEPER_2", "EXTRACT_CURRENT_PRIZE", "Prize2"),
    "REACH_DEEPER_2": (7, "POLLINOUS_CORE", "EXTRACT_INSTEAD", "Prize3"),
}


def event_actions(frame, vocab):
    options = frame.table(s.Table.OPTIONS)
    result = {}
    for i, action in enumerate(frame.table(s.Table.ACTIONS)):
        if action[s.ActionCol.VERB] != s.Verb.CHOOSE_OPTION or action[s.ActionCol.SRC_TABLE] != s.Table.OPTIONS:
            continue
        index = int(action[s.ActionCol.SRC_ROW])
        if 0 <= index < len(options):
            key = vocab.name("event_option_key", int(options[index, s.OptionCol.KEY_ID]))
            result[i] = (index, key)
    return result


def _page(event, name):
    return f"{event}.pages.{name}.description"


def _item_ref(frame, option, table):
    rows = [int(row[s.RefCol.ENT_ROW]) for row in frame.table(s.Table.REFS)
            if row[s.RefCol.OWNER_TABLE] == s.Table.OPTIONS and row[s.RefCol.OWNER_ROW] == option
            and row[s.RefCol.ENT_TABLE] == table]
    return rows_with_vars(frame, table)[rows[0]] if len(rows) == 1 else None


def _finish(before, template, page, vocab, *, gold=0, damage=0, card=None, relic=None, potion=None,
            cards_to_add=(), cards_to_remove=(), replacements=(), heal=0):
    seat = rows_with_vars(before, s.Table.SEATS)
    seat[0][0][s.SeatCol.GOLD] += gold
    seat[0][0][s.SeatCol.HP] -= damage
    if heal:
        seat[0][0][s.SeatCol.HP] = min(int(seat[0][0][s.SeatCol.MAX_HP]), int(seat[0][0][s.SeatCol.HP]) + heal)
    cards = [(row, variables) for row, variables in rows_with_vars(before, s.Table.CARDS) if row[s.CardCol.ZONE] == s.Zone.DECK]
    relics = [(row, variables) for row, variables in rows_with_vars(before, s.Table.RELICS) if row[s.RelicCol.ZONE] == s.ItemZone.OWNED]
    potions = [(row, variables) for row, variables in rows_with_vars(before, s.Table.POTIONS) if row[s.PotionCol.ZONE] == s.ItemZone.OWNED]
    for removed in cards_to_remove:
        cards = deck_change(cards, removed, -1)
    for old, new in replacements:
        cards = deck_change(deck_change(cards, old, -1), new, 1)
    for added in (*cards_to_add, *((card,) if card is not None else ())):
        cards = deck_change(cards, added, 1)
        added_card_effect(relics, seat[0][0], vocab)
    if relic is not None:
        relic[0][s.RelicCol.ZONE] = s.ItemZone.OWNED
        relic[0][s.RelicCol.POS] = len(relics)
        relics.append(relic)
    if potion is not None:
        potions.append(potion)
        potions.sort(key=lambda item: int(item[0][s.PotionCol.SLOT]))
    seat[0][0][s.SeatCol.DECK_COUNT] = sum(row[s.CardCol.COUNT] for row, _ in cards)
    actions = []
    for i, (row, _) in enumerate(potions):
        for flag, verb in ((s.PotionFlag.USABLE, s.Verb.USE_POTION), (s.PotionFlag.DISCARDABLE, s.Verb.DISCARD_POTION)):
            if row[s.PotionCol.FLAGS] & flag:
                actions.append((verb, s.Table.POTIONS, i))
    actions.append((s.Verb.PROCEED, -1, -1))
    rows = [(np.array([verb, 0, table, i, -1, 0, 0], dtype="<i4"), ()) for verb, table, i in sorted(actions)]
    tables = collect_tables(before, {s.Table.SEATS: seat, s.Table.CARDS: cards, s.Table.RELICS: relics, s.Table.POTIONS: potions,
                                    s.Table.OPTIONS: [], s.Table.REFS: [], s.Table.ACTIONS: rows})
    return pack(template, tables, {
        s.G.EVENT_PAGE_KEY: vocab.id("event_page", page),
        s.G.EVENT_FLAGS: before.gvals[s.G.EVENT_FLAGS] | s.EventFlag.FINISHED,
    }, card_extra(before, cards))


def _damage(before, amount, vocab):
    for row, variables in rows_with_vars(before, s.Table.RELICS):
        if row[s.RelicCol.ZONE] == s.ItemZone.OWNED and vocab.name("relic", int(row[s.RelicCol.RELIC_ID])) == "TUNGSTEN_ROD":
            reduction = next((int(var[s.VarCol.SHOWN]) for var in variables
                              if vocab.name("var_name", int(var[s.VarCol.VAR_ID])) == "HpLossReduction"), None)
            if reduction is None:
                raise ValueError("Unknown Tungsten Rod reduction")
            return max(0, amount - reduction)
    return amount


def _flower(before, after, chosen, vocab, options):
    event = "COLOSSAL_FLOWER"
    page = vocab.name("event_page", before.gvals[s.G.EVENT_PAGE_KEY]).split(".")[2]
    if page not in FLOWER_PAGES or before.step_id + 1 != after.step_id:
        return {}
    loss, deeper, end_page, prize = FLOWER_PAGES[page]
    end = _page(event, end_page)
    after_page = vocab.name("event_page", after.gvals[s.G.EVENT_PAGE_KEY])
    gold_choices = [(i, index) for i, (index, key) in options.items() if key.split(".")[-1].startswith(end_page)]
    deep_choices = [(i, index) for i, (index, key) in options.items() if key.split(".")[-1] == deeper]
    if len(gold_choices) != 1 or len(deep_choices) != 1:
        return {}
    index, option = gold_choices[0]
    deep_index, deep_option = deep_choices[0]
    _, variables = rows_with_vars(before, s.Table.OPTIONS)[option]
    amount = next((int(v[s.VarCol.SHOWN]) for v in variables if vocab.name("var_name", int(v[s.VarCol.VAR_ID])) == prize), 0)
    if amount <= 0 or vocab.id("event_page", end) <= 1:
        return {}
    damage = _damage(before, loss, vocab)
    adjusted_seat = before.table(s.Table.SEATS).copy()
    adjusted_seat[0, s.SeatCol.HP] -= damage
    if adjusted_seat[0, s.SeatCol.HP] <= 0:
        return {}
    gold_result = _finish(before, after, end, vocab, gold=amount)
    if deeper == "POLLINOUS_CORE":
        relic = _item_ref(before, deep_option, s.Table.RELICS)
        if relic is None or vocab.name("relic", int(relic[0][s.RelicCol.RELIC_ID])) != "POLLINOUS_CORE":
            return {}
        relic[0][s.RelicCol.COUNTER] = 0
        final = _finish(before, after, _page(event, deeper), vocab, damage=damage, relic=relic)
        branches = {deep_index: final, index: gold_result}
        return branches if branches.get(chosen) == bytes(after.payload) else {}
    if (chosen == deep_index and after_page == _page(event, deeper) and
            np.array_equal(adjusted_seat, after.table(s.Table.SEATS))):
        return {chosen: bytes(after.payload), index: gold_result}
    return {}


def _legends(before, after, chosen, vocab, options):
    event = "THE_LEGENDS_WERE_TRUE"
    actual_page = _page(event, "SLOWLY_FIND_AN_EXIT")
    if (options[chosen][1].split(".")[-1] != "SLOWLY_FIND_AN_EXIT" or
            vocab.name("event_page", after.gvals[s.G.EVENT_PAGE_KEY]) != actual_page or
            not after.gvals[s.G.EVENT_FLAGS] & s.EventFlag.FINISHED or after.step_id - before.step_id not in (1, 2)):
        return {}
    alternative = next(((i, j) for i, (j, key) in options.items() if key.endswith(".NAB_THE_MAP")), None)
    if alternative is None:
        return {}
    index, option = alternative
    card = _item_ref(before, option, s.Table.CARDS)
    if card is None or vocab.name("card", int(card[0][s.CardCol.CARD_ID])) != "SPOILS_MAP":
        return {}
    existing = {int(row[s.PotionCol.SLOT]) for row in before.table(s.Table.POTIONS) if row[s.PotionCol.ZONE] == s.ItemZone.OWNED}
    gained = [item for item in rows_with_vars(after, s.Table.POTIONS) if int(item[0][s.PotionCol.SLOT]) not in existing]
    if len(gained) != 1 or gained[0][0][s.PotionCol.ZONE] != s.ItemZone.OWNED:
        return {}
    _, variables = rows_with_vars(before, s.Table.OPTIONS)[options[chosen][0]]
    loss = next((int(v[s.VarCol.SHOWN]) for v in variables if vocab.name("var_name", int(v[s.VarCol.VAR_ID])) == "Damage"), 0)
    if loss <= 0 or _finish(before, after, actual_page, vocab, damage=_damage(before, loss, vocab), potion=gained[0]) != bytes(after.payload):
        return {}
    return {chosen: bytes(after.payload), index: _finish(before, after, _page(event, "NAB_THE_MAP"), vocab, card=card)}


ANCIENT_CARD_RELICS = {
    "DOWSING_ROD": ("DOWSING", 1),
    "PAELS_HORN": ("RELAX", 2),
    "BLOOD_SOAKED_ROSE": ("ENTHRALLED", 1),
    "PRESERVED_FOG": ("FOLLY", 1),
    "TANXS_WHISTLE": ("WHISTLE", 1),
}
ANCIENT_PASSIVE_RELICS = {
    "PAELS_BLOOD", "LORDS_PARASOL", "MEAT_CLEAVER", "OBSIDIAN_VICE",
    "LAVA_ROCK", "CROSSBOW", "DRIFTWOOD",
}
ANCIENT_KNOWN_OWNED = KNOWN_OWNED | ANCIENT_PASSIVE_RELICS | {
    "SILKEN_TRESS", "ARCHAIC_TOOTH", "WAR_PAINT", "BLOOD_VIAL", "SELF_FORMING_CLAY",
    "STRIKE_DUMMY", "REGAL_PILLOW", "VENERABLE_TEA_SET", "MEAL_TICKET", "TANXS_WHISTLE",
}


def _removed_from_deck(before, after, added):
    def deck(frame):
        return [(row, variables) for row, variables in rows_with_vars(frame, s.Table.CARDS)
                if row[s.CardCol.ZONE] == s.Zone.DECK]

    # The final deck includes the curse granted by the relic.
    final = deck_change(deck(after), added, -1)
    counts = {card_content_key(row, variables): int(row[s.CardCol.COUNT]) for row, variables in final}
    removed = []
    for item in deck(before):
        row, variables = item
        count = int(row[s.CardCol.COUNT]) - counts.pop(card_content_key(row, variables), 0)
        if count < 0:
            return []
        removed.extend([item] * count)
    return [] if counts else removed


def ancient_outcomes(before, after, chosen, vocab, options):
    event = vocab.name("event", before.gvals[s.G.EVENT_ID])
    page = _page(event, "DONE")
    if (not after.gvals[s.G.EVENT_FLAGS] & s.EventFlag.FINISHED or
            vocab.name("event_page", after.gvals[s.G.EVENT_PAGE_KEY]) != page):
        return {}
    branches = {}
    for index, (option, _) in options.items():
        relic = _item_ref(before, option, s.Table.RELICS)
        if relic is None:
            continue
        name = vocab.name("relic", int(relic[0][s.RelicCol.RELIC_ID]))
        if name in ANCIENT_PASSIVE_RELICS:
            branches[index] = _finish(before, after, page, vocab, relic=relic)
            continue
        if name == "SILKEN_TRESS":
            gold = int(before.table(s.Table.SEATS)[0, s.SeatCol.GOLD])
            branches[index] = _finish(before, after, page, vocab, relic=relic, gold=-gold)
            continue
        if name == "ARCHAIC_TOOTH":
            card_rows = rows_with_vars(before, s.Table.CARDS)
            card_refs = [card_rows[int(ref[s.RefCol.ENT_ROW])] for ref in before.table(s.Table.REFS)
                         if ref[s.RefCol.OWNER_TABLE] == s.Table.OPTIONS and ref[s.RefCol.OWNER_ROW] == option
                         and ref[s.RefCol.ENT_TABLE] == s.Table.CARDS]
            if len(card_refs) == 2:
                deck_ids = {int(row[s.CardCol.CARD_ID]) for row, _ in card_rows if row[s.CardCol.ZONE] == s.Zone.DECK}
                first, second = card_refs
                first_owned = int(first[0][s.CardCol.CARD_ID]) in deck_ids
                second_owned = int(second[0][s.CardCol.CARD_ID]) in deck_ids
                if first_owned != second_owned:
                    old, new = (first, second) if first_owned else (second, first)
                    try:
                        branches[index] = _finish(before, after, page, vocab, relic=relic, replacements=((old, new),))
                    except ValueError:
                        continue
            continue
        if name not in ANCIENT_CARD_RELICS:
            continue
        card_name, copies = ANCIENT_CARD_RELICS[name]
        card_rows = before.table(s.Table.CARDS)
        possible = [int(ref[s.RefCol.ENT_ROW]) for ref in before.table(s.Table.REFS)
                    if ref[s.RefCol.OWNER_TABLE] == s.Table.OPTIONS and ref[s.RefCol.OWNER_ROW] == option
                    and ref[s.RefCol.ENT_TABLE] == s.Table.CARDS and
                    vocab.name("card", int(card_rows[int(ref[s.RefCol.ENT_ROW]), s.CardCol.CARD_ID])) == card_name]
        if len(possible) != 1:
            continue
        card = rows_with_vars(before, s.Table.CARDS)[possible[0]]
        removed = []
        if name == "PRESERVED_FOG":
            if index != chosen:
                continue
            removed = _removed_from_deck(before, after, card)
            variables = {vocab.name("var_name", int(var[s.VarCol.VAR_ID])): int(var[s.VarCol.SHOWN])
                         for var in relic[1]}
            if not removed or len(removed) != variables.get("Cards"):
                continue
        branches[index] = _finish(before, after, page, vocab, relic=relic, cards_to_remove=removed,
                                  cards_to_add=[card] * copies)
    return branches if len(branches) > 1 and branches.get(chosen) == bytes(after.payload) else {}


def event_outcomes(before, after, chosen, vocab):
    ancient = before.gvals[s.G.EVENT_FLAGS] & s.EventFlag.ANCIENT
    known = ANCIENT_KNOWN_OWNED if ancient else KNOWN_OWNED
    if (not same_room(before, after) or before.kind != s.Kind.EVENT or after.kind != s.Kind.EVENT or
            not before.gvals[s.G.EVENT_ID] or before.gvals[s.G.EVENT_ID] != after.gvals[s.G.EVENT_ID] or
            any(after.pub_rows[i] for i in (1, 2, 4, 5)) or after.sr_rows > 0 or
            any(vocab.name("relic", int(row[s.RelicCol.RELIC_ID])) not in known
                for row in before.table(s.Table.RELICS) if row[s.RelicCol.ZONE] == s.ItemZone.OWNED)):
        return {}
    options = event_actions(before, vocab)
    if chosen not in options or len(options) < 2:
        return {}
    event = vocab.name("event", before.gvals[s.G.EVENT_ID])
    handler = ancient_outcomes if ancient else {
        "COLOSSAL_FLOWER": _flower, "THE_LEGENDS_WERE_TRUE": _legends,
    }.get(event)
    result = handler(before, after, chosen, vocab, options) if handler is not None else {}
    return result if all(verified(payload) for payload in result.values()) else {}
