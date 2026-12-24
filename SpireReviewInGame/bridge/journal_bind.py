"""Bind a committed game operation to one legal action in a verified OBS.

The caller owns lineage, transaction boundaries and raw recording hashes.
Neither a suggested action nor a recording timestamp is evidence of a choice.
"""
from collections import Counter
import re

from reward_actions import certified_frame, reward_kind, special_upgrade


_INVALID = (AttributeError, LookupError, TypeError, ValueError, OverflowError)


def _number(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid journal integer")
    return value


def _model(vocab, category, key):
    if not isinstance(key, str) or not key.strip() or key in ("<PAD>", "<UNK>"):
        raise ValueError("Missing model id")
    # Match the official encoder, including its reserved id for unknown models.
    return vocab.id(category, key)


def _card(card, vocab):
    return _model(vocab, "card", card["id"]), _number(card["upgrade"])


def _observed(row, s):
    return int(row[s.CardCol.CARD_ID]), int(row[s.CardCol.UPGRADE_LEVEL])


def _cards(rows, s, zone, group=None):
    counts = Counter()
    for r in rows:
        if r[s.CardCol.ZONE] != zone or (group is not None and r[s.CardCol.AUX] != group):
            continue
        if r[s.CardCol.SEAT] != 0 or r[s.CardCol.COUNT] <= 0:
            raise ValueError("Invalid card row")
        counts[_observed(r, s)] += int(r[s.CardCol.COUNT])
    return counts


def _valid_digest(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-fA-F0-9]{64}", value))


def certify_frame(evidence, frame, backend, vocab):
    """Only for a raw OBS whose SHA was checked against its own capture event."""
    if getattr(frame, "relic_digest", None) is not None:
        return frame
    try:
        relics = evidence["relics"]
        if not _valid_digest(relics["digest"]) or not isinstance(relics["ids"], list):
            return frame
        ids = [vocab.name("relic", _model(vocab, "relic", key)) for key in relics["ids"]]
        return certified_frame(frame, dict(relics, ids=ids), backend, vocab)
    except _INVALID:
        return frame


def _place(data, frame, s):
    return (frame.gvals[s.G.N_SEATS] == 1 and not frame.gvals[s.G.IN_COMBAT]
            and _number(data["act"]) == frame.gvals[s.G.ACT_INDEX]
            and _number(data["floor"], 1) == frame.gvals[s.G.TOTAL_FLOOR])


def verify_state(evidence, frame, schema, vocab):
    """Verify the recorded public state plus independent relic save-state identity."""
    return _verify_state(evidence, evidence, frame, schema, vocab)


def verify_selection_state(event, frame, schema, vocab):
    """Called for each menu after the complete selection path has been verified."""
    before, after = event["before"], event["after"]
    if verify_state(before, frame, schema, vocab):
        return True
    award = event["data"].get("relicId")
    if award:
        return (after["relics"]["ids"] == [*before["relics"]["ids"], award]
                and _verify_state(before, after, frame, schema, vocab))
    return _verify_transform_gains(event, frame, schema, vocab)


def _verify_transform_gains(event, frame, s, vocab):
    """An event may append cards before opening a deck transformation.

    The receipt lists the target positions before removal. The result must
    preserve the other cards in order, then the gains visible in every menu,
    then exactly one replacement per target. Never infer a target from a gain.
    """
    try:
        if (event.get("kind") != "EVENT" or event.get("verb") != "CHOOSE_OPTION"
                or frame.kind != s.Kind.CARD_SELECT
                or frame.gvals[s.G.KIND_SUB] != s.CardSelectSub.DECK_TRANSFORM):
            return False
        before, after = event["before"], event["after"]
        deck, result, targets = before["deck"], after["deck"], event["data"]["cards"]
        if (not isinstance(targets, list) or not targets or not isinstance(deck, list)
                or not isinstance(result, list) or len(result) <= len(deck)):
            return False
        removed = set()
        for card in targets:
            pos = _number(card["deckIndex"])
            if (pos >= len(deck) or pos in removed or deck[pos]["id"] != card["id"]
                    or _number(deck[pos]["upgrade"]) != _number(card["upgrade"])):
                return False
            removed.add(pos)
        kept = [card for i, card in enumerate(deck) if i not in removed]
        if result[:len(kept)] != kept:
            return False
        gained = result[len(kept):-len(targets)]
        return verify_state(dict(before, deck=deck + gained), frame, s, vocab)
    except _INVALID:
        return False


def _potions_match(potions, frame, seat, s, vocab):
    if not isinstance(potions, list):
        return False
    slots = {_number(p["slot"]): _model(vocab, "potion", p["id"]) for p in potions}
    if len(slots) != len(potions):
        return False
    for p in frame.table(s.Table.POTIONS):
        if p[s.PotionCol.ZONE] == s.ItemZone.OWNED:
            slot = int(p[s.PotionCol.SLOT])
            if (p[s.PotionCol.SEAT] != 0 or not 0 <= slot < seat[s.SeatCol.POTION_SLOTS]
                    or slots.pop(slot, None) != p[s.PotionCol.POTION_ID]):
                return False
    return not slots


def _verify_state(evidence, relic_state, frame, schema, vocab):
    s = schema
    try:
        seats = frame.table(s.Table.SEATS)
        if not _place(evidence, frame, s) or len(seats) != 1 or seats[0][s.SeatCol.SEAT] != 0:
            return False
        seat = seats[0]
        for key, col in (("hp", s.SeatCol.HP), ("maxHp", s.SeatCol.MAX_HP), ("gold", s.SeatCol.GOLD)):
            if _number(evidence[key]) != seat[col]:
                return False
        deck = evidence["deck"]
        if not isinstance(deck, list) or len(deck) != seat[s.SeatCol.DECK_COUNT]:
            return False
        if Counter(_card(c, vocab) for c in deck) != _cards(frame.table(s.Table.CARDS), s, s.Zone.DECK):
            return False
        if not _potions_match(evidence["potions"], frame, seat, s, vocab):
            return False
        relics = relic_state["relics"]
        digest, ids, counters = relics["digest"], relics["ids"], relics["counters"]
        if (not _valid_digest(digest) or digest.upper() != frame.relic_digest.upper()
                or not isinstance(ids, list) or not isinstance(counters, list) or len(ids) != len(counters)):
            return False
        statuses = relic_state.get("relicStatuses")
        if statuses is not None and (not isinstance(statuses, list) or len(statuses) != len(ids)):
            return False
        remaining = set(range(len(ids)))
        for r in frame.table(s.Table.RELICS):
            if r[s.RelicCol.ZONE] == s.ItemZone.OWNED:
                pos = int(r[s.RelicCol.POS])
                if (r[s.RelicCol.SEAT] != 0 or pos not in remaining
                        or _model(vocab, "relic", ids[pos]) != r[s.RelicCol.RELIC_ID]
                        or type(counters[pos]) is not int or counters[pos] != r[s.RelicCol.COUNTER]
                        or statuses is not None and _model(vocab, "enum:RelicStatus", statuses[pos]) != r[s.RelicCol.STATUS]):
                    return False
                remaining.remove(pos)
        return not remaining
    except _INVALID:
        return False


def verify_start_effects(committed, opening, frame, s, vocab):
    """Check only the transition from an already verified event state to combat_begin.

    The combat OBS has draw piles rather than the permanent deck. More triggers
    can run between combat_begin and the first input, so a full native replay
    must independently prove the entire first OBS.
    """
    try:
        relics = opening["relics"]
        counters, statuses = relics["counters"], opening["relicStatuses"]
        potions = opening["potions"]
        if (opening != dict(committed, potions=potions, relicStatuses=statuses,
                            relics=dict(committed["relics"], counters=counters))
                or not _potions_match(potions, frame, frame.table(s.Table.SEATS)[0], s, vocab)
                or any(p not in potions for p in committed["potions"])):
            return False
        ids = relics["ids"]
        previous = committed["relics"]["counters"]
        prior_statuses = committed["relicStatuses"]
        if any(not isinstance(values, list) or len(values) != len(ids)
               for values in (counters, statuses, previous, prior_statuses)):
            return False
        remaining = set(range(len(ids)))
        c = s.RelicCol
        for row in frame.table(s.Table.RELICS):
            if row[c.ZONE] != s.ItemZone.OWNED:
                continue
            i = int(row[c.POS])
            if (i not in remaining or row[c.SEAT] != 0 or row[c.RELIC_ID] != _model(vocab, "relic", ids[i])
                    or type(counters[i]) is not int
                    or (counters[i] != previous[i] and counters[i] != row[c.COUNTER])
                    or (statuses[i] != prior_statuses[i]
                        and _model(vocab, "enum:RelicStatus", statuses[i]) != row[c.STATUS])):
                return False
            remaining.remove(i)
        return not remaining
    except _INVALID:
        return False


def _row(frame, tab, index, expected):
    if tab != expected or not 0 <= index < len(frame.table(expected)):
        raise ValueError("Invalid action source")
    return frame.table(expected)[index]


def _offer(frame, o, category, key, s, vocab):
    table, columns, col, zone = {
        "card": (s.Table.CARDS, s.CardCol, s.CardCol.CARD_ID, s.Zone.OFFER),
        "potion": (s.Table.POTIONS, s.PotionCol, s.PotionCol.POTION_ID, s.ItemZone.OFFER),
        "relic": (s.Table.RELICS, s.RelicCol, s.RelicCol.RELIC_ID, s.ItemZone.OFFER),
    }[category]
    r = _row(frame, o[s.OptionCol.REF_TABLE], o[s.OptionCol.REF_ROW], table)
    return (r[columns.ZONE] == zone and r[columns.SEAT] == 0
            and r[col] == _model(vocab, category, key))


def _event_key(key, has_relic, vocab):
    # VocabExport.EventOptionName canonicalizes numbered dialogue and relic buttons.
    token = _model(vocab, "event_option_key", key)
    if token != 1:
        return token
    match = re.fullmatch(r"(\w+\.dialogue)\.\d+", key)
    if match and (group := vocab.id("event_option_key", match[1])) != 1:
        return group
    return vocab.id("event_option_key", "RELIC_OPTION") if has_relic else token


def referenced_relic(frame, index, s, vocab):
    """A structural event button can carry its offered model only in REFS."""
    o = _row(frame, s.Table.OPTIONS, index, s.Table.OPTIONS)
    c, ref, relic = s.OptionCol, s.RefCol, s.RelicCol
    if (o[c.KIND] != s.OptionKind.EVENT_OPTION or o[c.SEAT] != 0
            or vocab.name("event_option_key", int(o[c.KEY_ID])) != "RELIC_OPTION"
            or o[c.REF_TABLE] != -1 or o[c.REF_ROW] != -1):
        return None
    refs = frame.table(s.Table.REFS)
    start, count = int(o[c.REF_OFF]), int(o[c.REF_CNT])
    if start < 0 or count < 1 or start + count > len(refs):
        return None
    found = None
    for r in refs[start:start + count]:
        if r[ref.OWNER_TABLE] != s.Table.OPTIONS or r[ref.OWNER_ROW] != index:
            return None
        if r[ref.CATEGORY] != s.RefCategory.RELIC and r[ref.ENT_TABLE] != s.Table.RELICS:
            continue
        row = int(r[ref.ENT_ROW])
        if (found or r[ref.CATEGORY] != s.RefCategory.RELIC or r[ref.ENT_TABLE] != s.Table.RELICS
                or not 0 <= row < len(frame.table(s.Table.RELICS))):
            return None
        item = frame.table(s.Table.RELICS)[row]
        token = int(item[relic.RELIC_ID])
        if (token <= 1 or token != r[ref.VOCAB_ID] or item[relic.SEAT] != 0
                or item[relic.ZONE] != s.ItemZone.OFFER or item[relic.POS] != o[c.POS]):
            return None
        found = vocab.name("relic", token)
    return found


def _option(frame, table, index, event, s, vocab):
    kind, data = event["kind"], event["data"]
    o = _row(frame, table, index, s.Table.OPTIONS)
    c = s.OptionCol
    expected = {"REWARD": s.OptionKind.REWARD_ITEM, "CARDREWARD": s.OptionKind.CARD_REWARD_ALT,
                "SHOP": s.OptionKind.SHOP_ENTRY, "REST": s.OptionKind.REST_OPTION,
                "EVENT": s.OptionKind.EVENT_OPTION, "TREASURE": s.OptionKind.TREASURE_RELIC,
                "BUNDLE": s.OptionKind.BUNDLE}
    if o[c.KIND] != expected[kind] or o[c.SEAT] != 0 or o[c.FLAGS] & s.OptionFlag.LOCKED:
        return False
    pos, token = int(o[c.POS]), int(o[c.KEY_ID])
    if kind == "CARDREWARD":
        alt = data.get("alternative") or ("SKIP" if data.get("skipped") is True else None)
        return alt in ("REROLL", "SKIP", "SACRIFICE") and vocab.name("card_reward_alt", token) == alt
    if kind == "REWARD":
        if _number(data.get("pos", -1), -1) not in (-1, pos):
            return False
        reward = reward_kind(vocab.name("enum:RewardType", token).lower())
        if reward_kind(data["type"]) != reward:
            return False
        if reward == "gold":
            return o[c.AMOUNT] == _number(data["amount"])
        if reward == "specialcard":
            if not _offer(frame, o, "card", data["id"], s, vocab):
                return False
            if data.get("cards", []) == []:  # older journal recorded only the ID
                return True
            card = frame.table(s.Table.CARDS)[o[c.REF_ROW]]
            return special_upgrade(data) == card[s.CardCol.UPGRADE_LEVEL]
        if reward in ("relic", "potion"):
            return _offer(frame, o, reward, data["id"], s, vocab)
        return reward in ("card", "removecard", "upgradecard")
    if _number(data["pos"]) != pos:
        return False
    if kind == "REST":
        return token == _model(vocab, "rest_option", data["id"])
    if kind == "EVENT":
        if frame.gvals[s.G.EVENT_ID] != _model(vocab, "event", data["eventId"]):
            return False
        relic = data.get("relicId")
        if relic:
            return (token == _event_key(data["id"], True, vocab)
                    and _offer(frame, o, "relic", relic, s, vocab))
        if vocab.name("event_option_key", token) == "RELIC_OPTION":
            offered = referenced_relic(frame, index, s, vocab)
            return (bool(offered) and data.get("historyKey") == offered + ".title"
                    and event["after"]["relics"]["ids"] == [*event["before"]["relics"]["ids"], offered])
        return token == _event_key(data["id"], False, vocab)
    if kind == "TREASURE":
        return _offer(frame, o, "relic", data["id"], s, vocab)
    if kind == "BUNDLE":
        cards = data["cards"]
        return (isinstance(cards, list) and bool(cards) and o[c.GROUP] == pos
                and Counter(_card(card, vocab) for card in cards)
                == _cards(frame.table(s.Table.CARDS), s, s.Zone.OFFER, pos))
    if kind == "SHOP":
        flags = s.OptionFlag.STOCKED | s.OptionFlag.AFFORDABLE
        if o[c.FLAGS] & flags != flags or o[c.PRICE] != _number(data["price"]):
            return False
        section = vocab.name("shop_section", token)
        if section == "CARD_REMOVAL":
            return data["id"] == section and o[c.REF_TABLE] == o[c.REF_ROW] == -1
        cat = {"CHARACTER_CARD": "card", "COLORLESS_CARD": "card", "RELIC": "relic", "POTION": "potion"}
        return section in cat and _offer(frame, o, cat[section], data["id"], s, vocab)
    return False


def _matches(row, frame, event, s, vocab):
    kind, verb, data = event["kind"], event["verb"], event["data"]
    a = s.ActionCol
    if row[a.SEAT] != 0:
        return False
    tab, index = int(row[a.SRC_TABLE]), int(row[a.SRC_ROW])
    action = s.Verb(int(row[a.VERB])).name
    # A skipped card reward is usually a SKIP alternative in OPTIONS.
    if action == "CHOOSE_OPTION" and (verb == action or (kind == "CARDREWARD" and verb == "SKIP")):
        return _option(frame, tab, index, event, s, vocab)
    if action != verb:
        return False
    if verb == "CRYSTAL_CLICK" and kind == "CRYSTAL":
        cell = _row(frame, tab, index, s.Table.CELLS)
        return (cell[s.CellCol.HIDDEN] == 1 and cell[s.CellCol.X] == _number(data["x"])
                and cell[s.CellCol.Y] == _number(data["y"])
                and frame.gvals[s.G.CRYSTAL_DIVINATIONS] == _number(data["divinations"], 1)
                and data["tool"] in ("Small", "Big")
                and row[a.AUX] == _model(vocab, "enum:CrystalSphereToolType", data["tool"]))
    if verb == "TRAVEL" and kind == "MAP":
        node = _row(frame, tab, index, s.Table.MAP_NODES)
        return (node[s.MapNodeCol.STATE] == s.MapNodeState.REACHABLE
                and node[s.MapNodeCol.ROW] == _number(data["row"])
                and node[s.MapNodeCol.COL] == _number(data["col"]))
    if verb == "PICK_OFFER_CARD" and kind == "CARDREWARD":
        card = _row(frame, tab, index, s.Table.CARDS)
        return (card[s.CardCol.ZONE] == s.Zone.OFFER and card[s.CardCol.SEAT] == 0
                and _number(data.get("slot", -1), -1) in (-1, card[s.CardCol.POS])
                and len(data["cards"]) == 1 and _card(data["cards"][0], vocab) == _observed(card, s))
    if verb in ("DISCARD_POTION", "USE_POTION"):
        potion = _row(frame, tab, index, s.Table.POTIONS)
        return (potion[s.PotionCol.ZONE] == s.ItemZone.OWNED and potion[s.PotionCol.SEAT] == 0
                and potion[s.PotionCol.SLOT] == _number(data["slot"])
                and potion[s.PotionCol.POTION_ID] == _model(vocab, "potion", data["id"]))
    return (tab == index == -1 and (verb == "PROCEED" or (verb == "OPEN_CHEST" and kind == "TREASURE")
            or (verb == "SKIP" and kind in ("TREASURE", "BUNDLE", "CARDREWARD"))))


def _unique(frame, s, predicate):
    found = [i for i, row in enumerate(frame.table(s.Table.ACTIONS)) if predicate(row)]
    return found[0] if len(found) == 1 else None


def _combat_source(row, frame, verb, data, s, vocab):
    a = s.ActionCol
    if row[a.SEAT] != 0 or row[a.VERB] != verb:
        return False
    table, index, target = int(row[a.SRC_TABLE]), int(row[a.SRC_ROW]), int(row[a.TGT_ROW])
    if verb == s.Verb.END_TURN:
        return table == index == target == -1
    if verb == s.Verb.PLAY_CARD:
        card = _row(frame, table, index, s.Table.CARDS)
        if (card[s.CardCol.SEAT] != 0 or card[s.CardCol.ZONE] != s.Zone.HAND
                or card[s.CardCol.POS] != _number(data["handPos"])
                or _observed(card, s) != (_model(vocab, "card", data["cardId"]), _number(data["upgradeLevel"]))):
            return False
    elif verb in (s.Verb.USE_POTION, s.Verb.DISCARD_POTION):
        potion = _row(frame, table, index, s.Table.POTIONS)
        if (potion[s.PotionCol.SEAT] != 0 or potion[s.PotionCol.ZONE] != s.ItemZone.OWNED
                or potion[s.PotionCol.SLOT] != _number(data["slot"])
                or potion[s.PotionCol.POTION_ID] != _model(vocab, "potion", data["potionId"])):
            return False
        if verb == s.Verb.DISCARD_POTION:
            return target == -1
    else:
        return False
    pos = _number(data["targetEnemyPos"], -1)
    if target == -1:
        return pos == -1 and data.get("targetCombatId") is None and data.get("targetModel") is None
    c = s.CreatureCol
    creature = _row(frame, s.Table.CREATURES, target, s.Table.CREATURES)
    if pos >= 0:
        return (creature[c.KIND] == s.CreatureKind.ENEMY and creature[c.POS] == pos
                and creature[c.MODEL_ID] == _model(vocab, "monster", data["targetModel"]))
    return (creature[c.KIND] == s.CreatureKind.PLAYER and creature[c.SEAT] == 0
            and creature[c.MODEL_ID] == _model(vocab, "character", data["targetModel"]))


def match_combat_input(action, frame, schema, vocab):
    """Bind one committed input per combat observation. Shared serials require replay."""
    s = schema
    try:
        g = frame.gvals
        if (frame.kind != s.Kind.COMBAT or g[s.G.N_SEATS] != 1 or not g[s.G.IN_COMBAT]
                or _number(action["act"]) != g[s.G.ACT_INDEX]
                or _number(action["floor"], 1) != g[s.G.TOTAL_FLOOR]
                or _number(action["round"], 1) != g[s.G.COMBAT_ROUND]):
            return None
        verb = s.Verb[action["verb"].upper()]
        seats = frame.table(s.Table.SEATS)
        if len(seats) != 1 or seats[0][s.SeatCol.SEAT] != 0:
            return None
        # The card callback runs after payment. Its two pre-spend fields are
        # the ones visible in the OBS presented to the player.
        energy, block = ("preEnergy", "preBlock") if verb == s.Verb.PLAY_CARD else ("energy", "block")
        if (_number(action["hp"]) != seats[0][s.SeatCol.HP]
                or _number(action[energy]) != seats[0][s.SeatCol.ENERGY]
                or _number(action[block]) != seats[0][s.SeatCol.BLOCK]):
            return None
        return _unique(frame, s, lambda r: _combat_source(r, frame, verb, action.get("data"), s, vocab))
    except _INVALID:
        return None


def match_action(event, frame, schema, vocab):
    """Return the only compatible legal action index, or None on any ambiguity."""
    s = schema
    try:
        kind, verb, data = event["kind"], event["verb"], event["data"]
        if kind == "POTION":
            if verb not in ("DISCARD_POTION", "USE_POTION"):
                return None
        elif kind != s.Kind(frame.kind).name.replace("_", ""):
            return None
        if (event["type"] != "action" or not isinstance(data, dict) or not _place(event, frame, s)
                or not verify_state(event["before"], frame, s, vocab)):
            return None
        if kind == "CARDREWARD":
            if data["type"] != "card":
                return None
            if verb == "PICK_OFFER_CARD":
                if (data.get("skipped") or data.get("alternative") or not isinstance(data["cards"], list)
                        or len(data["cards"]) != 1):
                    return None
                selected = data["cards"][0]
                if any(key in data and data[key] != selected[key] for key in ("id", "upgrade")):
                    return None
            elif verb in ("SKIP", "CHOOSE_OPTION"):
                if data.get("cards") or data.get("slot", -1) != -1:
                    return None
                if verb == "SKIP" and data.get("skipped") is not True:
                    return None
                if data.get("skipped") and data.get("alternative") not in (None, "", "SKIP"):
                    return None
            else:
                return None
            if "offers" in data:
                if not isinstance(data["offers"], list):
                    return None
                offered = sorted((int(c[s.CardCol.POS]), _observed(c, s)) for c in frame.table(s.Table.CARDS)
                                 if c[s.CardCol.ZONE] == s.Zone.OFFER)
                if offered != [(i, _card(c, vocab)) for i, c in enumerate(data["offers"])]:
                    return None
        return _unique(frame, s, lambda r: _matches(r, frame, event, s, vocab))
    except _INVALID:
        return None


def match_target_path(cards, frames, schema, vocab):
    """Resolve split card stacks from the observed selections, through confirmation.

    The receipt omits enchantments. Each click must increment exactly one
    unchanged choice row. A partial sequence cannot identify the missing rows.
    """
    s, c, a = schema, schema.CardCol, schema.ActionCol
    try:
        if not isinstance(cards, list) or not cards or len(frames) != len(cards) + 1:
            return None
        targets = [_card(card, vocab) for card in cards]
        base = frames[0].table(s.Table.CARDS)
        choices = [i for i, row in enumerate(base) if row[c.ZONE] == s.Zone.CHOICE]
        counts = Counter(_observed(base[i], s) for i in choices)
        if not any(counts[t] > 1 for t in targets):
            return None
        selected = [0] * len(base)
        actions = []
        for step, frame in enumerate(frames):
            g = frame.gvals
            if (frame.kind != s.Kind.CARD_SELECT or g[s.G.N_SEATS] != 1 or g[s.G.IN_COMBAT]
                    or g[s.G.SEL_COUNT] != step or not g[s.G.SEL_MIN] <= len(cards) <= g[s.G.SEL_MAX]):
                return None
            if step and (frame.relic_digest != frames[0].relic_digest or any(
                    [row.tobytes() for row in frame.table(t)] != [row.tobytes() for row in frames[0].table(t)]
                    for t in (s.Table.SEATS, s.Table.RELICS, s.Table.POTIONS, s.Table.VARS))):
                return None
            rows = frame.table(s.Table.CARDS)
            # Row order, enchantments and links to deck stacks must not change.
            if len(rows) != len(base):
                return None
            for row, original in zip(rows, base):
                if (row[:c.SEL_COUNT].tobytes() != original[:c.SEL_COUNT].tobytes()
                        or row[c.SEL_COUNT + 1:].tobytes() != original[c.SEL_COUNT + 1:].tobytes()):
                    return None
            current = [int(row[c.SEL_COUNT]) for row in rows]
            changed = [i for i, n in enumerate(current) if n != selected[i]]
            if not step:
                if changed:
                    return None
                continue
            if len(changed) != 1 or changed[0] not in choices:
                return None
            i = changed[0]
            if (rows[i][c.SEAT] != 0 or _observed(rows[i], s) != targets[step - 1]
                    or not selected[i] + 1 == current[i] <= rows[i][c.COUNT]):
                return None
            action = _unique(frames[step - 1], s, lambda r: r[a.SEAT] == 0 and r[a.VERB] == s.Verb.SELECT_CARD
                             and r[a.SRC_TABLE] == s.Table.CARDS and r[a.SRC_ROW] == i)
            if action is None:
                return None
            actions.append(action)
            selected = current
        confirm = _unique(frames[-1], s, lambda r: r[a.SEAT] == 0 and r[a.VERB] == s.Verb.CONFIRM_SELECTION
                          and r[a.SRC_TABLE] == r[a.SRC_ROW] == -1)
        return None if confirm is None else [*actions, confirm]
    except _INVALID:
        return None


def match_target(cards, frame, schema, vocab, *, ordered=False):
    """Resolve the next child selection of an already verified, committed parent.

    CHOICE rows can represent multiple identical cards. They are sorted by
    the encoder, so a deck index must never be used as an OBS row number.
    """
    try:
        s, g, c, a = schema, frame.gvals, schema.CardCol, schema.ActionCol
        if g[s.G.N_SEATS] != 1 or g[s.G.IN_COMBAT]:
            return None
        # CONFIRM is a separate event prompt. A card target cannot authorize it.
        if frame.kind != s.Kind.CARD_SELECT or not isinstance(cards, list) or not cards:
            return None
        if not g[s.G.SEL_MIN] <= len(cards) <= g[s.G.SEL_MAX]:
            return None
        targets = [_card(card, vocab) for card in cards]
        wanted, selected, rows = Counter(targets), Counter(), {}
        for i, row in enumerate(frame.table(s.Table.CARDS)):
            if row[c.ZONE] != s.Zone.CHOICE:
                continue
            key = _observed(row, s)
            n = int(row[c.SEL_COUNT])
            if (row[c.SEAT] != 0 or not 0 <= n <= wanted[key] <= row[c.COUNT]
                    or (key in wanted and key in rows)):
                return None
            rows[key] = i
            selected[key] += n
        if not wanted.keys() <= rows.keys() or sum(selected.values()) != g[s.G.SEL_COUNT]:
            return None
        if ordered and selected != Counter(targets[:int(g[s.G.SEL_COUNT])]):
            return None
        for key in targets:
            if not selected[key]:
                return _unique(frame, s, lambda r: r[a.SEAT] == 0 and r[a.VERB] == s.Verb.SELECT_CARD
                               and r[a.SRC_TABLE] == s.Table.CARDS and r[a.SRC_ROW] == rows[key])
            selected[key] -= 1
        return _unique(frame, s, lambda r: r[a.SEAT] == 0 and r[a.VERB] == s.Verb.CONFIRM_SELECTION
                       and r[a.SRC_TABLE] == r[a.SRC_ROW] == -1)
    except _INVALID:
        return None
