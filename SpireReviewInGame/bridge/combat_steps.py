"""Enrich the action ledger with live observations and verified, isolated replay steps."""
from __future__ import annotations

import base64
from collections import defaultdict
from contextlib import ExitStack

import combat_actions
import combat_ledger
from combat_ledger import key as _key
import combat_observations
import combat_replay
import review
import room_replay


def _validate_span(action, phases):
    """Match BuildChoicePicks, including empty selections and automatic closure."""
    if action["verb"] != "choice_result":
        valid = phases == ["action"]
    else:
        data = action.get("data") or {}
        picks = (data.get("combatCards") or data.get("canonicalCards")
                 or [i for i in data.get("indexes") or () if i >= 0])
        expected = ["pick"] * len(picks)
        if not expected:
            valid = phases == ["empty"]
        elif "queuedFromPick" in action:
            valid = phases == expected + ["confirm"]
        else:
            valid = phases in (expected, expected + ["confirm"])
    if not valid:
        raise ValueError(f"第 {action['seq']} 个操作的重放步骤不完整或重复")


def _validated_frames(baseline, attempt, root, decoder):
    """A successful takeover alone is insufficient: it skips shared serials."""
    actions = attempt["actions"]
    steps = baseline.get("stepFrames") or []
    end = attempt.get("end") or {}
    gate = combat_replay.verify_baseline(baseline, attempt=attempt, frames_root=root, require_l3_match=True)
    if not gate["ok"]:
        raise ValueError(gate["error"])
    if (end.get("hp") is None or type(end.get("won")) is not bool
            or (baseline.get("finalSnapshot") or {}).get("hp") != end["hp"]
            or baseline.get("combatWon") is not end["won"]
            or baseline.get("stepsConsumed") != len(actions) or baseline.get("stepMismatches")
            or baseline.get("stepsRecorded") != len(actions)
            or baseline.get("hostSteps") != len(steps)):
        raise ValueError("战斗结果、实战操作数或重放帧数不一致")
    if not any(gate["l3"].get(key) for key in ("matched", "trigger_resets", "skipped_shared")):
        raise ValueError("缺少实战局面校验")
    schema = decoder.schema
    frames = []
    spans = []
    for seq, action in enumerate(actions, 1):
        start = len(frames)
        if action.get("seq") != seq or action.get("floor") != attempt["floor"]:
            raise ValueError(f"第 {seq} 个实战操作序号或楼层不符")
        while len(frames) < len(steps) and steps[len(frames)].get("seq") == seq:
            k = len(frames)
            step = steps[k]
            frame = decoder.decode(base64.b64decode(step["frame"], validate=True))
            idx = step["action"]
            if (step["step"] != k or step.get("substep") != k - start or step["turn"] != action["round"]
                    or not frame.gvals[schema.G.IN_COMBAT] or frame.gvals[schema.G.TOTAL_FLOOR] != attempt["floor"]
                    or frame.gvals[schema.G.COMBAT_ROUND] != action["round"]
                    or not 0 <= idx < frame.n_actions):
                raise ValueError(f"第 {seq} 个操作的重放顺序、楼层或回合不符")
            verb = schema.Verb(int(frame.table(schema.Table.ACTIONS)[idx][schema.ActionCol.VERB])).name
            phase = step.get("phase")
            if action["verb"] == "choice_result":
                allowed = {"pick": ("SELECT_CARD",), "confirm": ("CONFIRM_SELECTION",),
                           "empty": ("SKIP", "CONFIRM_SELECTION")}
                if frame.kind != schema.Kind.CARD_SELECT or verb not in allowed.get(phase, ()):
                    raise ValueError(f"第 {seq} 个操作的选牌阶段不符")
            elif verb != action["verb"].upper():
                raise ValueError(f"第 {seq} 个操作与重放动作不符")
            frames.append(frame)
        span = range(start, len(frames))
        _validate_span(action, [steps[k].get("phase") for k in span])
        spans.append(span)
    if len(frames) != len(steps):
        raise ValueError("存在没有对应实战操作的重放步骤")
    return frames, spans


