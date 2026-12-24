"""Instrumentation for standalone regression runs only, never shipped in the mod."""
from __future__ import annotations

import functools
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter

_stream = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(payload, schema):
    # The host records its own encoding duration in this one header word.
    at = 4 * int(schema.H.HOST_US)
    return hashlib.sha256(bytes(payload[:at]) + bytes(payload[at + 4:])).hexdigest()


def install():
    global _stream
    if _stream is not None:
        return
    import review
    import room_replay
    import replay_desktop
    destination = Path(os.environ["SPIRE_REVIEW_PROBE_DIR"])
    _stream = (destination / f"events-{os.getpid()}.jsonl").open("x", encoding="utf-8", buffering=1)

    def log(kind, start, key, value):
        _stream.write(canonical([kind, round(perf_counter() - start, 7), key, value]) + "\n")

    def measure(cls, attribute, describe):
        original = getattr(cls, attribute)

        @functools.wraps(original)
        def traced(*args, **kwargs):
            start = perf_counter()
            result = original(*args, **kwargs)
            key, value = describe(result, *args, **kwargs)
            log(attribute, start, key, value)
            return result

        setattr(cls, attribute, traced)

    def inference(output, backend, frame, payload, session, serial, previous, automatic, expected):
        key = [session, serial, previous, bool(automatic), expected, digest(payload, backend.schema)]
        return key, [output.get("model"), output.get("pwin"), output.get("notes"),
                     [[a.get("row"), bool(a.get("banned"))] for a in output.get("actions", ())]]

    def native(frame, replay, backend, file, actions, fork=-1, seed=0):
        start = file if isinstance(file, room_replay.ReplayStart) else room_replay.ReplayStart(file, ())
        key = [start.path.name, list(actions), fork, seed, start.disabled_melted, start.counter_states, start.page_number]
        value = None if frame is None else [digest(frame.payload, backend.schema), getattr(frame, "relic_digest", None)]
        return key, value

    def sample(output, replay, backend, file, prefix, index, seed, reference, key, serial,
               expected, model, cache, *rest, **kwargs):
        identity = [key, serial, list(prefix), index, seed, kwargs.get("fork_at"),
                    kwargs.get("completing_target", False)]
        value = None
        if output is not None:
            score, trajectory = output
            value = [score, [[i, d.hex(), relic] for i, d, relic in trajectory]]
        return identity, value

    def request(output, client, file, actions, flags, fork=-1, seed=0, disabled_melted=(), counter_states=(), page_number=None):
        return [file.name, list(actions), flags, fork, seed, disabled_melted, counter_states, page_number], client.evidence

    measure(review.SpireNetBackend, "evaluate", inference)
    measure(room_replay.RoomReplay, "_native", native)
    measure(room_replay.RoomReplay, "_score_branch", sample)
    measure(replay_desktop.DesktopReplay, "request", request)
    measure(room_replay.ReplayProcess, "request", request)


def read_events(folder):
    """Skip timings and process IDs for comparisons. Preserve multiplicity."""
    for file in sorted(Path(folder).glob("events-*.jsonl")):
        with file.open(encoding="utf-8") as stream:
            for line in stream:
                yield json.loads(line)
