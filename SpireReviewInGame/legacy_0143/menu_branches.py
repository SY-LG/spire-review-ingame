"""Local estimates for card-target decisions and random relic rewards."""
import numpy as np
from collections import Counter
from spire import schema as s

from branch_frames import card_extra, collect_tables, deck_change, pack, rows_with_vars, same_room, verified
from event_branches import _finish, _item_ref, _page, event_actions
from shop_branches import KNOWN_OWNED, _shop_frame, removal_purchase, shop_source


def _rows(frame, table):
    return rows_with_vars(frame, table)


def _deck(frame):
    return [(row, variables) for row, variables in _rows(frame, s.Table.CARDS) if row[s.CardCol.ZONE] == s.Zone.DECK]


def _card_name(item, vocab, names):
    row = item[0]
    key = vocab.name("card", int(row[s.CardCol.CARD_ID]))
    return names.get("card", {}).get(key, key) + "+" * int(row[s.CardCol.UPGRADE_LEVEL])


def _keyword_bits(definition, vocab):
    return sum(1 << (vocab.id("enum:CardKeyword", keyword) - 3) for keyword in definition.get("keywords", ())
               if vocab.id("enum:CardKeyword", keyword) >= 3)


def _base_card(card_id, definition, vocab):
    row = np.zeros(s.N_COLS[s.Table.CARDS], dtype="<i4")
    row[[s.CardCol.ZONE, s.CardCol.CARD_ID, s.CardCol.COUNT]] = [s.Zone.DECK, card_id, 1]
    row[[s.CardCol.POS, s.CardCol.ENCHANT_AMOUNT, s.CardCol.VAR_OFF, s.CardCol.LINK_ROW, s.CardCol.AUX]] = -1
    row[s.CardCol.UPGRADE_LEVEL] = definition.get("level", 0)
    row[s.CardCol.ENERGY_COST] = 0 if definition.get("costs_x") else definition.get("energy_cost", -1)
    row[s.CardCol.STAR_COST] = 0 if definition.get("star_x") else definition.get("star_cost", -1)
    row[s.CardCol.KEYWORD_BITS] = _keyword_bits(definition, vocab)
    row[s.CardCol.COST_FLAGS] = (
        (s.CostFlag.COSTS_X if definition.get("costs_x") else 0)
        | (s.CostFlag.STAR_X if definition.get("star_x") else 0)
        | (s.CostFlag.STAR_VISIBLE if row[s.CardCol.STAR_COST] >= 0 else 0)
    )
    values = []
    for name in definition.get("printed_vars", ()):
        info = definition["vars"][name]
        base = info.get("base")
        if not isinstance(base, (int, float)) or int(base) != base:
            raise ValueError("Card uses an unsupported dynamic variable")
        values.append([s.Table.CARDS, 0, -1, vocab.id("var_name", name), int(base), int(base), int(base), 0])
    return row, np.asarray(sorted(values, key=lambda var: var[s.VarCol.VAR_ID]), dtype="<i4").reshape(-1, s.N_COLS[s.Table.VARS])


def _upgrade(item, catalog, vocab):
    row, variables = item
    card_id, level = map(int, row[[s.CardCol.CARD_ID, s.CardCol.UPGRADE_LEVEL]])
    old = catalog.entry("card", card_id, level)
    if not old or level >= old.get("max_upgrade_level", 0):
        return None
    enchant_id = int(row[s.CardCol.ENCHANT_ID])
    if (enchant_id and vocab.name("enchantment", enchant_id) not in {"SOWN", "CLONE"}) or row[s.CardCol.AFFLICTION_ID]:
        raise ValueError("Cannot infer an upgraded variant")
    new = catalog.entry("card", card_id, level + 1)
    if new.get("level") != level + 1:
        raise ValueError("Missing upgrade data")
    output, var_rows = _base_card(card_id, new, vocab)
    enchantment = [s.CardCol.ENCHANT_ID, s.CardCol.ENCHANT_AMOUNT, s.CardCol.ENCHANT_STATUS]
    output[enchantment] = row[enchantment]
    previous = {int(v[s.VarCol.VAR_ID]): v for v in variables}
    for var in var_rows:
        name = vocab.name("var_name", int(var[s.VarCol.VAR_ID]))
        prior = previous.get(int(var[s.VarCol.VAR_ID]))
        base = old.get("vars", {}).get(name, {}).get("base")
        if prior is None or base is None:
            continue
        for col in (s.VarCol.BASE, s.VarCol.SHOWN, s.VarCol.ENCHANTED):
            var[col] += int(prior[col]) - int(base)
    return output, var_rows


