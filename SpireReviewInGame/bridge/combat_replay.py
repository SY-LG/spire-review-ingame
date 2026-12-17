"""Combat baseline replay and 3-tier verification via SpireHost --combat-replay-serve."""
from __future__ import annotations

import base64
from collections import Counter
import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import combat_actions
import review
import room_replay


def _save_floor_and_act(save_path: Path) -> tuple[int, int]:
    """Read (act_index, floor_entering) from a room-entry .save JSON."""
    data = json.loads(save_path.read_text(encoding="utf-8-sig"))
    act = int(data.get("current_act_index", -1))
    history = data.get("map_point_history") or []
    visited = sum(len(a) for a in history if isinstance(a, list))
    # room-entry saves have not appended the newly entered room to map_point_history yet
    is_finished = data.get("pre_finished_room") is not None
    floor = visited if is_finished else visited + 1
    return act, floor


def find_combat_checkpoint(archive_dir: Path, act: int, floor: int) -> list[Path]:
    """Find candidate room-entry .save files for (act, floor), newest first."""
    if not archive_dir or not archive_dir.is_dir():
        return []
    candidates = []
    for path in sorted(archive_dir.glob("*-room-entry-*.save"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            s_act, s_floor = _save_floor_and_act(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if s_floor == floor and (act < 0 or s_act == act):
            candidates.append(path)
    return candidates


def _classify_relic_counter_diff(host_raw: bytes, rec_raw: bytes) -> str | None:
    """Return 'melted', 'transient', or None if host_raw and rec_raw differ ONLY in Table.RELICS COUNTER
    (identical STATUS, identical every other byte outside header and RELICS directory CRC):
    - 'melted': every differing row is an inert melted wax relic (FLAGS has WAX|MELTED; STS2 does not
      serialize dead pre-melt counters to .save).
    - 'transient': at least one non-melted relic has 0 <= host < rec (live-game visual reset lag).
    """
    if len(host_raw) != len(rec_raw) or len(host_raw) <= 64:
        return None
    try:
        from spire.proto import parse_frame
        from spire.schema import DIR_OFFSET, DIR_STRIDE, RelicCol, RelicFlag, Table, WORD
        hf = parse_frame(host_raw)
        rf = parse_frame(rec_raw)
        relic_tid = int(Table.RELICS)
        ht = hf.table(relic_tid)
        rt = rf.table(relic_tid)
        if ht.shape != rt.shape:
            return None
        drow = hf.directory[relic_tid]
        r_drow = rf.directory[relic_tid]
        if int(drow[0]) != relic_tid or int(drow[1]) != int(r_drow[1]) or int(drow[2]) != int(r_drow[2]) or int(drow[3]) != int(r_drow[3]):
            return None
        off = int(drow[3])
        cols = int(drow[2])
        stride = cols * 4
        end_off = off + int(drow[1]) * stride
        crc_off = DIR_OFFSET + (relic_tid * DIR_STRIDE + 4) * WORD
        if host_raw[64:crc_off] != rec_raw[64:crc_off]:
            return None
        if host_raw[crc_off + 4:off] != rec_raw[crc_off + 4:off]:
            return None
        if host_raw[end_off:] != rec_raw[end_off:]:
            return None
        counter_col = int(RelicCol.COUNTER)
        status_col = int(RelicCol.STATUS)
        flags_col = int(RelicCol.FLAGS)
        melted_mask = int(RelicFlag.WAX) | int(RelicFlag.MELTED)
        saw_melted = False
        saw_transient = False
        for r in range(ht.shape[0]):
            for c in range(ht.shape[1]):
                if int(ht[r, c]) != int(rt[r, c]):
                    if c != counter_col:
                        return None
                    if int(ht[r, status_col]) != int(rt[r, status_col]):
                        return None
                    is_melted = (int(ht[r, flags_col]) & melted_mask) == melted_mask
                    if is_melted:
                        saw_melted = True
                    else:
                        h_cnt = int(ht[r, counter_col])
                        r_cnt = int(rt[r, counter_col])
                        if h_cnt < 0 or r_cnt <= h_cnt:
                            return None
                        saw_transient = True
        if saw_transient:
            return "transient"
        if saw_melted:
            return "melted"
        return None
    except Exception:
        return None


def _is_transient_relic_counter_diff(host_raw: bytes, rec_raw: bytes) -> bool:
    return _classify_relic_counter_diff(host_raw, rec_raw) is not None


def verify_frame_digests(
    frame_digests: list[dict],
    frames_root: Path | None,
    step_frames: list[dict] | None = None,
    *,
    end_relic_verified: bool = False,
    stale_begin_key: tuple[str, int] | None = None,
) -> dict:
    """L3 verification: compare SpireHost frame body SHA-256 against recorded Advisor .bin frames.

    Only checks actions whose (session, serial) is unique within this combat, avoiding false
    positives when fast consecutive inputs share one Advisor polling serial or when a fast T1
    action inherited the stale pre-combat serial recorded at combat_begin.
    Tolerates single-frame live-game relic visual reset lag (COUNTER > 0 -> 0 with identical STATUS
    and every other byte identical) ONLY when a subsequent frame converges back to bit-for-bit match.
    """
    if frames_root is None or not frames_root.is_dir():
        return {"checked": 0, "matched": 0, "missing": len(frame_digests), "skipped_shared": 0, "skipped_stale": 0, "transient_relic": 0, "mismatched": []}

    serial_counts = Counter(
        (str(item.get("session") or ""), int(item.get("serial") or 0))
        for item in frame_digests
        if item.get("session") and int(item.get("serial") or 0) > 0
    )
    host_raw_by_sha: dict[str, bytes] = {}
    for sf in step_frames or ():
        b64 = sf.get("frame")
        if not b64:
            continue
        try:
            raw = base64.b64decode(b64)
            if len(raw) > 64:
                host_raw_by_sha[hashlib.sha256(raw[64:]).hexdigest()] = raw
        except Exception:
            continue

    checked = 0
    matched = 0
    mismatched: list[dict] = []
    transient_candidates: list[tuple[int, dict]] = []
    missing = 0
    skipped_shared = 0
    skipped_stale = 0
    results_seq: list[bool] = []  # True for exact match at each checked index

    for item in frame_digests:
        session = str(item.get("session") or "")
        serial = int(item.get("serial") or 0)
        host_sha = str(item.get("bodySha") or "")
        if not session or serial <= 0 or not host_sha:
            continue
        if stale_begin_key is not None and (session, serial) == stale_begin_key:
            skipped_stale += 1
            continue
        if serial_counts[(session, serial)] > 1:
            skipped_shared += 1
            continue
        sess_dir = frames_root / session
        if not sess_dir.is_dir():
            missing += 1
            continue
        matches = list(sess_dir.glob(f"{serial:05d}-*.bin"))
        if not matches:
            matches = list(sess_dir.glob(f"{serial:06d}*.bin"))
        if not matches:
            missing += 1
            continue
        bin_path = matches[0]
        raw = bin_path.read_bytes()
        if len(raw) <= 64:
            missing += 1
            continue
        rec_sha = hashlib.sha256(raw[64:]).hexdigest()
        chk_idx = checked
        checked += 1
        if rec_sha == host_sha:
            matched += 1
            results_seq.append(True)
        else:
            results_seq.append(False)
            entry = {"seq": item.get("seq"), "serial": serial, "hostSha": host_sha[:12], "recSha": rec_sha[:12]}
            host_raw = host_raw_by_sha.get(host_sha)
            kind = _classify_relic_counter_diff(host_raw, raw) if host_raw is not None else None
            if kind == "melted":
                # Dead pre-melt counter on an already-melted wax relic; persists harmlessly across the combat
                results_seq[-1] = True
                matched += 1
            elif kind == "transient":
                transient_candidates.append((chk_idx, entry))
            else:
                mismatched.append(entry)

    # Accept a transient relic counter candidate if a later checked frame converged back to exact match,
    # OR if it was the final checked action of the combat AND end-of-combat relicEvidence digest matched.
    transient_relic = 0
    for chk_idx, entry in transient_candidates:
        if any(results_seq[chk_idx + 1:]) or (chk_idx == len(results_seq) - 1 and end_relic_verified):
            transient_relic += 1
        else:
            mismatched.append(entry)

    return {
        "checked": checked,
        "matched": matched,
        "missing": missing,
        "skipped_shared": skipped_shared,
        "skipped_stale": skipped_stale,
        "transient_relic": transient_relic,
        "mismatched": mismatched,
    }


def verify_baseline(
    baseline: dict,
    *,
    attempt: dict | None = None,
    frames_root: Path | None = None,
    require_l3_match: bool = True,
) -> dict:
    """Unified 3-tier baseline gate required before any combat takeover or per-turn diff."""
    if not isinstance(baseline, dict):
        return {"ok": False, "error": "baseline returned empty response", "l3": None}
    if baseline.get("abort"):
        return {"ok": False, "error": f"engine aborted: {baseline['abort']}", "l3": None}
    if not baseline.get("ok"):
        err = baseline.get("error")
        if not err and baseline.get("stepMismatches"):
            err = "L2 state mismatch: " + str(baseline["stepMismatches"][0])
        return {"ok": False, "error": err or "player baseline replay failed", "l3": None}
    if not baseline.get("combatStarted") or not baseline.get("combatFinished"):
        return {"ok": False, "error": "baseline did not complete a combat", "l3": None}

    rec_steps = int(baseline.get("stepsRecorded") or 0)
    cons_steps = int(baseline.get("stepsConsumed") or 0)
    if cons_steps < rec_steps:
        return {"ok": False, "error": f"unconsumed recorded actions ({cons_steps}/{rec_steps})", "l3": None}

    end_relic_verified = False
    if attempt is not None:
        if bool(baseline.get("combatWon")) != bool(attempt.get("won")):
            return {
                "ok": False,
                "error": f"L2 outcome mismatch: host_won={baseline.get('combatWon')} != rec_won={attempt.get('won')}",
                "l3": None,
            }
        end_rec = attempt.get("end") or {}
        rec_hp = end_rec.get("hp")
        final_snap = baseline.get("finalSnapshot") or {}
        host_hp = final_snap.get("hp")
        if rec_hp is not None and host_hp is not None and int(host_hp) != int(rec_hp):
            return {
                "ok": False,
                "error": f"L2 final HP mismatch: host_hp={host_hp} != rec_hp={rec_hp}",
                "l3": None,
            }
        rec_relic_digest = str(((end_rec.get("relicEvidence") or {}).get("digest")) or "")
        host_relic_digest = str(((final_snap.get("relicEvidence") or {}).get("digest")) or "")
        if rec_relic_digest and host_relic_digest and rec_relic_digest == host_relic_digest:
            end_relic_verified = True

    stale_begin_key = None
    if attempt is not None:
        begin_rec = attempt.get("begin") or {}
        b_sess = str(begin_rec.get("session") or "")
        b_ser = int(begin_rec.get("serial") or 0)
        if b_sess and b_ser > 0:
            stale_begin_key = (b_sess, b_ser)

    l3 = verify_frame_digests(
        baseline.get("frameDigests") or [],
        frames_root,
        baseline.get("stepFrames"),
        end_relic_verified=end_relic_verified,
        stale_begin_key=stale_begin_key,
    )
    if require_l3_match and l3["checked"] > 0 and l3["mismatched"]:
        first = l3["mismatched"][0]
        return {
            "ok": False,
            "error": f"L3 model input mismatch at seq={first['seq']} serial={first['serial']}",
            "l3": l3,
        }

    return {"ok": True, "error": None, "l3": l3}


def build_turn_contexts(engine, step_frames: list[dict]) -> dict[int, dict]:
    """Replay baseline (frame, action) pairs into official Advisor trackers without running PyTorch.

    Follows official SpireAdvisor infer.py (make_trackers + observe/record + UXGuard observe_action).
    Returns {turn_number: {"history": PublicHistory|None, "cycle": CycleBan|None, "prev_action": int, "ux_steps": list}}
    captured strictly before the first decision of each turn T.
    """
    if not step_frames or engine is None:
        return {}
    from infer import _snapshot_cycle
    from spire.proto import parse_frame

    model = getattr(engine, "model", None)
    if model is None:
        raise RuntimeError("AdvisorEngine 缺少已加载的模型，无法构造回合推理上下文。")
    tok = model.tok
    trackers = model.make_trackers()
    history = trackers.history
    cycle = trackers.cycle

    turn_contexts: dict[int, dict] = {}
    prev_action = -1
    seen_turns: set[int] = set()
    ux_steps: list[tuple] = []

    for item in step_frames:
        turn = int(item.get("turn") or 0)
        raw_b64 = item.get("frame")
        act = int(item.get("action", -1))
        if not raw_b64:
            continue
        if turn > 0 and turn not in seen_turns:
            seen_turns.add(turn)
            turn_contexts[turn] = {
                "history": history.fork() if history is not None else None,
                "cycle": _snapshot_cycle(cycle) if cycle is not None else None,
                "prev_action": prev_action,
                "ux_steps": list(ux_steps),
            }
        frame = parse_frame(base64.b64decode(raw_b64))
        enc = tok.encode_batch([frame], sort=True)
        samples = enc.samples() if callable(getattr(enc, "samples", None)) else enc.samples
        sample = samples[0]
        if history is not None:
            history.observe(frame)
        if cycle is not None:
            cycle.observe(frame, sample)
        if act >= 0:
            if history is not None:
                history.record(frame, sample, act)
            if cycle is not None:
                cycle.record(frame, act)
            ux_steps.append((frame, act))
        prev_action = act
    return turn_contexts


def install_context(engine, game_id: str, ctx: dict | None) -> int:
    """Install a forked copy of a turn's inference context (PublicHistory, CycleBan, UXGuard) into engine."""
    if not ctx or engine is None:
        return -1
    from infer import GameTrackers, _snapshot_cycle
    h = ctx.get("history")
    c = ctx.get("cycle")
    tracker = GameTrackers(
        history=h.fork() if h is not None else None,
        cycle=_snapshot_cycle(c) if c is not None else None,
    )
    games = getattr(engine, "games", None)
    if isinstance(games, dict):
        games[game_id] = tracker
    ux_guard = getattr(engine, "ux_guard", None)
    if ux_guard is not None:
        ux_guard.reset_env(game_id)
        for frame, act in ctx.get("ux_steps") or ():
            ux_guard.observe_action(game_id, frame, act)
    return int(ctx.get("prev_action", -1))


def cleanup_context(engine, game_id: str) -> None:
    """Remove isolated per-takeover trackers and UXGuard state from AdvisorEngine."""
    if engine is None:
        return
    games = getattr(engine, "games", None)
    if isinstance(games, dict):
        games.pop(game_id, None)
    ux_guard = getattr(engine, "ux_guard", None)
    if ux_guard is not None:
        try:
            ux_guard.reset_env(game_id)
        except Exception:
            pass


class CombatReplayClient:
    """Persistent stdin/stdout JSON Lines client for SpireHost --combat-replay-serve."""

    def __init__(self, dotnet: Path, spirehost_dll: Path, game_dir: Path, vocab_dir: Path):
        self.dotnet = Path(dotnet)
        self.spirehost_dll = Path(spirehost_dll)
        self.game_dir = Path(game_dir)
        self.vocab_dir = Path(vocab_dir)
        self.proc: subprocess.Popen | None = None

    def start(self):
        if self.proc is not None:
            return
        cmd = [
            str(self.dotnet),
            str(self.spirehost_dll),
            "--combat-replay-serve",
            "--game-dir", str(self.game_dir),
            "--vocab-dir", str(self.vocab_dir),
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def run_baseline(
        self,
        save_path: Path,
        actions: list[dict],
        *,
        event_actions: list[int] | None = None,
        event_choice_keys: list[str] | None = None,
        disabled_melted: list[dict] | None = None,
        flags: int = 134216475,
        capture_frames: bool = False,
    ) -> tuple[dict, float]:
        self.start()
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        req = {
            "mode": "baseline",
            "save": str(save_path),
            "actions": actions,
            "eventActions": event_actions or [],
            "eventChoiceKeys": event_choice_keys or [],
            "disabledMelted": disabled_melted or [],
            "flags": flags,
            "captureFrames": bool(capture_frames),
        }
        t0 = time.perf_counter()
        self.proc.stdin.write(json.dumps(req, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"SpireHost combat-replay-serve exited unexpectedly: {err[-400:]}")
            if line.startswith("@combat-replay "):
                dt_ms = (time.perf_counter() - t0) * 1000.0
                return json.loads(line[len("@combat-replay "):]), dt_ms

    def run_takeover(
        self,
        save_path: Path,
        actions: list[dict],
        engine,
        *,
        from_turn: int = 1,
        max_turns: int = 0,
        max_steps: int = 250,
        event_actions: list[int] | None = None,
        event_choice_keys: list[str] | None = None,
        disabled_melted: list[dict] | None = None,
        flags: int = 134216475,
        initial_context: dict | None = None,
        on_heartbeat=None,
        check_cancelled=None,
    ) -> tuple[dict, float]:
        """Run interactive model takeover (full combat or from turn T) with isolated inference context."""
        self.start()
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        req = {
            "mode": "takeover",
            "save": str(save_path),
            "actions": actions,
            "fromTurn": int(from_turn),
            "maxTurns": int(max_turns),
            "maxSteps": int(max_steps),
            "eventActions": event_actions or [],
            "eventChoiceKeys": event_choice_keys or [],
            "disabledMelted": disabled_melted or [],
            "flags": flags,
        }
        # Fresh isolated game id guarantees independent PublicHistory, CycleBan, and UXGuard state.
        game_id = f"combat-takeover-{uuid.uuid4().hex[:12]}"
        inherited_prev = install_context(engine, game_id, initial_context)
        req_seq = 0
        t0 = time.perf_counter()
        self.proc.stdin.write(json.dumps(req, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    err = self.proc.stderr.read() if self.proc.stderr else ""
                    raise RuntimeError(f"SpireHost combat-replay-serve exited during takeover: {err[-400:]}")
                if line.startswith("@combat-heartbeat "):
                    if on_heartbeat is not None:
                        try:
                            on_heartbeat(json.loads(line[len("@combat-heartbeat "):]))
                        except ValueError:
                            pass
                    continue
                if line.startswith("@combat-decision "):
                    if check_cancelled is not None:
                        try:
                            check_cancelled()
                        except BaseException:
                            self.proc.stdin.write('{"cancel":true}\n')
                            self.proc.stdin.flush()
                            # Drain final @combat-replay line cleanly
                            while True:
                                tail = self.proc.stdout.readline()
                                if not tail or tail.startswith("@combat-replay "):
                                    break
                            raise
                    dec = json.loads(line[len("@combat-decision "):])
                    raw = base64.b64decode(dec["frame"])
                    prev_action = inherited_prev if req_seq == 0 else int(dec.get("prevAction", -1))
                    req_seq += 1
                    res = engine.infer(
                        req_id=req_seq,
                        game=game_id,
                        frame_bytes=raw,
                        prev_action=prev_action,
                        peek=False,
                    )
                    chosen = _pick_best_action(res)
                    pwin = float(res.get("pwin") or 0.0)
                    prob = _action_prob(res, chosen)
                    self.proc.stdin.write(json.dumps({"action": chosen, "pwin": pwin, "prob": prob}) + "\n")
                    self.proc.stdin.flush()
                    continue
                if line.startswith("@combat-replay "):
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    return json.loads(line[len("@combat-replay "):]), dt_ms
        finally:
            # Clean up isolated game tracker and UXGuard state inside AdvisorEngine
            cleanup_context(engine, game_id)

    def close(self):
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)
        self.proc = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()


def _pick_best_action(infer_res: dict) -> int:
    """Select the model's chosen legal action row (respecting UXGuard / CycleBan)."""
    if "action" in infer_res and infer_res["action"] is not None:
        return int(infer_res["action"])
    if "chosen" in infer_res and infer_res["chosen"] is not None:
        return int(infer_res["chosen"])
    for item in infer_res.get("actions") or ():
        if not item.get("banned") and item.get("row") is not None:
            return int(item["row"])
    return 0


def _action_prob(infer_res: dict, row: int) -> float:
    for item in infer_res.get("actions") or ():
        if item.get("row") == row:
            return float(item.get("prob") or 0.0)
    return 0.0


def verify_run_baselines(
    run_path: Path,
    client: CombatReplayClient,
    *,
    ledger_path: Path | None = None,
    frames_root: Path | None = None,
) -> list[dict]:
    """Run P2 3-tier baseline verification for every recorded combat in a run."""
    run = review.read_json(run_path)
    archive = room_replay.archive_for(run)
    ledger = ledger_path or (review.OUTPUT / "combat-actions.jsonl")
    frames = frames_root or (review.ADVISOR / "frames")
    by_floor = combat_actions.load(ledger, run)
    results = []
    for floor in sorted(by_floor):
        attempt = combat_actions.final_attempt(by_floor[floor])
        if attempt is None:
            continue
        candidates = find_combat_checkpoint(archive, attempt["act"], floor) if archive else []
        if not candidates:
            results.append({
                "floor": floor,
                "ok": False,
                "error": "missing room-entry checkpoint save",
                "steps": len(attempt["actions"]),
            })
            continue
        best_res = None
        best_ms = 0.0
        used_save = candidates[0]
        for save in candidates:
            res, dt_ms = client.run_baseline(save, attempt["actions"])
            best_res, best_ms, used_save = res, dt_ms, save
            if res.get("ok"):
                break
        assert best_res is not None
        gate = verify_baseline(best_res, attempt=attempt, frames_root=frames, require_l3_match=True)
        end_rec = attempt.get("end") or {}
        rec_hp = end_rec.get("hp")
        final_snap = best_res.get("finalSnapshot") or {}
        host_hp = final_snap.get("hp")
        results.append({
            "floor": floor,
            "save": used_save.name,
            "ok": gate["ok"],
            "l1_error": gate["error"] or best_res.get("error"),
            "l2_mismatches": best_res.get("stepMismatches") or [],
            "host_won": best_res.get("combatWon"),
            "rec_won": attempt.get("won"),
            "host_hp": host_hp,
            "rec_hp": rec_hp,
            "steps_recorded": best_res.get("stepsRecorded"),
            "steps_consumed": best_res.get("stepsConsumed"),
            "host_steps": best_res.get("hostSteps"),
            "turns": sorted(int(k) for k in (best_res.get("turnStartSnapshots") or {}).keys()),
            "l3": gate["l3"],
            "elapsed_ms": round(best_ms, 1),
        })
    return results
