"""Rebuild missing decision screens from a proven checkpoint and an ordered transaction list."""
from dataclasses import dataclass
import hashlib
import struct
from pathlib import Path

from journal_bind import match_action, verify_state
from reward_actions import DecisionFrame
from room_replay import exact_public_match, ReplayStart
from run_journal import identity
import review


@dataclass(frozen=True)
class ReplayedObservation:
    payload: bytes

    def read_bytes(self):
        return self.payload


def _entry(replay, backend, path, event):
    """Restore only runtime flags independently captured before the first input."""
    frame = replay._native(backend, path, [])
    evidence = event.get("before") or {}
    statuses = evidence.get("relicStatuses")
    if frame is None or not statuses:
        return path, frame
    s, vocab = backend.schema, backend.vocab()
    relics = evidence.get("relics") or {}
    digest = getattr(frame, "relic_digest", None)
    if not digest or digest != relics.get("digest") or len(statuses) != len(relics.get("ids", ())):
        return path, None
    melted, counters = [], []
    col = s.RelicCol
    for row in frame.table(s.Table.RELICS):
        if row[col.ZONE] != s.ItemZone.OWNED:
            continue
        pos = int(row[col.POS])
        if not 0 <= pos < len(statuses):
            return path, None
        was = vocab.name("enum:RelicStatus", int(row[col.STATUS]))
        status = statuses[pos]
        if was == status:
            continue
        item = dict(pos=pos, id=relics["ids"][pos])
        flags = int(row[col.FLAGS])
        wax = s.RelicFlag.WAX | s.RelicFlag.MELTED
        if flags & wax == wax and status == "Disabled" and was == "Normal":
            melted.append(item)
        elif (not flags & (s.RelicFlag.MELTED | s.RelicFlag.USED_UP) and row[col.COUNTER] >= 0
              and {was, status} == {"Normal", "Active"}):
            counters.append(dict(item, counter=int(row[col.COUNTER]), was=was, status=status, digest=digest))
        else:
            return path, None
    if not melted and not counters:
        return path, frame
    start = ReplayStart(path, tuple(melted), tuple(counters))
    return start, replay._native(backend, start, [])


def _start(plan, available, replay, backend, prior, event, following, prefix):
    schema, vocab = backend.schema, backend.vocab()
    observed = available[following][0]
    if prior is None:
        # A fast first click may precede even the first room observation.
        # Require exactly one eligible start that independently verifies it.
        act = event["act"] + 1
        room = int(observed.gvals[schema.G.ACT_FLOOR])
        files = [p for index in (room, room + 1, room - 1) for p in replay.checkpoints[act, index]]
        starts = []
        for path in plan.checkpoints(files, through=event["_capture"]):
            path, initial = _entry(replay, backend, path, event)
            if initial is not None and match_action(event, initial, schema, vocab) is not None:
                starts.append((path, [], initial))
        return starts[0] if len(starts) == 1 else None

    if available[prior][0].episode_id != observed.episode_id:
        return None
    reached = _play_bound(plan, available, replay, backend, prior, prefix)
    if reached is None or not verify_state(plan.bindings[prior][0].get("after"), reached[2], schema, vocab):
        return None
    return reached


def _play_bound(plan, available, replay, backend, prior, prefix):
    """Locate the exact recorded menu, then execute only its committed action."""
    session, sn = prior
    before = available[prior][0]
    folder = Path(session)
    event, chosen = plan.bindings[prior]
    floor = event["floor"]
    trace = [(key[1], available[key][0], plan.bindings.get(key, (None, plan.children.get(key, -1)))[1])
             for key in prefix if key[0] == session]
    replay.floors[session, floor] = trace
    try:
        location = replay._locate(backend, before, dict(kind=available[prior][1][2], serial=sn),
                                  folder, (), {})
    finally:
        replay.floors.pop((session, floor), None)
    if location is None:
        return None
    checkpoint, sequence = location
    sequence = [*sequence, chosen]
    frame = replay._native(backend, checkpoint, sequence)
    return (checkpoint, sequence, frame) if frame is not None else None


