"""Read-only check of every committed input, including single inputs without an Advisor serial.

python -B tools/verify_combat_coverage.py --actions combat-actions.jsonl --reports-dir reports sample.run
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import combat_actions
import review
import saved_reports


def verify_coverage(ledger, rows):
    """Derive the expected sequence from the ledger, independently of the renderer."""
    observed = defaultdict(list)
    for row in rows:
        if row.get("combat") and row.get("combat_seq") is not None:
            observed[row["floor"]].append(row)
    errors = []
    battles = groups = actions = covered = unvalued = 0
    for floor, attempts in ledger.items():
        attempt = combat_actions.final_attempt(attempts)
        if not attempt:
            continue
        battles += 1
        expected = attempt["actions"]
        actual = observed.pop(floor, [])
        actions += len(expected)
        refs = Counter((a.get("session"), a.get("serial")) for a in expected if a.get("serial"))
        groups += sum(n > 1 for n in refs.values())
        seen = [r["combat_seq"] for r in actual]
        if seen != list(range(1, len(expected) + 1)):
            errors.append(f"第 {floor} 层应有 {len(expected)} 手，实际序号为 {seen}")
        previous = set()
        for seq, (act, row) in enumerate(zip(expected, actual), 1):
            ref = act.get("session"), act.get("serial")
            shared = ref in previous
            previous.add(ref)
            label = f"第 {floor} 层操作 {seq}"
            if (act.get("seq") != seq or act.get("floor") != floor or row["combat_seq"] != seq
                    or row.get("combat_attempt") != attempt["attempt"] or row.get("round") != act["round"]
                    or not row.get("chosen")):
                errors.append(f"{label} 的战斗、序号、回合或操作不符")
                continue
            if row.get("observation") == "action_only":
                if (not row.get("replay_status") or row.get("decision_verb") != act["verb"].upper()
                        or row.get("reconstructed") or row.get("pwin") is not None
                        or row.get("action_after_pwin") is not None or row.get("top")):
                    errors.append(f"{label} 缺失原因或估值标记不符")
                else:
                    unvalued += 1
                continue
            verbs = ({"SELECT_CARD", "CONFIRM_SELECTION", "SKIP"} if act["verb"] == "choice_result"
                     else {act["verb"].upper()})
            if (row.get("decision_verb") not in verbs or row.get("pwin") is None or row.get("incomplete_group")
                    or (row.get("serial") and (row.get("session"), row["serial"]) != ref)
                    or bool(row.get("reconstructed")) != (shared or not row.get("serial"))
                    or not row.get("serial") and row.get("live_result")):
                errors.append(f"{label} 的实战来源、动作、估值或补算标记不符")
                continue
            covered += 1
    if observed:
        errors.append(f"有操作来自未记录战斗的楼层 {sorted(observed)}")
    if not battles:
        errors.append("对局没有对应的战斗日志")
    return dict(battles=battles, groups=groups, actions=actions, covered=covered, unvalued=unvalued, errors=errors)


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
                  f"已估值 {result['covered']}/{result['actions']} 手，仅有操作记录 {result['unvalued']} 手")
            for problem in result["errors"]:
                print(f"  {problem}")
            failed |= bool(result["errors"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"{path.name} 无法核实，{exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
