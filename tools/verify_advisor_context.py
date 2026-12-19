"""Offline verification suite for Practice Branch SpireAdvisor context reconstruction.

Consolidates P0-B (4-category request-chain audit), P0-C (Full-Run A vs Floor-Truncated B +
negative control), and P0-D (OBS v1 offset 20/24 remapping + intervening peek handoff check).

Usage (requires local SpireAdvisor recordings and official models):
    python -B -X utf8 tools/verify_advisor_context.py --session 375ff44d-5 --diff --targets 4126,4396,4521,4885
    python -B -X utf8 tools/verify_advisor_context.py --session 375ff44d-6 --audit
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import sys
import time
import numpy as np

BRIDGE = Path(__file__).resolve().parent.parent / "SpireReviewInGame" / "bridge"
if str(BRIDGE) not in sys.path:
    sys.path.insert(0, str(BRIDGE))

import practice_advisor
import review


def audit_session(session_name: str) -> None:
    adv_mod = review.search_game()
    if adv_mod is None:
        raise RuntimeError("SpireAdvisor installation not found.")
    folder = review.ADVISOR / "frames" / session_name
    entries = review.frame_files(folder)
    backend = review.RecordingBackend(adv_mod)
    schema = backend.schema
    vocab = backend.vocab()
    logs = review.picked_actions(review.ADVISOR, [folder])

    counts = Counter()
    unlogged_kinds = Counter()
    invalid_chosen_kinds = Counter()
    for ser, _, auto, fr, actual, chosen in review.recorded_decisions(folder, entries, backend, logs, vocab=vocab):
        kind = schema.Kind(int(fr.kind)).name
        counts["total"] += 1
        if auto:
            counts["auto_bin"] += 1
        elif not actual:
            counts["unlogged_non_auto"] += 1
            unlogged_kinds[kind] += 1
        elif isinstance(chosen, int) and 0 <= chosen < fr.n_actions:
            counts["valid_logged"] += 1
        else:
            counts["invalid_chosen"] += 1
            invalid_chosen_kinds[kind] += 1

    print(f"=== Audit {session_name} ===")
    print(f"  total={counts['total']} valid_logged={counts['valid_logged']} auto_bin={counts['auto_bin']} "
          f"unlogged_non_auto={counts['unlogged_non_auto']} {dict(unlogged_kinds)} "
          f"invalid_chosen={counts['invalid_chosen']} {dict(invalid_chosen_kinds)}")


def run_diff(session_name: str, target_serials: list[int], neg_serial: int | None) -> None:
    adv_mod = review.search_game()
    if adv_mod is None:
        raise RuntimeError("SpireAdvisor installation not found.")
    sys.path.insert(0, str(adv_mod / "server"))
    from infer import AdvisorEngine  # type: ignore

    folder = review.ADVISOR / "frames" / session_name
    entries = review.frame_files(folder)
    backend = review.RecordingBackend(adv_mod)
    schema = backend.schema
    vocab = backend.vocab()
    logs = review.picked_actions(review.ADVISOR, [folder])
    raw_by_serial = {ser: path.read_bytes() for path, ser, _, _ in entries}

    chain = []
    char_name = ""
    for ser, _, auto, fr, actual, chosen in review.recorded_decisions(folder, entries, backend, logs, vocab=vocab):
        if not char_name:
            char_id = int(fr.tables[schema.Table.SEATS][0, schema.SeatCol.CHARACTER_ID])
            char_name = str(vocab.name("character", char_id) or "").upper()
        if auto or not actual:
            continue
        if not (chosen == -1 or (isinstance(chosen, int) and 0 <= chosen < fr.n_actions)):
            continue
        chain.append({
            "serial": int(ser),
            "floor": int(fr.gvals[schema.G.TOTAL_FLOOR]),
            "kind": schema.Kind(int(fr.kind)).name,
            "episode_id": int(fr.episode_id),
            "step_id": int(fr.step_id),
            "chosen": int(chosen),
            "raw": raw_by_serial[ser],
        })

    ckpt = sorted((review.ADVISOR / "models").glob(f"{char_name}-*.pt"), key=lambda p: p.stat().st_mtime, reverse=True)[0]
    engine = AdvisorEngine(ckpt=ckpt, vocab_dir=adv_mod / "vocab", device="cpu")
    print(f"=== Diff A vs B: session={session_name}, char={char_name}, model={ckpt.name} ===")

    def snap(game: str, resp: dict) -> dict:
        st = engine._get_game(game)
        ux = engine.ux_guard._ep.get(game)
        acts = resp.get("actions") or []
        rs = resp.get("status") or {}
        return {
            "active_bans": () if st.cycle is None else tuple(st.cycle.active_bans),
            "ux_skipped_cr": [] if ux is None else [sorted(r.skipped_cr_pos) for r in ux.reward_sets],
            "rows": [int(a["row"]) for a in acts],
            "banned": [bool(a.get("banned")) for a in acts],
            "probs": np.asarray([float(a.get("prob") or 0.0) for a in acts], dtype=np.float64),
            "pwin": float(resp.get("pwin") or 0.0),
            "banned_rows": list(rs.get("banned_rows") or []),
        }

    def diff_snaps(a: dict, b: dict) -> list[str]:
        out = []
        for k in ("active_bans", "ux_skipped_cr", "rows", "banned", "banned_rows"):
            if a[k] != b[k]:
                out.append(f"{k}: {a[k]} vs {b[k]}")
        if abs(a["pwin"] - b["pwin"]) > 1e-5:
            out.append(f"pwin: {a['pwin']} vs {b['pwin']}")
        if a["probs"].size and float(np.max(np.abs(a["probs"] - b["probs"]))) > 1e-5:
            out.append(f"probs_max_diff={float(np.max(np.abs(a['probs'] - b['probs']))):.2e}")
        return out

    # Path A: Full-run continuous
    engine.reset_game("path_A")
    snaps_a: dict[int, dict] = {}
    p_act, p_step, p_ep = -1, None, None
    req_id = 1
    max_t = max(target_serials)
    t0 = time.perf_counter()
    for item in chain:
        if item["serial"] > max_t:
            break
        if p_ep is not None and item["episode_id"] != p_ep:
            p_act, p_step = -1, None
        resp = engine.infer(req_id=req_id, game="path_A", frame_bytes=item["raw"], prev_action=p_act, prev_step_id=p_step, peek=False)
        req_id += 1
        if item["serial"] in target_serials:
            snaps_a[item["serial"]] = snap("path_A", resp)
        p_act, p_step, p_ep = item["chosen"], item["step_id"], item["episode_id"]
    print(f"Path A finished {req_id - 1} steps in {time.perf_counter() - t0:.2f}s")

    # Path B: Remapped floor prefix via practice_advisor.extract_floor_prefix
    for tgt in target_serials:
        item = next(x for x in chain if x["serial"] == tgt)
        extracted, err = practice_advisor.extract_floor_prefix(session_name, item["floor"], tgt)
        if err or extracted is None:
            print(f"  Target ser={tgt}: REJECTED_FAIL_CLOSED ({err})")
            continue
        game_b = f"practice-diff-{tgt}"
        engine.reset_game(game_b)
        tb = time.perf_counter()
        p_act, p_step = -1, None
        for idx, pf in enumerate(extracted["prefix"], start=1):
            remapped = practice_advisor.remap_obs_header(pf["raw"], 99, idx)
            r = engine.infer(req_id=req_id, game=game_b, frame_bytes=remapped, prev_action=p_act, prev_step_id=p_step, peek=False)
            req_id += 1
            assert r.get("ok") and (idx == 1 or p_act < 0 or not r.get("trackers_reset"))
            p_act, p_step = pf["chosen"], idx
        # T0 remapped to (99, len(prefix)+1)
        t0_step = len(extracted["prefix"]) + 1
        resp_b = engine.infer(
            req_id=req_id,
            game=game_b,
            frame_bytes=practice_advisor.remap_obs_header(item["raw"], 99, t0_step),
            prev_action=p_act,
            prev_step_id=p_step,
            peek=False,
        )
        req_id += 1
        diffs = diff_snaps(snaps_a[tgt], snap(game_b, resp_b))
        print(f"  Target ser={tgt} (fl={item['floor']}, prefix={len(extracted['prefix'])}, {(time.perf_counter()-tb)*1000:.1f}ms): "
              f"{'PASS' if not diffs else f'FAIL {diffs}'}")
        assert not diffs, f"A vs B mismatch on ser={tgt}: {diffs}"

    if neg_serial and neg_serial in snaps_a:
        item = next(x for x in chain if x["serial"] == neg_serial)
        engine.reset_game("neg_ctrl")
        r_neg = engine.infer(req_id=req_id, game="neg_ctrl", frame_bytes=item["raw"], prev_action=-1, prev_step_id=None, peek=False)
        neg_diffs = diff_snaps(snaps_a[neg_serial], snap("neg_ctrl", r_neg))
        print(f"  Negative Control ser={neg_serial}: detected_diffs={neg_diffs}")
        assert neg_diffs, "Negative control failed to detect missing history!"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--audit", action="store_true")
    ap.add_argument("--diff", action="store_true")
    ap.add_argument("--targets", default="")
    ap.add_argument("--neg", type=int, default=0)
    args = ap.parse_args()
    if args.audit:
        audit_session(args.session)
    if args.diff:
        tgts = [int(x) for x in args.targets.split(",") if x.strip()]
        run_diff(args.session, tgts, args.neg or None)


if __name__ == "__main__":
    main()