def _selection_start(action, step, frame, anchor, anchors, files, decoder):
    """The ledger writes choice_result on completion, the host captures before the pick."""
    session, serial = _key(action)
    end = anchors.get((session, serial))
    if not end or not end["automatic"] or end["kind"] != "CARDSELECT":
        return None
    start = anchors.get((session, serial - 1))
    if (not start or start["automatic"] or start["kind"] != "CARDSELECT"
            or start["serial"] <= anchor["serial"]
            or start["floor"] != anchor["floor"] or end["floor"] != anchor["floor"]
            or start["round"] != action["round"] or end["round"] != action["round"]
            or start.get("decision_verb") != "SELECT_CARD" or start.get("_chosen_index") != step["action"]):
        return None
    # Only a single pick followed by an automatic confirmation can use this boundary.
    s = decoder.schema
    confirm = decoder.decode(files[session, serial].read_bytes())
    g = s.G
    if (frame.kind != s.Kind.CARD_SELECT or confirm.kind != frame.kind
            or any(frame.gvals[k] != confirm.gvals[k] for k in
                   (g.IN_COMBAT, g.TOTAL_FLOOR, g.COMBAT_ROUND, g.KIND_SUB, g.SEL_MIN, g.SEL_MAX))
            or (frame.gvals[g.SEL_COUNT], frame.gvals[g.SEL_MAX], confirm.gvals[g.SEL_COUNT]) != (0, 1, 1)
            or confirm.n_actions != 1
            or confirm.table(s.Table.ACTIONS)[0][s.ActionCol.VERB] != s.Verb.CONFIRM_SELECTION):
        return None
    return files.get((session, start["serial"]))


def _end_relic_verified(attempt, baseline):
    recorded = ((attempt.get("end") or {}).get("relicEvidence") or {}).get("digest")
    replayed = ((baseline.get("finalSnapshot") or {}).get("relicEvidence") or {}).get("digest")
    return bool(recorded and recorded == replayed)


def verify_gap_boundary(action, frame, row, path):
    """An adjacent observation proves the gap only on exact body equality."""
    if (path is None or row["round"] != action["round"] or len(frame.payload) <= 64
            or frame.payload[64:] != path.read_bytes()[64:]):
        raise ValueError("缺失操作相邻的局面与实战不一致")


def _verify_gap(plan, offsets, frames, spans, files, baseline):
    """Missing serials have no left-hand Advisor frame. Require real evidence on the other side."""
    first, right = offsets[0], offsets[-1] + 1
    if any(len(spans[i]) != 1 or "queuedFromPick" in plan.actions[i] for i in offsets):
        raise ValueError("选牌或排队操作缺少独立的决策边界")
    if first == 0 and right == len(plan.actions):
        raise ValueError("本场没有可核对的实战画面")
    if right == len(plan.actions) and not _end_relic_verified(plan.attempt, baseline):
        raise ValueError("末手缺少可核对的战斗结束证据")
    models = set()
    for i in (right, first - 1):
        if i < 0 or i >= len(plan.actions):
            continue
        # A shared serial describes the first input, never the last one.
        ref = _key(plan.actions[i])
        i = plan.by_key[ref][0]
        row = plan.anchors[ref]
        k = spans[i][-1]
        verify_gap_boundary(plan.actions[i], frames[k], row, files.get(ref))
        if row.get("model") and row["model"] != review.RECORDED_MODEL:
            models.add(row["model"])
    if len(models) != 1:
        raise ValueError("无法核实相邻实战画面的估值模型")
    return models.pop()


