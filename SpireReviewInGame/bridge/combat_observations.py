"""Classify non-committed combat observations from consecutive verified frames."""
from collections import Counter
from functools import lru_cache

import combat_replay
import review


def _toggle(before, after, s):
    """Return (card row, +/-1, action index) for one isolated selection change."""
    if (before.kind != s.Kind.CARD_SELECT or after.kind != before.kind
            or before.vocab_hash != after.vocab_hash):
        return None
    count = s.G.SEL_COUNT
    direction = after.gvals[count] - before.gvals[count]
    if abs(direction) != 1 or any(a != b for i, (a, b) in
                                   enumerate(zip(before.gvals, after.gvals)) if i != count):
        return None
    for table in s.Table:
        if table in (s.Table.CARDS, s.Table.ACTIONS):
            continue
        a, b = before.table(table), after.table(table)
        if a.shape != b.shape or (a != b).any():
            return None
    a, b = before.table(s.Table.CARDS), after.table(s.Table.CARDS)
    if a.shape != b.shape:
        return None
    rows, cols = (a != b).nonzero()
    if len(rows) != 1 or cols[0] != s.CardCol.SEL_COUNT:
        return None
    pos = int(rows[0])
    col = s.CardCol.SEL_COUNT
    if (a[pos, s.CardCol.ZONE] != s.Zone.CHOICE
            or int(b[pos, col]) - int(a[pos, col]) != direction):
        return None
    # For an undo, the card must become selectable again at that exact row.
    frame = before if direction > 0 else after
    indices = [i for i, action in enumerate(frame.table(s.Table.ACTIONS))
               if action[s.ActionCol.VERB] == s.Verb.SELECT_CARD
               and action[s.ActionCol.SRC_TABLE] == s.Table.CARDS
               and action[s.ActionCol.SRC_ROW] == pos]
    return (pos, direction, indices[0]) if len(indices) == 1 else None


def _confirmed(frame, action, decoder):
    """Tie the final marked cards to the committed result, including duplicate copies."""
    s = decoder.schema
    chosen = (action.get("data") or {}).get("combatCards")
    if (not chosen or frame.kind != s.Kind.CARD_SELECT
            or not any(row[s.ActionCol.VERB] == s.Verb.CONFIRM_SELECTION
                       for row in frame.table(s.Table.ACTIONS))
            or frame.gvals[s.G.SEL_COUNT] != len(chosen)):
        return False
    expected = Counter((c["cardId"], c["upgradeLevel"], c["pile"], c["pilePos"]) for c in chosen)
    actual = Counter()
    cards = frame.table(s.Table.CARDS)
    col = s.CardCol
    for row in cards:
        if row[col.ZONE] != s.Zone.CHOICE or not row[col.SEL_COUNT]:
            continue
        link = int(row[col.LINK_ROW])
        if not 0 <= link < len(cards):
            return False
        source = cards[link]
        if any(source[k] != row[k] for k in (col.CARD_ID, col.UPGRADE_LEVEL, col.SEAT)):
            return False
        name = decoder.vocab().name("card", int(row[col.CARD_ID]))
        pile = s.Zone(int(source[col.ZONE])).name.lower()
        actual[name, int(row[col.UPGRADE_LEVEL]), pile, int(source[col.POS])] += int(row[col.SEL_COUNT])
    return expected == actual


