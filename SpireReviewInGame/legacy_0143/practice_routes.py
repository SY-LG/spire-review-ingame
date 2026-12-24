"""Reconstruct completed room choices before handing control back to the player."""
from collections import Counter

from route_branches import _exits


def _name(vocab, category, key):
    name = vocab.name(category, int(key))
    if not name or name in ("UNK", "<UNK>"):
        raise ValueError("无法核实实录中的物品或选项。")
    return name


def _deck(frame, s, vocab):
    cards = Counter()
    c = s.CardCol
    for row in frame.table(s.Table.CARDS):
        if row[c.ZONE] == s.Zone.DECK:
            count = int(row[c.COUNT])
            if count <= 0:
                raise ValueError("实录牌组数量不完整。")
            cards[_name(vocab, "card", row[c.CARD_ID]), int(row[c.UPGRADE_LEVEL])] += count
    if cards.total() != frame.table(s.Table.SEATS)[0, s.SeatCol.DECK_COUNT]:
        raise ValueError("实录牌组与卡牌总数不符。")
    return cards


def _inventory(frame, s, vocab):
    relics = [_name(vocab, "relic", r[s.RelicCol.RELIC_ID]) for r in frame.table(s.Table.RELICS)
              if r[s.RelicCol.ZONE] == s.ItemZone.OWNED]
    return dict(deck=[dict(id=name, upgrade=level) for name, level in _deck(frame, s, vocab).elements()],
                relics=relics)


def expected_rest(frame, s, vocab):
    """Match the remaining legal choices, including the option to leave early."""
    options = frame.table(s.Table.OPTIONS)
    choices = []
    proceed = False
    for action in frame.table(s.Table.ACTIONS):
        verb = action[s.ActionCol.VERB]
        if verb == s.Verb.PROCEED:
            proceed = True
        elif verb == s.Verb.CHOOSE_OPTION:
            i = int(action[s.ActionCol.SRC_ROW])
            if action[s.ActionCol.SRC_TABLE] != s.Table.OPTIONS or not 0 <= i < len(options):
                raise ValueError("火堆选项来源不明确。")
            choices.append(_name(vocab, "rest_option", options[i][s.OptionCol.KEY_ID]))
    if (not choices and not proceed) or len(choices) != len(set(choices)):
        raise ValueError("无法核实剩余的火堆选项。")
    return dict(restOptions=choices, restCanProceed=proceed, **_inventory(frame, s, vocab))


def entry_counters(frame, s, vocab):
    """Only the first verified room observation can supply unsaved activation states."""
    digest = getattr(frame, "relic_digest", None)
    if not digest or len(digest) != 64:
        return []
    c = s.RelicCol
    result = []
    for r in frame.table(s.Table.RELICS):
        if (r[c.ZONE] != s.ItemZone.OWNED or r[c.COUNTER] < 0
                or int(r[c.FLAGS]) & (s.RelicFlag.MELTED | s.RelicFlag.USED_UP)):
            continue
        status = vocab.name("enum:RelicStatus", int(r[c.STATUS]))
        if status in ("Normal", "Active"):
            result.append(dict(pos=int(r[c.POS]), id=_name(vocab, "relic", r[c.RELIC_ID]),
                               counter=int(r[c.COUNTER]), status=status))
    return result


def expected_map(frame, s, vocab):
    # A curve point can be a forced single exit. A route decision has at least two.
    exits = _exits(frame, s, minimum=1)
    nodes = frame.table(s.Table.MAP_NODES)
    c = s.MapNodeCol
    current = [(int(n[c.COL]), int(n[c.ROW])) for n in nodes if n[c.STATE] == s.MapNodeState.CURRENT]
    if current != [(int(frame.gvals[s.G.CUR_COL]), int(frame.gvals[s.G.CUR_ROW]))]:
        raise ValueError("实录地图的当前位置不一致。")
    reachable = {i for i, n in enumerate(nodes) if n[c.STATE] == s.MapNodeState.REACHABLE}
    choices = {(int(nodes[i, c.COL]), int(nodes[i, c.ROW])) for i in exits.values()}
    travel_count = sum(a[s.ActionCol.VERB] == s.Verb.TRAVEL for a in frame.table(s.Table.ACTIONS))
    if not exits or set(exits.values()) != reachable or len(choices) != travel_count:
        raise ValueError("无法核实实录地图上可选择的全部路线。")
    return dict(mapX=current[0][0], mapY=current[0][1], mapChoices=[dict(x=x, y=y) for x, y in sorted(choices)],
                **_inventory(frame, s, vocab))


