"""Recover verified inputs before a practice target, including before the first scan."""
from __future__ import annotations

import hashlib
from pathlib import Path

import combat_replay
import combat_steps
import review


def gap_anchor(actions, target):
    """Use a real boundary for history, never the session of a zero-serial action."""
    if not 0 <= target < len(actions) or actions[target].get("serial") != 0:
        raise ValueError("目标操作不在未录制的连续操作中。")
    left, right = target, target + 1
    while left and actions[left - 1].get("serial") == 0:
        left -= 1
    while right < len(actions) and actions[right].get("serial") == 0:
        right += 1
    if left == 0 and right == len(actions):
        raise ValueError("本场没有可核对的实战画面。")
    if any(a["verb"] == "choice_result" or "queuedFromPick" in a for a in actions[left:right]):
        raise ValueError("选牌或排队操作缺少独立的决策边界。")
    session, serial = combat_steps._key(actions[left - 1 if left else right])
    if not session or not serial or serial <= 0:
        raise ValueError("连续操作缺少可核实的相邻画面。")
    return left, right, (session, serial)


def _recording(session, serial, following, decoder, *, opening_floor=None, event_count=0,
               entries_by_folder=None):
    # The next committed choice may reference the automatic confirmation after
    # a single pick. Supply both scans to the same boundary check as review.
    wanted = {serial}
    if following is not None:
        next_session, number = combat_steps._key(following)
        if next_session != session or not number or number <= serial:
            raise ValueError("连续操作结束后缺少同一会话的下一张实录画面。")
        wanted.add(number)
        if following["verb"] == "choice_result":
            wanted.add(number - 1)
    folder = review.ADVISOR / "frames" / session
    source = review.frame_files(folder) if entries_by_folder is None else entries_by_folder.get(session, ())
    entries = [e for e in source if e[1] <= max(wanted)]
    files = {}
    for path, number, _, _ in entries:
        # The host tells us how many clicks the next committed selection
        # took. Keep its opening scan even if it preceded several picks.
        if number >= serial:
            if (session, number) in files:
                raise ValueError(f"实录画面 #{number} 有多份，无法确定连续操作的起点或终点。")
            files[session, number] = path

    logs = review.picked_actions(review.ADVISOR, [folder])
    schema = decoder.schema
    anchors = {}
    prior_events = 0
    for number, kind, auto, frame, actual, chosen in review.recorded_decisions(
        folder, entries, decoder, logs, vocab=decoder.vocab()
    ):
        if number < serial and opening_floor is not None and frame.gvals[schema.G.TOTAL_FLOOR] == opening_floor:
            if frame.gvals[schema.G.IN_COMBAT]:
                raise ValueError("开局核对点之前已有战斗画面，不能作为本次战斗的起点。")
            if kind == "EVENT" and not auto and actual and 0 <= chosen < frame.n_actions:
                prior_events += 1
        if number not in wanted or not frame.gvals[schema.G.IN_COMBAT]:
            continue
        if number == serial:
            if auto and (frame.n_actions != 1 or actual):
                raise ValueError("连续操作起点不是唯一的自动动作。")
            if not auto and not actual and opening_floor is None and entries_by_folder is None:
                raise ValueError("连续操作起点缺少实战决策记录。")
        verb = ""
        if 0 <= chosen < frame.n_actions:
            row = frame.table(schema.Table.ACTIONS)[chosen]
            verb = schema.Verb(int(row[schema.ActionCol.VERB])).name
        elif chosen != -1:
            raise ValueError("连续操作的实录动作编号越界。")
        anchors[session, number] = dict(
            session=session, serial=number, automatic=auto, kind=kind, _chosen_index=chosen,
            decision_verb=verb, floor=int(frame.gvals[schema.G.TOTAL_FLOOR]),
            round=int(frame.gvals[schema.G.COMBAT_ROUND]),
        )
    if opening_floor is not None and prior_events != event_count:
        raise ValueError("无法核实进入战斗前的事件选择。")
    return files, anchors