def _options(frame):
    for index, action in enumerate(frame.table(s.Table.ACTIONS)):
        if action[s.ActionCol.VERB] == s.Verb.CHOOSE_OPTION and action[s.ActionCol.SRC_TABLE] == s.Table.OPTIONS:
            yield index, int(action[s.ActionCol.SRC_ROW])


def _variable(frame, option, name, vocab):
    _, rows = _rows(frame, s.Table.OPTIONS)[option]
    return next((int(row[s.VarCol.SHOWN]) for row in rows if vocab.name("var_name", int(row[s.VarCol.VAR_ID])) == name), 0)


def _score(backend, payload, key, serial, expected):
    return backend.evaluate(backend.decode(payload), payload, key, serial, -1, True, expected)


def _ai_pick(backend, payload, key, serial, expected):
    result = _score(backend, payload, key, serial, expected)
    frame = backend.decode(payload)
    actions = frame.table(s.Table.ACTIONS)
    options = sorted(result.get("actions", []), key=lambda item: item.get("prob", 0), reverse=True)
    for item in options:
        index = item.get("row", -1)
        if isinstance(index, int) and 0 <= index < len(actions) and not item.get("banned"):
            action = actions[index]
            if action[s.ActionCol.VERB] == s.Verb.SELECT_CARD:
                return int(action[s.ActionCol.SRC_ROW])
    return None


def _act_row(verb, src=-1):
    return np.array([verb, 0, s.Table.CARDS if src >= 0 else -1, src, -1, 0, 0], dtype="<i4"), ()


