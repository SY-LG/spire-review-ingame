"""Ordinary merchant purchases and recorded card removals."""
import numpy as np
from spire import schema as s
from spire.proto import card_content_key

from branch_frames import card_extra, collect_tables, deck_change, pack, rows_with_vars, same_room, verified
from catalog_rules import card_add_effect


# These have no extra effect when acquired in a shop, or activate only in combat.
PASSIVE_PURCHASES = frozenset({
    "ODDLY_SMOOTH_STONE", "GAME_PIECE", "CAPTAINS_WHEEL", "MUMMIFIED_HAND", "BRIMSTONE",
    "MINIATURE_CANNON", "BRONZE_SCALES", "CENTENNIAL_PUZZLE", "ORNAMENTAL_FAN",
    "ANCHOR", "BAG_OF_MARBLES", "BAG_OF_PREPARATION", "HAPPY_FLOWER", "PEN_NIB",
    "LANTERN", "VAJRA", "THREAD_AND_NEEDLE", "HORN_CLEAT",
})
KNOWN_OWNED = PASSIVE_PURCHASES | {
    "BURNING_BLOOD", "DOWSING_ROD", "REPTILE_TRINKET", "TUNGSTEN_ROD", "RIPPLE_BASIN",
    "PAELS_BLOOD", "OBSIDIAN_VICE", "POLLINOUS_CORE", "BOOK_OF_FIVE_RINGS", "PRESERVED_FOG",
}
ITEM_COLUMNS = {
    s.Table.CARDS: (s.CardCol.ZONE, s.CardCol.POS, s.Zone.OFFER, s.CardCol.CARD_ID, "card"),
    s.Table.RELICS: (s.RelicCol.ZONE, s.RelicCol.POS, s.ItemZone.OFFER, s.RelicCol.RELIC_ID, "relic"),
    s.Table.POTIONS: (s.PotionCol.ZONE, s.PotionCol.SLOT, s.ItemZone.OFFER, s.PotionCol.POTION_ID, "potion"),
}


def shop_source(frame, action):
    actions = frame.table(s.Table.ACTIONS)
    if not 0 <= action < len(actions):
        return None
    row = actions[action]
    if row[s.ActionCol.VERB] != s.Verb.CHOOSE_OPTION or row[s.ActionCol.SRC_TABLE] != s.Table.OPTIONS:
        return None
    index = int(row[s.ActionCol.SRC_ROW])
    options = frame.table(s.Table.OPTIONS)
    if not 0 <= index < len(options):
        return None
    return index, options[index]


def removal_purchase(frame, action, vocab):
    source = shop_source(frame, action)
    return source is not None and vocab.name("shop_section", int(source[1][s.OptionCol.KEY_ID])) == "CARD_REMOVAL"


def added_card_effect(relics, seat, vocab):
    for row, variables in relics:
        if row[s.RelicCol.ZONE] != s.ItemZone.OWNED or vocab.name("relic", int(row[s.RelicCol.RELIC_ID])) != "BOOK_OF_FIVE_RINGS":
            continue
        values = {vocab.name("var_name", int(var[s.VarCol.VAR_ID])): int(var[s.VarCol.SHOWN]) for var in variables}
        cards, heal = values.get("Cards"), values.get("Heal")
        counter = int(row[s.RelicCol.COUNTER])
        if cards is None or heal is None or not 0 <= counter < cards:
            raise ValueError("Unknown Book of Five Rings effect")
        row[s.RelicCol.COUNTER] = (counter + 1) % cards
        if row[s.RelicCol.COUNTER] == 0:
            seat[s.SeatCol.HP] = min(int(seat[s.SeatCol.MAX_HP]), int(seat[s.SeatCol.HP]) + heal)


def _removed_card(before, after):
    left = rows_with_vars(before, s.Table.CARDS)
    right = rows_with_vars(after, s.Table.CARDS)
    counts = {card_content_key(row, variables): int(row[s.CardCol.COUNT]) for row, variables in right
              if row[s.CardCol.ZONE] == s.Zone.DECK}
    removed = []
    for item in left:
        row, variables = item
        if row[s.CardCol.ZONE] != s.Zone.DECK:
            continue
        remaining = counts.pop(card_content_key(row, variables), 0)
        difference = int(row[s.CardCol.COUNT]) - remaining
        if difference < 0 or difference > 1:
            return None
        if difference:
            removed.append(item)
    return removed[0] if len(removed) == 1 and not counts else None


def purchase_gold(before_gold, after_gold, price, actual_price, adds_card, actual_adds_card):
    """Gold after a purchase, preserving the real purchase's non-price gain.

    Buying a card can trigger gold-granting relics (for example "whenever you add
    a card, gain 15 Gold").  The real aftermath already contains that gain; for an
    alternative card only the price differs.  A purchase that does not add a card
    keeps the plain before - price rule.
    """
    if adds_card and actual_adds_card:
        return after_gold + actual_price - price
    return before_gold - price