def _verify_group(offsets, frames, actions, anchor, files, *, anchors, steps, spans, decoder,
                  end_relic_verified=False):
    if offsets != list(range(offsets[0], offsets[-1] + 1)):
        raise ValueError("同一画面的操作顺序不连续")
    left, right = offsets[0], offsets[-1] + 1
    if anchor.get("automatic"):
        k = spans[left][-1]
        # An auto scan is a peek, not a choice. Only accept the unique legal
        # input verified by the host, followed by a separately committed action.
        if (len(offsets) < 2 or frames[k].n_actions != 1 or steps[k]["action"] != 0
                or ("queuedFromPick" in actions[left] and steps[k]["phase"] != "confirm")):
            raise ValueError("自动画面没有唯一可核对的操作")
    # Verify the next observation first: a temporary relic counter difference at
    # the start needs exact convergence, never another tolerated difference.
    converged = False
    for i in (right, left):
        if i == len(actions):
            continue  # outcome, count and HP already verified
        session, serial = _key(actions[i])
        span = spans[i]
        if i == right and len(span) > 1:
            serial -= len(span) - 1
            if serial <= anchor["serial"]:
                raise ValueError("选牌起点与连续操作重叠")
        k = span[-1] if i == left else span[0]
        path = files.get((session, serial))
        if session != anchor["session"] or path is None:
            raise ValueError("连续操作缺少同一会话的起止画面")
        host, recorded = frames[k].payload, path.read_bytes()
        if (i == right and host[64:] != recorded[64:] and len(span) == 1
                and actions[i]["verb"] == "choice_result"):
            start = _selection_start(actions[i], steps[k], frames[k], anchor, anchors, files, decoder)
            if start is not None:
                recorded = start.read_bytes()
                serial -= 1
        if not combat_replay.verified_combat_frame(
                host, recorded, next_match=converged,
                end_relic_verified=right == len(actions) and end_relic_verified):
            raise ValueError("连续操作前后的局面与实战不一致")
        if i == right:
            converged = serial == anchor["serial"] + 1 and host[64:] == recorded[64:]


def _render(decoder, folder, serial, frame, step, result, character):
    """Use exactly the same action labels, target grouping and ranking as normal review."""
    decoder.records[folder.name, serial] = result
    kind = review.kind_key(decoder.schema.Kind(int(frame.kind)).name)
    prepared = [(serial, kind, False, frame, {}, step["action"])]
    errors = []
    row, _ = next(review.scan_frames(folder, [], decoder, {}, character, errors, prepared=prepared))
    if errors or not row["chosen"] or row["pwin"] is None:
        raise ValueError("未取得可靠的操作或胜率")
    return row


def _peek_steps(actions, frames, spans, anchors, files, verified):
    """Only real choices advance Advisor. A ledger entry can also be a forced
    preview or the execution of a potion already queued during selection."""
    peeks = set()
    for i, action in enumerate(actions):
        key = _key(action)
        if key in verified:
            offsets = verified[key]
            if i == offsets[0] and len(offsets) > 1 and "queuedFromPick" in action:
                peeks.add(spans[offsets[1]][0])
            if i == offsets[0] and anchors[key]["automatic"]:
                peeks.add(spans[i][-1])
            continue
        # A final choice serial sometimes refers to an auto confirmation
        # absent from the host steps. Never skip the preceding manual pick.
        k = spans[i][-1]
        if (anchors.get(key, {}).get("automatic") and frames[k].n_actions == 1
                and key in files and frames[k].payload[64:] == files[key].read_bytes()[64:]):
            peeks.add(k)
    return peeks


def _infer_step(name, seq, serial, model, k, frames, steps, contexts, backend, decoder, folder, character):
    frame = frames[k]
    try:
        previous = combat_replay.install_context(backend.engine, name, contexts[k])
        result = backend.evaluate(frame, frame.payload, name, seq, previous, False, character)
    finally:
        combat_replay.cleanup_context(backend.engine, name)
    if not result.get("model") or result["model"] != model:
        raise ValueError("补算模型与实战估值不一致")
    row = _render(decoder, folder, serial, frame, steps[k], result, character)
    row.update(id=name, combat_seq=seq, reconstructed=True)
    return row


