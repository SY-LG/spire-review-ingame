"""Offline batch verification tool for Practice Branch specs & SpireAdvisor context prefixes.

Scans local Slay the Spire 2 runs (.run + checkpoints + combat-actions.jsonl + run-journal.jsonl
+ Advisor .bin frames) and evaluates recorded decision points across room types and combat.
Automatically skips runs that are wholly unavailable (unsupported mode per combat_actions,
missing checkpoints, or missing Advisor recordings).

Exit codes:
    0 - At least 1 valid sample evaluated with 0 invariant failures, 0 handoff mismatches, and 0 exceptions.
    1 - One or more invariant violations, handoff mismatches, or unexpected exceptions detected.
    2 - NO_DATA (0 candidate nodes evaluated).

Intentionally does not start with ``test_`` so standard unittest discovery skips it.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "SpireReviewInGame" / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import review
from practice_verify import verify_run

SCRIPT_VERSION = 5


def _find_history_roots() -> list[Path]:
    steam = review.ROAMING / "SlayTheSpire2" / "steam"
    return [steam] if steam.is_dir() else []


def _discover_runs(
    explicit_runs: list[str],
    *,
    latest: int,
    since_ts: float | None,
    char_filter: str | None,
    history_roots: list[Path] | None = None,
) -> list[Path]:
    roots = history_roots if history_roots is not None else _find_history_roots()
    if explicit_runs:
        out: list[Path] = []
        for item in explicit_runs:
            p = Path(item)
            if p.is_file():
                out.append(p.resolve())
                continue
            found = None
            for root in roots:
                matches = list(root.rglob(item))
                if matches:
                    found = matches[0]
                    break
            if found is None:
                raise FileNotFoundError(f"找不到对局文件：{item}")
            out.append(found.resolve())
        return out

    all_runs: list[Path] = []
    for root in roots:
        all_runs.extend(root.rglob("*.run"))
    all_runs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    want_char = (char_filter or "").strip().upper()
    out = []
    for p in all_runs:
        if since_ts is not None and p.stat().st_mtime < since_ts:
            continue
        if want_char:
            try:
                run = review.read_json(p)
                players = run.get("players") or [{}]
                role = review.char_key(players[0].get("character")).upper()
                if role != want_char:
                    continue
            except Exception:
                continue
        out.append(p.resolve())
        if latest > 0 and len(out) >= latest:
            break
    return out


def run_cli(argv: list[str] | None = None, *, backend=None, history_roots: list[Path] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Batch offline verification for Practice Branch specs & Advisor prefixes.")
    ap.add_argument("--run", action="append", default=[], help="Specific .run filename or path (repeatable).")
    ap.add_argument("--latest", type=int, default=25, help="Scan latest N runs (default 25; 0 = unlimited with --since).")
    ap.add_argument("--since", default="", help="Only include runs modified on/after YYYY-MM-DD.")
    ap.add_argument("--char", default="", help="Filter by character (e.g. DEFECT, FOOL, SILENT).")
    ap.add_argument("--max-combat-per-floor", type=int, default=3, help="Sample up to K combat frames per floor (0 = all).")
    ap.add_argument("--out", type=Path, help="Optional JSON report output path (always written even on failure).")
    args = ap.parse_args(argv)

    since_ts = datetime.strptime(args.since, "%Y-%m-%d").timestamp() if args.since else None
    if backend is None:
        adv_mod = review.search_game()
        if adv_mod is None:
            raise RuntimeError("找不到 SpireAdvisor 安装目录。")
        backend = review.RecordingBackend(adv_mod)

    runs = _discover_runs(
        args.run, latest=args.latest, since_ts=since_ts, char_filter=args.char, history_roots=history_roots
    )
    print(f"Discovered {len(runs)} candidate .run files...", flush=True)

    t0 = time.perf_counter()
    skipped: Counter[str] = Counter()
    empty_runs: list[str] = []
    ok_runs: list[dict[str, Any]] = []
    tot_gen: Counter[str] = Counter()
    tot_ver: Counter[str] = Counter()
    tot_deg: Counter[str] = Counter()
    tot_inv_fail: Counter[str] = Counter()
    tot_ho_fail: Counter[str] = Counter()
    tot_rej: Counter[str] = Counter()
    tot_rej_reasons: Counter[str] = Counter()
    tot_rej_ex: dict[str, str] = {}
    tot_inv_errs: list[str] = []
    tot_ho_errs: list[str] = []
    tot_unexp_rej: list[str] = []
    tot_unexp: list[str] = []
    tot_loss: Counter[str] = Counter()
    by_char: Counter[str] = Counter()

    for idx, rp in enumerate(runs, start=1):
        try:
            res = verify_run(rp, backend, max_combat_per_floor=args.max_combat_per_floor)
        except Exception as exc:
            res = {"status": "error", "run": rp.name, "reason": f"{type(exc).__name__}: {exc}"}
        st = res["status"]
        if st == "skip":
            skipped[res["reason"]] += 1
            continue
        if st == "empty":
            empty_runs.append(res["run"])
            tot_loss.update(res.get("loss") or {})
            continue
        if st == "error":
            tot_unexp.append(f"{res['run']}: {res['reason']}")
            continue

        ok_runs.append(res)
        by_char[res["char"]] += 1
        tot_gen.update(res["generated"])
        tot_ver.update(res["verified"])
        tot_deg.update(res.get("degraded") or {})
        tot_inv_fail.update(res["invariant_failed"])
        tot_ho_fail.update(res["handoff_failed"])
        tot_rej.update(res["rejected"])
        tot_rej_reasons.update(res["reject_reasons"])
        for k, ex in res["reject_examples"].items():
            tot_rej_ex.setdefault(k, ex)
        tot_inv_errs.extend(res["invariant_errors"])
        tot_ho_errs.extend(res["handoff_errors"])
        tot_unexp_rej.extend(res.get("unexpected_rejections") or ())
        tot_unexp.extend(res["unexpected_errors"])
        tot_loss.update(res.get("loss") or {})
        print(
            f"  [{idx}/{len(runs)}] {rp.name} ({res['char']}): "
            f"verified={sum(res['verified'].values())}/{sum(res['generated'].values())} "
            f"degraded={sum((res.get('degraded') or {}).values())} "
            f"rejected={sum(res['rejected'].values())} inv_fail={sum(res['invariant_failed'].values())} "
            f"ho_fail={sum(res['handoff_failed'].values())}",
            flush=True,
        )

    elapsed = time.perf_counter() - t0
    total_evaluated = sum(tot_gen.values()) + sum(tot_rej.values())
    total_verified = sum(tot_ver.values())
    total_failures = sum(tot_inv_fail.values()) + sum(tot_ho_fail.values()) + len(tot_unexp_rej) + len(tot_unexp)

    if total_evaluated == 0:
        status_label = "NO_DATA"
        exit_code = 2
    elif total_failures > 0 or total_verified == 0:
        status_label = "FAIL"
        exit_code = 1
    else:
        status_label = "PASS"
        exit_code = 0

    print(f"\n=== Practice Offline Verification [{status_label}] ({elapsed:.1f}s) ===")
    print(
        f"Evaluated runs: {len(ok_runs)} {dict(by_char)} | Empty runs: {len(empty_runs)} | "
        f"Skipped runs: {sum(skipped.values())} {dict(skipped)}"
    )
    print(f"Sample loss: {dict(tot_loss)}")

    print("\n--- Node Verification Summary by Kind ---")
    all_kinds = sorted(set(tot_gen) | set(tot_rej))
    print(f"  {'Kind':<12} {'Verified':>8} {'Degraded':>8} {'Generated':>9} {'InvFail':>8} {'HandoffFail':>11} {'Rejected':>9}")
    for k in all_kinds:
        print(
            f"  {k:<12} {tot_ver[k]:>8} {tot_deg[k]:>8} {tot_gen[k]:>9} {tot_inv_fail[k]:>8} "
            f"{tot_ho_fail[k]:>11} {tot_rej[k]:>9}"
        )

    if tot_inv_errs:
        print(f"\n--- Invariant Errors ({len(tot_inv_errs)}) ---")
        for e in tot_inv_errs[:10]:
            print(f"  [INV] {e}")
    if tot_ho_errs:
        print(f"\n--- Handoff Mismatches / Prefix Errors ({len(tot_ho_errs)}) ---")
        for e in tot_ho_errs[:10]:
            print(f"  [HO]  {e}")
    if tot_unexp_rej:
        print(f"\n--- Unexpected Rejections ({len(tot_unexp_rej)}) ---")
        for e in tot_unexp_rej[:10]:
            print(f"  [UREJ] {e}")
    if tot_unexp:
        print(f"\n--- Unexpected Exceptions ({len(tot_unexp)}) ---")
        for e in tot_unexp[:10]:
            print(f"  [ERR] {e}")

    if tot_rej_reasons:
        total_rej_sum = sum(tot_rej_reasons.values())
        print(f"\n--- Rejections by Reason (total={total_rej_sum}) ---")
        top = tot_rej_reasons.most_common(12)
        shown = 0
        for kr, cnt in top:
            shown += cnt
            print(f"  [{cnt:>4}] {kr}")
            print(f"         e.g. {tot_rej_ex.get(kr, '')}")
        if total_rej_sum > shown:
            print(f"  ... and {total_rej_sum - shown} more across {len(tot_rej_reasons) - len(top)} additional categories")

    if args.out:
        args.out.write_text(
            json.dumps(
                {
                    "scriptVersion": SCRIPT_VERSION,
                    "status": status_label,
                    "exitCode": exit_code,
                    "elapsedSec": round(elapsed, 2),
                    "sampling": {
                        "latest": args.latest,
                        "since": args.since,
                        "char": args.char,
                        "maxCombatPerFloor": args.max_combat_per_floor,
                    },
                    "evaluatedRuns": len(ok_runs),
                    "emptyRuns": empty_runs,
                    "byChar": dict(by_char),
                    "skippedRuns": dict(skipped),
                    "sampleLoss": dict(tot_loss),
                    "generated": dict(tot_gen),
                    "verified": dict(tot_ver),
                    "degraded": dict(tot_deg),
                    "invariantFailed": dict(tot_inv_fail),
                    "handoffFailed": dict(tot_ho_fail),
                    "rejected": dict(tot_rej),
                    "rejectReasons": dict(tot_rej_reasons),
                    "invariantErrors": tot_inv_errs,
                    "handoffErrors": tot_ho_errs,
                    "unexpectedRejections": tot_unexp_rej,
                    "unexpectedErrors": tot_unexp,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"\nSaved JSON report -> {args.out}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(run_cli())