def confirm_combat_entry(plan, available, replay, backend, key, end):
    """An event must lead directly to this combat OBS, without an inferred click."""
    event = plan.bindings[key][0]
    prefix = sorted((k for k in available if k[0] == key[0] and plan.order[k] <= plan.order[key]
                     and plan.frames[k]["stream"] == event["stream"] and plan.frames[k]["floor"] == event["floor"]),
                    key=plan.order.__getitem__)
    reached = _play_bound(plan, available, replay, backend, key, prefix)
    return reached is not None and exact_public_match(reached[2], available[end][0], backend.schema)


def _rebuild(plan, available, replay, backend, prior, missing, following, prefix):
    """Prove both sides before exposing even the first regenerated observation."""
    schema, vocab = backend.schema, backend.vocab()
    start = _start(plan, available, replay, backend, prior, missing[0], following, prefix)
    if start is None:
        return
    checkpoint, sequence, frame = start
    session = following[0]
    observed_episode = available[following][0].episode_id
    generated = []
    for event in missing:
        picked = match_action(event, frame, schema, vocab)
        if picked is None or not getattr(frame, "relic_digest", None):
            return
        # Use the recording's episode ID for both receipt verification and
        # later scans. The host assigns a different transport ID. Preserve
        # the entire native state and independent relic evidence.
        raw = bytearray(frame.payload)
        struct.pack_into("<i", raw, int(schema.H.EPISODE_ID) * 4, observed_episode)
        payload = bytes(raw)
        digest = hashlib.sha256(payload).hexdigest().upper()
        generated.append((event, DecisionFrame(backend.decode(payload), frame.relic_digest, digest), picked))
        sequence.append(picked)
        frame = replay._native(backend, checkpoint, sequence)
        if frame is None or not verify_state(event.get("after"), frame, schema, vocab):
            return
    if not exact_public_match(frame, available[following][0], schema):
        return
    # Serial numbers belong to Advisor. Do not overwrite a real observation or
    # treat replay frames as live AI answers / valid practice launch targets.
    for n, (event, frame, picked) in enumerate(generated, 1):
        kind = review.kind_key(schema.Kind(frame.kind).name)
        serial = 1_500_000_000 + event["_order"]
        while (session, serial) in plan.frames:
            serial += 1
        key = session, serial
        index = event["_capture"] + n / (len(generated) + 1)
        plan.order[key] = index
        plan.frames[key] = dict(session=session, serial=serial, stream=event["stream"],
                                act=event["act"], floor=event["floor"], kind=kind, _order=index,
                                sha=frame.raw_sha)
        plan.bindings[key] = event, picked
        plan.sources[identity(event)] = key
        plan.synthetic[key] = frame.relic_digest
        plan.restored.add(key)
        del plan.missing[identity(event)]
        available[key] = frame, (ReplayedObservation(bytes(frame.payload)), serial, kind, False)


def recover(plan, available, replay, model, check):
    """Both ends must belong to the same visit. A room save can prove the first input."""
    actions = plan.actions
    i = 0
    while i < len(actions):
        check()
        if identity(actions[i]) not in plan.missing:
            i += 1
            continue
        first = i
        stream, floor = actions[i]["stream"], actions[i]["floor"]
        while (i < len(actions) and identity(actions[i]) in plan.missing
               and (actions[i]["stream"], actions[i]["floor"]) == (stream, floor)):
            i += 1
        if not plan.active(actions[first]):
            continue
        prior = None
        if first and (actions[first - 1]["stream"], actions[first - 1]["floor"]) == (stream, floor):
            prior = plan.sources.get(identity(actions[first - 1]))
            if prior is None:
                continue
        room = sorted((k for k in available if plan.frames[k]["stream"] == stream
                       and plan.frames[k]["floor"] == floor), key=plan.order.__getitem__)
        offset = room.index(prior) + 1 if prior else 0
        if not prior:
            # A combat may precede the first reward. It is not a room input.
            while offset < len(room) and plan.frames[room[offset]].get("kind") in ("COMBAT", "CARDSELECT"):
                offset += 1
        if offset == len(room) or plan.order[room[offset]] <= actions[i - 1]["_capture"]:
            continue
        if prior and prior[0] != room[offset][0]:
            continue
        try:
            _rebuild(plan, available, replay, model(), prior, actions[first:i], room[offset], room[:offset])
        except (OSError, ValueError, KeyError, IndexError, RuntimeError) as exc:
            plan.warn(f"第 {floor} 层缺失局面重放失败（{type(exc).__name__}）。")