def _shop_frame(before, template, selected, removed, vocab, sold_option=None):
    seats = rows_with_vars(before, s.Table.SEATS)
    seat = seats[0][0]
    options = rows_with_vars(before, s.Table.OPTIONS)
    items = {table: rows_with_vars(before, table) for table in ITEM_COLUMNS}
    run = before.pub_run.copy()
    before_gold = int(seat[s.SeatCol.GOLD])
    after_gold = int(template.table(s.Table.SEATS)[0, s.SeatCol.GOLD])
    actual_option = before.table(s.Table.OPTIONS)[sold_option] if sold_option is not None else None
    actual_price = int(actual_option[s.OptionCol.PRICE]) if actual_option is not None else 0
    actual_section = (vocab.name("shop_section", int(actual_option[s.OptionCol.KEY_ID]))
                      if actual_option is not None else "")
    actual_adds_card = (actual_option is not None and actual_section != "CARD_REMOVAL" and
                        int(actual_option[s.OptionCol.REF_TABLE]) == s.Table.CARDS)
    sold_flags = 0
    if sold_option is not None:
        sold_flags = int(template.table(s.Table.OPTIONS)[sold_option][s.OptionCol.FLAGS])
    if selected is not None:
        selected_option = options[selected][0]
        price = int(selected_option[s.OptionCol.PRICE])
        section = vocab.name("shop_section", int(selected_option[s.OptionCol.KEY_ID]))
        adds_card = (section != "CARD_REMOVAL" and
                     int(selected_option[s.OptionCol.REF_TABLE]) == s.Table.CARDS)
        seat[s.SeatCol.GOLD] = purchase_gold(before_gold, after_gold, price, actual_price,
                                             adds_card, actual_adds_card)
        if section == "CARD_REMOVAL":
            items[s.Table.CARDS] = deck_change(items[s.Table.CARDS], removed, -1)
            run[0, s.PubRunCol.REMOVALS_USED] += 1
            run[0, s.PubRunCol.NEXT_REMOVAL_PRICE] = template.pub_run[0, s.PubRunCol.NEXT_REMOVAL_PRICE]
        else:
            table, index = map(int, selected_option[[s.OptionCol.REF_TABLE, s.OptionCol.REF_ROW]])
            item = items[table].pop(index)
            if table == s.Table.CARDS:
                items[table] = deck_change(items[table], item, 1)
                # Buying any card fires the same "a card was added" effects, so keep the
                # real aftermath's resources instead of re-deriving the game's counters.
                after_seat = template.table(s.Table.SEATS)[0]
                seat[s.SeatCol.HP] = after_seat[s.SeatCol.HP]
                seat[s.SeatCol.MAX_HP] = after_seat[s.SeatCol.MAX_HP]
                counters = {int(row[s.RelicCol.RELIC_ID]): int(row[s.RelicCol.COUNTER])
                            for row in template.table(s.Table.RELICS)}
                for row, _ in items[s.Table.RELICS]:
                    relic_id = int(row[s.RelicCol.RELIC_ID])
                    if relic_id in counters:
                        row[s.RelicCol.COUNTER] = counters[relic_id]
            elif table == s.Table.RELICS:
                row = item[0]
                row[s.RelicCol.ZONE] = s.ItemZone.OWNED
                row[s.RelicCol.POS] = sum(r[s.RelicCol.ZONE] == s.ItemZone.OWNED for r, _ in items[table])
                items[table].insert(int(row[s.RelicCol.POS]), item)
            else:
                occupied = {int(row[s.PotionCol.SLOT]) for row, _ in items[table] if row[s.PotionCol.ZONE] == s.ItemZone.OWNED}
                row = item[0]
                row[s.PotionCol.ZONE] = s.ItemZone.OWNED
                row[s.PotionCol.SLOT] = next(pos for pos in range(int(seat[s.SeatCol.POTION_SLOTS])) if pos not in occupied)
                row[s.PotionCol.FLAGS] = s.PotionFlag.DISCARDABLE
                items[table].append(item)
                items[table].sort(key=lambda item: (item[0][s.PotionCol.ZONE], item[0][s.PotionCol.SLOT]))
        selected_option[[s.OptionCol.FLAGS, s.OptionCol.PRICE, s.OptionCol.REF_TABLE, s.OptionCol.REF_ROW]] = \
            [sold_flags, -1, -1, -1]

    seat[s.SeatCol.DECK_COUNT] = sum(r[s.CardCol.COUNT] for r, _ in items[s.Table.CARDS] if r[s.CardCol.ZONE] == s.Zone.DECK)
    refs = {}
    for table, (zone, pos, offer, _, _) in ITEM_COLUMNS.items():
        refs.update({(table, int(row[pos])): i for i, (row, _) in enumerate(items[table]) if row[zone] == offer})
    potion_rows = items[s.Table.POTIONS]
    slots_full = sum(row[s.PotionCol.ZONE] == s.ItemZone.OWNED for row, _ in potion_rows) >= seat[s.SeatCol.POTION_SLOTS]
    actions = []
    for i, (row, _) in enumerate(potion_rows):
        if row[s.PotionCol.ZONE] == s.ItemZone.OWNED:
            for flag, verb in ((s.PotionFlag.USABLE, s.Verb.USE_POTION), (s.PotionFlag.DISCARDABLE, s.Verb.DISCARD_POTION)):
                if row[s.PotionCol.FLAGS] & flag:
                    actions.append((verb, s.Table.POTIONS, i))
    for i, (option, _) in enumerate(options):
        flags = int(option[s.OptionCol.FLAGS])
        if not flags & s.OptionFlag.STOCKED:
            continue
        table, price = int(option[s.OptionCol.REF_TABLE]), int(option[s.OptionCol.PRICE])
        option[s.OptionCol.FLAGS] = (flags & ~(s.OptionFlag.AFFORDABLE | s.OptionFlag.LOCKED)
                                    | (s.OptionFlag.AFFORDABLE if price <= seat[s.SeatCol.GOLD] else 0)
                                    | (s.OptionFlag.LOCKED if table == s.Table.POTIONS and slots_full else 0))
        if table in ITEM_COLUMNS:
            option[s.OptionCol.REF_ROW] = refs[(table, int(option[s.OptionCol.POS]))]
        if price <= seat[s.SeatCol.GOLD] and not option[s.OptionCol.FLAGS] & s.OptionFlag.LOCKED:
            actions.append((s.Verb.CHOOSE_OPTION, s.Table.OPTIONS, i))
    actions.append((s.Verb.PROCEED, -1, -1))
    action_rows = [(np.array([verb, 0, table, index, -1, 0, 0], dtype="<i4"), ()) for verb, table, index in sorted(actions)]
    tables = collect_tables(before, {**items, s.Table.SEATS: seats, s.Table.OPTIONS: options, s.Table.ACTIONS: action_rows})
    return pack(template, tables, trailers={s.PUB_V2_TABLES[0]: run, **card_extra(before, items[s.Table.CARDS])})