def _upgrade_menu(before, catalog, vocab, enchantment=None, acquired_relic=None):
    deck = _deck(before)
    cards, previews, targets, actions = deck.copy(), [], {}, []
    for index, item in enumerate(deck):
        if enchantment:
            current = item[0]
            definition = catalog.entry("card", int(current[s.CardCol.CARD_ID]), int(current[s.CardCol.UPGRADE_LEVEL]))
            if (not definition or definition.get("type") not in {"Attack", "Skill", "Power"} or
                    "Unplayable" in definition.get("keywords", []) or current[s.CardCol.ENCHANT_ID] or
                    current[s.CardCol.AFFLICTION_ID]):
                continue
            upgraded = (current.copy(), item[1])
            upgraded[0][[s.CardCol.ENCHANT_ID, s.CardCol.ENCHANT_AMOUNT, s.CardCol.ENCHANT_STATUS]] = [
                vocab.id("enchantment", enchantment), 1, vocab.id("enum:EnchantmentStatus", "Normal"),
            ]
        else:
            upgraded = _upgrade(item, catalog, vocab)
        if upgraded is None:
            continue
        src, variables = item
        row = src.copy()
        target_index = len(cards)
        row[[s.CardCol.ZONE, s.CardCol.LINK_ROW, s.CardCol.AUX]] = [s.Zone.CHOICE, index, 9 if enchantment else 8]
        cards.append((row, variables))
        display = upgraded[0].copy()
        display[[s.CardCol.ZONE, s.CardCol.LINK_ROW]] = [s.Zone.PREVIEW, target_index]
        preview_vars = upgraded[1].copy()
        old_vars = {int(v[s.VarCol.VAR_ID]): int(v[s.VarCol.BASE]) for v in variables}
        for var in preview_vars:
            if int(var[s.VarCol.BASE]) != old_vars.get(int(var[s.VarCol.VAR_ID])):
                var[s.VarCol.FLAGS] |= s.VarFlag.JUST_UPGRADED
        previews.append((display, preview_vars))
        targets[target_index] = (item, upgraded)
        actions.append(_act_row(s.Verb.SELECT_CARD, target_index))
    if not actions:
        return None, {}
    for row, _ in _rows(before, s.Table.ACTIONS):
        if row[s.ActionCol.VERB] in (s.Verb.USE_POTION, s.Verb.DISCARD_POTION):
            actions.append((row, ()))
    if before.kind == s.Kind.REST:
        actions.append(_act_row(s.Verb.CANCEL))
    actions.sort(key=lambda item: tuple(item[0]))
    relics = [(row, variables) for row, variables in _rows(before, s.Table.RELICS) if row[s.RelicCol.ZONE] == s.ItemZone.OWNED]
    if acquired_relic is not None:
        row, variables = acquired_relic
        row = row.copy()
        row[[s.RelicCol.ZONE, s.RelicCol.POS]] = [s.ItemZone.OWNED, len(relics)]
        relics.append((row, variables))
    tables = collect_tables(before, {s.Table.CARDS: cards + previews, s.Table.ACTIONS: actions,
                                     s.Table.RELICS: relics, s.Table.OPTIONS: [], s.Table.REFS: []})
    flags = s.SelFlag.UPGRADE_PREVIEW
    if before.kind == s.Kind.REST:
        flags |= s.SelFlag.CANCELABLE | s.SelFlag.MANUAL_CONFIRM
    parent = []
    if before.kind == s.Kind.REST:
        parent = [[s.Kind.REST, s.PubParentMenuItemKind.REST_OPTION, s.PubParentMenuVocabCat.REST_OPTION,
                   before.table(s.Table.OPTIONS)[option, s.OptionCol.KEY_ID], -1, -1, 12, option]
                  for _, option in _options(before)]
    globals_ = {s.G.KIND: s.Kind.CARD_SELECT, s.G.KIND_SUB: 9 if enchantment else 7,
                s.G.PROMPT_KEY: vocab.id("prompt_key", "card_selection/TO_ENCHANT" if enchantment else "card_selection/TO_UPGRADE"),
                s.G.SEL_MIN: 1, s.G.SEL_MAX: 1, s.G.SEL_FLAGS: flags, s.G.REST_FLAGS: 0,
                s.G.EVENT_FLAGS: 0, s.G.EVENT_ID: 0, s.G.EVENT_PAGE_KEY: 0}
    if enchantment:
        globals_.update({s.G.SEL_ENCHANT_ID: vocab.id("enchantment", enchantment), s.G.SEL_ENCHANT_AMOUNT: 1})
    payload = pack(before, tables, globals_,
                   {s.PUB_V2_TABLES[5]: np.asarray(parent, dtype="<i4").reshape(-1, s.PUB_PARENT_MENU_N_COLS)},
                   flags=(int(before.flags) | int(s.FrameFlag.UPGRADE_PREVIEW)))
    return (payload, targets) if verified(payload) else (None, {})


def _recorded_target(frame, index):
    cards = _rows(frame, s.Table.CARDS)
    item = cards[index]
    row = item[0]
    link = int(row[s.CardCol.LINK_ROW])
    if link < 0 or cards[link][0][s.CardCol.ZONE] != s.Zone.DECK:
        return None, None
    updated = next(((r, v) for r, v in cards if r[s.CardCol.ZONE] == s.Zone.PREVIEW and r[s.CardCol.LINK_ROW] == index), None)
    if updated is not None:
        updated[0][s.CardCol.LINK_ROW] = -1
        updated[0][s.CardCol.COST_FLAGS] &= ~(s.CostFlag.COST_JUST_UPGRADED | s.CostFlag.STAR_JUST_UPGRADED)
        vars_ = updated[1].copy()
        vars_[:, s.VarCol.FLAGS] &= ~s.VarFlag.JUST_UPGRADED
        updated = (updated[0], vars_)
    return cards[link], updated


def _rest_frame(before, after, heal=0, replace=None):
    seats = _rows(before, s.Table.SEATS)
    seat = seats[0][0]
    seat[s.SeatCol.HP] = min(int(seat[s.SeatCol.MAX_HP]), int(seat[s.SeatCol.HP]) + heal)
    deck = _deck(before)
    if replace:
        deck = deck_change(deck_change(deck, replace[0], -1), replace[1], 1)
    tables = collect_tables(before, {s.Table.SEATS: seats, s.Table.CARDS: deck, s.Table.OPTIONS: [],
                                     s.Table.REFS: [], s.Table.ACTIONS: _rows(after, s.Table.ACTIONS)})
    return pack(after, tables, trailers=card_extra(before, deck))


