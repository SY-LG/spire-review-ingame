"""Publish recorded estimates first, then refine each floor and its alternatives."""
from collections import defaultdict, deque
import os
from time import monotonic

import review
import room_replay


class AnalysisCancelled(BaseException):
    """An explicit user request; never save an unfinished report as complete."""
    # Like asyncio.CancelledError: broad per-frame error handlers must not swallow it.


def deepen(run_path, mod, previous, source, progress, check_cancelled, *, desktop=False, replay_dir=None):
    """Rebuild the original per-floor inference context and run exactly one comparison job."""
    if not previous or previous.get("room_replay_revision") != room_replay.REVISION:
        raise RuntimeError("请先完成本局初版分析。")
    point = next((p for p in previous["points"] if p.get("review_source") == source
                  and p.get("review_kind") == "choice"), None)
    if not point or not any(len(c.get("targets", [])) < c.get("target_count", 0)
                            for c in point["choice_results"]):
        raise RuntimeError("该节点没有待分析的单张目标。")
    run = review.read_json(run_path)
    if not mod or not room_replay.available(run, replay_dir):
        raise RuntimeError("缺少房间重放或模型，已保留初版。")
    floor = point["floor"]
    sessions = review.find_sessions(run, run_path, review.ADVISOR / "frames")
    folder = next((f for f in sessions if f.name == point["session"]), None)
    if not folder:
        raise RuntimeError("找不到对应的录制，已保留初版。")
    progress(f"正在还原第 {floor} 层的选牌局面…")
    recording = review.RecordingBackend(mod)
    entries = []
    for entry in review.frame_files(folder):
        check_cancelled()
        if recording.decode(entry[0].read_bytes()).gvals[recording.schema.G.TOTAL_FLOOR] == floor:
            entries.append(entry)
    logs = review.picked_actions(review.ADVISOR, [folder])
    character = review.char_key(run["players"][0]["character"])
    backend = review.SpireNetBackend(mod, review.ADVISOR / "models")
    replay = room_replay.RoomReplay(run, replay_dir, desktop)
    replay.deep_source = source
    replay.check_cancelled = check_cancelled
    try:
        replay.ledger = review.reward_actions.load(review.OUTPUT / "reward-actions.jsonl", run)
        scan = review.scan_frames(folder, entries, backend, logs, character, [],
                                  tracker=f"{folder.name}:floor:{floor}", defer=True, replay=replay,
                                  ledger=replay.ledger, ledger_vocab=recording.vocab())
        origin = None
        for row, jobs in scan:
            check_cancelled()
            if row["id"] == source:
                origin = row
            for key, field, work in jobs:
                if key != source or field != "estimates" or origin is None:
                    continue
                last = ""
                while True:
                    check_cancelled()
                    try:
                        next(work)
                    except StopIteration as stop:
                        choices = stop.value
                        break
                    status = origin.get("replay_status", "")
                    if status and status != last:
                        progress(f"分析全部选牌 · 第 {floor} 层 · {status}")
                        last = status
                if not choices or origin.get("replay_status") or replay.client.failed:
                    raise RuntimeError(origin.get("replay_status") or "未能完成全部选牌的分析，已保留初版。")
                return merge_deep(previous, point, origin, choices)
    finally:
        replay.close()
    raise RuntimeError("未能核实原选牌节点，已保留初版。")


def merge_deep(previous, point, origin, choices):
    # A changed model, recording, or target menu must never contaminate a saved report.
    old = point["choice_results"]
    def signature(rows):
        return sorted((c["label"], c["played"], c["target_count"],
                       next((t["action"] for t in c["targets"] if t["played"]), None))
                      for c in rows if c.get("targets"))

    if (point["review_source"] != origin["id"] or point["model"] != origin["model"]
            or point["pwin"] != origin.get("actual_win") or point["review_before"] != origin["pwin"]
            or len(choices) != len(old) or signature(old) != signature(choices)
            or any(len(c.get("targets", [])) != c.get("target_count", 0) for c in choices)):
        raise RuntimeError("局面或模型与初版不一致，已保留初版。")
    initial = {k: point.get(k) for k in ("choice_results", "comparison", "conservative_loss")}
    revised = dict(point, choice_results=choices, comparison=origin["comparison"],
                   conservative_loss=origin.get("conservative_loss"), initial=initial)
    return dict(previous, from_cache=False, points=[revised if p is point else p for p in previous["points"]])


def analyze(run_path, mod, emit, priority, progress, advisor=review.ADVISOR, sessions_override=None, replay_dir=None,
            desktop=False, check_cancelled=lambda: None):
    check_cancelled()
    run = review.read_json(run_path)
    replay = room_replay.RoomReplay(run, replay_dir, desktop) if room_replay.available(run, replay_dir) else None
    if replay is not None:
        replay.check_cancelled = check_cancelled
    try:
        return _analyze(run, run_path, mod, emit, priority, progress, advisor, sessions_override,
                        replay, replay_dir, desktop, check_cancelled)
    finally:
        if replay is not None:
            replay.close()


