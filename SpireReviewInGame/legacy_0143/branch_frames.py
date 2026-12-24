"""Build a full Advisor frame from independent rows and their variable slices."""
import struct

import numpy as np
from spire import schema as s
from spire.proto import card_content_key, fnv1a32, frame_problems, parse_frame


SLICES = {spec.owner: spec for spec in s.SLICES if spec.child == s.Table.VARS}


def rows_with_vars(frame, table):
    spec = SLICES.get(table)
    all_vars = frame.table(s.Table.VARS)
    rows = []
    for row in frame.table(table):
        variables = all_vars[:0]
        if spec is not None:
            offset, count = int(row[spec.off_col]), int(row[spec.cnt_col])
            variables = all_vars[offset:offset + count] if count else all_vars[:0]
        rows.append((row.copy(), variables))
    return rows


def deck_change(rows, choice, count):
    row, variables = choice
    card = row.copy()
    card[s.CardCol.ZONE] = s.Zone.DECK
    card[s.CardCol.POS] = -1
    card[s.CardCol.COUNT] = 1
    key = card_content_key(card, variables)
    deck = {card_content_key(r, v): (r, v) for r, v in rows if r[s.CardCol.ZONE] == s.Zone.DECK}
    other = [(r, v) for r, v in rows if r[s.CardCol.ZONE] != s.Zone.DECK]
    if key in deck:
        existing = deck[key][0]
        existing[s.CardCol.COUNT] += count
        if existing[s.CardCol.COUNT] == 0:
            del deck[key]
    elif count == 1:
        deck[key] = (card, variables)
    else:
        raise ValueError("The removed card is missing from the deck")
    return [deck[k] for k in sorted(deck)] + other


def collect_tables(frame, overrides):
    tables = {}
    variables = []
    for table in s.Table:
        if table == s.Table.VARS:
            continue
        items = overrides[table] if table in overrides else rows_with_vars(frame, table)
        spec = SLICES.get(table)
        result = []
        for index, (row, var_rows) in enumerate(items):
            if spec is not None:
                row[spec.off_col] = len(variables) if len(var_rows) else -1
                row[spec.cnt_col] = len(var_rows)
                for variable in var_rows:
                    cell = variable.copy()
                    cell[s.VarCol.OWNER_TABLE] = table
                    cell[s.VarCol.OWNER_ROW] = index
                    variables.append(cell)
            result.append(row)
        tables[table] = np.asarray(result, dtype="<i4").reshape(-1, s.N_COLS[table])
    tables[s.Table.VARS] = np.asarray(variables, dtype="<i4").reshape(-1, s.N_COLS[s.Table.VARS])
    return tables


def pack(frame, tables, globals_=None, trailers=None, flags=None):
    head = bytearray(frame.payload[:s.DATA_OFFSET])
    data = bytearray()
    for table in s.Table:
        rows = tables[table]
        raw = rows.astype("<i4", copy=False).tobytes()
        struct.pack_into("<iiiiI", head, s.DIR_OFFSET + table * s.DIR_STRIDE * 4,
                         table, len(rows), rows.shape[1], s.DATA_OFFSET + len(data), fnv1a32(raw))
        data.extend(raw)
    tail = max(int(row[3]) + int(row[1]) * int(row[2]) * 4 for row in frame.directory)
    for _ in range(int(frame.header[s.H.N_TABLES]) - s.N_TABLES):
        kind, rows, cols, off, checksum = struct.unpack_from("<iiiiI", frame.payload, tail)
        dest = s.DATA_OFFSET + len(data) + s.DIR_STRIDE * 4
        tail = off + rows * cols * 4
        if trailers and kind in trailers:
            table = trailers[kind]
            rows, cols = table.shape
            raw = table.astype("<i4", copy=False).tobytes()
            checksum = fnv1a32(raw)
        else:
            raw = frame.payload[off:tail]
        data.extend(struct.pack("<iiiiI", kind, rows, cols, dest, checksum))
        data.extend(raw)
    struct.pack_into("<i", head, s.H.FRAME_BYTES * 4, len(head) + len(data))
    struct.pack_into("<i", head, s.H.N_ACTIONS * 4, len(tables[s.Table.ACTIONS]))
    if flags is not None:
        struct.pack_into("<i", head, s.H.FLAGS * 4, flags)
    for index, value in (globals_ or {}).items():
        struct.pack_into("<i", head, s.GLOBAL_OFFSET + index * 4, value)
    return bytes(head + data)


def verified(payload):
    frame = parse_frame(payload, verify_hashes=True)
    return not frame_problems(frame)


def card_extra(frame, cards):
    extra = frame.pub_card_row_extra
    if extra is None or not len(extra):
        return {}
    index_col = s.PubCardRowExtraCol.OWNER_CARD_ROW
    old = rows_with_vars(frame, s.Table.CARDS)

    def key(item):
        row, variables = item
        return (int(row[s.CardCol.POS]), card_content_key(row, variables))

    new_index = {key(item): i for i, item in enumerate(cards)}
    result = []
    for item in extra:
        old_card = old[int(item[index_col])]
        index = new_index.get(key(old_card))
        if index is None:
            continue
        if cards[index][0][s.CardCol.COUNT] != old_card[0][s.CardCol.COUNT]:
            raise ValueError("An altered card has extra per-instance state")
        row = item.copy()
        row[index_col] = index
        result.append(row)
    return {s.PUB_V2_TABLES[3]: np.asarray(sorted(result, key=lambda row: int(row[index_col])),
                                        dtype="<i4").reshape(-1, extra.shape[1])}


def same_room(before, after):
    return (before.episode_id == after.episode_id and
            before.gvals[s.G.TOTAL_FLOOR] == after.gvals[s.G.TOTAL_FLOOR] and
            before.gvals[s.G.N_SEATS] == after.gvals[s.G.N_SEATS] == 1 and
            not before.gvals[s.G.IN_COMBAT] and not after.gvals[s.G.IN_COMBAT])
