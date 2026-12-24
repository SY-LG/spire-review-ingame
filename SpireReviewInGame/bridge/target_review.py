"""Expand one choice or the outstanding choices for a run rating in one worker."""
import combat_replay
import progressive
import review
import room_replay


def _inputs(run_path, run, recording, backend, character, replay, legacy, check):
    root = review.ADVISOR / "frames"
    if legacy:
        # Use only the selected frozen analyzer, including its own ledger and frame decoder.
        sessions = review.find_sessions(run, run_path, root)
        replay.ledger = review.reward_actions.load(review.OUTPUT / "reward-actions.jsonl", run)
        groups = {}
        def entries(folder, floor):
            if folder not in groups:
                floors = {}
                for entry in review.frame_files(folder):
                    check()
                    frame = recording.decode(entry[0].read_bytes())
                    floors.setdefault(frame.gvals[recording.schema.G.TOTAL_FLOOR], []).append(entry)
                groups[folder] = floors
            return groups[folder].get(floor, [])
    else:
        import combat_steps
        import journal_timeline
        import run_journal
        plan = run_journal.load(review.OUTPUT, run)
        sessions = plan.sessions(root)
        combat_log = plan.filter_combat(combat_steps.load_ledger(run, []))
        combat_steps.bind_inputs(plan, combat_log, recording)
        _, grouped = journal_timeline.prepare(
            plan, run, recording, sessions, check=check, replay=replay,
            model=lambda: progressive._prepare_model(backend, character), combat_log=combat_log)

        def entries(folder, floor):
            return [e for e in grouped[folder.name] if plan.frames[folder.name, e[1]]["floor"] == floor]
    return {s.name: s for s in sessions}, entries


def expand(run_path, mod, previous, source, progress, check, *, legacy, desktop=False, replay_dir=None):
    if not previous or previous.get("room_replay_revision") != room_replay.REVISION:
        raise RuntimeError("请先完成本局初版分析。")
    pending = [p for p in previous["points"] if p.get("review_kind") == "choice"
               and (source == "*" or p.get("review_source") == source)
               and any(len(c.get("targets", [])) < c.get("target_count", 0) for c in p["choice_results"])]
    if not pending:
        raise RuntimeError("该节点没有待分析的单张目标。")
    run = review.read_json(run_path)
    if not mod or not room_replay.available(run, replay_dir):
        raise RuntimeError("缺少房间重放或模型，已保留初版。")
    recording = review.RecordingBackend(mod)
    character = review.char_key(run["players"][0]["character"])
    backend = review.SpireNetBackend(mod, review.ADVISOR / "models")
    replay = room_replay.RoomReplay(run, replay_dir, desktop)
    replay.check_cancelled = check
    try:
        sessions, entries = _inputs(run_path, run, recording, backend, character, replay, legacy, check)
        logs = {}
        for index, point in enumerate(pending, 1):
            check()
            folder = sessions.get(point["session"])
            if not folder:
                raise RuntimeError("找不到对应的录制，已保留初版。")
            floor = point["floor"]
            label = f"分析全部选牌 {index}/{len(pending)} · 第 {floor} 层"
            progress(label)
            if folder not in logs:
                logs[folder] = review.picked_actions(review.ADVISOR, [folder])
            replay.deep_source = point["review_source"]
            tracker = f"{folder.name}:floor:{floor}"
            try:
                scan = review.scan_frames(folder, entries(folder, floor), backend, logs[folder], character, [],
                                          tracker=tracker, defer=True, replay=replay,
                                          ledger=replay.ledger, ledger_vocab=recording.vocab())
                previous = _evaluate(previous, point, scan, replay, label, progress, check)
            finally:
                # A second decision on this floor must start with a fresh history.
                if backend.engine is not None:
                    combat_replay.cleanup_context(backend.engine, tracker)
        return previous
    finally:
        replay.close()


def _evaluate(previous, point, scan, replay, label, progress, check):
    origin = None
    source = point["review_source"]
    for row, jobs in scan:
        check()
        if row["id"] == source:
            origin = row
        for key, field, work in jobs:
            if key != source or field != "estimates" or origin is None:
                continue
            last = ""
            while True:
                check()
                try:
                    next(work)
                except StopIteration as stop:
                    choices = stop.value
                    break
                status = origin.get("replay_status", "")
                if status and status != last:
                    progress(f"{label} · {status}")
                    last = status
            if not choices or origin.get("replay_status") or replay.client.failed:
                raise RuntimeError(origin.get("replay_status") or "未能完成全部选牌的分析，已保留初版。")
            return progressive.merge_deep(previous, point, origin, choices)
    raise RuntimeError("未能核实原选牌节点，已保留初版。")
