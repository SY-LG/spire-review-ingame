"""Optional floor workers. Only the coordinator owns report order and publishes previews."""
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from time import monotonic

import progressive
import review
import room_replay

# The offline benchmark may supply an importable callable. Normal analysis never
# loads a probe from an environment path.
worker_initializer = None


def worker_count(groups):
    value = os.environ.get("SPIRE_REVIEW_WORKERS", "1")
    if value not in ("1", "2"):
        raise ValueError("SPIRE_REVIEW_WORKERS 必须为 1 或 2")
    return min(int(value), max(1, groups))


def choices_first(groups, rows):
    """Move short floors with decisions ahead, never split their historical context."""
    def rank(key):
        _, folder = key
        entries = groups[key]
        relevant = any(
            r.get("choice_status") == "completed" or r.get("route_options")
            for _, serial, *_ in entries for r in (rows[f"{folder.name}:{serial}"],)
        )
        return (not relevant, len(entries))

    return {key: groups[key] for key in sorted(groups, key=rank)}


def _serve(pipe, stop, selection, targets, workers, config, initializer):
    mod, advisor, character, ledger, logs, route_picks, run, replay_dir, desktop = config

    def check():
        if stop.is_set():
            raise progressive.AnalysisCancelled()

    def priority():
        index = selection.value
        return targets[index] if index >= 0 else (0, "")

    if initializer is not None:
        initializer()
    check()
    vocab = review.RecordingBackend(mod).vocab()
    backend = review.SpireNetBackend(mod, advisor / "models")
    # Keep the official backend's thread count identical to serial analysis and
    # deepening. Small numerical drift can change tie ordering or block a merge.
    check()
    replay = room_replay.RoomReplay(run, replay_dir, desktop) if run is not None else None
    try:
        if replay is not None:
            replay.ledger = ledger
            replay.check_cancelled = check
        while not stop.is_set():
            if not pipe.poll(.05):
                continue
            key, entries = pipe.recv()
            rows, finished, errors = {}, set(), []

            def publish(count, pending, selected):
                pipe.send(("preview", rows, finished, []))

            progressive.refine({key: entries}, rows, finished, errors, backend, logs, character,
                               replay, ledger, vocab, route_picks, priority, publish, check)
            if replay is not None and replay.client.failed:
                raise RuntimeError(replay.client.error or "房间重放进程中断")
            pipe.send(("done", rows, finished, errors))
    finally:
        if replay is not None:
            replay.close()


def _worker(pipe, *args):
    with pipe:
        try:
            _serve(pipe, *args)
        except progressive.AnalysisCancelled:
            pass
        except Exception as exc:
            pipe.send(("error", f"{type(exc).__name__}: {exc}"))
            raise


def _next(pending, floor, source):
    matching = [key for key in pending if key[0] == floor]
    if matching:
        return next((key for key in matching if source.startswith(key[1].name + ":")), matching[0])
    return next(iter(pending))


def _merge(key, expected, message, rows, finished):
    kind, updates, completed, errors = message
    floor, folder = key
    if (kind not in ("preview", "done") or not updates.keys() <= expected or
            (kind == "done" and updates.keys() != expected) or not completed <= updates.keys() or
            any(row["floor"] != floor or row["session"] != folder.name or row["id"] != source
                for source, row in updates.items())):
        raise RuntimeError(f"第 {floor} 层复算画面与原始录制不一致")
    rows.update(updates)  # Replacing existing keys keeps recording order even across reloads.
    finished.update(completed)


def _shutdown(pool, stop):
    stop.set()
    # Drain in-flight previews so workers never block writing to a full pipe
    # while we wait for their replay cleanup to complete.
    deadline = monotonic() + 105
    reading = set(pool)
    while reading and monotonic() < deadline:
        for pipe in wait(reading, timeout=.1):
            try:
                pipe.recv()
            except (EOFError, OSError):
                reading.remove(pipe)
    failed = False
    for pipe, process in pool.items():
        pipe.close()
        process.join(max(0, deadline - monotonic()))
        if process.is_alive():
            process.kill()
            process.join()
        failed |= process.exitcode != 0
        process.close()
    if failed:
        raise RuntimeError("并行复盘进程未正常退出，本次结果未保存")


def distribute(workers, groups, rows, finished, errors, config, priority, progress, emit, check):
    """Send one floor at a time. An explicit user selection precedes queued work."""
    ctx = mp.get_context("spawn")
    targets = [(row["floor"], source) for source, row in rows.items()]
    indexes = {target: i for i, target in enumerate(targets)}
    selection, stop = ctx.Value("i", -1), ctx.Event()
    pending = dict(groups)
    active, pool, warnings, counts = {}, {}, {}, {}
    last = monotonic()
    try:
        for _ in range(workers):
            check()
            pipe, child = ctx.Pipe()
            process = ctx.Process(target=_worker, args=(child, stop, selection, targets, workers, config,
                                                       worker_initializer))
            try:
                process.start()
            except BaseException:
                pipe.close()
                raise
            finally:
                child.close()
            pool[pipe] = process
        while pending or active:
            check()
            focus = priority()
            selection.value = indexes.get(focus, -1)
            for pipe in pool:
                if pipe not in active and pending:
                    key = _next(pending, *focus)
                    entries = pending.pop(key)
                    active[pipe] = (key, {f"{key[1].name}:{e[1]}" for e in entries})
                    pipe.send((key, entries))
            focused = focus[1] in finished
            for pipe in wait(pool, timeout=.05):
                message = pipe.recv()
                if message[0] == "error":
                    raise RuntimeError("并行复盘失败：" + message[1])
                key, expected = active[pipe]
                _merge(key, expected, message, rows, finished)
                counts[key] = len(message[1])
                if message[0] == "done":
                    warnings[key] = message[3]
                    del active[pipe]
            if monotonic() - last >= 1 or (not focused and focus[1] in finished):
                progress(f"正在复算 {sum(counts.values())}/{len(rows)} 个局面 · {len(active)} 个楼层并行")
                emit()
                last = monotonic()
    except Exception as failure:
        try:
            _shutdown(pool, stop)
        except RuntimeError as cleanup:
            raise RuntimeError(f"{failure}（{cleanup}）") from failure
        raise
    except BaseException:
        # Cancellation is acknowledged only after every worker has exited.
        _shutdown(pool, stop)
        raise
    else:
        _shutdown(pool, stop)
    for key in groups:
        errors.extend(warnings[key][:max(0, 3 - len(errors))])