def _analyze(run, run_path, mod, emit, priority, progress, advisor, sessions_override,
             replay, replay_dir, desktop, check_cancelled):
    check_cancelled()
    history = review.historic_floors(run, review.game_choice_titles(mod.parent.parent) if mod else None)
    sessions = (review.find_sessions(run, run_path, advisor / "frames")
                if sessions_override is None else sessions_override)
    if not sessions or mod is None:
        report = review.build_report(run_path, advisor=advisor, mod=mod, progress=progress)
        check_cancelled()
        emit(report)
        return report

    character = review.char_key((run.get("players") or [{}])[0].get("character"))
    recording = review.RecordingBackend(mod)
    ledger = review.reward_actions.load(review.OUTPUT / "reward-actions.jsonl", run)
    reward_log = ledger.labels(review.game_choice_titles(mod.parent.parent))
    vocab = recording.vocab()
    if replay is not None:
        replay.ledger = ledger
    import combat_steps
    logs = review.picked_actions(advisor, sessions)
    errors = []
    combat_log = combat_steps.load_ledger(run, errors)
    rows = {}
    groups = {}
    route_picks = {}
    progress("正在读取录制画面和决策日志…")
    for folder in sessions:
        entries = review.frame_files(folder)
        files = {entry[1]: entry for entry in entries}
        floors = defaultdict(list)
        for row, _ in review.scan_frames(folder, entries, recording, logs, character, errors, ledger=ledger,
                                         ledger_vocab=vocab, route_picks=route_picks):
            check_cancelled()
            rows[row["id"]] = row
            floors[row["floor"]].append(files[row["serial"]])
            if len(rows) % 250 == 0:
                progress(f"已读取 {len(rows)} 个录制画面…")
        for floor, floor_entries in floors.items():
            groups[(floor, folder)] = floor_entries

    finished_sources = set()
    backend = None

    def report(complete=False):
        decisions = list(rows.values())
        if complete:
            decisions = combat_steps.complete(run, decisions, errors, mod, advisor, sessions, character, progress,
                                               backend=backend, desktop=desktop, replay_dir=replay_dir,
                                               check=check_cancelled, ledger=combat_log)
        else:
            decisions = combat_steps.preview(combat_log, decisions, mod)
        result = review.assemble_report(run, run_path, history, sessions, decisions, errors, reward_log,
                                        finished_sources=None if complete else finished_sources, combat_log=combat_log)
        if complete and replay is not None:
            if not replay.client.failed:
                result["room_replay_revision"] = room_replay.REVISION
            else:
                result["replay_failure"] = replay.client.error
                result["warnings"].insert(0, "房间重放进程中断。")
        return result

    emit(report())
    check_cancelled()
    progress("已显示录制中的估值，正在启动模型…")
    import floor_parallel
    choices = os.environ.get("SPIRE_REVIEW_PRIORITY") == "choices"
    if choices:
        groups = floor_parallel.choices_first(groups, rows)
    workers = floor_parallel.worker_count(len(groups))
    if workers > 1:
        floor_parallel.distribute(
            workers, groups, rows, finished_sources, errors,
            (mod, advisor, character, ledger, logs, route_picks, run if replay is not None else None,
             replay_dir, desktop),
            priority, progress, lambda: emit(report()), check_cancelled,
        )
    else:
        backend = review.SpireNetBackend(mod, advisor / "models")

        def publish(count, pending, selected):
            progress(f"正在复算 {count}/{len(rows)} 个局面 · 待算备选 {pending}{selected}")
            emit(report())

        refine(groups, rows, finished_sources, errors, backend, logs, character, replay, ledger,
               vocab, route_picks, priority, publish, check_cancelled)
    check_cancelled()
    return report(complete=True)


def refine(groups, rows, finished_sources, errors, backend, logs, character, replay, ledger,
           vocab, route_picks, priority, publish, check_cancelled):
    """Use the same per-frame and deferred-branch semantics in both execution modes."""
    scans = {key: review.scan_frames(key[1], entries, backend, logs, character, errors,
                                     tracker=f"{key[1].name}:floor:{key[0]}", defer=True, replay=replay,
                                     ledger=ledger, ledger_vocab=vocab, route_picks=route_picks)
             for key, entries in groups.items()}
    alternatives = {}
    by_floor = defaultdict(deque)
    count = 0
    background_branch = False
    last_update = monotonic()
    focus_completed = set()

    while scans or alternatives:
        check_cancelled()
        floor, source = priority()
        key = by_floor[floor][0] if by_floor.get(floor) else None
        scan = next((item for item in scans if item[0] == floor), None)
        picked = source if source in alternatives else None
        if picked is None and scan is None:
            picked = key
        if picked is None and scan is None:
            scan = next(iter(scans), None)
            if background_branch or scan is None:
                picked = next(iter(alternatives), None)
            background_branch = not background_branch

        if picked is not None:
            row, field, work = alternatives[picked]
            try:
                next(work)
            except (StopIteration, ValueError, KeyError, IndexError, RuntimeError) as exc:
                if isinstance(exc, StopIteration):
                    if exc.value:
                        row[field] = exc.value
                else:
                    row["replay_status"] = f"备选未估值：{exc}"
                    row["alternatives_blocked"] = True
                    if len(errors) < 3:
                        errors.append(row["replay_status"])
                finished_sources.add(picked)
                del alternatives[picked]
                by_floor[row["floor"]].remove(picked)
                if picked == source:
                    focus_completed.add(picked)
        else:
            try:
                row, jobs = next(scans[scan])
            except StopIteration:
                del scans[scan]
                if backend.engine is not None:
                    backend.engine.games.pop(f"{scan[1].name}:floor:{scan[0]}", None)
            else:
                count += 1
                rows[row["id"]] = row
                for origin, field, work in jobs:
                    alternatives[origin] = (rows[origin], field, work)
                    by_floor[row["floor"]].append(origin)
        now = monotonic()
        if now - last_update >= 1.0 or source in focus_completed:
            focus_completed.discard(source)
            selected = f" · 优先处理第 {floor} 层" if source and (source in alternatives or any(k[0] == floor for k in scans)) else ""
            publish(count, len(alternatives), selected)
            last_update = now
