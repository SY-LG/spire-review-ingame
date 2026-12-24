"""Publish recorded estimates first, then refine each floor and its alternatives."""
from collections import defaultdict, deque
import os
from time import monotonic

import review
import room_replay
import run_journal
import journal_timeline


class AnalysisCancelled(BaseException):
    """An explicit user request; never save an unfinished report as complete."""
    # Like asyncio.CancelledError: broad per-frame error handlers must not swallow it.


def deepen(run_path, mod, previous, source, progress, check_cancelled, *, desktop=False, replay_dir=None):
    from target_review import expand
    return expand(run_path, mod, previous, source, progress, check_cancelled,
                  legacy=False, desktop=desktop, replay_dir=replay_dir)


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


def _prepare_model(backend, character):
    backend.prepare(character)
    return backend


def _analyze(run, run_path, mod, emit, priority, progress, advisor, sessions_override,
             replay, replay_dir, desktop, check_cancelled):
    check_cancelled()
    progress("正在按实际存读档核对本局操作…")
    plan = run_journal.load(review.OUTPUT, run)
    if mod is None:
        raise RuntimeError("缺少 SpireAdvisor，无法解码本局的局面记录。")
    names = review.game_choice_titles(mod.parent.parent)
    history = review.historic_floors(run, names)
    sessions = plan.sessions(advisor / "frames")
    if sessions_override is not None:
        supplied = {f.name: f for f in sessions_override}
        sessions = [supplied.get(f.name, f) for f in sessions]

    character = review.char_key((run.get("players") or [{}])[0].get("character"))
    recording = review.RecordingBackend(mod)
    backend = None

    def model():
        nonlocal backend
        if backend is None:
            progress("正在用房间存档核实操作和结算局面…")
            backend = review.SpireNetBackend(mod, advisor / "models")
        return _prepare_model(backend, character)

    import combat_steps
    errors = []
    combat_log = plan.filter_combat(combat_steps.load_ledger(run, errors))
    ledger, grouped = journal_timeline.prepare(plan, run, recording, sessions, check=check_cancelled,
                                               replay=replay, model=model, combat_log=combat_log)
    reward_log = ledger.labels(names)
    vocab = recording.vocab()
    logs = review.picked_actions(advisor, sessions)
    combat_steps.bind_inputs(plan, combat_log, recording)
    rows = {}
    groups = {}
    route_picks = {}
    progress("正在读取录制画面和决策日志…")
    for folder in sessions:
        entries = grouped[folder.name]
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

    def report(complete=False):
        decisions = journal_timeline.timeline(plan, rows.values(), names)
        if complete:
            decisions = combat_steps.complete(run, decisions, errors, mod, advisor, sessions, character, progress,
                                               backend=backend, desktop=desktop, replay_dir=replay_dir,
                                               check=check_cancelled, ledger=combat_log, journal=plan,
                                               entries_by_folder=grouped)
        else:
            decisions = combat_steps.preview(combat_log, decisions, mod, journal=plan)
        result = review.assemble_report(run, run_path, history, sessions, decisions, errors, reward_log,
                                        finished_sources=None if complete else finished_sources, combat_log=combat_log,
                                        journal=plan)
        if complete and replay is not None:
            if not replay.client.failed:
                result["room_replay_revision"] = room_replay.REVISION
            else:
                result["replay_failure"] = replay.client.error
                result["warnings"].insert(0, "房间重放进程中断。")
        return journal_timeline.report_summary(plan, result, complete)

    emit(report())
    check_cancelled()
    if not groups:
        return report(complete=True)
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
        backend = backend or review.SpireNetBackend(mod, advisor / "models")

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
