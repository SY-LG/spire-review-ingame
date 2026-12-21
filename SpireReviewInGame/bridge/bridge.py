"""Small command-line bridge between the Godot mod and the local reviewer."""
from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
from time import monotonic, sleep

import combat_actions
import combat_diff
import combat_replay
import practice_spec
import practice_advisor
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
            unsupported = combat_actions.unsupported_run_reason(record)
            runs.append({
                "path": str(path),
                "date": datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M"),
                "title": f"{review.CHARACTERS.get(role, role or '未知角色')}  A{record.get('ascension', '—')}",
                "result": "弃局" if record.get("was_abandoned") else "通关" if record.get("win") else "未通关",
                "captured": captured,
                "replay_available": room_replay.available(record) and not unsupported,
                "unsupported_reason": unsupported,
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
    if args.run.is_file():
        unsupported = combat_actions.unsupported_run_reason(review.read_json(args.run))
        if unsupported:
            raise RuntimeError(unsupported)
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
    if previous is not None:
        # A temporary replay failure must not overwrite a more complete saved timeline.
        verified = {row["id"] for row in previous["decisions"] if row.get("reconstructed")}
        if verified.difference(row["id"] for row in data["decisions"] if row.get("reconstructed")):
            data["warnings"].insert(0, "本次未能验证全部补算步骤，已保留先前保存的报告。")
            return data
    try:
        if saved_reports.path_for(args.run) == destination:
            return saved_reports.save(destination, data)
        data["warnings"].insert(0, "分析时对局文件发生变化，本次结果未保存。")
    except OSError:
        data["warnings"].insert(0, "本次分析无法保存到本地。")
    return data


def _resolve_vocab_dir(mod_dir: Path, engine_dir: Path, *, prefer_advisor: bool = False) -> Path:
    """Locate the SpireNet vocab directory across standard install.py and dev layouts.

    SpireHost defaults to replay-engine/host/vocab (copied & verified from SpireAdvisor at install time),
    while AdvisorEngine follows review.py and prefers mods/SpireAdvisor/vocab directly.
    """
    host_vocab = engine_dir / "host" / "vocab"
    advisor_mod = review.search_game()
    advisor_vocab = (advisor_mod / "vocab") if advisor_mod is not None else None
    candidates: list[Path] = []
    if prefer_advisor:
        if advisor_vocab is not None:
            candidates.append(advisor_vocab)
        candidates.append(host_vocab)
    else:
        candidates.append(host_vocab)
        if advisor_vocab is not None:
            candidates.append(advisor_vocab)
    candidates.append(mod_dir / "vocab")
    for cand in candidates:
        if cand.is_dir():
            return cand
    tried = "、".join(str(p) for p in candidates)
    raise RuntimeError(f"找不到 SpireNet 词表目录（已检查：{tried}）")


def _resolve_combat_engine(mod_dir: Path, engine_dir=None):
    """Locate dotnet, SpireHost.dll, game dir, and vocab dir from deployed mod or env."""
    engine_dir = engine_dir or room_replay.ENGINE
    dotnet = engine_dir / "dotnet" / "dotnet.exe"
    if not dotnet.is_file():
        dotnet_cfg = mod_dir / "bridge" / "dotnet.path"
        if dotnet_cfg.is_file():
            configured = Path(dotnet_cfg.read_text(encoding="utf-8-sig").strip())
            if configured.is_file():
                dotnet = configured
    if not dotnet.is_file():
        env_dotnet = os.environ.get("SPIRE_REVIEW_DOTNET")
        if env_dotnet and Path(env_dotnet).is_file():
            dotnet = Path(env_dotnet)
        else:
            found = shutil.which("dotnet")
            dotnet = Path(found) if found else Path("dotnet")
    host_dll = engine_dir / "host" / "SpireHost.dll"
    game_dir = engine_dir / "game"
    if not host_dll.is_file():
        raise RuntimeError(f"找不到战斗重放引擎：{host_dll}")
    vocab_dir = _resolve_vocab_dir(mod_dir, engine_dir)
    return dotnet, host_dll, game_dir, vocab_dir


def _load_combat_context(run_path: Path, floor: int):
    run = review.read_json(run_path)
    unsupported = combat_actions.unsupported_run_reason(run)
    if unsupported:
        raise RuntimeError(unsupported)
    archive = room_replay.archive_for(run)
    if archive is None:
        raise RuntimeError("本局缺少房间存档记录，无法进行战斗模型接管。")
    by_floor = combat_actions.load(review.OUTPUT / "combat-actions.jsonl", run)
    attempt = combat_actions.final_attempt(by_floor.get(floor) or [])
    if attempt is None:
        raise RuntimeError(f"第 {floor} 层缺少战斗动作录制（需使用新版本录制后方可接管）。")
    candidates = combat_replay.find_combat_checkpoint(archive, attempt["act"], floor)
    if not candidates:
        raise RuntimeError(f"第 {floor} 层缺少进房存档，无法重放战斗。")
    attempt = combat_replay.prepare_queued_potions(attempt, review.ADVISOR / "frames")
    return run, attempt, candidates[0]


def _resolve_model_ckpt(run: dict) -> tuple[Path, str, str]:
    models_dir = review.ADVISOR / "models"
    ckpts = sorted(models_dir.glob("*.pt"))
    if not ckpts:
        raise RuntimeError(f"找不到 SpireNet 模型文件：{models_dir}")
    player = (run.get("players") or [{}])[0]
    role = review.char_key(player.get("character")).lower()
    if not role:
        raise RuntimeError("无法识别对局角色，禁止使用错误职业模型进行战斗复盘。")
    ckpt = next((p for p in ckpts if role in p.name.lower()), None)
    if ckpt is None:
        raise RuntimeError(f"缺少角色 {role.upper()} 对应的 SpireNet 模型权重（目录：{models_dir}）。")
    model_hash = combat_diff.file_sha256(ckpt)[:16]
    return ckpt, ckpt.stem, model_hash


def _extract_disabled_melted(save_path: Path, attempt: dict) -> list[dict]:
    """Identify melted wax relics whose runtime RelicStatus is Disabled for RestoreMeltedRelics.

    STS2 serializes IsWax/IsMelted inside relic props.bools, but does not persist transient
    RelicStatus.Disabled. When a live Advisor .bin frame is available for this combat, match
    upstream room_replay.disabled_melted_slots() by reading only melted wax relics whose
    STATUS is Disabled in the live frame; otherwise fall back to save props.bools.
    """
    try:
        save_data = review.read_json(save_path)
    except (OSError, ValueError):
        return []
    players = save_data.get("players") or []
    if len(players) != 1:
        return []
    relics = players[0].get("relics") or []
    melted_by_pos: dict[int, str] = {}
    for pos, relic in enumerate(relics):
        if not isinstance(relic, dict):
            continue
        is_wax = bool(relic.get("is_wax"))
        is_melted = bool(relic.get("is_melted"))
        props = relic.get("props")
        if isinstance(props, dict):
            for b in props.get("bools") or ():
                if not isinstance(b, dict):
                    continue
                name = b.get("name")
                if name == "IsWax" and b.get("value") is True:
                    is_wax = True
                elif name == "IsMelted" and b.get("value") is True:
                    is_melted = True
        if is_wax and is_melted:
            raw_id = str(relic.get("id") or "")
            entry = raw_id.split(".", 1)[-1] if "." in raw_id else raw_id
            if entry:
                melted_by_pos[pos] = entry
    if not melted_by_pos:
        return []

    # Prefer exact live Advisor .bin STATUS (matches upstream room_replay.disabled_melted_slots)
    frames_root = review.ADVISOR / "frames"
    for act in attempt.get("actions") or ():
        sess = str(act.get("session") or "")
        serial = int(act.get("serial") or 0)
        if not sess or serial <= 0:
            continue
        sess_dir = frames_root / sess
        if not sess_dir.is_dir():
            continue
        matches = list(sess_dir.glob(f"{serial:05d}-*.bin")) or list(sess_dir.glob(f"{serial:06d}*.bin"))
        if not matches:
            continue
        try:
            from spire.proto import parse_frame
            from spire.schema import ItemZone, RelicCol, RelicFlag, Table
            frame = parse_frame(matches[0].read_bytes())
            rt = frame.table(int(Table.RELICS))
            mask = int(RelicFlag.WAX) | int(RelicFlag.MELTED)
            # RelicStatus.Disabled == 4 in STS2 enum:RelicStatus (0=None,1=?,2=Normal,3=Active,4=Disabled)
            disabled_positions = set()
            for row in rt:
                if (
                    int(row[int(RelicCol.ZONE)]) == int(ItemZone.OWNED)
                    and (int(row[int(RelicCol.FLAGS)]) & mask) == mask
                    and int(row[int(RelicCol.STATUS)]) == 4
                ):
                    disabled_positions.add(int(row[int(RelicCol.POS)]))
            return [{"pos": p, "id": melted_by_pos[p]} for p in sorted(melted_by_pos) if p in disabled_positions]
        except Exception:
            break

    # Without live Advisor .bin evidence, do not guess which melted wax relics have Status.Disabled.
    return []


def _load_advisor_engine(mod_dir: Path, ckpt: Path):
    import sys
    advisor_mod = review.search_game()
    if advisor_mod is not None:
        advisor_server = advisor_mod / "server"
        if advisor_server.is_dir() and str(advisor_server) not in sys.path:
            sys.path.insert(0, str(advisor_server))
    from infer import AdvisorEngine
    models_dir = review.ADVISOR / "models"
    vocab_dir = _resolve_vocab_dir(mod_dir, room_replay.ENGINE, prefer_advisor=True)
    return AdvisorEngine(
        ckpt=ckpt,
        vocab_dir=vocab_dir,
        device="cpu",
        auto_switch_models=True,
        models_dir=models_dir,
    )


def _create_combat_client(args, dotnet: Path, host_dll: Path, game_dir: Path, vocab_dir: Path):
    if getattr(args, "desktop_replay", False):
        import combat_desktop
        return combat_desktop.DesktopCombatReplayClient(dotnet, host_dll, game_dir, vocab_dir)
    return combat_replay.CombatReplayClient(dotnet, host_dll, game_dir, vocab_dir)


def _load_game_names():
    advisor = review.search_game()
    if advisor is None:
        return {}
    try:
        return review.game_choice_titles(advisor.parent.parent)
    except Exception:
        return {}


def _extract_event_choice_keys(run: dict, floor: int) -> list[str]:
    """Extract event option TextKeys for a floor from run.json map_point_history."""
    hist = [pt for act in (run.get("map_point_history") or []) if isinstance(act, list) for pt in act]
    if floor <= 0 or floor > len(hist):
        return []
    entry = hist[floor - 1]
    if not isinstance(entry, dict):
        return []
    keys: list[str] = []
    for ps in entry.get("player_stats") or ():
        if not isinstance(ps, dict):
            continue
        for ev in ps.get("event_choices") or ():
            if not isinstance(ev, dict):
                continue
            title = ev.get("title")
            if isinstance(title, dict) and title.get("key"):
                keys.append(str(title["key"]))
            elif isinstance(title, str) and title:
                keys.append(title)
    return keys


def _localize_target(tgt: str, names: dict) -> str:
    if not tgt:
        return ""
    char_cn = review.CHARACTERS.get(tgt.upper())
    if char_cn:
        return char_cn
    cn = review.model_title(names, "monster", tgt) or tgt
    # Strip unresolved dynamic placeholders like "实验体 #C{Count}" -> "实验体"
    cn = re.sub(r"\s*#?[A-Za-z]?\{[^}]+\}", "", cn).strip()
    return cn or tgt


def _build_enemy_slot_labels(turn_snaps: dict | None, turns: list[dict], names: dict) -> dict[tuple[str, str], str]:
    """Number duplicate enemy models (#1, #2, ...) by slot order; unique enemies stay unnumbered."""
    slots_by_model: dict[str, list[str]] = {}

    def register(model: str, slot: str):
        if not model or not slot:
            return
        lst = slots_by_model.setdefault(model, [])
        if slot not in lst:
            lst.append(slot)

    for snap in (turn_snaps or {}).values():
        if not isinstance(snap, dict):
            continue
        for e in snap.get("enemies") or ():
            if isinstance(e, dict):
                register(str(e.get("model") or ""), str(e.get("slot") or ""))

    for t in turns:
        if not isinstance(t, dict):
            continue
        for key in ("actions", "modelActions"):
            for a in t.get(key) or ():
                if isinstance(a, dict):
                    register(str(a.get("targetModel") or ""), str(a.get("targetSlot") or ""))
        for a in t.get("playerActions") or ():
            d = a.get("data") if isinstance(a, dict) else None
            if isinstance(d, dict):
                slot = str(d.get("targetSlot") or "")
                if not slot and d.get("targetCombatId") is not None:
                    slot = f"id:{d['targetCombatId']}"
                register(str(d.get("targetModel") or ""), slot)

    labels: dict[tuple[str, str], str] = {}
    for model, slots in slots_by_model.items():
        base = _localize_target(model, names)
        if len(slots) >= 2:
            for idx, slot in enumerate(slots, 1):
                labels[(model, slot)] = f"{base} #{idx}"
        elif len(slots) == 1:
            labels[(model, slots[0])] = base
    return labels


def _localize_action_list(actions: list[dict], names: dict, slot_labels: dict[tuple[str, str], str]):
    for a in actions:
        if not isinstance(a, dict):
            continue
        card = a.get("card") or ""
        if card:
            a["cardName"] = review.model_title(names, "card", card) or card
        pot = a.get("potion") or ""
        if pot:
            a["potionName"] = review.model_title(names, "potion", pot) or pot
        tgt = a.get("targetModel") or ""
        slot = a.get("targetSlot") or ""
        if tgt:
            a["targetName"] = slot_labels.get((tgt, slot)) or _localize_target(tgt, names)


def _localize_player_action_list(actions: list[dict], names: dict, slot_labels: dict[tuple[str, str], str]):
    for a in actions:
        if not isinstance(a, dict):
            continue
        d = a.get("data")
        if not isinstance(d, dict):
            continue
        card = d.get("cardId") or ""
        if card:
            d["cardName"] = review.model_title(names, "card", card) or card
        pot = d.get("potionId") or ""
        if pot:
            d["potionName"] = review.model_title(names, "potion", pot) or pot
        tgt = d.get("targetModel") or ""
        slot = str(d.get("targetSlot") or "")
        if not slot and d.get("targetCombatId") is not None:
            slot = f"id:{d['targetCombatId']}"
        if tgt:
            d["targetName"] = slot_labels.get((tgt, slot)) or _localize_target(tgt, names)


def _localize_combat_turns(turns: list[dict], names: dict, turn_snaps: dict | None = None):
    slot_labels = _build_enemy_slot_labels(turn_snaps, turns, names)
    for t in turns:
        if not isinstance(t, dict):
            continue
        _localize_action_list(t.get("actions") or [], names, slot_labels)
        _localize_action_list(t.get("modelActions") or [], names, slot_labels)
        _localize_player_action_list(t.get("playerActions") or [], names, slot_labels)


def run_combat_takeover_task(args, progress):
    mod_dir = Path(__file__).resolve().parent.parent
    run, attempt, save_path = _load_combat_context(args.run, args.floor)
    from_turn = max(1, int(args.from_turn))
    max_turns = max(0, int(args.max_turns))
    dotnet, host_dll, game_dir, vocab_dir = _resolve_combat_engine(mod_dir)
    ckpt, model_name, model_hash = _resolve_model_ckpt(run)
    identity = combat_diff.build_cache_identity(
        run_hash=combat_diff.file_sha256(args.run)[:16],
        floor=args.floor,
        checkpoint_hash=combat_diff.file_sha256(save_path)[:16],
        action_prefix_hash=combat_diff.actions_sha256(attempt["actions"])[:16],
        from_turn=from_turn,
        max_turns=max_turns,
        model_hash=model_hash,
        mode="takeover",
    )
    if not args.refresh:
        cached = combat_diff.load_cached(identity)
        if cached is not None:
            progress("已读取本地战斗接管缓存…")
            out = dict(cached["result"])
            out["fromCache"] = True
            return out

    progress("正在加载模型与战斗存档…")
    engine = _load_advisor_engine(mod_dir, ckpt)

    def check_cancelled():
        marker = getattr(args, "cancel", None)
        if marker is not None and marker.exists():
            from progressive import AnalysisCancelled
            raise AnalysisCancelled()

    event_choice_keys = _extract_event_choice_keys(run, args.floor)
    disabled_melted = _extract_disabled_melted(save_path, attempt)
    frames_root = review.ADVISOR / "frames"
    client = _create_combat_client(args, dotnet, host_dll, game_dir, vocab_dir)
    with client:
        progress(f"正在校验第 {args.floor} 层玩家基线…")
        baseline, base_ms = client.run_baseline(
            save_path,
            attempt["actions"],
            event_choice_keys=event_choice_keys,
            disabled_melted=disabled_melted,
            capture_frames=True,
        )
        gate = combat_replay.verify_baseline(baseline, attempt=attempt, frames_root=frames_root, require_l3_match=True)
        if not gate["ok"]:
            raise RuntimeError(f"玩家基线校验失败：{gate['error']}")
        initial_context = None
        if from_turn > 1:
            turn_contexts = combat_replay.build_turn_contexts(engine, baseline.get("stepFrames") or [])
            initial_context = turn_contexts.get(from_turn)
            if initial_context is None:
                raise RuntimeError(f"缺少第 {from_turn} 回合推理上下文，无法执行中途接管。")
        progress(f"正在由模型从第 {from_turn} 回合接管战斗…")
        res, dt_ms = client.run_takeover(
            save_path,
            attempt["actions"],
            engine,
            from_turn=from_turn,
            max_turns=max_turns,
            event_choice_keys=event_choice_keys,
            disabled_melted=disabled_melted,
            initial_context=initial_context,
            on_heartbeat=lambda hb: progress(f"模型接管中 · 第 {hb.get('turn', '?')} 回合 ({hb.get('step', 0)} 步)…"),
            check_cancelled=check_cancelled,
        )
    if not res.get("ok"):
        raise RuntimeError(f"模型战斗接管失败：{res.get('error') or '未知错误'}")

    turns_out = res.get("turns") or []
    _localize_combat_turns(turns_out, _load_game_names(), baseline.get("turnStartSnapshots"))
    payload = {
        "ok": True,
        "mode": "takeover",
        "floor": args.floor,
        "fromTurn": from_turn,
        "maxTurns": max_turns,
        "model": model_name,
        "fromCache": False,
        "elapsedMs": round(dt_ms, 1),
        "baselineMs": round(base_ms, 1),
        "playerWon": bool(attempt.get("won")),
        "playerFinalHp": (baseline.get("finalSnapshot") or {}).get("hp"),
        "playerTurns": len(baseline.get("turnStartSnapshots") or {}),
        "modelWon": bool(res.get("combatWon")),
        "modelFinalHp": (res.get("finalSnapshot") or {}).get("hp"),
        "modelTurns": len(turns_out),
        "modelSteps": int(res.get("modelSteps") or 0),
        "turns": turns_out,
    }
    combat_diff.save_cached(identity, payload, status="completed")
    return payload


def run_combat_diff_task(args, progress):
    mod_dir = Path(__file__).resolve().parent.parent
    run, attempt, save_path = _load_combat_context(args.run, args.floor)
    dotnet, host_dll, game_dir, vocab_dir = _resolve_combat_engine(mod_dir)
    ckpt, model_name, model_hash = _resolve_model_ckpt(run)
    identity = combat_diff.build_cache_identity(
        run_hash=combat_diff.file_sha256(args.run)[:16],
        floor=args.floor,
        checkpoint_hash=combat_diff.file_sha256(save_path)[:16],
        action_prefix_hash=combat_diff.actions_sha256(attempt["actions"])[:16],
        from_turn=1,
        max_turns=1,
        model_hash=model_hash,
        mode="diff",
    )
    if not args.refresh:
        cached = combat_diff.load_cached(identity)
        if cached is not None:
            progress("已读取本地逐回合对比缓存…")
            out = dict(cached["result"])
            out["fromCache"] = True
            return out

    progress("正在加载模型与战斗存档…")
    engine = _load_advisor_engine(mod_dir, ckpt)

    def check_cancelled():
        marker = getattr(args, "cancel", None)
        if marker is not None and marker.exists():
            from progressive import AnalysisCancelled
            raise AnalysisCancelled()

    event_choice_keys = _extract_event_choice_keys(run, args.floor)
    disabled_melted = _extract_disabled_melted(save_path, attempt)
    frames_root = review.ADVISOR / "frames"
    client = _create_combat_client(args, dotnet, host_dll, game_dir, vocab_dir)
    with client:
        res = combat_diff.analyze_combat_turns(
            save_path,
            attempt["actions"],
            client,
            engine,
            attempt=attempt,
            frames_root=frames_root,
            event_choice_keys=event_choice_keys,
            disabled_melted=disabled_melted,
            on_turn_done=lambda tr, done, total: progress(f"逐回合对比 {done}/{total} · 第 {tr['turn']} 回合…"),
            check_cancelled=check_cancelled,
        )
    if not res.get("ok"):
        raise RuntimeError(f"逐回合战斗对比失败：{res.get('error') or '未知错误'}")

    turn_snaps = res.pop("turnStartSnapshots", None)
    _localize_combat_turns(res.get("turns") or [], _load_game_names(), turn_snaps)
    payload = dict(res)
    payload["mode"] = "diff"
    payload["floor"] = args.floor
    payload["model"] = model_name
    payload["fromCache"] = False
    combat_diff.save_cached(identity, payload, status="completed")
    return payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=(
        "list", "analyze", "combat-takeover", "combat-diff",
        "practice-spec", "practice-advisor-rebuild", "practice-advisor-reset",
    ))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--run", type=Path)
    parser.add_argument("--floor", type=int, default=0)
    parser.add_argument("--from-turn", type=int, default=1)
    parser.add_argument("--max-turns", type=int, default=0)
    parser.add_argument("--kind", choices=("room", "combat"), default="room")
    parser.add_argument("--post-room", action="store_true")
    parser.add_argument("--open-shop", action="store_true")
    parser.add_argument("--step", type=int, default=0)
    parser.add_argument("--target-seq", type=int, default=0)
    parser.add_argument("--attempt-id", default="")
    parser.add_argument("--advisor-session", default="")
    parser.add_argument("--advisor-serial", type=int, default=0)
    parser.add_argument("--review-source", default="")
    parser.add_argument("--review-category", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--advisor-host", default="127.0.0.1")
    parser.add_argument("--advisor-port", type=int, default=47800)
    parser.add_argument("--practice-game", default="")
    parser.add_argument("--live-episode", type=int, default=-1)
    parser.add_argument("--character", default="")
    parser.add_argument("--zero-prefix", action="store_true")
    parser.add_argument("--timeout", type=float, default=30.0)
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
    elif args.task == "combat-takeover":
        if not args.run or args.floor <= 0:
            parser.error("combat-takeover requires --run and --floor")
        from progressive import AnalysisCancelled
        try:
            data = run_combat_takeover_task(args, lambda message: print(message, flush=True))
        except AnalysisCancelled:
            data = {"cancelled": True}
            print("已停止战斗接管。", flush=True)
    elif args.task == "combat-diff":
        if not args.run or args.floor <= 0:
            parser.error("combat-diff requires --run and --floor")
        from progressive import AnalysisCancelled
        try:
            data = run_combat_diff_task(args, lambda message: print(message, flush=True))
        except AnalysisCancelled:
            data = {"cancelled": True}
            print("已停止逐回合对比。", flush=True)
    elif args.task == "practice-spec":
        if not args.run or args.floor <= 0:
            parser.error("practice-spec requires --run and --floor")
        data = practice_spec.build_practice_spec(
            args.run,
            kind=args.kind,
            floor=args.floor,
            post_room=args.post_room,
            open_shop=args.open_shop,
            turn=args.from_turn,
            step=args.step,
            target_seq=args.target_seq,
            attempt_id=args.attempt_id,
            advisor_session=args.advisor_session,
            advisor_serial=args.advisor_serial,
            review_source=args.review_source,
            review_category=args.review_category,
            label=args.label,
        )
    elif args.task == "practice-advisor-rebuild":
        data = practice_advisor.rebuild_advisor_context(
            host=args.advisor_host,
            port=args.advisor_port,
            practice_game=args.practice_game,
            live_episode=args.live_episode,
            character=args.character,
            advisor_session=args.advisor_session,
            floor=args.floor,
            target_serial=args.advisor_serial,
            run_path=args.run,
            target_seq=args.target_seq,
            attempt_id=args.attempt_id,
            zero_prefix=args.zero_prefix,
            timeout_sec=args.timeout,
        )
    elif args.task == "practice-advisor-reset":
        data = practice_advisor.reset_practice_game(
            host=args.advisor_host,
            port=args.advisor_port,
            practice_game=args.practice_game,
            timeout_sec=min(args.timeout, 5.0),
        )
    else:
        data = run_list()
    review.write_json(args.output, data, compact=True)


if __name__ == "__main__":
    main()