def _actual_upgrade(before, after, vocab, names):
    prior = Counter((int(row[s.CardCol.CARD_ID]), int(row[s.CardCol.UPGRADE_LEVEL]), int(row[s.CardCol.ENCHANT_ID]))
                    for row, _ in _deck(before) for _ in range(int(row[s.CardCol.COUNT])))
    current = Counter((int(row[s.CardCol.CARD_ID]), int(row[s.CardCol.UPGRADE_LEVEL]), int(row[s.CardCol.ENCHANT_ID]))
                      for row, _ in _deck(after) for _ in range(int(row[s.CardCol.COUNT])))
    removed, added = prior - current, current - prior
    for card_id, level, enchant in removed:
        if added[card_id, level + 1, enchant] > 0:
            title = vocab.name("card", card_id)
            return "升级「" + names.get("card", {}).get(title, title) + "+" * level + "」"
    return None


def _upgrade_target(backend, before, menus, key, serial, expected, catalog, vocab, enchantment=None, acquired_relic=None):
    match = next((frame for frame in menus if frame.kind == s.Kind.CARD_SELECT
                  and frame.gvals[s.G.KIND_SUB] == (9 if enchantment else 7)), None)
    try:
        if match is not None:
            index = _ai_pick(backend, match.payload, key, serial, expected)
            return _recorded_target(match, index) if index is not None else (None, None)
        payload, options = _upgrade_menu(before, catalog, vocab, enchantment, acquired_relic)
        index = _ai_pick(backend, payload, key, serial, expected) if payload else None
        return options.get(index, (None, None))
    except (ValueError, KeyError, IndexError):
        pass
    return None, None


def additional_scores(backend, before, after, picked, observed, menus, key, serial, expected, choices):
    import review

    if not same_room(before, after):
        return
    catalog = backend.engine.model.catalog
    if catalog is None:
        return
    vocab = backend.vocab()
    model = observed["model"]
    names = review.game_choice_titles(backend.mod.parent.parent)

    def add(label, payload, played=False):
        frame = backend.decode(payload)
        result = backend.evaluate(frame, payload, key, serial, -1, True, expected)
        score = result.get("pwin")
        if score is not None and result.get("model") == model:
            item = dict(label=label, win=score, played=played)
            outcome = review.choice_outcome(observed, frame, s, vocab, names)
            if outcome is not None:
                item["outcomes"] = [outcome]
            choices.append(item)

    if before.kind == s.Kind.REST and after.kind == s.Kind.REST:
        if after.gvals[s.G.REST_FLAGS] != s.RestFlag.CHOSEN:
            return
        if any(vocab.name("relic", int(row[s.RelicCol.RELIC_ID])) not in KNOWN_OWNED
               for row in before.table(s.Table.RELICS) if row[s.RelicCol.ZONE] == s.ItemZone.OWNED):
            return
        options = {vocab.name("rest_option", int(before.table(s.Table.OPTIONS)[option, s.OptionCol.KEY_ID])): (index, option)
                   for index, option in _options(before)}
        if "HEAL" in options:
            index, option = options["HEAL"]
            amount = _variable(before, option, "Heal", vocab)
            payload = _rest_frame(before, after, heal=amount)
            if amount > 0 and (picked != index or payload == bytes(after.payload)):
                add("睡觉", payload, picked == index)
                yield
        if "SMITH" in options:
            old, new = _upgrade_target(backend, before, menus, key, serial, expected, catalog, vocab)
            yield
            if old is not None and new is not None:
                payload = _rest_frame(before, after, replace=(old, new))
                played = picked == options["SMITH"][0] and bytes(after.payload) == payload
                add("升级「" + _card_name(old, vocab, names) + "」", payload, played)
                yield
        if not any(option["played"] for option in choices):
            title = _actual_upgrade(before, after, vocab, names) or observed["chosen"]
            add(title, after.payload, True)
            yield
    elif before.kind == s.Kind.SHOP and after.kind == s.Kind.SHOP and removal_purchase(before, picked, vocab):
        menu = next((frame for frame in menus if frame.kind == s.Kind.CARD_SELECT), None)
        if menu is None or not any(option["played"] for option in choices):
            return
        index = _ai_pick(backend, menu.payload, key, serial, expected)
        yield
        old, _ = _recorded_target(menu, index) if index is not None else (None, None)
        if old is not None:
            option, _ = shop_source(before, picked)
            payload = _shop_frame(before, after, option, old, vocab)
            label = "移除「" + _card_name(old, vocab, names) + "」"
            if bytes(after.payload) == payload:
                next(choice for choice in choices if choice["played"])["label"] = label
            elif verified(payload):
                add(label, payload)
                yield
    elif before.kind == s.Kind.EVENT and after.kind == s.Kind.EVENT:
        yield from _event_scores(backend, before, after, picked, observed, menus, key, serial, expected,
                                 choices, catalog, vocab, names, add)


