"""Sequential combat worker for a single 0.15 report. The game owns the input stream."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys

import bridge
from progressive import AnalysisCancelled
import recording_source


def execute(session, request, progress):
    if "floors" in request:
        floors = request["floors"]
        if not isinstance(floors, list) or not all(type(f) is int and f > 0 for f in floors):
            raise ValueError("战斗缓存请求的楼层无效。")
        return {"hits": session.cached_fights(floors)}
    floor, start = request["floor"], request["start"]
    if type(floor) is not int or floor < 1 or type(start) is not int or start < 0:
        raise ValueError("战斗复盘请求的楼层或回合无效。")
    return session.analyze(floor, start, progress)


def serve(args):
    if recording_source.select(args.run).engine != recording_source.CURRENT:
        raise RuntimeError("该录制不能使用 0.15 战斗分析进程。")

    def progress(message):
        print("@progress " + message, flush=True)

    with closing(bridge.CombatSession(args)) as session:
        for line in sys.stdin:
            try:
                result = execute(session, json.loads(line), progress)
            except AnalysisCancelled:
                session.close()
                result = {"cancelled": True}
            except bridge.BaselineError as exc:
                result = {"error": str(exc)}
            except Exception as exc:
                # After an interrupted pipe exchange a fresh host is required.
                session.close()
                result = {"error": str(exc) or type(exc).__name__}
            print("@result " + json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--cancel", type=Path, required=True)
    parser.add_argument("--desktop-replay", action="store_true")
    serve(parser.parse_args())
