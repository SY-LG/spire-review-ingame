"""Reuse a live Advisor reply only for the identical request and checkpoint."""
import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=16)
def _weight_hash(path, mtime, size):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest().upper()


def _prob(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


class Results:
    def __init__(self, root):
        self.root = root / "decision-results"
        self.sessions = {}

    def _read(self, session):
        records = {}
        try:
            with (self.root / (session + ".jsonl")).open("rb") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if (not isinstance(item, dict) or item.get("schema") != 1
                            or item.get("session") != session or type(item.get("serial")) is not int):
                        continue
                    serial = item["serial"]
                    # Serial collisions are not evidence of which request was final.
                    records[serial] = item if serial not in records else None
        except OSError:
            return {}
        return records

    def lookup(self, session, serial, frame, peek, checkpoint):
        if session not in self.sessions:
            self.sessions[session] = self._read(session)
        entry = self.sessions[session].get(serial)
        if not entry or entry.get("peek") is not peek:
            return None
        result = entry.get("result")
        if not isinstance(result, dict):
            return None
        actions = result.get("actions")
        if (result.get("ok") is not True or result.get("id") != serial or result.get("character_mismatch")
                or not _prob(result.get("pwin")) or result.get("model_file") != checkpoint.name
                or (result.get("hp_pred") is not None and not _prob(result["hp_pred"]))
                or result.get("model") != checkpoint.stem or result.get("n_actions") != frame.n_actions
                or not isinstance(actions, list) or len(actions) != frame.n_actions
                or not all(isinstance(a, dict) and type(a.get("row")) is int and _prob(a.get("prob"))
                           and type(a.get("banned")) is bool for a in actions)
                or {a["row"] for a in actions} != set(range(frame.n_actions))
                or entry.get("sha") != hashlib.sha256(frame.payload).hexdigest().upper()):
            return None
        try:
            stat = checkpoint.stat()
            if entry.get("weights") != _weight_hash(checkpoint, stat.st_mtime_ns, stat.st_size):
                return None
        except OSError:
            return None
        return result


def observe(engine, tracker, frame, previous, peek, result, schema):
    """Advance Advisor's public history without a neural forward pass.

    A later uncached decision or a room branch still needs the preceding state.
    Keep speculative frames out of history, just as Advisor does for peek.
    """
    model = engine.model
    if (result.get("reset_flags") != int(model.reset_flags)
            or frame.vocab_hash not in model.accepted_vocab_hashes
            or int(frame.header[8]) not in model.allowed_n_tables):
        return False
    state = engine.games.get(tracker)
    if state is None:
        state = model.make_trackers()
        engine.games[tracker] = state
    if peek:
        return True
    key = (frame.episode_id, frame.step_id)
    if state.last_key == key:
        return False
    sample = model.tok.encode_batch([frame], sort=True).samples()[0]
    pf = state.pending_frame
    hist, cyc = state.history, state.cycle
    if pf is not None:
        valid = 0 <= previous < pf.n_actions
        if valid and (cyc is None or previous not in cyc.active_bans):
            if hist is not None:
                hist.record(pf, state.pending_sample, previous)
            if cyc is not None:
                cyc.record(pf, previous)
        else:
            if hist is not None:
                hist.clear()
            if cyc is not None:
                cyc.clear()
        if frame.episode_id != pf.episode_id or frame.gvals[schema.G.TOTAL_FLOOR] < pf.gvals[schema.G.TOTAL_FLOOR]:
            engine.ux_guard.reset_env(tracker)
        elif valid:
            engine.ux_guard.observe_action(tracker, pf, previous)
    if hist is not None:
        hist.observe(frame)
    if cyc is not None:
        cyc.observe(frame, sample)
    state.pending_frame, state.pending_sample = frame, sample
    state.last_key, state.last_response = key, result
    state.pending_recommended = result["actions"][0]["row"]
    return True