def _event_scores(backend, before, after, picked, observed, menus, key, serial, expected, choices, catalog, vocab, names, add):
    from review_nodes import clean_choice

    event_id = before.gvals[s.G.EVENT_ID]
    if event_id != after.gvals[s.G.EVENT_ID] or not after.gvals[s.G.EVENT_FLAGS] & s.EventFlag.FINISHED:
        return
    if any(vocab.name("relic", int(row[s.RelicCol.RELIC_ID])) not in KNOWN_OWNED
           for row in before.table(s.Table.RELICS) if row[s.RelicCol.ZONE] == s.ItemZone.OWNED):
        return
    event = vocab.name("event", event_id)
    find = event_actions(before, vocab)
    model = observed["model"]
    if picked not in find:
        return
    if event in ("AROMA_OF_CHAOS", "SAPPHIRE_SEED"):
        suffix = "MAINTAIN_CONTROL" if event == "AROMA_OF_CHAOS" else "EAT"
        would_upgrade = next(((index, option) for index, (option, name) in find.items() if name.endswith("." + suffix)), None)
        if would_upgrade is not None:
            herb_heal = _variable(before, would_upgrade[1], "Heal", vocab) if suffix == "EAT" else 0
            old, new = _upgrade_target(backend, before, menus if picked == would_upgrade[0] else (),
                                       key, serial, expected, catalog, vocab)
            yield
            if old is not None and new is not None:
                payload = _finish(before, after, _page(event, suffix), vocab, replacements=((old, new),), heal=herb_heal)
                played = picked == would_upgrade[0] and payload == bytes(after.payload)
                title = names.get("event", {}).get(find[would_upgrade[0]][1], clean_choice(observed["chosen"]))
                if verified(payload):
                    add(f"{title} · 升级「{_card_name(old, vocab, names)}」", payload, played)
                    yield
        if event == "SAPPHIRE_SEED":
            planting = next((index for index, (_, option_key) in find.items() if option_key.endswith(".PLANT")), None)
            if planting is None:
                return
            old, new = _upgrade_target(backend, before, menus if planting == picked else (), key, serial,
                                       expected, catalog, vocab, enchantment="SOWN")
            yield
            if old is not None and new is not None:
                payload = _finish(before, after, _page(event, "PLANT"), vocab, replacements=((old, new),))
                if verified(payload):
                    add(f"种植培育 · 附魔「{_card_name(old, vocab, names)}」", payload,
                        planting == picked and payload == bytes(after.payload))
                    yield
    elif event in {"NEOW", "PAEL"}:
        for index, (option, _) in find.items():
            relic = _item_ref(before, option, s.Table.RELICS)
            if relic is None:
                continue
            relic_key = vocab.name("relic", int(relic[0][s.RelicCol.RELIC_ID]))
            relic_title = names.get("relic", {}).get(relic_key, relic_key)
            if relic_key in {"POMANDER", "PAELS_GROWTH"}:
                enchantment = "CLONE" if relic_key == "PAELS_GROWTH" else None
                old, new = _upgrade_target(backend, before, menus if index == picked else (),
                                           key, serial, expected, catalog, vocab, enchantment, relic)
                yield
                if old is not None and new is not None:
                    if enchantment:
                        new[0][s.CardCol.ENCHANT_AMOUNT] = 4
                    action = "附魔" if enchantment else "升级"
                    payload = _finish(before, after, _page(event, "DONE"), vocab, relic=relic, replacements=((old, new),))
                    if verified(payload):
                        add(f"{relic_title} · {action}「{_card_name(old, vocab, names)}」", payload,
                            index == picked and payload == bytes(after.payload))
                        yield
            elif relic_key == "ARCANE_SCROLL":
                yield from _arcane_scores(backend, before, after, relic, relic_title, key, serial, expected,
                                          catalog, vocab, model, choices)
    elif event == "VAKUU" and menus and any(option["played"] for option in choices):
        option, _ = find[picked]
        relic = _item_ref(before, option, s.Table.RELICS)
        card = _item_ref(before, option, s.Table.CARDS)
        if relic and card and vocab.name("relic", int(relic[0][s.RelicCol.RELIC_ID])) == "PRESERVED_FOG":
            menu = next((frame for frame in menus if frame.gvals[s.G.KIND_SUB] == 10), None)
            if menu is not None:
                removed = yield from _multi_remove(backend, menu, key, serial, expected)
                if removed:
                    payload = _finish(before, after, _page(event, "DONE"), vocab, relic=relic,
                                      cards_to_remove=removed, cards_to_add=(card,))
                    titles = Counter(_card_name(item, vocab, names) for item in removed)
                    detail = "、".join(f"「{title}」" + (f" ×{amount}" if amount > 1 else "")
                                     for title, amount in titles.items())
                    label = "腌制活雾 · 移除" + detail
                    if payload == bytes(after.payload):
                        next(option for option in choices if option["played"])["label"] = label
                    elif verified(payload):
                        add(label, payload)
                        yield
    if choices and not any(option["played"] for option in choices):
        add(clean_choice(observed["chosen"]), after.payload, True)
        yield


