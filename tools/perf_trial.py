"""Isolated single-trial entry point. Invoked by perf_suite.py, never by the mod."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
from time import perf_counter

import perf_probe


def save(path, data):
    path.write_text(perf_probe.canonical(data), encoding="utf-8")


def fingerprint(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.glob("*.py"))}


def inputs(review, room_replay, path, mod, engine):
    """Fingerprint only the requested run's log records, plus every dependency used for replay."""
    run = review.read_json(path)
    import run_journal
    journal = run_journal.load(review.OUTPUT, run)
    sessions = journal.sessions(review.ADVISOR / "frames")
    names = {s.name for s in sessions}
    files = [path, mod / "SpireAdvisor.json", mod.parent.parent / "release_info.json"]
    files += [entry[0] for folder in sessions for entry in journal.entries(folder)]
    files += list(room_replay.archive_for(run).glob("*.save"))
    files += list((review.ADVISOR / "models").glob("*.pt"))
    files += list((mod / "server").rglob("*.py")) + list((mod / "vocab").glob("*.json"))
    files += [p for p in engine.rglob("*") if p.is_file() and p.suffix not in (".log", ".pyc")]
    checksum = hashlib.sha256()
    for f in sorted(files):
        checksum.update(f.parent.name.encode() + b"/" + f.name.encode() + b"\0")
        with f.open("rb") as data:
            checksum.update(hashlib.file_digest(data, "sha256").digest())
    for log in [*sorted(review.ADVISOR.glob("decisions-*.jsonl")), review.OUTPUT / "run-journal.jsonl",
                review.OUTPUT / "combat-actions.jsonl"]:
        if not log.is_file():
            continue
        with log.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and (obj.get("game") in names or
                        (obj.get("start") == run.get("start_time") and obj.get("seed") == run.get("seed"))):
                    checksum.update(line.encode())
    return checksum.hexdigest()


def record_choices(report, when, visible):
    """Count a choice only when its estimates match the finished comparison."""
    for point in report["points"]:
        if point.get("review_kind") not in ("choice", "route") or point.get("replay_status"):
            continue
        rows = point.get("choice_results", [])
        if len(rows) < 2 or any(row.get("win") is None for row in rows):
            continue
        signature = perf_probe.canonical([point["review_source"], point["review_before"], point["pwin"],
                                          rows, point.get("comparison"), point.get("conservative_loss")])
        visible.setdefault(signature, when)


def choice_times(final, elapsed, visible):
    complete = {}
    record_choices(final, elapsed, complete)
    times = sorted(visible.get(key, elapsed) for key in complete)
    if not times:
        return {}
    return {"count": len(times), "first": times[0], "half": times[(len(times)-1)//2], "all": times[-1]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument("run")
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--engine", type=Path)
    args = parser.parse_args()
    source = args.source.resolve()
    out = args.trial.resolve()
    out.mkdir(parents=True, exist_ok=False)
    hashes = fingerprint(source)
    sys.path.insert(0, str(source))
    os.environ["SPIRE_REVIEW_PROBE_DIR"] = str(out)
    import review
    import progressive
    import room_replay

    mod = review.search_game()
    engine = args.engine or mod.parent / "SpireReviewInGame/replay-engine"
    path = next((p for p in review.list_runs(10000) if p.stem == args.run), None)
    if not path or not room_replay.available(review.read_json(path), engine):
        raise RuntimeError(f"{args.run} 缺少对局、存档或重放组件")
    dependencies = inputs(review, room_replay, path, mod, engine)
    perf_probe.install()
    if (source / "floor_parallel.py").exists():
        import floor_parallel
        floor_parallel.worker_initializer = perf_probe.install
    previews = []
    visible = {}
    last = 0.0
    started = perf_counter()

    def emit(report):
        before = perf_counter()
        review.write_json(out / "preview.json", report, compact=True)
        previews.append((perf_counter() - started, perf_counter() - before))
        record_choices(report, previews[-1][0], visible)

    def progress(message):
        nonlocal last
        if perf_counter() - last > 25:
            print(f"{args.run} {perf_counter()-started:.1f}s {message}", flush=True)
            last = perf_counter()

    def check():
        if (out / "stop").exists():
            raise progressive.AnalysisCancelled()

    data = progressive.analyze(path, mod, emit, lambda: (0, ""), progress, replay_dir=engine,
                               desktop=not args.direct, check_cancelled=check)
    elapsed = perf_counter() - started
    if hashes != fingerprint(source):
        raise RuntimeError("测试期间计算源码发生变化，本次结果无效")
    if dependencies != inputs(review, room_replay, path, mod, engine):
        raise RuntimeError("录像、存档、决策记录、模型或引擎发生变化，本次结果无效")
    save(out / "report.json", data)
    (out / "preview.json").unlink(missing_ok=True)
    counts, seconds = Counter(), Counter()
    for kind, duration, _, _ in perf_probe.read_events(out):
        counts[kind] += 1
        seconds[kind] += duration
    if not (previews and counts["evaluate"] and data.get("model") and data.get("decisions")
            and data.get("room_replay_revision") == room_replay.REVISION and not data.get("replay_failure")):
        raise RuntimeError("缺少预览、模型估值、有效重放或记录，拒绝计入成绩")
    metrics = dict(run=args.run, title=data["title"], elapsed=elapsed, first=previews[0][0],
                   choices=choice_times(data, elapsed, visible),
                   previews=len(previews), preview_seconds=sum(x[1] for x in previews),
                   calls=counts, seconds=seconds, decisions=len(data["decisions"]), nodes=len(data["points"]),
                   workers=int(os.environ.get("SPIRE_REVIEW_WORKERS", 1)),
                   transport="direct" if args.direct else os.environ.get("SPIRE_REVIEW_TRANSPORT","file"),
                   input_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), dependency_sha256=dependencies,
                   sources=hashes)
    save(out / "metrics.json", metrics)
    print(f"完成 {elapsed:.2f}s · {counts['evaluate']} 次估值，{counts['request']} 次重放，"
          f"{counts['_score_branch']} 个分支样本", flush=True)


if __name__ == "__main__":
    main()
