"""Resolve recorded choices once, before either inference or timeline construction."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ChoiceFlow:
    status: str
    end: int | None = None


def same_location(before, after, schema):
    return (before.episode_id == after.episode_id
            and before.gvals[schema.G.TOTAL_FLOOR] == after.gvals[schema.G.TOTAL_FLOOR]
            and before.gvals[schema.G.N_SEATS] == after.gvals[schema.G.N_SEATS] == 1)


def menu_phase(origin, frame, schema):
    """Classify the next native decision from the opening operation's perspective.

    Returning to a reward list closes an individual card pick. The room
    operation that opened the list still owns it, including relic triggers.
    """
    k = schema.Kind
    if frame.gvals[schema.G.IN_COMBAT]:
        return "settled"
    if frame.kind in (k.CARD_SELECT, k.CONFIRM, k.BUNDLE, k.CARD_REWARD):
        return "child"
    if origin in (k.EVENT, k.REST, k.SHOP):
        if frame.kind in (k.CRYSTAL, k.REWARD):
            return "child"
        if frame.kind not in (origin, k.MAP) and not (origin == k.EVENT and frame.kind == k.SHOP):
            return "unsupported"
    return "settled"


def state_key(frame, schema):
    # Transport step IDs change on every visit; game state and relic evidence do not.
    return (frame.kind, frame.vocab_hash, bytes(frame.payload[schema.GLOBAL_OFFSET:]),
            getattr(frame, "relic_digest", None))


def verb(frame, action, schema):
    if 0 <= action < frame.n_actions:
        return frame.table(schema.Table.ACTIONS)[action, schema.ActionCol.VERB]
    return None


def cancelled_choices(records, schema):
    """Explicit back/cancel plus an exact return proves which unfinished steps were undone.

    Match the nearest visit, including submenu visits. Cancelling an inner menu
    must not undo its parent purchase or an earlier, already completed choice.
    """
    cancelled = set()
    visits = {}
    pending_cancel = None
    previous = None
    for i, (serial, kind, automatic, frame, actual, action) in enumerate(records):
        if (previous is not None and not same_location(previous, frame, schema)) or frame.gvals[schema.G.IN_COMBAT]:
            visits.clear()
            pending_cancel = None
        previous = frame
        if frame.gvals[schema.G.IN_COMBAT]:
            continue
        if automatic:
            continue
        key = state_key(frame, schema)
        if pending_cancel is not None:
            match = visits.get(key)
            if match is not None and match < pending_cancel:
                cancelled.update(record[0] for record in records[match:pending_cancel + 1])
                # Discard visits inside the abandoned branch, not visits before it.
                visits = {k: at for k, at in visits.items() if at < match}
            pending_cancel = None
        visits[key] = i
        if verb(frame, action, schema) == schema.Verb.CANCEL:
            pending_cancel = i
    return cancelled


def _shop_result_after_map(records, index, schema, waits):
    """A shop step can be recorded twice around an uncommitted map preview.

    The action log is keyed by step, so the purchase is attached to the first
    copy. Only cross adjacent, proven round trips to that exact shop state.
    """
    from shop_branches import shop_source

    start, _, _, before, _, action = records[index]
    source = shop_source(before, action)
    digest = getattr(before, "relic_digest", None)
    seats = before.table(schema.Table.SEATS)
    if source is None or not digest or len(seats) != 1:
        return None

    def continuous(pos):
        serial, _, _, frame, _, _ = records[pos]
        return (serial == start + pos - index and same_location(before, frame, schema)
                and not frame.gvals[schema.G.IN_COMBAT] and frame.vocab_hash == before.vocab_hash)

    pos = index + 1
    while pos < len(records) and records[pos][3].kind == schema.Kind.MAP:
        if pos + 2 >= len(records) or not continuous(pos) or not continuous(pos + 1):
            return None
        _, _, auto, preview, log, picked = records[pos]
        _, _, returned_auto, returned, returned_log, returned_pick = records[pos + 1]
        if (auto or log or picked != -1 or returned_auto or returned_log or returned_pick != -1
                or preview.step_id != before.step_id + 1 or returned.step_id != before.step_id
                or getattr(preview, "relic_digest", None) != digest
                or preview.table(schema.Table.SEATS).tobytes() != seats.tobytes()
                or state_key(returned, schema) != state_key(before, schema)):
            return None
        pos += 2

    # Never search ahead for a matching purchase. Only ordinary child menus
    # may precede the result, which still needs exact native replay for scoring.
    for cursor in range(pos, len(records)):
        serial, _, _, after, _, _ = records[cursor]
        if not continuous(cursor):
            return None
        if waits(before, action, after):
            continue
        if (after.kind != schema.Kind.SHOP or not getattr(after, "relic_digest", None)
                or cursor == pos and after.step_id != before.step_id + 1):
            return None
        row, option = source
        col = schema.OptionCol
        old, new = before.table(schema.Table.OPTIONS), after.table(schema.Table.OPTIONS)
        balance = after.table(schema.Table.SEATS)
        price = int(option[col.PRICE])
        if (new.shape != old.shape or len(balance) != 1 or price < 0
                or seats[0, schema.SeatCol.GOLD] - balance[0, schema.SeatCol.GOLD] != price
                or not (option[col.FLAGS] & schema.OptionFlag.STOCKED)):
            return None
        changed = (old[:, col.FLAGS] ^ new[:, col.FLAGS]) & schema.OptionFlag.STOCKED
        if (changed.nonzero()[0].tolist() != [row]
                or any(option[k] != new[row, k] for k in (col.KIND, col.POS, col.KEY_ID))):
            return None
        return serial
    return None


def resolve_choices(records, schema, waits, previews=(), *, journal=None, session=None):
    """Return completion/cancellation and the exact result serial for each opening action.

    Room operations use the same phases as the simulator. The journal can
    constrain a boundary but cannot turn an intermediate menu into a result.
    """
    cancelled = cancelled_choices(records, schema) | set(previews)
    receipts = journal.settlements if journal is not None else {}
    resolved = {}
    for i, (serial, kind, automatic, before, actual, action) in enumerate(records):
        if automatic or before.gvals[schema.G.IN_COMBAT] or not 0 <= action < before.n_actions:
            continue
        if not (kind in {"CARDREWARD", "BUNDLE"}
                or kind in {"REST", "SHOP", "EVENT"} and verb(before, action, schema) == schema.Verb.CHOOSE_OPTION):
            continue
        if serial in cancelled:
            resolved[serial] = ChoiceFlow("cancelled")
            continue
        resolved[serial] = ChoiceFlow("incomplete")
        if (session, serial) in receipts and receipts[session, serial] is None:
            continue
        if kind == "SHOP" and i + 1 < len(records) and records[i + 1][3].kind == schema.Kind.MAP:
            result = _shop_result_after_map(records, i, schema, waits)
            if result is not None and receipts.get((session, serial), result) == result:
                resolved[serial] = ChoiceFlow("completed", result)
            continue
        for next_serial, _, _, following, _, _ in records[i + 1:]:
            if not same_location(before, following, schema):
                break
            if kind in ("EVENT", "REST", "SHOP"):
                phase = menu_phase(before.kind, following, schema)
                if phase == "unsupported":
                    break
                if phase == "child":
                    continue
            elif waits(before, action, following):
                continue
            # A receipt cannot skip a new decision page or end inside a submenu.
            if receipts.get((session, serial), next_serial) != next_serial:
                break
            resolved[serial] = ChoiceFlow("completed", next_serial)
            break
    return resolved
