"""Replay legal room actions in an isolated game host using a recorded checkpoint."""
from __future__ import annotations

import base64
from collections import Counter, defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import os
from math import log2, sqrt
from pathlib import Path
from queue import Empty, Queue
from statistics import fmean, stdev
import struct
import subprocess
from threading import Thread

import review
import single_target
from choice_flow import menu_phase

REVISION = 42
SAMPLE_BATCHES = (4, 8, 16, 32)
ENGINE = review.HERE.parent / "replay-engine"
DEATH = object()  # distinct from a model estimate of 0 and a failed draw (None)


class BranchSamples(list):
    """Keep the terminal count attached when a winning target replaces its parent."""
    death_samples = 0

    def add(self, score):
        if score is DEATH:
            self.death_samples += 1
            score = 0.0
        self.append(score)


def supported_gain(scores, option, baseline):
    """Discount a paired advantage for noise. Both halves must agree."""
    gaps = [a - b for a, b in zip(scores[option], scores[baseline])]
    n = len(gaps)
    if min(fmean(gaps[:n//2]), fmean(gaps[n//2:])) <= 0:
        return 0.0
    multiplier = 3 + 0.25 * log2(len(scores) - 1)
    noise = multiplier * stdev(gaps) / sqrt(n)
    mean = fmean(gaps)
    return max(0.0, mean - max(0.001, noise))


def conservative_loss(scores, picked):
    """Only after the full budget, when no unique leader could be established."""
    if (picked not in scores or len(scores) < 3 or
            any(len(values) != SAMPLE_BATCHES[-1] for values in scores.values())):
        return None
    gain = max(supported_gain(scores, i, picked) for i in scores if i != picked)
    return gain or None


def comparison_status(scores, unchanged):
    """A conservative stopping heuristic, not a calibrated confidence interval."""
    n = len(next(iter(scores.values())))
    if unchanged:
        # All branches reproduced their complete visible trajectories under fresh seeds.
        return "stable"
    if n < 8:
        return "uncertain"
    leader = max(scores, key=lambda i: fmean(scores[i]))
    # Check the leader against every rival on the SAME draws. Require both
    # halves to agree and a wider margin when there are many competitors.
    return ("stable" if all(supported_gain(scores, leader, other) > 0
                            for other in scores if other != leader) else "uncertain")


def paired_estimates(source, legal, simulate, minimum=0):
    """Advance one branch per yield, so priority changes and cancellation still work."""
    scores = {i: BranchSamples() for i in legal}
    initial = {}
    unchanged = True
    for sample in range(SAMPLE_BATCHES[-1]):
        seed = int.from_bytes(hashlib.sha256(f"{source}:{sample}".encode()).digest()[:8], "little")
        for index in legal:
            result = simulate(index, seed)
            if result is None:
                # Dropping a failed draw would bias a branch against rare outcomes.
                return "failed", {}
            score, trajectory = result
            scores[index].add(score)
            if sample == 0:
                initial[index] = (score, trajectory)
            elif (score, trajectory) != initial[index]:
                unchanged = False
            yield
        n = sample + 1
        if n in SAMPLE_BATCHES and n >= minimum:
            status = comparison_status(scores, unchanged)
            if status == "stable" or n == SAMPLE_BATCHES[-1]:
                return status, scores


def staged_estimates(source, legal, simulate, plan_for, score_target):
    """Extend all shared branches to the same sample boundary without replaying old draws.

    A revealed random menu has its own sampling origin. Its winner can never
    retroactively improve the operation that rolled this particular menu.
    """
    draws, children = {}, {}

    def parent(index, seed):
        if (index, seed) not in draws:
            draws[index, seed] = simulate(index, seed)
        return draws[index, seed]

    minimum = 0
    while True:
        status, scores = yield from paired_estimates(source, legal, parent, minimum)
        if not scores:
            return "failed", {}, {}
        n = len(scores[legal[0]])
        details = {}
        extend = n
        for index in legal:
            plan = plan_for(index)
            if plan is None:
                continue
            ai, target, labels, candidates, conditional = plan
            child_source = f"{source}:target:{index}" if conditional else source

            def play_card(card, seed):
                if not conditional:
                    result = parent(index, seed)
                    if result is None or card == ai:
                        return result
                    # New samples may reveal a different menu. Stop forcing row
                    # numbers across menus and rebuild the plan on the next pass.
                    if plan_for(index) != plan:
                        return None
                key = index, card, seed, conditional
                if key not in children:
                    children[key] = score_target(index, card, seed, conditional)
                return children[key]

            state, values = yield from paired_estimates(child_source, candidates, play_card,
                                                        0 if conditional else n)
            if not conditional and plan_for(index) != plan:
                extend = next(size for size in SAMPLE_BATCHES if size > n)
                break
            if not values:
                return "failed", {}, {}
            if not conditional and len(values[ai]) > n:
                extend = len(values[ai])
                break
            margin = conservative_loss(values, target) if state == "uncertain" else None
            detail = single_target.summarize(values, target, ai, labels, state, margin, conditional)
            details[index] = detail
            if not conditional and state == "stable":
                scores[index] = values[detail["targets"][0]["action"]]
        if extend == n:
            if details and n > SAMPLE_BATCHES[0]:
                status = comparison_status(scores, False)
                if status == "uncertain" and n < SAMPLE_BATCHES[-1]:
                    extend = next(size for size in SAMPLE_BATCHES if size > n)
            if extend == n:
                return status, scores, details
        minimum = extend


def consistent_gold_gain(deltas, samples):
    """Annotate a gain only if every completed draw shows the same positive net change."""
    if not samples or len(deltas) != samples or len(set(deltas)) != 1:
        return None
    gain = deltas[0]
    return gain if gain is not None and gain > 0 else None


def archive_for(run, *, root=None):
    seed, started = run.get("seed"), run.get("start_time")
    if not isinstance(seed, str) or not isinstance(started, int):
        return None
    key = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16].upper()
    directory = (root if root is not None else review.OUTPUT) / "checkpoints" / f"{started}-{key}"
    return directory if directory.is_dir() else None


def available(run, engine=None):
    engine = engine or ENGINE
    return (engine / "dotnet/dotnet.exe").is_file() and (engine / "host/SpireHost.dll").is_file() and archive_for(run) is not None


def decode_response(response):
    if response.get("error"):
        return None
    if response.get("death") is True:
        return DEATH if "frame" in response and response["frame"] is None else None
    return base64.b64decode(response["frame"], validate=True) if response.get("frame") else None


class ReplayProcess:
    def __init__(self, directory):
        self.directory = directory
        self.process = None
        self.failed = False
        self.error = ""

    def _start(self):
        self.messages = Queue()
        self.diagnostics = deque(maxlen=8)
        environment = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith(("STEAM", "DOTNET_", "CORECLR_", "COMPLUS_"))}
        environment["SPIREHOST_GAME_DIR"] = str(self.directory / "game")
        self.process = subprocess.Popen(
            [str(self.directory / "dotnet/dotnet.exe"), str(self.directory / "host/SpireHost.dll"), "--room-replay-serve"],
            cwd=self.directory, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        Thread(target=self._read, args=(self.process.stdout, self.messages), daemon=True).start()
        Thread(target=self._read_diagnostics, args=(self.process.stderr, self.diagnostics), daemon=True).start()

    @staticmethod
    def _read(stream, messages):
        try:
            for line in stream:
                if line.startswith("@room-replay "):
                    messages.put(line[len("@room-replay "):])
        finally:
            messages.put(None)

    @staticmethod
    def _read_diagnostics(stream, buffer):
        for line in stream:
            buffer.append(line.strip()[:300])

    def request(self, file, actions, flags, fork=-1, seed=0, disabled_melted=(), counter_states=(), page_number=None):
        if self.failed:
            raise RuntimeError("房间重放进程已停止")
        command = dict(save=str(file), actions=actions, flags=flags & 0xFFFFFFFF, fork=fork, seed=seed,
                       disabledMelted=disabled_melted, counterStates=counter_states, pageNumber=page_number)
        try:
            if self.process is None:
                self._start()
            self.process.stdin.write(json.dumps(command) + "\n")
            self.process.stdin.flush()
            response = self.messages.get(timeout=45)
            if response is None:
                raise EOFError
            response = json.loads(response)
            self.evidence = response.get("evidence")
            return decode_response(response)
        except (OSError, Empty, EOFError, ValueError) as exc:
            self.failed = True
            status = self.process.poll() if self.process is not None else None
            if status is None and isinstance(exc, EOFError) and self.process is not None:
                with suppress(subprocess.TimeoutExpired):
                    status = self.process.wait(timeout=0.3)
            detail = f"退出代码 0x{status & 0xffffffff:08X}" if status else "等待重放响应超时" if isinstance(exc, Empty) else str(exc)
            if fatal := next((line for line in reversed(getattr(self, "diagnostics", ()))
                              if line.startswith("SPIREHOST_FATAL ")), ""):
                detail = fatal.removeprefix("SPIREHOST_FATAL ")
            self.error = f"房间重放进程失去连接（{detail or '未返回结果'}）"
            self.close()
            raise RuntimeError(self.error) from None

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        with suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        with suppress(OSError):
            process.stdout.close()
            process.stderr.close()


def trailer_entries(frame, schema):
    """Directory entries of the trailer tables that follow the 16 base tables."""
    tail = max((int(row[3]) + int(row[1]) * int(row[2]) * 4 for row in frame.directory), default=schema.DATA_OFFSET)
    entries = []
    for _ in range(int(frame.header[schema.H.N_TABLES]) - schema.N_TABLES):
        kind, rows, columns, offset, checksum = struct.unpack_from("<iiiiI", frame.payload, tail)
        entries.append((int(kind), int(rows), int(columns), int(offset), int(checksum)))
        tail = offset + rows * columns * 4
    return entries


def complete_layout(frame, reference, schema):
    return [(k, c) for k, _, c, _, _ in trailer_entries(frame, schema)] == [
        (k, c) for k, _, c, _, _ in trailer_entries(reference, schema)]


def public_key(frame, schema, *, omit_prompt_source=False):
    """Index candidates by their public state. Final matches verify the entire frame."""
    start = schema.GLOBAL_OFFSET
    fields = frame.payload[start:start + 4 * len(frame.gvals)]
    if omit_prompt_source:
        fields = bytearray(fields)
        for field in (schema.G.PROMPT_SOURCE_CAT, schema.G.PROMPT_SOURCE_ID):
            struct.pack_into("<i", fields, int(field) * 4, 0)
    digest = hashlib.sha256(fields)
    for table, rows, columns, _, _ in frame.directory:
        if rows:
            digest.update(struct.pack("<iii", int(table), int(rows), int(columns)))
            values = frame.table(int(table))
            digest.update(values.tobytes())
    return digest.digest()


def trace_keys(trace, schema):
    """An older recorder may omit the source of a card-selection prompt."""
    return [(public_key(frame, schema),
             frame.kind == schema.Kind.CARD_SELECT
             and frame.gvals[schema.G.PROMPT_SOURCE_CAT] == 0
             and frame.gvals[schema.G.PROMPT_SOURCE_ID] == 0)
            for _, frame, _ in trace]


def trace_positions(frame, keys, schema, start=0):
    exact = public_key(frame, schema)
    prompt = public_key(frame, schema, omit_prompt_source=True) if frame.kind == schema.Kind.CARD_SELECT else None
    return (i for i in range(start, len(keys))
            if keys[i][0] == exact or (keys[i][1] and keys[i][0] == prompt))


def next_trace_position(frame, trace, keys, schema, start, returns=()):
    matches = trace_positions(frame, keys, schema, start)
    position = next(matches, None)
    if position is None or frame.kind != schema.Kind.REWARD:
        return position
    # The UI can close and reopen the same reward screen without taking a reward.
    # Follow its recorded action after any unlogged view changes on the same floor.
    floor = frame.gvals[schema.G.TOTAL_FLOOR]
    seats = frame.table(schema.Table.SEATS)
    for later in matches:
        cursor = position
        while cursor < later:
            if cursor + 2 <= later and trace[cursor + 1][0] in returns:
                cursor += 2
                continue
            _, recorded, action = trace[cursor]
            other_seats = recorded.table(schema.Table.SEATS)
            if (action >= 0 or recorded.gvals[schema.G.TOTAL_FLOOR] != floor or
                    recorded.kind not in (schema.Kind.REWARD, schema.Kind.MAP) or
                    other_seats.shape != seats.shape or not (other_seats == seats).all()):
                break
            cursor += 1
        if cursor < later:
            break
        position = later
    return position


def exact_public_match(frame, recorded, schema):
    if frame.vocab_hash != recorded.vocab_hash or frame.kind != recorded.kind:
        return False
    if not frame.gvals[schema.G.IN_COMBAT]:
        evidence = getattr(frame, "relic_digest", None)
        if not evidence or evidence != getattr(recorded, "relic_digest", None):
            return False
    # Directory, hashes, all rows and every auxiliary table are inside this range.
    return frame.payload[schema.GLOBAL_OFFSET:] == recorded.payload[schema.GLOBAL_OFFSET:]


def _committed_redraw(frame, trace, position, schema, journal, session):
    """Advance the replay cursor only. Keep every observation in the model history."""
    if (journal is None or trace[position][2] != -1 or frame.gvals[schema.G.IN_COMBAT]
            or frame.kind == schema.Kind.REWARD):
        return position
    act, floor = frame.gvals[schema.G.ACT_INDEX], frame.gvals[schema.G.TOTAL_FLOOR]
    first = previous = None
    for i in range(position, len(trace)):
        serial, recorded, action = trace[i]
        key = session, serial
        meta = journal.frames.get(key)
        if (not meta or key in journal.synthetic or key in journal.blocked or key in journal.children
                or key in journal.conflicts or (meta.get("act"), meta.get("floor")) != (act, floor)
                or not journal.active(meta) or not exact_public_match(frame, recorded, schema)):
            break
        if first is None:
            first = meta
        elif (meta["stream"] != first["stream"] or meta.get("prev_action") != -1
              or meta["_order"] <= previous["_order"]
              or any(e["type"] != "save" for e in journal.events[previous["_order"] + 1:meta["_order"]])):
            break
        previous = meta
        if key in journal.bindings:
            event, picked = journal.bindings[key]
            # A receipt may be written after its child menus. Check input cursors
            # as well as the persisted events between these two observations.
            if ((event["stream"], event["act"], event["floor"]) == (first["stream"], act, floor)
                    and event["_capture"] == meta["_order"]
                    and 0 <= action == picked < frame.n_actions
                    and not any(first["_order"] <= e["_capture"] <= event["_capture"]
                                and e["_order"] != event["_order"] for e in journal.actions)):
                return i
            break
        if action != -1:
            break
    return position


@dataclass(frozen=True)
class ReplayStart:
    path: Path
    disabled_melted: tuple
    counter_states: tuple = ()
    page_number: dict | None = None


def room_entry(initial, trace, schema):
    """Never borrow evidence from a later visit to the same screen."""
    floor = initial.gvals[schema.G.TOTAL_FLOOR]
    return next((f for _, f, _ in trace if f.gvals[schema.G.TOTAL_FLOOR] == floor
                 and f.kind == initial.kind), None)


def _shared_numbers(entry, s):
    """Candidate description numbers appear once on every button. The host
    must separately prove ownership by PageVars, never a button's own Vars."""
    o, v = s.OptionCol, s.VarCol
    options = entry.table(s.Table.OPTIONS)
    if len(options) < 2 or any(r[o.KIND] != s.OptionKind.EVENT_OPTION or r[o.SEAT] != 0 for r in options):
        return
    groups = defaultdict(list)
    for index, row in enumerate(entry.table(s.Table.VARS)):
        if row[v.OWNER_TABLE] == s.Table.OPTIONS:
            groups[int(row[v.VAR_ID])].append((index, row))
    for token, rows in groups.items():
        if token <= 1 or len(rows) != len(options):
            continue
        value = int(rows[0][1][v.SHOWN])
        if all(row[v.OWNER_ROW] == i and row[v.TARGET_ROW] == -1 and row[v.FLAGS] == s.VarFlag.LOCSTRING
               and row[v.SHOWN] == row[v.BASE] == row[v.ENCHANTED] == value
               and opt[o.VAR_OFF] <= index < opt[o.VAR_OFF] + opt[o.VAR_CNT]
               for i, (opt, (index, row)) in enumerate(zip(options, rows))):
            yield token, value, [index for index, _ in rows]


def event_page_number(initial, entry, schema, vocab, reload_entry, *, counter_states=()):
    """Require two independent loads that differ only in one printed number."""
    from branch_frames import pack
    s, v = schema, schema.VarCol
    digest = getattr(entry, "relic_digest", None)
    if (not digest or entry.kind != s.Kind.EVENT or entry.gvals[s.G.N_SEATS] != 1
            or entry.gvals[s.G.IN_COMBAT] or entry.gvals[s.G.EVENT_ID] <= 1
            or entry.gvals[s.G.EVENT_PAGE_KEY] <= 1):
        return None
    body = entry.payload[s.GLOBAL_OFFSET:]

    def printed(frame, indices, value):
        if (getattr(frame, "relic_digest", None) != digest or frame.kind != entry.kind
                or frame.vocab_hash != entry.vocab_hash or frame.catalog_hash != entry.catalog_hash):
            return None
        table = frame.table(s.Table.VARS)
        if table.shape != entry.table(s.Table.VARS).shape:
            return None
        values = table[indices, v.SHOWN:v.ENCHANTED + 1]
        if not (values == values[0, 0]).all():
            return None
        # Test a copy only. Compare all remaining bytes, including trailers.
        # Both loads must exhibit the same independently eligible status changes.
        if counter_states and _counter_candidates(frame, entry, s, vocab) != counter_states:
            return None
        tables = _comparison_tables(frame, entry, s, counter_states)
        tables[s.Table.VARS] = table.copy()
        tables[s.Table.VARS][indices, v.SHOWN:v.ENCHANTED + 1] = value
        if pack(frame, tables)[s.GLOBAL_OFFSET:] == body:
            return int(values[0, 0])
        return None

    for token, value, indices in _shared_numbers(entry, s):
        first = printed(initial, indices, value)
        if first is None:
            continue
        # Even the first load can coincide with the recording by chance.
        second = printed(reload_entry(), indices, value)
        if second == first and first != value:
            second = printed(reload_entry(), indices, value)
        if second is not None and first != second:
            return dict(eventId=vocab.name("event", int(entry.gvals[s.G.EVENT_ID])),
                        pageKey=vocab.name("event_page", int(entry.gvals[s.G.EVENT_PAGE_KEY])),
                        key=vocab.name("var_name", token), value=value, digest=digest,
                        bodySha=hashlib.sha256(body).hexdigest().upper())
    return None


def _counter_candidates(initial, entry, schema, vocab):
    """Identify allowed transitions. Callers still have to compare the entire entry."""
    digest = getattr(initial, "relic_digest", None)
    if (not digest or digest != getattr(entry, "relic_digest", None)
            or initial.vocab_hash != entry.vocab_hash or initial.catalog_hash != entry.catalog_hash
            or initial.kind != entry.kind
            or initial.gvals[schema.G.IN_COMBAT] or initial.gvals[schema.G.N_SEATS] != 1):
        return ()
    col = schema.RelicCol
    rows, observed = initial.table(schema.Table.RELICS), entry.table(schema.Table.RELICS)
    if rows.shape != observed.shape:
        return ()
    positions = [int(row[col.POS]) for row in rows if row[col.ZONE] == schema.ItemZone.OWNED]
    if sorted(positions) != list(range(len(positions))):
        return ()
    states = []
    for row, recorded in zip(rows, observed):
        if row[col.STATUS] == recorded[col.STATUS]:
            continue
        was = vocab.name("enum:RelicStatus", int(row[col.STATUS]))
        status = vocab.name("enum:RelicStatus", int(recorded[col.STATUS]))
        counter = int(row[col.COUNTER])
        activation = counter >= 0 and {was, status} == {"Normal", "Active"}
        disabled = counter == -1 and was == "Normal" and status == "Disabled"
        if (row[col.ZONE] != schema.ItemZone.OWNED or row[col.SEAT] != 0
                or int(row[col.FLAGS]) & (schema.RelicFlag.MELTED | schema.RelicFlag.USED_UP)
                or not (activation or disabled)):
            return ()
        states.append(dict(pos=int(row[col.POS]), id=vocab.name("relic", int(row[col.RELIC_ID])),
                           counter=counter, was=was, status=status, digest=digest))
    return tuple(states)


def _comparison_tables(frame, entry, s, states):
    tables = {k: frame.table(k) for k in s.Table}
    if states:
        rows = tables[s.Table.RELICS] = tables[s.Table.RELICS].copy()
        rows[:, s.RelicCol.STATUS] = entry.table(s.Table.RELICS)[:, s.RelicCol.STATUS]
    return tables


def counter_activation_states(initial, entry, schema, vocab):
    """Restore runtime indicators omitted by saves, only on otherwise identical entries."""
    states = _counter_candidates(initial, entry, schema, vocab)
    if not states:
        return ()
    # Comparison only. The host must reproduce the entire recorded frame itself.
    from branch_frames import pack
    tables = _comparison_tables(initial, entry, schema, states)
    if pack(initial, tables)[schema.GLOBAL_OFFSET:] != entry.payload[schema.GLOBAL_OFFSET:]:
        return ()
    return states


def disabled_melted_slots(initial, trace, schema, vocab):
    """Read the transient status only from a certified pre-choice room entry."""
    digest = getattr(initial, "relic_digest", None)
    if not digest:
        return ()
    col = schema.RelicCol
    mask = schema.RelicFlag.WAX | schema.RelicFlag.MELTED
    entry = room_entry(initial, trace, schema)
    if getattr(entry, "relic_digest", None) != digest:
        return ()
    return tuple(dict(pos=int(row[col.POS]), id=vocab.name("relic", int(row[col.RELIC_ID])))
                 for row in entry.table(schema.Table.RELICS)
                 if row[col.ZONE] == schema.ItemZone.OWNED and int(row[col.FLAGS]) & mask == mask
                 and vocab.name("enum:RelicStatus", int(row[col.STATUS])) == "Disabled")


class RoomReplay:
    def __init__(self, run, engine=None, desktop=False):
        self.directory = archive_for(run)
        if desktop:
            from replay_desktop import DesktopReplay

            self.client = DesktopReplay(engine or ENGINE)
        else:
            self.client = ReplayProcess(engine or ENGINE)
        self.ledger = None
        self.deep_source = None
        self.check_cancelled = lambda: None
        self.floors = {}
        self.checkpoints = defaultdict(list)
        if self.directory is not None:
            for file in sorted(self.directory.glob("act-*-room-*-*.save")):
                _, act, _, room, *_ = file.name.split("-")
                if act.isdecimal() and room.isdecimal():
                    self.checkpoints[int(act), int(room)].append(file)

    def close(self):
        self.client.close()

    def _native(self, backend, file, actions, fork=-1, seed=0):
        self.check_cancelled()
        start = file if isinstance(file, ReplayStart) else ReplayStart(file, ())
        payload = self.client.request(start.path, actions, int(backend.engine.model.reset_flags), fork, seed,
                                      start.disabled_melted, start.counter_states, start.page_number)
        self.check_cancelled()
        if payload is DEATH:
            return DEATH if 0 <= fork < len(actions) else None
        if payload is None:
            return None
        from reward_actions import certified_frame
        return certified_frame(backend.decode(payload), getattr(self.client, "evidence", None), backend)

    def _trace(self, backend, folder, entries, logs, floor):
        key = folder.name, floor
        if key not in self.floors:
            self.floors[key] = [(serial, frame, action) for serial, _, _, frame, _, action
                               in review.recorded_decisions(folder, entries, backend, logs,
                                                               ledger=self.ledger, vocab=backend.vocab())]
        return self.floors[key]

    @staticmethod
    def _segment(trace, end, start=None):
        # Restored observations have their own serials. Only list order encodes time.
        ids = {entry[0]: i for i, entry in enumerate(trace)}
        if end not in ids or start is not None and start not in ids:
            return []
        return trace[ids.get(start, -1) + 1:ids[end] + 1]

    def _locate(self, backend, target, observed, folder, entries, logs):
        s = backend.schema
        floor = int(target.gvals[s.G.TOTAL_FLOOR])
        act, room = int(target.gvals[s.G.ACT_INDEX]) + 1, int(target.gvals[s.G.ACT_FLOOR])
        trace = self._segment(self._trace(backend, folder, entries, logs, floor), observed["serial"])
        if not trace or trace[-1][0] != observed["serial"]:
            return None
        keys = trace_keys(trace, s)
        reward = observed["kind"] == "CARDREWARD"
        # The game exposes both zero- and one-based room counters at different boundaries.
        files = [file for index in (room, room + 1, room - 1) for file in self.checkpoints[act, index]]
        journal = getattr(self.ledger, "journal", None)
        if journal is not None:
            files = journal.checkpoints(files, (folder.name, observed["serial"]))
        files.sort(key=lambda file: reward != ("-finished-room-" in file.name))
        for path in files:
            file = path
            initial = self._native(backend, file, [])
            if initial is None:
                continue
            slots = disabled_melted_slots(initial, trace, s, backend.vocab())
            if slots:
                # Keep this evidence scoped to this job, including every counterfactual fork.
                file = ReplayStart(path, slots)
                initial = self._native(backend, file, [])
                if initial is None:
                    continue
            entry = room_entry(initial, trace, s)
            number = None
            counters = ()
            if initial.kind == s.Kind.EVENT and entry is not None and journal is not None:
                sn = next(sn for sn, frame, _ in trace if frame is entry)
                key = folder.name, sn
                if key in journal.frames and key not in journal.synthetic:
                    counters = _counter_candidates(initial, entry, s, backend.vocab())
                    number = event_page_number(initial, entry, s, backend.vocab(),
                                               lambda: self._native(backend, file, []), counter_states=counters)
                    if number and number["bodySha"] != journal.frames[key].get("bodySha"):
                        continue
            if not number:
                counters = counter_activation_states(initial, entry, s, backend.vocab())
            if counters or number:
                file = ReplayStart(path, slots, counters, number)
                initial = self._native(backend, file, [])
                if initial is None or not exact_public_match(initial, entry, s):
                    continue
            reached = self._follow_trace(backend, file, [], initial, trace, keys, target=target, session=folder.name)
            if reached is not None and exact_public_match(reached[0], target, s):
                return file, reached[1]
        return None

    def _follow_trace(self, backend, file, prefix, current, trace, keys, target=None, *, session=None):
        s = backend.schema
        journal = getattr(self.ledger, "journal", None)
        returns = review.reward_return_visits(trace, s)
        if target is not None and exact_public_match(current, target, s):
            return current, prefix
        position = (next_trace_position(current, trace, keys, s, 0, returns) if current.kind == s.Kind.REWARD
                    else max(trace_positions(current, keys, s), default=None))
        if position is None:
            return None
        while position < len(keys) - 1:
            action = trace[position][2]
            if 0 <= action < current.n_actions:
                options = [action]
            elif journal is not None and current.n_actions > 1:
                # An uncommitted overlay can close. Never discover a purchase or
                # another player decision by enumerating counterfactual branches.
                options = [i for i, row in enumerate(current.table(s.Table.ACTIONS))
                           if row[s.ActionCol.VERB] in (s.Verb.CANCEL, s.Verb.PROCEED)]
            else:
                options = range(current.n_actions)
            matches = []
            for index in options:
                frame = self._native(backend, file, [*prefix, index])
                if frame is None:
                    continue
                next_position = next_trace_position(frame, trace, keys, s, position + 1, returns)
                if next_position is not None:
                    matches.append((next_position, index, frame))
            if len(matches) != 1:
                return None
            position, index, frame = matches[0]
            prefix.append(index)
            current = frame
            if target is not None and exact_public_match(current, target, s):
                return current, prefix
            position = _committed_redraw(current, trace, position, s, journal, session)
        return current, prefix

    def choices(self, backend, pending, following, session, serial, expected, folder, entries, logs):
        from review_nodes import clean_choice, deck_changes

        before, picked, labels, observed, context = pending
        s = backend.schema
        legal = review.room_choice_actions(before, s)
        if picked not in legal:
            return []
        if len(legal) < 2 and not any(
                single_target.options(f, s) for _, f, _ in self._segment(
                    self._trace(backend, folder, entries, logs, observed["floor"]), serial, observed["serial"])[:-1]):
            return []
        observed["alternatives_blocked"] = True
        if not getattr(before, "relic_digest", None):
            observed["replay_status"] = "缺少本次选择的遗物状态记录，备选未估值"
            return []
        observed["replay_status"] = "正在核对选择前的局面"
        location = self._locate(backend, before, observed, folder, entries, logs)
        yield
        if location is None:
            observed["replay_status"] = "选择前的遗物状态或局面未与录像对齐，备选未估值"
            return []
        file, prefix = location
        # The verified path skips abandoned previews. Never take the first click from the log.
        actual_path = [*prefix, picked]
        actual = self._reach_recorded_result(backend, file, actual_path, following,
                                             folder, entries, logs, observed, serial)
        if actual is None:
            observed["replay_status"] = "实选结果与录像不一致"
            return []
        names = review.game_choice_titles(backend.mod.parent.parent)
        vocab = backend.vocab()

        titles = {}
        for index in legal:
            recorded_label = labels.get(index, "")
            if not recorded_label or recorded_label.startswith("选择选项 #"):
                recorded_label = self._label(backend, before, index, names, vocab)
            titles[index] = clean_choice(recorded_label)
        repeats = Counter(titles.values())
        key = f"{session}:native:{observed['serial']}"
        backend.engine.games[key] = context
        try:
            real_payload = bytes(actual.payload)
            real_eval = backend.evaluate(backend.decode(real_payload), real_payload, key, serial, picked, True, expected)
            played_win = review.probability(real_eval.get("pwin"))
            if played_win is None or real_eval.get("model") != observed["model"]:
                observed["replay_status"] = "当前模型无法读取重放结果"
                return []
            observed["actual_win"] = played_win
            observed["replay_status"] = "正在比较各项预计胜率"
            # Only identical peek calls within this frozen decision context can be reused.
            cache = {}
            continuations = defaultdict(set)
            menus = {}
            varied = set()
            played_menu = None
            if len(actual_path) > len(prefix) + 1:
                prompt = self._native(backend, file, [*prefix, picked])
                if prompt is None:
                    observed["replay_status"] = "无法核实后续选择"
                    return []
                if single_target.options(prompt, s):
                    played_menu = prompt
            deep = self.deep_source == observed["id"]

            def inspect_menu(index, frame, decision):
                if index not in menus:
                    menus[index] = (frame, decision)
                else:
                    first, ai = menus[index]
                    if (decision != ai or (first is None) != (frame is None)
                            or first is not None and not exact_public_match(frame, first, s)):
                        varied.add(index)

            gold_deltas = defaultdict(list)

            def record_result(index, frame, nested):
                seats = frame.table(s.Table.SEATS)
                if len(seats) == 1 and observed.get("gold") is not None:
                    gold_deltas[index].append(int(seats[0, s.SeatCol.GOLD]) - observed["gold"])
                if nested:
                    changes = deck_changes(observed, review.room_inventory(frame, s, vocab, names))
                    continuations[index].add("、".join(changes))

            rounds = 0

            def simulate(index, seed):
                nonlocal rounds
                if index == legal[0]:
                    rounds += 1
                    observed["replay_status"] = f"正在比较预计胜率 · 第 {rounds} 组"
                return self._score_branch(backend, file, prefix, index, seed, following, key, serial,
                                          expected, observed["model"], cache, before, record_result, inspect_menu)

            plans = {}

            def plan_for(index):
                cache_key = index, index in varied
                if cache_key in plans:
                    return plans[cache_key]
                menu, ai = menus.get(index, (None, None))
                target = None
                conditional = index in varied
                if index == picked:
                    if played_menu is None:
                        return None
                    target = actual_path[len(prefix) + 1]
                    if menu is None or not exact_public_match(played_menu, menu, s):
                        conditional = True
                    menu = played_menu
                elif conditional or menu is None:
                    return None
                targets = single_target.options(menu, s)
                if conditional:
                    payload = bytes(menu.payload)
                    result = backend.evaluate(backend.decode(payload), payload, key, serial, index, True, expected)
                    ai = single_target.policy(result, targets) if result.get("model") == observed["model"] else None
                if ai not in targets or (index == picked and target not in targets):
                    raise ValueError("无法核实单张选牌的实选或 AI 首选")
                labels_by_card = single_target.labels(menu, targets, s, vocab, names)
                candidates = targets if deep else [i for i in targets if i in (target, ai)]
                plans[cache_key] = (ai, target, labels_by_card, candidates, conditional)
                return plans[cache_key]

            def score_target(index, card, seed, conditional):
                size = len(plans[index, index in varied][3])
                observed["replay_status"] = f"正在比较 {size} 个单张目标"
                return self._score_branch(backend, file, [*prefix, index], card, seed, following,
                                          key, serial, expected, observed["model"], cache, before,
                                          completing_target=True, fork_at=None if conditional else len(prefix))

            status, scores, details = yield from staged_estimates(
                observed["id"], legal, simulate, plan_for, score_target)
            if status == "uncertain":
                loss = conservative_loss(scores, picked)
                if loss is not None:
                    status = "conservative"
                    observed["conservative_loss"] = loss
            observed["comparison"] = status
            observed["alternatives_blocked"] = not scores
            observed["replay_status"] = "" if scores else "部分模拟未完成，无法比较预计胜率"
            choices = []
            for index in legal:
                label = titles[index]
                if repeats[label] > 1:
                    label = f"{label}（选项 {index + 1}）"
                values = scores.get(index, [])
                # Only identical complete trajectories may supply a single concrete follow-up.
                if index not in details and len(values) == SAMPLE_BATCHES[0] and len(continuations[index]) == 1:
                    change = next(iter(continuations[index]))
                    if change:
                        label += " · 模拟" + change
                choices.append(dict(label=label, action=index, ai=index == observed.get("ai_action"),
                                    win=fmean(values) if values else None,
                                    played=index == picked, replay_samples=len(values),
                                    death_samples=values.death_samples if values else 0,
                                    gold_gain=consistent_gold_gain(gold_deltas[index], len(values)),
                                    **details.get(index, {})))
            return sorted(choices, key=lambda item: item["win"] or 0, reverse=True)
        finally:
            backend.engine.games.pop(key, None)

    def _reach_recorded_result(self, backend, file, prefix, following, folder, entries, logs, observed, serial):
        schema = backend.schema
        trace = self._segment(self._trace(backend, folder, entries, logs, observed["floor"]),
                              serial, observed["serial"])
        keys = trace_keys(trace, schema)
        for _ in range(8):
            frame = self._native(backend, file, prefix)
            if frame is None:
                return None
            if exact_public_match(frame, following, schema):
                return frame
            if keys and keys[-1][0] == public_key(following, schema) and next(trace_positions(frame, keys, schema), None) is not None:
                reached = self._follow_trace(backend, file, prefix, frame, trace, keys, session=folder.name)
                if reached is not None and exact_public_match(reached[0], following, schema):
                    return reached[0]
                return None
            if frame.n_actions != 1 or int(frame.gvals[schema.G.TOTAL_FLOOR]) != int(following.gvals[schema.G.TOTAL_FLOOR]):
                return None
            prefix.append(0)
        return None

    @staticmethod
    def _label(backend, frame, index, names, vocab):
        s = backend.schema
        action = frame.table(s.Table.ACTIONS)[index]
        if action[s.ActionCol.VERB] == s.Verb.PROCEED:
            return "离开火堆" if frame.kind == s.Kind.REST else "离开商店"
        if frame.kind == s.Kind.REST:
            option = frame.table(s.Table.OPTIONS)[action[s.ActionCol.SRC_ROW]]
            name = vocab.name("rest_option", int(option[s.OptionCol.KEY_ID]))
            return {"HEAL": "睡觉", "SMITH": "升级卡牌"}.get(name, review.asset_name(name))
        return review.branch_label(frame, index, s, vocab, names)

    def _score_branch(self, backend, file, prefix, index, seed, reference, key, serial, expected, model, cache, origin,
                      record_result=None, inspect_menu=None, completing_target=False, fork_at=None):
        s = backend.schema
        actions = [*prefix, index]
        trajectory = []
        reward_visits = defaultdict(set)
        cancelling = False
        # Bound runaway simulations. Only an actual outcome can supply a score.
        for _ in range(64):
            frame = self._native(backend, file, actions, fork=len(prefix) if fork_at is None else fork_at, seed=seed)
            if frame is DEATH:
                if not trajectory and inspect_menu:
                    inspect_menu(index, None, None)
                return DEATH, trajectory
            if frame is None:
                return None
            phase = menu_phase(origin.kind, frame, s)
            if phase == "unsupported" or cancelling and exact_public_match(frame, origin, s):
                return None
            if (not complete_layout(frame, reference, s) or
                    (not frame.gvals[s.G.IN_COMBAT] and not getattr(frame, "relic_digest", None))):
                return None
            payload = bytes(frame.payload)
            # HOST_US is the duration of encoding the observation. Ignore ONLY
            # this transport field for reuse, never edit the payload sent to Advisor.
            timing = int(s.H.HOST_US) * 4
            digest = hashlib.sha256(payload[:timing] + payload[timing + 4:]).digest()
            identity = (actions[-1], digest, getattr(frame, "relic_digest", None))
            trajectory.append(identity)
            result = cache.get(identity)
            if result is None:
                result = backend.evaluate(backend.decode(payload), payload, key, serial, actions[-1], True, expected)
                if len(cache) < 128:
                    cache[identity] = result
            if result.get("model") != model:
                return None
            targets = single_target.options(frame, s) if len(trajectory) == 1 and inspect_menu else []
            if len(trajectory) == 1 and inspect_menu:
                inspect_menu(index, frame if targets else None, single_target.policy(result, targets))
            if phase == "settled":
                if record_result is not None:
                    record_result(index, frame, len(trajectory) > 1)
                score = review.probability(result.get("pwin"))
                return (score, trajectory) if score is not None else None
            # Skipping a card can re-open the very same reward list. Do not
            # repeatedly open an unchanged offer with the same frozen policy.
            tried = reward_visits[public_key(frame, s), frame.relic_digest] if frame.kind == s.Kind.REWARD else None
            decision = next((option["row"] for option in result.get("actions", ())
                             if not option.get("banned") and (not tried or option["row"] not in tried)), None)
            if targets:
                decision = single_target.policy(result, targets)
                completing_target = True
            elif completing_target and frame.kind in (s.Kind.CARD_SELECT, s.Kind.CONFIRM):
                # A selected deck card can require a separate confirmation. Never
                # let the policy cancel it and score the return to the opening menu.
                confirm = [i for i, a in enumerate(frame.table(s.Table.ACTIONS))
                           if a[s.ActionCol.VERB] == s.Verb.CONFIRM_SELECTION]
                if len(confirm) != 1:
                    return None
                decision = confirm[0]
                completing_target = False
            else:
                completing_target = False
            if not isinstance(decision, int) or not 0 <= decision < frame.n_actions:
                return None
            cancelling = (frame.kind in (s.Kind.CARD_SELECT, s.Kind.CONFIRM)
                          and frame.table(s.Table.ACTIONS)[decision, s.ActionCol.VERB] == s.Verb.CANCEL)
            if tried is not None:
                tried.add(decision)
            actions.append(decision)
        return None
