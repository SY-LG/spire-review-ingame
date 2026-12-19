"""Read-only check of every shared combat observation in one or more finished runs.

python -B tools/verify_combat_coverage.py --actions combat-actions.jsonl --reports-dir reports sample.run
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_actions
import review
import saved_reports


def verify_coverage(ledger, rows):
    """Derive the expected groups from the ledger, never from reconstructed rows."""
    observed = defaultdict(list)
    for row in rows:
        if row.get("combat"):
            observed[row.get("floor"), row.get("session"), row.get("serial")].append(row)
    errors = []
    battles = groups = actions = covered = 0
    for floor, attempts in ledger.items():
        attempt = combat_actions.final_attempt(attempts)
        if not attempt:
            continue
        battles += 1
        by_scan = defaultdict(list)
        for seq, act in enumerate(attempt["actions"], 1):
            if act.get("seq") != seq or act.get("floor") != floor:
                errors.append(f"第 {floor} 层动作日志序号 {seq} 或楼层不符")
            by_scan[act.get("session"), act.get("serial")].append(act)
        for (session, serial), expected in by_scan.items():
            if len(expected) < 2:
                continue
            groups += 1
            actions += len(expected)
            label = f"第 {floor} 层 {session}:{serial}"
            if not session or not serial or serial < 0:
                errors.append(f"{label} 缺少有效实录画面编号")
                continue
            actual = observed[floor, session, serial]
            wanted = [act.get("seq") for act in expected]
            seen = [r.get("combat_seq") for r in actual]
            if seen != wanted:
                errors.append(f"{label} 应有操作 {wanted}，实际为 {seen}")
            for i, act in enumerate(expected):
                seq = act.get("seq")
                if i >= len(actual) or seen[i] != seq or seen.count(seq) != 1:
                    continue
                row = actual[i]
                verbs = ({"SELECT_CARD", "CONFIRM_SELECTION", "SKIP"} if act["verb"] == "choice_result"
                         else {act["verb"].upper()})
                if (row.get("round") != act["round"] or row.get("decision_verb") not in verbs
                        or row.get("incomplete_group") or not row.get("chosen") or row.get("pwin") is None
                        or bool(row.get("reconstructed")) != (i > 0)):
                    errors.append(f"{label} 操作 {seq} 的回合、动作、估值或补算标记不符")
                    continue
                covered += 1
    if not battles:
        errors.append("对局没有对应的战斗日志")
    return dict(battles=battles, groups=groups, actions=actions, covered=covered, errors=errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path, help="对局历史 .run 文件")
    parser.add_argument("--actions", type=Path, default=review.OUTPUT / "combat-actions.jsonl")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--reports-dir", type=Path, default=review.OUTPUT / "reports")
    source.add_argument("--report", type=Path, help="指定单场对局的报告 JSON")
    args = parser.parse_args()
    if args.report and len(args.runs) != 1:
        parser.error("--report 只适用于一场对局")
    failed = False
    for path in args.runs:
        try:
            run = review.read_json(path)
            report = review.read_json(args.report or args.reports_dir / saved_reports.path_for(path).name)
            result = verify_coverage(combat_actions.load(args.actions, run), report["decisions"])
            print(f"{path.name}  {result['battles']} 场战斗，{result['groups']} 组连续操作，"
                  f"核对通过 {result['covered']}/{result['actions']} 手")
            for problem in result["errors"]:
                print(f"  {problem}")
            failed |= bool(result["errors"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"{path.name} 无法核实，{exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