def _selection_edits(action, rows, occupied, read, decoder, render):
    """Apply the whole edit history or none of it. No inferred clicks across a gap."""
    n = action["serial"]
    if n not in rows or rows[n]["kind"] != "CARDSELECT" or rows[n]["round"] != action["round"]:
        return {}
    start = n
    while (start - 1 in rows and start - 1 not in occupied
           and rows[start - 1]["kind"] == "CARDSELECT"
           and rows[start - 1]["round"] == action["round"]):
        start -= 1
    if start == n or not any(not rows[j]["chosen"] for j in range(start, n)):
        return {}
    s = decoder.schema
    if not _confirmed(read(n), action, decoder):
        return {}
    edits = {}
    pending = {}
    for j in range(start, n):
        before, after = read(j), read(j + 1)
        change = _toggle(before, after, s)
        if change is None:
            # A counter reset before the first pick does not belong to the selection.
            if not pending and after.gvals[s.G.SEL_COUNT] == 0 and (
                    combat_replay._classify_relic_counter_diff(after.payload, before.payload) == "transient"):
                continue
            return {}
        pos, direction, index = change
        row = rows[j]
        if direction == 1:
            pending.setdefault(pos, []).append((j, index))
            continue
        if not pending.get(pos):
            return {}
        old, _ = pending[pos].pop()
        card = before.table(s.Table.CARDS)[pos]
        title = review.vocab_label(decoder.vocab(), "card", card[s.CardCol.CARD_ID],
                                   review.game_choice_titles(decoder.mod.parent.parent))
        if not title:
            return {}
        title += "+" * int(card[s.CardCol.UPGRADE_LEVEL])
        edits[old] = dict(rows[old], chosen=f"勾选 {title}（后取消）", top=[],
                          decision_verb="SELECT_CARD", observation="temporary_pick")
        edits[j] = dict(row, chosen=f"取消勾选 {title}", top=[], automatic=False,
                        decision_verb="DESELECT_CARD", observation="deselect")
    for picks in pending.values():
        for j, index in picks:
            row = rows[j]
            if row["chosen"]:
                if row.get("_chosen_index") != index:
                    return {}
            elif not row["automatic"]:
                formatted = render(row, read(j), index)
                edits[j] = dict(row, chosen=formatted["chosen"], top=formatted["top"],
                                decision_verb="SELECT_CARD", verified_action=True)
    return edits


def classify(attempt, anchors, files, decoder, render):
    """Return replacements for one final combat attempt. Do not modify source rows."""
    begin, end = attempt.get("begin") or {}, attempt.get("end") or {}
    # On reload, combat_begin can precede the first poll of the new session.
    # A zero serial has no observation and may still carry the previous session.
    # Validate the remaining observations against the current combat's session.
    session = end.get("session")
    lower = begin.get("serial", 0) if begin.get("session") == session else 0
    if (not begin or not session or not attempt["actions"]
            or any(a.get("seq") != seq or a.get("floor") != attempt["floor"]
                   or (a.get("serial") and (a.get("session") != session or not lower < a["serial"] <= end["serial"]))
                   for seq, a in enumerate(attempt["actions"], 1))):
        return {}
    rows = {n: r for (se, n), r in anchors.items() if se == session and r["floor"] == attempt["floor"]
            and lower < n <= end["serial"] and (se, n) in files}
    occupied = {a["serial"] for a in attempt["actions"]}
    edits = {}

    @lru_cache(maxsize=32)
    def read(n):
        frame = decoder.parse(files[session, n].read_bytes(), verify_hashes=True)
        g = decoder.schema.G
        if (not frame.gvals[g.IN_COMBAT] or frame.gvals[g.TOTAL_FLOOR] != attempt["floor"]
                or frame.gvals[g.COMBAT_ROUND] != rows[n]["round"]):
            raise ValueError(f"画面 {n} 与实战楼层或回合不符")
        return frame

    for n, row in rows.items():
        if (n in occupied or row["chosen"] or row["automatic"] or n + 1 not in rows
                or row["round"] != rows[n + 1]["round"]):
            continue
        before, after = read(n), read(n + 1)
        if (before.vocab_hash == after.vocab_hash and
                combat_replay._classify_relic_counter_diff(after.payload, before.payload) == "transient"):
            edits[n] = dict(row, automatic=True, observation="relic_counter", top=[])
    for action in attempt["actions"]:
        if action["verb"] == "choice_result":
            edits.update(_selection_edits(action, rows, occupied, read, decoder, render))
    return {r["id"]: [r] for r in edits.values()}
