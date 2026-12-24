"""Offline developer verification tool for in-combat replay, model takeover, and per-turn diff.

Runs against real local Slay the Spire 2 runs (.run + room-entry checkpoints + combat-actions.jsonl
+ optional Advisor .bin frames) using the deployed SpireReviewInGame replay engine and official
SpireNet models. Intentionally does not start with ``test_`` so standard unit-test discovery skips it.

Examples:
    python -X utf8 tools/verify_combat_runs.py --latest 1
    python -X utf8 tools/verify_combat_runs.py --latest 1 --full
    python -X utf8 tools/verify_combat_runs.py --latest 6 --char DEFECT --full --out report.json
    python -X utf8 tools/verify_combat_runs.py --run 1797698532.run --floor 2 --full
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = REPO_ROOT / "SpireReviewInGame" / "bridge"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import bridge
import recording_source
import combat_actions
import combat_diff
import combat_replay
import review
import room_replay


def _default_history_roots(explicit: list[Path] | None = None) -> list[Path]:
    if explicit:
        return [p.resolve() for p in explicit if p.is_dir()]
    roots: list[Path] = []
    steam = review.ROAMING / "SlayTheSpire2" / "steam"
    if steam.is_dir():
        roots.append(steam)
    return roots


def _resolve_mod_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    advisor_mod = review.search_game()
    if advisor_mod is not None:
        deployed = advisor_mod.parent / "SpireReviewInGame"
        if (deployed / "replay-engine" / "host" / "SpireHost.dll").is_file():
            return deployed
    local_mod = REPO_ROOT / "SpireReviewInGame"
    if (local_mod / "replay-engine" / "host" / "SpireHost.dll").is_file():
        return local_mod
    raise RuntimeError(
        "找不到已部署的 SpireReviewInGame 目录（含 replay-engine/host/SpireHost.dll），"
        "请通过 --mod-dir 显式指定。"
    )


def _ensure_advisor_server_on_path(mod_dir: Path | None = None) -> Path | None:
    """Ensure SpireAdvisor's ``server`` directory is on ``sys.path`` in baseline-only mode.

    ``combat_replay._classify_relic_counter_diff`` and ``bridge._extract_disabled_melted`` import
    ``spire.proto``/``spire.schema`` to parse recorded Advisor ``.bin`` frames. Adding the server
    directory here makes those imports available without loading PyTorch or model weights.
    """
    candidates: list[Path] = []
    advisor_mod = review.search_game()
    if advisor_mod is not None:
        candidates.append(advisor_mod / "server")
    if mod_dir is not None:
        candidates.append(mod_dir.parent / "SpireAdvisor" / "server")
    for server_dir in candidates:
        if server_dir.is_dir():
            s = str(server_dir)
            if s not in sys.path:
                sys.path.insert(0, s)
            return server_dir
    return None


def _discover_runs(
    explicit_runs: list[str],
    *,
    latest: int,
    char_filter: str | None,
    history_roots: list[Path],
) -> tuple[list[Path], list[dict]]:
    """Return (resolved_run_paths, missing_explicit_errors)."""
    if explicit_runs:
        resolved: list[Path] = []
        missing: list[dict] = []
        for item in explicit_runs:
            p = Path(item)
            if p.is_file():
                resolved.append(p.resolve())
                continue
            found = None
            for root in history_roots:
                matches = list(root.rglob(item))
                if matches:
                    found = matches[0]
                    break
            if found is None:
                missing.append({"run": item, "stage": "discover", "error": f"run_not_found:{item}"})
            else:
                resolved.append(found.resolve())
        return resolved, missing

    all_runs: list[Path] = []
    for root in history_roots:
        all_runs.extend(root.rglob("*.run"))
    all_runs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    selected: list[Path] = []
    want_char = char_filter.strip().upper() if char_filter else ""
    actions_log = review.OUTPUT / "combat-actions.jsonl"
    for rpath in all_runs:
        try:
            run = json.loads(rpath.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if combat_actions.unsupported_run_reason(run):
            continue
        players = run.get("players") or []
        role = review.char_key(players[0].get("character")).upper() if players else ""
        if want_char and role != want_char:
            continue
        by_floor = combat_actions.load(actions_log, run)
        if not by_floor:
            continue
        selected.append(rpath.resolve())
        if len(selected) >= latest:
            break
    return selected, []


def _validate_takeover_result(tk: dict) -> str | None:
    if not isinstance(tk, dict):
        return "invalid_result:empty_takeover"
    if tk.get("abort"):
        return f"engine_aborted:{tk['abort']}"
    if tk.get("ok") is not True:
        return str(tk.get("error") or "takeover_failed")
    if not isinstance(tk.get("combatWon"), bool):
        return "invalid_result:missing_combatWon"
    if tk.get("combatFinished") is not True:
        return "invalid_result:combat_not_finished"
    if not isinstance(tk.get("finalSnapshot"), dict):
        return "invalid_result:missing_finalSnapshot"
    turns = tk.get("turns")
    if not isinstance(turns, list):
        return "invalid_result:missing_turns"
    if len(turns) == 0 and int(tk.get("modelSteps") or 0) > 0:
        return "invalid_result:empty_turns_with_steps"
    return None


def _validate_diff_result(df: dict, baseline: dict) -> str | None:
    if not isinstance(df, dict):
        return "invalid_result:empty_diff"
    if df.get("ok") is not True:
        turns = df.get("turns") or []
        t_errs = [t for t in turns if not t.get("ok")]
        if t_errs:
            return "; ".join(f"T{t.get('turn')}:{t.get('error')}" for t in t_errs)
        return str(df.get("error") or "diff_failed")
    expected_turns = sorted(int(k) for k in (baseline.get("turnStartSnapshots") or {}).keys())
    if not expected_turns:
        return "invalid_result:no_baseline_turns"
    turns = df.get("turns")
    if not isinstance(turns, list) or not turns:
        return "invalid_result:empty_diff_turns"
    actual_turns = [int(t.get("turn") or 0) for t in turns]
    if len(actual_turns) != len(set(actual_turns)):
        return f"invalid_result:duplicate_turns({actual_turns})"
    if sorted(actual_turns) != expected_turns:
        return f"invalid_result:turn_set_mismatch(got={sorted(actual_turns)},expected={expected_turns})"
    bad = [t for t in turns if t.get("ok") is not True]
    if bad:
        return "; ".join(f"T{t.get('turn')}:{t.get('error')}" for t in bad)
    if int(df.get("totalTurns") or 0) != len(turns):
        return f"invalid_result:totalTurns_mismatch({df.get('totalTurns')}!={len(turns)})"
    actual_diffs = sum(1 for t in turns if t.get("isDiff"))
    if int(df.get("diffTurns") or 0) != actual_diffs:
        return f"invalid_result:diffTurns_mismatch({df.get('diffTurns')}!={actual_diffs})"
    return None


def _summarize_l3(l3: dict | None) -> dict:
    d = l3 or {}
    return {
        "checked": int(d.get("checked") or 0),
        "matched": int(d.get("matched") or 0),
        "missing": int(d.get("missing") or 0),
        "skipped_shared": int(d.get("skipped_shared") or 0),
        "skipped_stale": int(d.get("skipped_stale") or 0),
        "transient_relic": int(d.get("transient_relic") or 0),
        "mismatched": list(d.get("mismatched") or ()),
    }


def verify_runs(
    run_paths: list[Path],
    *,
    mod_dir: Path,
    do_takeover: bool,
    do_diff: bool,
    floor_filter: int | None,
    require_l3: bool,
    initial_failures: list[dict] | None = None,
    explicit_mode: bool = False,
) -> dict:
    t_all = time.perf_counter()
    room_replay.ENGINE = mod_dir / "replay-engine"
    _ensure_advisor_server_on_path(mod_dir)
    dotnet, host_dll, game_dir, vocab_dir = bridge._resolve_combat_engine(mod_dir)
    names = bridge._load_game_names()
    frames_root = review.ADVISOR / "frames"
    need_model = do_takeover or do_diff
    host_source = "worktree" if mod_dir.resolve() == (REPO_ROOT / "SpireReviewInGame").resolve() else "deployed"

    totals = {
        "requested_runs": len(run_paths) + len(initial_failures or ()),
        "verified_runs": 0,
        "skipped_runs": 0,
        "combats": 0,
        "baseline_ok": 0,
        "baseline_fail": 0,
        "l3_checked": 0,
        "l3_matched": 0,
        "l3_missing": 0,
        "l3_skipped_shared": 0,
        "l3_skipped_stale": 0,
        "transient_relic": 0,
        "takeover_ok": 0,
        "takeover_fail": 0,
        "diff_ok": 0,
        "diff_fail": 0,
        "expected_turns": 0,
        "turns_ok": 0,
        "turns_failed": 0,
        "diff_turns": 0,
    }
    failures: list[dict] = list(initial_failures or ())
    skipped_runs: list[dict] = []
    run_reports: list[dict] = []
    models_meta: dict[str, dict] = {}

    # Pre-load run metadata & group by character with per-run error isolation.
    by_char: dict[str, list[tuple[Path, dict, list[int]]]] = {}
    for rp in run_paths:
        try:
            run = json.loads(rp.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            err = f"unreadable_run:{exc}"
            failures.append({"run": rp.name, "stage": "load_run", "error": err})
            skipped_runs.append({"run": rp.name, "reason": err})
            totals["skipped_runs"] += 1
            print(f"  [RUN {rp.name}] FAIL load_run: {err}", flush=True)
            continue

        unsupported = combat_actions.unsupported_run_reason(run)
        if unsupported:
            skipped_runs.append({"run": rp.name, "reason": f"unsupported_mode:{unsupported}"})
            totals["skipped_runs"] += 1
            if explicit_mode:
                failures.append({"run": rp.name, "stage": "mode_guard", "error": unsupported})
            continue

        try:
            if recording_source.select(rp).engine != recording_source.CURRENT:
                raise ValueError("战斗检查仅支持 0.15 操作日志。")
            recording = bridge._load_combat_recording(rp)
        except (OSError, RuntimeError, ValueError) as exc:
            failures.append({"run": rp.name, "stage": "recording", "error": str(exc)})
            continue
        _, plan, _, by_floor = recording
        floors = sorted(set(plan.attempts) | set(by_floor))
        if floor_filter is not None:
            floors = [f for f in floors if f == floor_filter]
        if not floors:
            reason = f"floor_{floor_filter}_not_found" if (floor_filter is not None and by_floor) else "no_combat_actions"
            skipped_runs.append({"run": rp.name, "reason": reason})
            totals["skipped_runs"] += 1
            continue

        players = run.get("players") or [{}]
        role = review.char_key(players[0].get("character")).upper() or "UNKNOWN"
        by_char.setdefault(role, []).append((rp, run, floors))

    client = combat_replay.CombatReplayClient(dotnet, host_dll, game_dir, vocab_dir)
    if by_char:
        client.start()
    try:
        for char_name, entries in by_char.items():
            engine = None
            if need_model:
                try:
                    ckpt, model_name, model_hash = bridge._resolve_model_ckpt(entries[0][1])
                    models_meta[char_name] = {"model": model_name, "modelHash": model_hash}
                    print(f"\n=== {char_name} | model={model_name} ({model_hash}) ===", flush=True)
                    engine = bridge._load_advisor_engine(mod_dir, ckpt)
                except Exception as exc:
                    err = f"model_load_error:{type(exc).__name__}:{exc}"
                    for rp, _, _ in entries:
                        failures.append({"run": rp.name, "char": char_name, "stage": "load_model", "error": err})
                        skipped_runs.append({"run": rp.name, "reason": err})
                        totals["skipped_runs"] += 1
                    print(f"=== {char_name} | FAIL load_model: {err} ===", flush=True)
                    continue
            else:
                print(f"\n=== {char_name} | baseline-only ===", flush=True)

            for run_path, run, floors in entries:
                print(
                    f"--- {run_path.name} (seed={run.get('seed')}, win={run.get('win')}, {len(floors)} combats) ---",
                    flush=True,
                )
                r_rec = {"run": run_path.name, "seed": run.get("seed"), "char": char_name, "combats": []}
                run_had_combat = False

                try:
                    recording = bridge._load_combat_recording(run_path)
                except (OSError, RuntimeError, ValueError) as exc:
                    failures.append({"run": run_path.name, "stage": "recording", "error": str(exc)})
                    continue
                for floor in floors:
                    totals["combats"] += 1
                    run_had_combat = True
                    f_rec: dict = {"floor": floor}
                    t0 = time.perf_counter()
                    try:
                        _, att, save_path = bridge._load_combat_context(run_path, floor, recording=recording)
                        ek = bridge._extract_event_choice_keys(run, floor)
                        dm = bridge._extract_disabled_melted(save_path, att)
                    except Exception as exc:
                        err = f"context_error: {exc}"
                        f_rec["error"] = err
                        totals["baseline_fail"] += 1
                        failures.append({"run": run_path.name, "floor": floor, "stage": "context", "error": err})
                        print(f"  [F{floor:02d}] FAIL context: {err}", flush=True)
                        r_rec["combats"].append(f_rec)
                        continue

                    try:
                        base, base_ms, gate = bridge.verify_fight(
                            client, att, save_path, ek, dm, require_l3=require_l3)
                    except Exception as exc:
                        err = f"{type(exc).__name__}: {exc}"
                        f_rec["baseline"] = {"ok": False, "error": err}
                        totals["baseline_fail"] += 1
                        failures.append({"run": run_path.name, "floor": floor, "stage": "baseline_exc", "error": err})
                        print(f"  [F{floor:02d}] EXC baseline: {err}", flush=True)
                        try:
                            client.close()
                            client.start()
                        except Exception as restart_exc:
                            failures.append({"run": run_path.name, "floor": floor, "stage": "host_restart", "error": str(restart_exc)})
                            r_rec["combats"].append(f_rec)
                            break
                        r_rec["combats"].append(f_rec)
                        continue

                    l3 = _summarize_l3(gate.get("l3"))
                    totals["l3_checked"] += l3["checked"]
                    totals["l3_matched"] += l3["matched"]
                    totals["l3_missing"] += l3["missing"]
                    totals["l3_skipped_shared"] += l3["skipped_shared"]
                    totals["l3_skipped_stale"] += l3["skipped_stale"]
                    totals["transient_relic"] += l3["transient_relic"]
                    f_rec["baseline"] = {
                        "ok": gate["ok"],
                        "error": gate["error"],
                        "ms": round(base_ms, 1),
                        "l3": l3,
                    }
                    if not gate["ok"]:
                        totals["baseline_fail"] += 1
                        failures.append({"run": run_path.name, "floor": floor, "stage": "baseline", "error": gate["error"]})
                        print(f"  [F{floor:02d}] FAIL baseline: {gate['error']}", flush=True)
                        r_rec["combats"].append(f_rec)
                        continue

                    totals["baseline_ok"] += 1
                    combat_failed = False

                    tk_summary = ""
                    if do_takeover:
                        try:
                            tk, tk_ms = client.run_takeover(
                                save_path,
                                att["actions"],
                                engine,
                                from_turn=1,
                                max_turns=0,
                                event_choice_keys=ek,
                                disabled_melted=dm,
                            )
                            tk_err = _validate_takeover_result(tk)
                            if tk_err is None:
                                bridge._localize_combat_turns(tk.get("turns") or [], names, base.get("turnStartSnapshots"))
                                totals["takeover_ok"] += 1
                                f_rec["takeover"] = {
                                    "ok": True,
                                    "ms": round(tk_ms, 1),
                                    "won": bool(tk["combatWon"]),
                                    "hp": tk["finalSnapshot"].get("hp"),
                                    "turns": len(tk["turns"]),
                                }
                                tk_summary = f"  tk={'W' if tk['combatWon'] else 'L'}({f_rec['takeover']['hp']}hp,{f_rec['takeover']['turns']}T)"
                            else:
                                combat_failed = True
                                totals["takeover_fail"] += 1
                                f_rec["takeover"] = {"ok": False, "error": tk_err}
                                failures.append({"run": run_path.name, "floor": floor, "stage": "takeover", "error": tk_err})
                                print(f"  [F{floor:02d}] FAIL takeover: {tk_err}", flush=True)
                        except Exception as exc:
                            combat_failed = True
                            err = f"{type(exc).__name__}: {exc}"
                            totals["takeover_fail"] += 1
                            f_rec["takeover"] = {"ok": False, "error": err}
                            failures.append({"run": run_path.name, "floor": floor, "stage": "takeover_exc", "error": err})
                            print(f"  [F{floor:02d}] EXC takeover: {err}", flush=True)
                            try:
                                client.close()
                                client.start()
                            except Exception as restart_exc:
                                failures.append({"run": run_path.name, "floor": floor, "stage": "host_restart", "error": str(restart_exc)})
                                r_rec["combats"].append(f_rec)
                                break

                    diff_summary = ""
                    if do_diff:
                        expected_n = len(base.get("turnStartSnapshots") or {})
                        totals["expected_turns"] += expected_n
                        try:
                            df = combat_diff.analyze_combat_turns(
                                save_path,
                                att["actions"],
                                client,
                                engine,
                                attempt=att,
                                frames_root=frames_root,
                                event_choice_keys=ek,
                                disabled_melted=dm,
                            )
                            turns = df.get("turns") if isinstance(df, dict) and isinstance(df.get("turns"), list) else []
                            ok_turns = sum(1 for t in turns if isinstance(t, dict) and t.get("ok") is True)
                            fail_turns = len(turns) - ok_turns
                            totals["turns_ok"] += ok_turns
                            totals["turns_failed"] += fail_turns
                            df_err = _validate_diff_result(df, base)
                            if df_err is None:
                                bridge._localize_combat_turns(turns, names, df.get("turnStartSnapshots"))
                                totals["diff_ok"] += 1
                                totals["diff_turns"] += int(df["diffTurns"])
                                f_rec["diff"] = {
                                    "ok": True,
                                    "expectedTurns": expected_n,
                                    "totalTurns": len(turns),
                                    "diffTurns": int(df["diffTurns"]),
                                }
                                diff_summary = f"  diff={df['diffTurns']}/{len(turns)}T"
                            else:
                                combat_failed = True
                                totals["diff_fail"] += 1
                                f_rec["diff"] = {
                                    "ok": False,
                                    "error": df_err,
                                    "expectedTurns": expected_n,
                                    "turnsOk": ok_turns,
                                    "turnsFailed": fail_turns,
                                }
                                failures.append({"run": run_path.name, "floor": floor, "stage": "diff", "error": df_err})
                                print(f"  [F{floor:02d}] FAIL diff: {df_err}", flush=True)
                        except Exception as exc:
                            combat_failed = True
                            err = f"{type(exc).__name__}: {exc}"
                            totals["diff_fail"] += 1
                            f_rec["diff"] = {"ok": False, "error": err, "expectedTurns": expected_n}
                            failures.append({"run": run_path.name, "floor": floor, "stage": "diff_exc", "error": err})
                            print(f"  [F{floor:02d}] EXC diff: {err}", flush=True)
                            try:
                                client.close()
                                client.start()
                            except Exception as restart_exc:
                                failures.append({"run": run_path.name, "floor": floor, "stage": "host_restart", "error": str(restart_exc)})
                                r_rec["combats"].append(f_rec)
                                break

                    if not combat_failed:
                        dt_s = time.perf_counter() - t0
                        tr_note = f" [tr={l3['transient_relic']}]" if l3["transient_relic"] else ""
                        won_ch = "W" if att.get("won") else "L"
                        print(
                            f"  [F{floor:02d}] OK ({won_ch})  L3={l3['matched']}/{l3['checked']}{tr_note}"
                            f"{tk_summary}{diff_summary}  ({dt_s:.1f}s)",
                            flush=True,
                        )
                    r_rec["combats"].append(f_rec)

                if run_had_combat:
                    totals["verified_runs"] += 1
                run_reports.append(r_rec)
    finally:
        client.close()

    if totals["combats"] == 0:
        status = "NO_DATA"
        ok = False
    elif failures:
        status = "FAILED"
        ok = False
    else:
        status = "OK"
        ok = True

    return {
        "ok": ok,
        "status": status,
        "elapsedSec": round(time.perf_counter() - t_all, 1),
        "meta": {
            "bridgeSource": "worktree",
            "hostSource": host_source,
            "requireL3": require_l3,
            "doTakeover": do_takeover,
            "doDiff": do_diff,
            "floorFilter": floor_filter,
            "models": models_meta,
        },
        "totals": totals,
        "skippedRuns": skipped_runs,
        "failures": failures,
        "runs": run_reports,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="append", default=[], help="Explicit .run path or filename (repeatable).")
    parser.add_argument("--latest", type=int, default=1, help="Number of latest recorded runs to scan when --run is omitted (default: 1).")
    parser.add_argument("--char", type=str, default=None, help="Filter by character key (e.g. IRONCLAD, SILENT, DEFECT, REGENT, NECROBINDER, FOOL).")
    parser.add_argument("--floor", type=int, default=None, help="Verify only a specific floor.")
    parser.add_argument("--full", action="store_true", help="Run baseline + full model takeover + all-turn diff.")
    parser.add_argument("--takeover", action="store_true", help="Include full model takeover (fromTurn=1).")
    parser.add_argument("--diff", action="store_true", help="Include all-turn diff analysis.")
    parser.add_argument("--no-l3", action="store_true", help="Relax outer baseline L3 gate (only valid without --diff/--full).")
    parser.add_argument("--history-dir", action="append", type=Path, default=[], help="Override STS2 .run history search directory (repeatable).")
    parser.add_argument("--mod-dir", type=Path, default=None, help="Override deployed SpireReviewInGame mod directory.")
    parser.add_argument("--out", type=Path, default=None, help="Write detailed JSON report to this path.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.no_l3 and (args.diff or args.full):
        parser.error("--no-l3 仅支持与纯 baseline 或 --takeover 搭配；--diff 与 --full 始终走生产严格 L3 门控。")

    mod_dir = _resolve_mod_dir(args.mod_dir)
    run_paths, missing_explicit = _discover_runs(
        args.run,
        latest=max(1, args.latest),
        char_filter=args.char,
        history_roots=_default_history_roots(args.history_dir),
    )

    report = verify_runs(
        run_paths,
        mod_dir=mod_dir,
        do_takeover=args.full or args.takeover,
        do_diff=args.full or args.diff,
        floor_filter=args.floor,
        require_l3=not args.no_l3,
        initial_failures=missing_explicit,
        explicit_mode=bool(args.run),
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n================ SUMMARY ({report['status']}) ================", flush=True)
    print(json.dumps(report["totals"], ensure_ascii=False, indent=2), flush=True)
    if report["skippedRuns"]:
        print("Skipped runs:", report["skippedRuns"], flush=True)
    print(f"Elapsed: {report['elapsedSec']}s | Failures: {len(report['failures'])}", flush=True)
    for f in report["failures"]:
        print("  FAIL:", f, flush=True)
    if report["status"] == "NO_DATA":
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