def _arcane_scores(backend, before, after, relic, title, key, serial, expected, catalog, vocab, model, choices):
    character_id = int(before.table(s.Table.SEATS)[0, s.SeatCol.CHARACTER_ID])
    character = vocab.name("character", character_id)
    pool = [(card_id, entries[0]) for card_id, entries in catalog.entries.get("card", {}).items()
            if entries and entries[0].get("rarity") == "Rare" and
            entries[0].get("pool") == character + "_CARD_POOL" and
            entries[0].get("multiplayer_constraint") != "MultiplayerOnly"]
    values = []
    for card_id, definition in pool:
        row = _base_card(card_id, definition, vocab)
        # Give each hypothetical pickup its own relic row. The event encoder mutates this copy.
        item = (relic[0].copy(), relic[1])
        payload = _finish(before, after, _page("NEOW", "DONE"), vocab, relic=item, card=row)
        if not verified(payload):
            return
        result = _score(backend, payload, key, serial, expected)
        if result.get("pwin") is None or result.get("model") != model:
            return
        values.append(result["pwin"])
        yield
    if values:
        choices.append(dict(label=f"{title}（按全解锁稀有牌池，{len(values)} 张）",
                            win=sum(values) / len(values), played=False, low=min(values), high=max(values)))


def _multi_remove(backend, menu, key, serial, expected):
    cards = _rows(menu, s.Table.CARDS)
    actions = _rows(menu, s.Table.ACTIONS)
    amount = int(menu.gvals[s.G.SEL_MIN])
    if not 1 <= amount <= 5 or menu.gvals[s.G.SEL_COUNT]:
        return []
    removed = []
    for count in range(amount):
        available = [(row, vars_) for row, vars_ in actions
                     if row[s.ActionCol.VERB] != s.Verb.SELECT_CARD or
                     cards[row[s.ActionCol.SRC_ROW]][0][s.CardCol.SEL_COUNT] < cards[row[s.ActionCol.SRC_ROW]][0][s.CardCol.COUNT]]
        tables = collect_tables(menu, {s.Table.CARDS: cards, s.Table.ACTIONS: available})
        payload = pack(menu, tables, {s.G.SEL_COUNT: count})
        if not verified(payload):
            return []
        target = _ai_pick(backend, payload, key, serial, expected)
        yield
        if target is None:
            return []
        old, _ = _recorded_target(menu, target)
        if old is None:
            return []
        removed.append(old)
        cards[target][0][s.CardCol.SEL_COUNT] += 1
    return removed
