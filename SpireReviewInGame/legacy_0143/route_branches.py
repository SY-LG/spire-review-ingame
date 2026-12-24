"""Estimate a chosen exit from the public map before entering its room."""

ROOM_LABELS = {
    "Unknown": "未知", "Shop": "商店", "Treasure": "宝箱", "RestSite": "火堆",
    "Monster": "普通怪", "Elite": "精英", "Boss": "首领", "Ancient": "远古之灵",
}


def _exits(frame, schema, *, minimum=2):
    if frame.gvals[schema.G.N_SEATS] != 1:
        return {}
    nodes = frame.table(schema.Table.MAP_NODES)
    exits = {}
    for index, action in enumerate(frame.table(schema.Table.ACTIONS)):
        target = int(action[schema.ActionCol.SRC_ROW])
        if (action[schema.ActionCol.VERB] == schema.Verb.TRAVEL
                and action[schema.ActionCol.SRC_TABLE] == schema.Table.MAP_NODES
                and 0 <= target < len(nodes)
                and nodes[target, schema.MapNodeCol.STATE] == schema.MapNodeState.REACHABLE):
            exits[index] = target
    if len(set(exits.values())) != len(exits) or len(exits) < minimum:
        return {}
    return exits


def landing_action(frame, after, s):
    """Use only the identity of a proven landing, never its outcome for scoring."""
    exits = _exits(frame, s)
    if (not exits or frame.kind != s.Kind.MAP or frame.episode_id != after.episode_id
            or frame.vocab_hash != after.vocab_hash or after.gvals[s.G.N_SEATS] != 1
            or after.gvals[s.G.ACT_INDEX] != frame.gvals[s.G.ACT_INDEX]
            or any(after.gvals[k] != frame.gvals[k] + 1 for k in (s.G.TOTAL_FLOOR, s.G.ACT_FLOOR))):
        return None
    nodes, landed = frame.table(s.Table.MAP_NODES), after.table(s.Table.MAP_NODES)
    edges = frame.table(s.Table.MAP_EDGES)
    c, state = s.MapNodeCol, s.MapNodeState
    identity = [c.ROW, c.COL, c.POINT_TYPE]
    if (len(nodes) != len(landed) or nodes[:, identity].tobytes() != landed[:, identity].tobytes()
            or edges.tobytes() != after.table(s.Table.MAP_EDGES).tobytes()):
        return None
    current = [i for i, n in enumerate(nodes) if n[c.STATE] == state.CURRENT]
    dest = [i for i, n in enumerate(landed) if n[c.STATE] == state.CURRENT]
    if len(current) != 1 or len(dest) != 1 or landed[current[0], c.STATE] != state.VISITED:
        return None
    targets = {i for i, n in enumerate(nodes) if n[c.STATE] == state.REACHABLE}
    if targets != set(exits.values()) or not any(
            e[s.MapEdgeCol.FROM_NODE_ROW] == current[0] and e[s.MapEdgeCol.TO_NODE_ROW] == dest[0]
            for e in edges):
        return None
    return next((i for i, target in exits.items() if target == dest[0]), None)


def route_choices(frame, picked, schema, vocab):
    exits = _exits(frame, schema)
    if picked not in exits:
        return {}
    nodes = frame.table(schema.Table.MAP_NODES)
    ordered = sorted(exits, key=lambda index: (nodes[exits[index], schema.MapNodeCol.COL],
                                               nodes[exits[index], schema.MapNodeCol.ROW]))
    directions = {2: ("左路", "右路"), 3: ("左路", "中路", "右路")}.get(len(exits))
    choices = {}
    for position, index in enumerate(ordered):
        target = exits[index]
        node = nodes[target]
        label = directions[position] if directions else f"从左第 {position + 1} 条路"
        if vocab is not None:
            try:
                kind = vocab.name("enum:MapPointType", int(node[schema.MapNodeCol.POINT_TYPE]))
            except (IndexError, KeyError, ValueError):
                kind = None
            if kind in ROOM_LABELS:
                label += f" · {ROOM_LABELS[kind]}"
        choices[index] = (target, label)
    return choices


def route_payloads(frame, choices):
    from branch_frames import collect_tables, pack, rows_with_vars, verified
    from spire import schema as s

    nodes = frame.table(s.Table.MAP_NODES)
    routes = frame.route
    targets = {target for target, _ in choices.values()}
    reachable = {i for i, node in enumerate(nodes) if node[s.MapNodeCol.STATE] == s.MapNodeState.REACHABLE}
    if targets != reachable or routes is None or set(routes[:, s.RouteCol.OWNER_ROW]) != targets:
        return

    actions = rows_with_vars(frame, s.Table.ACTIONS)
    for index, (target, _) in choices.items():
        map_rows = rows_with_vars(frame, s.Table.MAP_NODES)
        for other in targets - {target}:
            map_rows[other][0][s.MapNodeCol.STATE] = s.MapNodeState.NORMAL
        tables = collect_tables(frame, {s.Table.MAP_NODES: map_rows, s.Table.ACTIONS: [actions[index]]})
        trailers = {s.ROUTE_TABLE: routes[routes[:, s.RouteCol.OWNER_ROW] == target]}
        payload = pack(frame, tables, trailers=trailers)
        if not verified(payload):
            raise ValueError("The constrained route could not be represented as a valid map frame")
        yield index, payload