def _expand(anchor, offsets, attempt, frames, steps, spans, contexts, backend, decoder, folder, character, check):
    # Commit the entire group together; a failed inference must not give one
    # input credit for the combined effect of multiple actions.
    serial = anchor["serial"]
    first = dict(anchor, combat_seq=attempt["actions"][offsets[0]]["seq"])
    i = spans[offsets[0]][-1]
    queued = "queuedFromPick" in attempt["actions"][offsets[0]]
    if any(attempt["actions"][j]["verb"] == "choice_result" for j in offsets[1:]):
        raise ValueError("共享画面内缺少独立的选牌边界")
    if first["automatic"]:
        schema = decoder.schema
        name = review.action_label(frames[i], 0, schema, decoder.vocab(),
                                   review.game_choice_titles(decoder.mod.parent.parent))
        verb = frames[i].table(schema.Table.ACTIONS)[0][schema.ActionCol.VERB]
        first.update(chosen=f"{name}（唯一可选）", decision_verb=schema.Verb(int(verb)).name, top=[])
    elif not first["chosen"]:
        result = anchor.get("_unmatched_result") or {}
        formatted = _render(decoder, folder, serial, frames[i], steps[i], result, character)
        for field in ("chosen", "top", "decision_verb", "used_potion", "identical_card", "_observed_input"):
            if field in formatted:
                first[field] = formatted[field]
        first["verified_action"] = True
    elif first.get("_chosen_index") != steps[i]["action"]:
        raise ValueError("实选操作不一致")
    expanded = [first]
    for pos in offsets[1:]:
        check()
        seq = attempt["actions"][pos]["seq"]
        i = spans[pos][0]
        name = f"{anchor['id']}/action/{seq}"
        extra = _infer_step(name, seq, serial, first["model"], i, frames, steps, contexts,
                            backend, decoder, folder, character)
        if queued and pos == offsets[1]:
            if extra.get("decision_verb") != "USE_POTION":
                raise ValueError("排队用药与操作不符")
            # The user already queued this use. Show its execution, never
            # score the automatic transition as another free decision.
            extra.update(queued_execution=True, top=[], chosen=extra["used_potion"] + "（排队生效）")
        expanded.append(extra)
    return expanded


def load_ledger(run, errors):
    try:
        return combat_actions.load(review.OUTPUT / "combat-actions.jsonl", run)
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        errors.append(f"无法读取战斗操作，已保留原逐手记录（{exc}）。")
        return {}


def bind_inputs(journal, combat_log, recording):
    """Index only the committed attempt, after loading the selected branch."""
    journal.combat_inputs = defaultdict(list)
    journal.combat_vocab = recording.vocab()
    for attempts in combat_log.values():
        attempt = combat_actions.final_attempt(attempts)
        if attempt is None:
            continue
        start = journal.order["combat_begin", attempt["attempt"]]
        for action in attempt["actions"]:
            key = _key(action)
            # A fast first play can still refer to a previous room. A zero
            # serial has no independent observation and must await replay.
            if key in journal.frames and journal.order[key] > start:
                journal.combat_inputs[key].append(action)


def recorded_action(journal, key, frame, actual, chosen):
    """Replace the recorded row only after verifying the source, target and pre-state."""
    from journal_bind import match_combat_input

    actions = getattr(journal, "combat_inputs", {}).get(key)
    if not actions:
        return actual, chosen
    # The floor worker initializes its own official schema. Python modules
    # cannot be serialized into the Windows spawn context.
    from spire import schema
    if frame.kind != schema.Kind.COMBAT:
        return actual, chosen
    # No distinct per-play observations are available in a shared group.
    # Leave its first input unresolved until _verify_group proves both ends.
    picked = (match_combat_input(actions[0], frame, schema, journal.combat_vocab)
              if len(actions) == 1 else None)
    log = dict(actual)
    if picked != chosen:
        log.pop("chosen_label", None)
    if picked is None:
        log.pop("chosen", None)
        return log, -1
    if chosen >= 0 and picked != chosen:
        journal.conflicts.add(key)
    log["chosen"] = picked
    return log, picked


def _plans(ledger, rows, mod):
    names = review.game_choice_titles(mod.parent.parent) if mod else {}
    for attempts in ledger.values():
        if attempts and attempts[-1]["actions"]:
            plan = combat_ledger.Plan(attempts, rows, names)
            plan.bind()
            yield plan