def shop_outcomes(before, after, chosen, vocab, catalog=None):
    if (not same_room(before, after) or before.kind != s.Kind.SHOP or after.kind != s.Kind.SHOP or
            before.gvals != after.gvals or before.gvals[s.G.SHOP_FLAGS] or before.rows[s.Table.REFS] or
            after.rows[s.Table.REFS] or not before.pub_rows[0] or
            any(before.pub_rows[i] or after.pub_rows[i] for i in (1, 2, 4, 5)) or after.sr_rows > 0 or
            any(row[s.CardCol.ZONE] not in (s.Zone.OFFER, s.Zone.DECK) or row[s.CardCol.LINK_ROW] != -1
                for row in before.table(s.Table.CARDS))):
        return {}
    removal = removal_purchase(before, chosen, vocab)
    if not removal and before.step_id + 1 != after.step_id:
        return {}
    owned = [int(row[s.RelicCol.RELIC_ID]) for row in before.table(s.Table.RELICS)
             if row[s.RelicCol.ZONE] == s.ItemZone.OWNED]
    effects = [card_add_effect(catalog, relic_id) for relic_id in owned] if catalog is not None else [None]
    # A card-dependent reaction makes an alternative card unsafe; a count-only reaction is
    # safe only when the real purchase was also a card, because then the real aftermath
    # already contains it.
    conditional = any(effect in (None, "conditional") for effect in effects)
    count_only = any(effect == "count" for effect in effects)
    actual_source = shop_source(before, chosen)
    actual_table = int(actual_source[1][s.OptionCol.REF_TABLE]) if actual_source is not None else None
    actual_adds_card = actual_table == s.Table.CARDS and not removal
    removed = _removed_card(before, after) if removal else None
    allowed = {}
    for index in range(before.n_actions):
        source = shop_source(before, index)
        if source is None:
            continue
        option_row, option = source
        table, ref = map(int, option[[s.OptionCol.REF_TABLE, s.OptionCol.REF_ROW]])
        if table == s.Table.CARDS:
            if conditional or (count_only and not actual_adds_card):
                continue
        elif table == s.Table.RELICS:
            relic = before.table(table)[ref]
            definition = catalog.entry("relic", int(relic[s.RelicCol.RELIC_ID])) if catalog is not None else None
            if not definition or definition.get("has_upon_pickup_effect"):
                continue
        elif table == s.Table.POTIONS:
            potion = before.table(table)[ref]
            definition = catalog.entry("potion", int(potion[s.PotionCol.POTION_ID])) if catalog is not None else None
            if not definition or definition.get("usage") not in {"CombatOnly", "Automatic"}:
                continue
        elif table not in ITEM_COLUMNS and not (index == chosen and removed is not None):
            continue
        allowed[index] = option_row
    if chosen not in allowed:
        return {}
    actual = allowed[chosen]
    if _shop_frame(before, after, actual, removed, vocab, actual) != bytes(after.payload):
        return {}
    result = {index: _shop_frame(before, after, row, removed, vocab, actual) for index, row in allowed.items()}
    result[-1] = _shop_frame(before, after, None, None, vocab)
    return {index: payload for index, payload in result.items() if verified(payload)}