def verified_prefix(run_path: Path, floor: int, session: str, serial: int, seq: int,
                    attempt_id: str, flags: int) -> tuple[list[dict], str]:
    """Replay one combat without loading a model. Exclude the target request itself."""
    import bridge

    if (not session or session in (".", "..") or Path(session).name != session
            or not attempt_id or floor <= 0 or serial <= 0 or seq <= 0
            or type(flags) is not int or flags < 0):
        raise ValueError("连续操作缺少有效的定位信息或模型参数。")
    run, attempt, save = bridge._load_combat_context(run_path, floor)
    if attempt["attempt"] != attempt_id or attempt["floor"] != floor:
        raise ValueError("练习目标与本层最后一次战斗记录不一致。")
    actions = attempt["actions"]
    key = session, serial
    target = seq - 1
    if target >= len(actions) or actions[target]["seq"] != seq:
        raise ValueError("缺少指定序号的战斗操作。")
    offsets = [i for i, a in enumerate(actions) if combat_steps._key(a) == key]
    opening = False
    gap = actions[target].get("serial") == 0
    if gap:
        left, right, ref = gap_anchor(actions, target)
        if ref != key:
            raise ValueError("连续操作的核对画面已变化。")
        opening = left == 0
        if not opening:
            offsets.extend(range(left, right))
    elif target not in offsets[1:]:
        raise ValueError("指定的操作不在同一实录画面的连续操作中。")
    if offsets != list(range(offsets[0], offsets[-1] + 1)):
        raise ValueError("同一画面的操作顺序不连续。")
    if not opening and "queuedFromPick" in actions[offsets[0]]:
        raise ValueError("排队药水会在选牌结束后自动生效，无法从生效瞬间接管。")
    if not opening and any(actions[i]["verb"] == "choice_result" for i in offsets[1:]):
        raise ValueError("连续操作中缺少独立的选牌画面，无法核实推理历史。")
    mod = review.search_game()
    if mod is None:
        raise ValueError("找不到 SpireAdvisor，无法验证连续操作。")
    decoder = review.RecordingBackend(mod)
    events = bridge._extract_event_choice_keys(run, floor)
    entries = attempt.get("_frame_entries")
    if opening:
        files, anchors = _recording(session, serial, None, decoder, opening_floor=floor, event_count=len(events),
                                    entries_by_folder=entries)
    else:
        right = offsets[-1] + 1
        files, anchors = _recording(session, serial, actions[right] if right < len(actions) else None, decoder,
                                    entries_by_folder=entries)
    anchor = anchors.get(key)
    if not anchor or anchor["floor"] != floor or anchor["round"] != actions[offsets[0]]["round"]:
        raise ValueError("连续操作起点的实录画面缺失或楼层、回合不符。")

    with combat_replay.CombatReplayClient(*bridge._resolve_combat_engine(review.HERE.parent)) as client:
        baseline, _ = client.run_baseline(
            save, actions, capture_frames=True, flags=flags,
            event_choice_keys=events,
            disabled_melted=bridge._extract_disabled_melted(save, attempt))
    frames, spans = combat_steps._validated_frames(baseline, attempt, review.ADVISOR / "frames", decoder)
    steps = baseline["stepFrames"]
    for action, span in zip(actions, spans):
        if action["verb"] == "choice_result" and any(
                frames[k].gvals[decoder.schema.G.SEL_COUNT] != n for n, k in enumerate(span)):
            raise ValueError("无法核实多选牌的重放顺序。")
    stop = spans[target][0]
    if gap and frames[stop].n_actions == 1:
        raise ValueError("唯一自动动作不能作为实时推理的接手点。")
    if opening:
        # The first real scan follows the entire gap. It proves convergence
        # only. Do not replay the scan or anything after the requested input.
        combat_steps.verify_gap_boundary(actions[right], frames[spans[right][0]], anchor, files[key])
        start = 0
    else:
        end_verified = combat_steps._end_relic_verified(attempt, baseline)
        combat_steps._verify_group(offsets, frames, actions, anchor, files,
                                   anchors=anchors, steps=steps, spans=spans, decoder=decoder,
                                   end_relic_verified=end_verified)
        if gap and right == len(actions) and not end_verified:
            raise ValueError("末手缺少可核对的战斗结束证据。")
        # Earlier picks are already in the recorded floor prefix.
        start = spans[offsets[0]][-1]
        if anchor["_chosen_index"] not in (-1, steps[start]["action"]):
            raise ValueError("连续操作的第一手与实战选择不一致。")

    # Header ids are remapped by the caller. The model vocabulary and catalog
    # must still match the original scan across the entire replayed segment.
    recorded = files[key].read_bytes()
    hashes = recorded[12:20]
    if any(frame.payload[12:20] != hashes for frame in frames[start:stop + 1]):
        raise ValueError("连续操作的重放词表或目录与实战不符。")
    # A forced transition was peeked, never committed to Advisor's history.
    # For a real first decision preserve the exact observation Advisor saw,
    # including any verified, transient relic display lag.
    prefix = []
    for i in range(start, stop):
        recorded_step = not opening and i == start
        peek = anchor["automatic"] if recorded_step else (gap and frames[i].n_actions == 1)
        if peek:
            continue
        prefix.append(dict(raw=recorded if recorded_step else frames[i].payload, chosen=steps[i]["action"]))
    return prefix, hashlib.sha256(frames[stop].payload[64:]).hexdigest()