def _mainline_rows(rows, ledger, journal):
    if journal is None:
        return rows
    from run_journal import identity

    covered = {floor for floor, attempts in ledger.items() if attempts and attempts[-1]["actions"]}
    observed = {r["floor"] for r in rows if r["combat"]}
    missing = (set(journal.attempts) | observed) - covered
    for floor in sorted(missing):
        journal.warn(f"第 {floor} 层缺少主线战斗操作，当前版本无法复盘该场战斗。")
    retained = [r for r in rows if not r["combat"] or r["floor"] in covered]
    if covered - observed:
        # With the entire fight unobserved, merge() would otherwise insert
        # the block after its rewards. A zero-serial marker locates the block
        # without creating an observation or supplying any model input.
        captures = {identity(e): e["_capture"] + .5 for e in journal.actions}
        for floor in sorted(covered - observed):
            attempt = ledger[floor][-1]["attempt"]
            start = journal.order["combat_begin", attempt]
            for i, row in enumerate(retained):
                if row["floor"] != floor:
                    continue
                position = journal.order.get(_key(row), captures.get(row.get("journal_id"), -1))
                if position > start:
                    retained.insert(i, dict(floor=floor, combat=True, id=f"begin/{attempt}", session="", serial=0))
                    break
    return retained


def preview(ledger, rows, mod, *, journal=None):
    """Use the same identities and ordering while the model is still loading."""
    rows = _mainline_rows(rows, ledger, journal)
    return combat_ledger.merge(rows, _plans(ledger, rows, mod), [], preview=True) if ledger else rows


def _resolve(plan, attempt, groups, gaps, baseline, frames, spans, files, folders,
             backend, decoder, character, check):
    steps = baseline["stepFrames"]
    anchors = plan.anchors
    verified = {}
    checked_gaps = []
    for key, offsets in groups.items():
        check()
        try:
            _verify_group(offsets, frames, attempt["actions"], anchors[key], files,
                          anchors=anchors, steps=steps, spans=spans, decoder=decoder,
                          end_relic_verified=_end_relic_verified(attempt, baseline))
            verified[key] = offsets
        except Exception as exc:
            plan.failures.update(dict.fromkeys(offsets, str(exc)))
    for offsets in gaps:
        check()
        try:
            model = _verify_gap(plan, offsets, frames, spans, files, baseline)
            checked_gaps.append((offsets, model))
        except Exception as exc:
            plan.failures.update(dict.fromkeys(offsets, str(exc)))

    missing = {spans[i][0] for offsets in verified.values() for i in offsets[1:]}
    missing.update(spans[i][0] for offsets, _ in checked_gaps for i in offsets)
    peeks = _peek_steps(attempt["actions"], frames, spans, anchors, files, verified)
    contexts = combat_replay.build_turn_contexts(
        backend.engine, steps, capture_steps=missing, peek_steps=peeks) if missing else {}
    for key, offsets in verified.items():
        check()
        try:
            expanded = _expand(anchors[key], offsets, attempt, frames, steps, spans, contexts, backend,
                               decoder, folders[key[0]], character, check)
            if any(row.get("pwin") is None or not combat_ledger.matches(plan.actions[i], row)
                   for i, row in zip(offsets, expanded, strict=True)):
                raise ValueError("实战操作或估值无法核实")
            plan.resolved.update(zip(offsets, expanded))
        except Exception as exc:
            plan.failures.update(dict.fromkeys(offsets, str(exc)))
    for offsets, model in checked_gaps:
        # Do not publish a partial sequence or attribute its combined change to one action.
        batch = {}
        try:
            for i in offsets:
                check()
                a = plan.actions[i]
                row = _infer_step(plan.identity(i), a["seq"], 0, model, spans[i][0], frames, steps,
                                  contexts, backend, decoder, folders[plan.session], character)
                if not combat_ledger.matches(a, row):
                    raise ValueError("重放动作与实战操作不一致")
                row["won"] = plan.won  # The room host starts its own episode counter.
                batch[i] = row
            plan.resolved.update(batch)
        except Exception as exc:
            plan.failures.update(dict.fromkeys(offsets, str(exc)))


