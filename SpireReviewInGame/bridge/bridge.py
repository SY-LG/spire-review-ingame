"""Small command-line bridge between the Godot mod and the local reviewer."""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep

import review
import room_replay
import saved_reports


def run_list():
    runs = []
    for path in review.list_runs():
        try:
            record = review.read_json(path)
            stats = (record.get("players") or [{}])[0]
            role = review.char_key(stats.get("character"))
            captured = bool(review.find_sessions(record, path, review.ADVISOR / "frames"))
            runs.append({
                "path": str(path),
                "date": datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M"),
                "title": f"{review.CHARACTERS.get(role, role or '未知角色')}  A{record.get('ascension', '—')}",
                "result": "弃局" if record.get("was_abandoned") else "通关" if record.get("win") else "未通关",
                "captured": captured,
                "replay_available": room_replay.available(record),
            })
        except (OSError, ValueError, TypeError):
            continue
    return {"runs": runs, "recording": review.review_ready(review.search_game()),
            "cache_format": saved_reports.FORMAT, "replay_revision": room_replay.REVISION}


def analyze_run(args, progress):
    from progressive import AnalysisCancelled

    def check_cancelled():
        marker = getattr(args, "cancel", None)
        if marker is not None and marker.exists():
            raise AnalysisCancelled()

    check_cancelled()
    destination = saved_reports.path_for(args.run)
    previous = saved_reports.load(destination)
    needs_replay = previous is not None and args.progressive and previous.get("room_replay_revision") != room_replay.REVISION \
        and room_replay.available(review.read_json(args.run))
    deep = getattr(args, "deep", None)
    if previous is not None and not args.refresh and not needs_replay and not deep:
        progress("已读取本地分析…")
        return previous

    if args.progressive:
        progress("正在打开录制文件…")
        from progressive import analyze

        focus = (0, "")
        checked = 0.0

        def priority():
            nonlocal focus, checked
            now = monotonic()
            if now - checked >= 0.06:
                checked = now
                try:
                    floor, _, source = args.priority.read_text(encoding="utf-8").strip().partition(" ")
                    if floor.isdecimal() and source:
                        focus = (int(floor), source)
                except OSError:
                    pass
            return focus

        def emit(report):
            for attempt in range(4):
                try:
                    review.write_json(args.preview, report, compact=True)
                    return
                except PermissionError:
                    if attempt == 3 and not args.preview.exists():
                        raise
                    sleep(0.02)

        if previous is not None:
            emit(previous)
        if deep:
            from progressive import deepen
            data = deepen(args.run, review.search_game(), previous, deep, progress, check_cancelled,
                          desktop=getattr(args, "desktop_replay", False))
        else:
            # Keep the saved result visible throughout an explicit refresh.
            data = analyze(args.run, review.search_game(), emit if previous is None else lambda _: None,
                           priority, progress, desktop=getattr(args, "desktop_replay", False),
                           check_cancelled=check_cancelled)
    else:
        data = review.build_report(args.run, mod=review.search_game(), progress=progress)

    check_cancelled()
    if not saved_reports.has_model_estimates(data):
        if previous is not None:
            raise RuntimeError("本次未取得新的模型估值，已保留原分析。")
        return data
    if data.get("replay_failure") and previous is not None:
        return data
    try:
        if saved_reports.path_for(args.run) == destination:
            return saved_reports.save(destination, data)
        data["warnings"].insert(0, "分析时对局文件发生变化，本次结果未保存。")
    except OSError:
        data["warnings"].insert(0, "本次分析无法保存到本地。")
    return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=("list", "analyze"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--run", type=Path)
    parser.add_argument("--progressive", action="store_true")
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--priority", type=Path)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--deep", help="Only enumerate the single-card targets of this review source")
    parser.add_argument("--desktop-replay", action="store_true")
    parser.add_argument("--cancel", type=Path)
    args = parser.parse_args()
    if args.task == "analyze":
        if not args.run:
            parser.error("analyze requires --run")
        if args.deep and (not args.progressive or args.refresh):
            parser.error("--deep requires --progressive and excludes --refresh")
        if args.progressive and (args.preview is None or args.priority is None):
            parser.error("progressive analysis requires --preview and --priority")
        from progressive import AnalysisCancelled
        try:
            data = analyze_run(args, lambda message: print(message, flush=True))
        except AnalysisCancelled:
            # analyze() has already closed the replay worker before returning here.
            data = {"cancelled": True}
            print("已停止分析。", flush=True)
    else:
        data = run_list()
    review.write_json(args.output, data, compact=True)


if __name__ == "__main__":
    main()