def floor_stats(run, floor):
    for act in run.get("map_point_history", ()):
        if floor <= len(act):
            stats = act[floor - 1].get("player_stats") or []
            return stats[0] if len(stats) == 1 else {}
        floor -= len(act)
    return {}


def confirmed_cards(records, start, end, s, vocab):
    """Use the committed selection, never the first click in a cancellable picker."""
    pickers = [(auto, frame, action) for serial, _, auto, frame, _, action in records
               if start < serial < end and frame.kind == s.Kind.CARD_SELECT]
    if not pickers:
        return {}
    confirmed = []
    for auto, frame, action in pickers:
        index = 0 if auto and frame.n_actions == 1 else action
        if 0 <= index < frame.n_actions and frame.table(s.Table.ACTIONS)[index, s.ActionCol.VERB] == s.Verb.CONFIRM_SELECTION:
            confirmed.append(frame)
    if len(confirmed) != 1:
        raise ValueError("无法确认实际提交的选牌操作。")
    c = s.CardCol
    marked = [row for row in confirmed[0].table(s.Table.CARDS) if row[c.ZONE] == s.Zone.CHOICE and row[c.SEL_COUNT]]
    # Identical copies share one row. The confirmation counts cards, not rows.
    if (not marked or any(not 0 < r[c.SEL_COUNT] <= r[c.COUNT] for r in marked)
            or sum(int(r[c.SEL_COUNT]) for r in marked) != confirmed[0].gvals[s.G.SEL_COUNT]):
        raise ValueError("确认画面与实录选牌数量不一致。")
    cards = [dict(id=_name(vocab, "card", r[c.CARD_ID]), upgrade=int(r[c.UPGRADE_LEVEL]))
             for r in marked for _ in range(int(r[c.SEL_COUNT]))]
    return dict(cards=cards, subLabel=cards[0]["id"], subUpgrade=cards[0]["upgrade"])


def rest_step(frame, src_row, after, pick, s, vocab):
    option = frame.table(s.Table.OPTIONS)[src_row]
    name = _name(vocab, "rest_option", option[s.OptionCol.KEY_ID])
    if name == "COOK":
        before, result = _deck(frame, s, vocab), _deck(after, s, vocab)
        removed = Counter((card["id"], card["upgrade"]) for card in pick.get("cards", ()))
        if not removed or before - result != removed or result - before:
            raise ValueError("火堆实际移除的卡牌与确认记录不一致。")
    elif name == "SMITH":
        before, result = _deck(frame, s, vocab), _deck(after, s, vocab)
        if len(pick.get("cards", [])) != 1:
            raise ValueError("缺少火堆升级确认记录。")
        card, level = pick["subLabel"], pick["subUpgrade"]
        if before - result != Counter({(card, level): 1}) or result - before != Counter({(card, level + 1): 1}):
            raise ValueError("火堆实际升级的卡牌与确认记录不一致。")
    return dict(kind="RestOption", label=name, index=src_row, **pick)


def treasure_step(records, stats, s, vocab):
    """Opening and taking can be two observations of one chest, or just the final claim."""
    selected = []
    opened = skipped = False
    for _, _, auto, frame, _, index in records:
        if frame.kind != s.Kind.TREASURE:
            continue
        if auto and frame.n_actions == 1:
            index = 0
        if not 0 <= index < frame.n_actions:
            continue
        action = frame.table(s.Table.ACTIONS)[index]
        verb = action[s.ActionCol.VERB]
        if verb == s.Verb.OPEN_CHEST:
            opened = True
        elif verb == s.Verb.SKIP:
            skipped = True
        elif verb == s.Verb.CHOOSE_OPTION:
            src = int(action[s.ActionCol.SRC_ROW])
            if action[s.ActionCol.SRC_TABLE] != s.Table.OPTIONS or src < 0:
                raise ValueError("宝箱选择来源不明确。")
            opt = frame.table(s.Table.OPTIONS)[src]
            ref = int(opt[s.OptionCol.REF_ROW])
            if opt[s.OptionCol.REF_TABLE] != s.Table.RELICS or ref < 0:
                raise ValueError("宝箱选择没有对应的遗物。")
            item = frame.table(s.Table.RELICS)[ref]
            selected.append(_name(vocab, "relic", item[s.RelicCol.RELIC_ID]))
    rewards = stats.get("relic_choices", [])
    picked = [r["choice"].removeprefix("RELIC.") for r in rewards if r["was_picked"]]
    if (not stats or len(selected) > 1 or picked != selected or (skipped and (selected or not rewards))
            or not (selected or skipped or opened and not rewards)):
        raise ValueError("无法核实宝箱是空箱、已跳过还是已领取。")
    return dict(kind="TreasureOpen", label=selected[0] if selected else "", index=-1, skip=skipped)