def complete(run, rows, errors, mod, advisor, sessions, character, progress, *, backend=None,
             desktop=False, replay_dir=None, check=lambda: None, ledger=None, journal=None,
             entries_by_folder=None):
    """Only start a replay host when a committed input lacks a reliable observation."""
    import bridge

    if ledger is None:
        ledger = load_ledger(run, errors)
        if journal is not None:
            ledger = journal.filter_combat(ledger)
    rows = _mainline_rows(rows, ledger, journal)
    plans = list(_plans(ledger, rows, mod))
    if not plans:
        return rows
    folders = {s.name: s for s in sessions}
    if entries_by_folder is None:
        entries_by_folder = {f.name: (journal.entries(f) if journal is not None else review.frame_files(f))
                             for f in sessions}
    files = combat_replay.index_frames(entries_by_folder)
    client = decoder = None
    archive = room_replay.archive_for(run)
    with ExitStack() as stack:
        for plan in plans:
            check()
            floor, attempt, anchors = plan.floor, plan.attempt, plan.anchors
            if plan.invalid or not mod or not anchors:
                continue
            try:
                if decoder is None:
                    decoder = review.RecordingBackend(mod)

                def render_pick(row, frame, idx):
                    return _render(decoder, folders[row["session"]], row["serial"], frame, {"action": idx},
                                   row.get("_unmatched_result") or {}, character)

                edits = combat_observations.classify(attempt, anchors, files, decoder, render_pick)
                plan.auxiliary = {name: changed[0] for name, changed in edits.items()}
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, IndexError) as exc:
                errors.append(f"第 {floor} 层自动变化或选牌过程无法核实（{exc}）。")
                if decoder is None:
                    continue
            try:
                groups = plan.anchored_gaps()
                gaps = list(plan.gaps())
                if not groups and not gaps:
                    continue
                if not archive or not room_replay.available(run, replay_dir):
                    raise ValueError("缺少存档或重放引擎")
                if journal is None:
                    raise ValueError("缺少主线操作日志，无法核对战斗存档")
                attempt = combat_replay.prepare_queued_potions(dict(attempt, _frame_files=files), advisor / "frames")
                candidates = combat_replay.find_combat_checkpoint(archive, attempt["act"], floor,
                                                                  journal=journal, attempt=attempt)
                if not candidates:
                    raise ValueError("缺少主线中可核实的进房存档")
                if backend is None:
                    backend = review.SpireNetBackend(mod, advisor / "models")
                engine = backend.prepare(character)
                progress(f"正在核对第 {floor} 层战斗操作…")
                if client is None:
                    config = bridge._resolve_combat_engine(review.HERE.parent, replay_dir)
                    if desktop:
                        from combat_desktop import DesktopCombatReplayClient
                        worker = DesktopCombatReplayClient(*config)
                    else:
                        worker = combat_replay.CombatReplayClient(*config)
                    stack.callback(worker.close)
                    worker.start()
                    client = worker
                for save in candidates:
                    check()
                    baseline, _ = client.run_baseline(
                        save, attempt["actions"], capture_frames=True, flags=int(engine.model.reset_flags),
                        event_choice_keys=bridge._extract_event_choice_keys(run, floor),
                        disabled_melted=bridge._extract_disabled_melted(save, attempt))
                    try:
                        frames, spans = _validated_frames(baseline, attempt, advisor / "frames", decoder)
                        break
                    except ValueError:
                        if save == candidates[-1]:
                            raise
                _resolve(plan, attempt, groups, gaps, baseline, frames, spans, files, folders,
                         backend, decoder, character, check)
            except Exception as exc:
                plan.failures.update(dict.fromkeys(set(range(len(plan.actions))) - plan.resolved.keys(), str(exc)))
    return combat_ledger.merge(rows, plans, errors)
