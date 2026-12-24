"""Bind committed operations to public observations, without guessing a missing click."""
from collections import Counter, defaultdict
import hashlib

import review
import reward_actions
from run_journal import identity, reference, JournalError

DECISIONS = {"CARDREWARD", "BUNDLE", "EVENT", "REST", "SHOP", "MAP"}


def label(event, names):
    kind, verb, data = event["kind"], event["verb"], event["data"]
    if kind == "CARDREWARD":
        if data.get("skipped") or verb == "SKIP":
            return "跳过卡牌奖励"
        cards = [review.model_title(names, "card", c.get("id")) + "+" * int(c.get("upgrade", 0))
                 for c in data.get("cards") or [] if c.get("id")]
        if cards:
            return "选牌 " + "、".join(cards)
    if kind == "CRYSTAL":
        return f"水晶球 · 第 {data['y'] + 1} 行第 {data['x'] + 1} 列" if all(
            type(data.get(k)) is int for k in ("x", "y")) else "水晶球翻格"
    if kind == "POTION":
        return ("使用药水" if verb == "USE_POTION" else "丢弃药水") + " · " + review.model_title(names, "potion", data.get("id"))
    if kind == "REWARD":
        category = reward_actions.reward_kind(data.get("type"))
        if category == "gold":
            return f"领取 {data.get('amount', '')} 金币"
        if category == "specialcard" and data.get("id"):
            return "领取 " + reward_actions.special_title(data, names)
        if category in ("potion", "relic") and data.get("id"):
            return "领取 " + review.model_title(names, category, data["id"])
        return {"card": "打开卡牌奖励", "removecard": "移除卡牌", "upgradecard": "升级卡牌"}.get(category, "领取奖励")
    if kind == "MAP":
        return f"选路 · 第 {data['col'] + 1} 列" if type(data.get("col")) is int else "选路"
    what = data.get("id") or data.get("type") or data.get("label")
    name = {"REWARD": "领取奖励", "SHOP": "商店购买", "REST": "火堆操作", "EVENT": "事件选择",
            "TREASURE": "开启宝箱", "BUNDLE": "选择卡牌包"}.get(kind, review.KINDS.get(kind, "局外操作"))
    return name + (" · " + str(what) if what else "")


def attach(plan, session, serial, frame, backend, vocab):
    from journal_bind import certify_frame
    key = session, serial
    meta = plan.frames.get(key)
    if not meta or hashlib.sha256(frame.payload).hexdigest().upper() != meta["sha"].upper():
        return None
    if key in plan.synthetic:
        return reward_actions.DecisionFrame(frame, plan.synthetic[key], meta["sha"])
    return certify_frame({"relics": meta.get("evidence")}, frame, backend, vocab)


def make_ledger(plan, run):
    ledger = reward_actions.RewardLedger(plan.frames, [])
    ledger.journal = plan
    return ledger


def action_for(plan, folder, sn, frame, kind, actual, chosen, schema):
    """Overlay action identity, not any labels or estimates from a different click."""
    key = folder.name, sn
    if frame.gvals[schema.G.IN_COMBAT]:
        import combat_steps
        return combat_steps.recorded_action(plan, key, frame, actual, chosen)
    bound = plan.bindings.get(key)
    if bound:
        event, picked = bound
        if chosen >= 0 and chosen != picked:
            plan.conflicts.add(key)
        log = dict(actual)
        log["chosen"] = picked
        log["_journal"] = identity(event)
        if chosen != picked:
            log.pop("chosen_label", None)
        return log, picked
    if key in plan.children:
        return {"chosen": plan.children[key]}, plan.children[key]
    # These are display/navigation and cancellation records, never a substitute
    # for a journalled purchase, reward, map movement or other actual decision.
    if 0 <= chosen < frame.n_actions:
        verb = frame.table(schema.Table.ACTIONS)[chosen, schema.ActionCol.VERB]
        if verb in (schema.Verb.CANCEL, schema.Verb.PROCEED):
            return actual, chosen
    return {k: v for k, v in actual.items() if k not in ("chosen", "chosen_label")}, -1


def _decode(plan, ledger, folder, backend, vocab, check):
    result = {}
    for path, sn, kind, auto in plan.entries(folder):
        check()
        key = folder.name, sn
        meta = plan.frames[key]
        try:
            frame = backend.decode(path.read_bytes())
            name = review.kind_key(backend.schema.Kind(frame.kind).name)
            if (kind and kind != name) or (meta.get("kind") and name != meta["kind"]):
                raise ValueError("画面种类不一致")
            if meta.get("floor") != int(frame.gvals[backend.schema.G.TOTAL_FLOOR]):
                raise ValueError("楼层与操作日志不一致")
            frame = attach(plan, folder.name, sn, frame, backend, vocab)
            if frame is None:
                raise ValueError("局面内容已变化")
            result[key] = (frame, (path, sn, name, auto))
        except (ValueError, OSError, KeyError, IndexError) as exc:
            plan.warn(f"第 {meta['floor']} 层画面校验失败（{exc}）。")
    return result


def _bound_special_card(frame, picked, item, s, vocab):
    # Only the already-bound, unique action at the recorded position can
    # attest an older offer's level. Leave the original transaction untouched.
    action = frame.table(s.Table.ACTIONS)[picked]
    option = frame.table(s.Table.OPTIONS)[action[s.ActionCol.SRC_ROW]]
    if item.get("pos", -1) != option[s.OptionCol.POS] or option[s.OptionCol.REF_TABLE] != s.Table.CARDS:
        return []
    card = frame.table(s.Table.CARDS)[option[s.OptionCol.REF_ROW]]
    level = int(card[s.CardCol.UPGRADE_LEVEL])
    if level < 0 or vocab.name("card", int(card[s.CardCol.CARD_ID])) != item["id"]:
        return []
    return [dict(id=item["id"], upgrade=level)]


def _unchanged_reward_return(plan, available, opening, choice, s):
    # A close is logged even when the choice is still available. It can be
    # omitted in practice only after witnessing the same untouched menu.
    session, n = opening
    back = (session, n + 2)
    if (choice != (session, n + 1) or any(k not in available or k in plan.synthetic
                                         for k in (opening, choice, back))):
        return False
    for key in (opening, choice):
        event, _ = plan.bindings[key]
        if not event.get("before") or event["before"] != event.get("after"):
            return False
    if plan.bindings[choice][0]["verb"] != "SKIP":
        return False
    before, after = available[opening][0], available[back][0]
    if not getattr(before, "relic_digest", None) or before.relic_digest != getattr(after, "relic_digest", None):
        return False
    trace = [(k[1], available[k][0], plan.bindings[k][1] if k != back else -1)
             for k in (opening, choice, back)]
    return choice[1] in review.reward_return_visits(trace, s)


def _claim_records(plan, ledger, available, s, vocab):
    """One completed transaction per reward. Use resolved open/menu references."""
    cards = defaultdict(list)
    for e in plan.actions:
        if e["kind"] == "CARDREWARD":
            cards[e["stream"], e.get("parent")].append(e)
    for event in plan.actions:
        if event["kind"] != "REWARD":
            continue
        data = event["data"]
        children = cards[event["stream"], event["id"]]
        key = plan.sources.get(identity(event))
        targets = [plan.sources.get(identity(c)) for c in children]
        if not key or any(not target or target[0] != key[0] for target in targets):
            continue
        target = targets[-1] if targets else None
        item = dict(data)
        if (reward_actions.reward_kind(data.get("type")) == "specialcard" and not children and key not in plan.synthetic
                and data.get("cards", []) == [] and key in plan.bindings and key in available):
            item["cards"] = _bound_special_card(available[key][0], plan.bindings[key][1], item, s, vocab)
        if children:
            item.update(children[-1]["data"])
            item["cards"] = [card for c in children for card in c["data"].get("cards") or ()]
            item["rerolled"] = any(c["data"].get("rerolled") or c["data"].get("alternative") == "REROLL"
                                   for c in children)
            item["card_frames"] = [t[1] for t in targets]
            if (len(children) == 1 and item.get("skipped") and not item["cards"] and not item["rerolled"]
                    and _unchanged_reward_return(plan, available, key, target, s)):
                item["returned_frame"] = target[1] + 1
        item.update(type=data.get("type"), session=key[0], open_frame=key[1],
                    card_frame=target[1] if target else 0, floor=event["floor"], act=event["act"],
                    seq=event["id"], instance=event["stream"])
        ledger.claims.append(item)


def _bind(plan, available, backend, vocab):
    from journal_bind import match_action, match_target
    schema = backend.schema
    groups = defaultdict(list)
    for key, (frame, entry) in available.items():
        meta = plan.frames[key]
        if not frame.gvals[schema.G.IN_COMBAT]:
            groups[meta["stream"], meta["floor"], entry[2]].append(key)
            groups[meta["stream"], meta["floor"], "POTION"].append(key)
    last = {}
    for i, event in enumerate(plan.actions):
        token = identity(event)
        group = event["stream"], event["floor"]
        if not plan.active(event):
            plan.missing[token] = "该房间的操作记录中断"
            continue
        keys = groups[group + (event["kind"],)]
        hint = reference(event)
        # Frame serial is a hint only. Use no future observation or other visit.
        candidates = [k for k in keys if k not in plan.bindings
                      and last.get(group, -1) < plan.order[k] <= event["_capture"]]
        key = None
        if hint in candidates:
            if match_action(event, available[hint][0], schema, vocab) is not None:
                key = hint
        elif hint not in plan.frames or plan.frames[hint]["stream"] == event["stream"]:
            possible = [k for k in candidates if match_action(event, available[k][0], schema, vocab) is not None]
            if len(possible) == 1:
                key = possible[0]
        if key is None:
            plan.missing[token] = "缺少可核实的操作前局面或唯一合法目标"
            continue
        picked = match_action(event, available[key][0], schema, vocab)
        plan.bindings[key] = event, picked
        last[group] = plan.order[key]
        plan.sources[token] = key
        cards = event["data"].get("cards")
        if cards and event["kind"] != "CARDREWARD":
            following = plan.actions[i + 1:i + 2]
            end = min(event["_order"], following[0]["_capture"] + 1) if following else event["_order"]
            for child in groups[group + ("CARDSELECT",)]:
                if not (plan.order[key] < plan.order[child] < end and child[0] == key[0]):
                    continue
                target = match_target(cards, available[child][0], schema, vocab)
                if target is not None:
                    plan.children[child] = target


def _bind_split_stacks(plan, available, event, keys, schema, vocab):
    from journal_bind import match_target_path, verify_selection_state

    menus = keys[:-1]
    frames = [available[k][0] for k in menus]
    path = match_target_path(event["data"].get("cards"), frames, schema, vocab)
    if not path:
        return
    for key, after, frame, action in zip(menus, keys[1:], frames, path):
        if not verify_selection_state(event, frame, schema, vocab):
            return
        # Automatic previews don't always carry the preceding input. The
        # selected row is still visible and a forced confirm must be unique.
        if plan.frames[key].get("peek"):
            if frame.n_actions != 1 or key != menus[-1]:
                return
        elif not plan.frames[after].get("peek"):
            previous = plan.frames[after].get("prev_action")
            if type(previous) is not int or previous != action:
                return
    plan.children.update(zip(menus, path))


def _bind_grid_gains(plan, available, event, keys, schema, vocab):
    """Verify a grid without explicit target metadata, without changing the recording."""
    from journal_bind import match_target, verify_state

    deck, result = event["before"]["deck"], event["after"]["deck"]
    if result[:len(deck)] != deck or len(result) <= len(deck):
        return
    gains = result[len(deck):]
    if len(keys) != len(gains) + 1:
        return
    targets = {}
    for i, (key, following) in enumerate(zip(keys, keys[1:])):
        frame = available[key][0]
        target = match_target(gains, frame, schema, vocab, ordered=True)
        observed = plan.frames[following].get("prev_action")
        if (target is None or type(observed) is not int or observed != target
                or plan.frames[key].get("peek") or frame.gvals[schema.G.SEL_COUNT] != i
                or not verify_state(event["before"], frame, schema, vocab)):
            return
        targets[key] = target
    plan.children.update(targets)


def _after_commit(plan, event, children):
    """Return the first proven observation key after this transaction."""
    began = False
    for i in range(event["_order"] + 1, len(plan.events)):
        entry = plan.events[i]
        if entry["type"] == "save":
            continue
        if event["kind"] == "EVENT" and entry["type"] == "combat_begin" and not began:
            began = True
            continue
        # A selector can return cards before they are applied. RoomActionRecorder
        # publishes those child receipts immediately after the parent succeeds.
        if (entry["type"] == "action" and entry.get("parent") == event["id"]
                and entry["stream"] == event["stream"] and entry.get("after") == event.get("after")):
            children.append(entry)
            continue
        if entry["type"] == "frame":
            return reference(entry), began
        if entry["type"] == "action":
            # Two successive inputs can have no persisted frame between them.
            # Only the verified native replay of this very next input can
            # supply its before-state. Never scan ahead for a matching frame.
            key = plan.sources.get(identity(entry))
            if (key in plan.synthetic and plan.bindings[key][0] is entry
                    and entry["stream"] == event["stream"] and entry["id"] > event["id"]
                    and entry.get("parent") is None and entry.get("before") == event.get("after")
                    and event["_order"] <= entry["_capture"] < plan.order[key] < i):
                return key, began
        return None, began
    return None, began


def _room_outcomes(plan, available, schema, vocab, *, confirm_entry=None):
    """Associate child menus with the transaction that actually awaited them."""
    from choice_flow import menu_phase, same_location
    from journal_bind import verify_state

    for key, (event, picked) in plan.bindings.items():
        if event["kind"] not in ("EVENT", "REST", "SHOP") or event["verb"] != "CHOOSE_OPTION":
            continue
        start, end = event["_capture"], event["_order"]
        span = [e for e in plan.events[start + 1:end] if e["type"] != "save"]
        children = [e for e in span if e["type"] == "action"]
        menus = [e for e in span if e["type"] == "frame"]
        selectors = bool(menus) and len(menus) == len(span) and event["data"].get("cards") == [] and all(
            e.get("kind") == "CARDSELECT" for e in menus)
        # Never look ahead for a coincidentally matching state. The first
        # observation after the receipt must itself prove the settlement.
        plan.settlements[key] = None
        result, began = _after_commit(plan, event, children)
        if result not in available:
            continue
        if key in plan.synthetic:
            if not start < plan.order[key] < start + 1:
                continue
        elif plan.order[key] != start:
            continue
        receipt = plan.frames[result]
        before, after = available[key][0], available[result][0]
        if after.gvals[schema.G.IN_COMBAT]:
            if (same_location(before, after, schema) and before.vocab_hash == after.vocab_hash
                    and _combat_entry(plan, key, event, result, after, schema, confirm_entry)):
                plan.settlements[key] = result[1]
            continue
        if (began or any(e["type"] not in ("frame", "action") for e in span)
                or any((e["stream"], e.get("act"), e.get("floor")) != (event["stream"], event["act"], event["floor"])
                       for e in [*menus, *children, receipt])):
            continue
        keys = [reference(e) for e in [*menus, receipt]]
        if any(k[0] != key[0] or k not in available or not same_location(before, available[k][0], schema)
               or before.vocab_hash != available[k][0].vocab_hash
               or available[k][0].gvals[schema.G.IN_COMBAT] for k in keys):
            continue
        if (any(menu_phase(before.kind, available[k][0], schema) != "child" for k in keys[:-1])
                or menu_phase(before.kind, after, schema) != "settled"
                or not verify_state(event.get("after"), after, schema, vocab)):
            continue
        # A skipped reward list has observations but no claim receipt.
        # Input ID and capture order prove ownership regardless of write order.
        inner = set(keys[:-1])
        sources = {plan.sources.get(identity(child)) for child in children}
        owners = {event["id"], *(child["id"] for child in children)}
        required = {k for k in inner if available[k][0].kind in (schema.Kind.CRYSTAL, schema.Kind.BUNDLE)}
        if (required <= sources <= inner
                and all(child["id"] > event["id"] and start < child["_capture"] < end
                        and (child.get("parent") is None
                             or child["parent"] in owners and child["parent"] < child["id"])
                        for child in children)):
            plan.settlements[key] = keys[-1][1]
            if (menus and not children and event["data"].get("cards")
                    and type(menus[0].get("prev_action")) is int and menus[0]["prev_action"] == picked
                    and all(m["kind"] == "CARDSELECT" for m in menus)
                    and not any(k in plan.children for k in keys[:-1])):
                _bind_split_stacks(plan, available, event, keys, schema, vocab)
        if selectors and type(span[0].get("prev_action")) is int and span[0]["prev_action"] == picked:
            _bind_grid_gains(plan, available, event, keys, schema, vocab)


def prepare(plan, run, backend, sessions, *, check=lambda: None, replay=None, model=None, combat_log=None):
    """One immutable mapping for previews, floor workers, replay and practice."""
    if combat_log is not None and run.get("win") is True:
        import combat_actions
        plan.victory = combat_actions.confirmed_victory(run, combat_log, journal=plan)
        if not plan.victory:
            plan.warn("最终首领战的结算记录无法核实，已保留原始复盘。")
    ledger = make_ledger(plan, run)
    vocab = backend.vocab()
    plan.children = {}
    available = {}
    for folder in sessions:
        available.update(_decode(plan, ledger, folder, backend, vocab, check))
    _bind(plan, available, backend, vocab)
    if replay is not None:
        replay.ledger = ledger
    if plan.missing and replay and model:
        import journal_replay
        journal_replay.recover(plan, available, replay, model, check)
    # A broken prefix invalidates posterior model history until the next floor.
    # Preserve observed actions. Never invent the earlier decisions.
    for event in plan.actions:
        if identity(event) in plan.missing:
            bound = plan.frames.get(reference(event), {})
            first = event["_capture"] + 0.5
            if bound.get("stream") == event["stream"] and reference(event) not in plan.bindings:
                first = bound["_order"]
            for key, (f, _) in available.items():
                info = plan.frames[key]
                if (info["stream"] == event["stream"] and info["floor"] == event["floor"]
                        and plan.order[key] >= first and not f.gvals[backend.schema.G.IN_COMBAT]):
                    plan.blocked[key] = "同一房间的操作顺序无法完整核对"

    def confirm_entry(key, end, begin):
        if not replay or not model or not combat_log:
            return False
        import journal_replay
        attempts = combat_log.get(begin["floor"])
        if not attempts or not _matching_start(plan, key, end, begin, attempts[-1], available[end][0],
                                               backend.schema, vocab):
            return False
        check()
        try:
            return journal_replay.confirm_combat_entry(plan, available, replay, model(), key, end)
        except (OSError, ValueError, KeyError, IndexError, RuntimeError) as exc:
            plan.warn(f"第 {begin['floor']} 层开战局面重放失败（{type(exc).__name__}）。")
            return False

    _room_outcomes(plan, available, backend.schema, vocab, confirm_entry=confirm_entry)
    _claim_records(plan, ledger, available, backend.schema, vocab)
    grouped = defaultdict(list)
    for key in sorted(available, key=plan.order.__getitem__):
        grouped[key[0]].append(available[key][1])
    return ledger, grouped


def _combat_entry(plan, key, event, end, frame, schema, confirm_entry=None):
    """Both callback orders are valid, but only at this exact combat handoff."""
    if event["kind"] != "EVENT" or event["verb"] != "CHOOSE_OPTION":
        return False
    start, stop = plan.order[key], plan.order[end]
    if (event["_capture"] != start or not start < event["_order"] < stop
            or key[0] != end[0] or key in plan.synthetic or end in plan.synthetic):
        return False
    window = plan.events[start:stop + 1]
    if any((e["stream"], e.get("act"), e.get("floor")) != (event["stream"], event["act"], event["floor"])
           for e in window if e["type"] != "save"):
        return False
    # No look-ahead across another input, a load, or an intervening observation.
    other = [e for e in window[1:-1] if e["type"] != "save" and e["_order"] != event["_order"]]
    if len(other) != 1 or other[0]["type"] != "combat_begin":
        return False
    begin, state = other[0], event.get("after")
    if (not isinstance(state, dict) or not isinstance(begin.get("state"), dict)
            or not isinstance(state.get("potions"), list) or not isinstance(state.get("relics"), dict)
            or plan.order.get(("combat_begin", begin["attempt"])) != begin["_order"]
            or state.get("act") != frame.gvals[schema.G.ACT_INDEX]
            or state.get("floor") != frame.gvals[schema.G.TOTAL_FLOOR]):
        return False
    seats = frame.table(schema.Table.SEATS)
    c = schema.SeatCol
    if (len(seats) != 1 or seats[0][c.SEAT] != 0
            or not isinstance(state.get("deck"), list) or len(state["deck"]) != seats[0][c.DECK_COUNT]
            or any(state.get(field) != seats[0][col] for field, col in (
                ("hp", c.HP), ("maxHp", c.MAX_HP), ("gold", c.GOLD)))):
        return False
    if begin["state"] == state:
        return True
    # The receipt can precede combat-start effects. Never loosen the reverse
    # callback order or accept an unexplained change in the event itself.
    return bool(confirm_entry and event["_order"] < begin["_order"] and state == event.get("before")
                and key not in plan.blocked and confirm_entry(key, end, begin))


def _matching_start(plan, key, end, begin, attempt, frame, schema, vocab):
    """Corroborate the transition using the combat recorder and first committed input."""
    from journal_bind import match_combat_input, verify_start_effects

    event, picked = plan.bindings[key]
    receipt = plan.frames[end]
    start, actions = attempt.get("begin"), attempt.get("actions")
    state = begin["state"]
    if (not start or not actions or attempt.get("attempt") != begin["attempt"]
            or plan.attempts[begin["floor"]].count(begin["attempt"]) != 1
            or start.get("attempt") != begin["attempt"] or start.get("relicEvidence") != state.get("relics")
            or any(start.get(k) != state.get(k) for k in ("act", "floor", "hp", "maxHp", "gold"))
            or receipt.get("peek") is not False or type(receipt.get("prev_action")) is not int
            or receipt["prev_action"] != picked):
        return False
    first = actions[0]
    return (first.get("attempt") == begin["attempt"] and type(first.get("seq")) is int
            and first["seq"] == 1 and reference(first) == end
            and not any(a.get("seq") == 1 or reference(a) == end for a in actions[1:])
            and match_combat_input(first, frame, schema, vocab) is not None
            and verify_start_effects(event["after"], state, frame, schema, vocab))


def verify_results(plan, records, flows, session, schema, vocab):
    """A correct click cannot establish an outcome by itself."""
    from journal_bind import verify_state
    by_serial = {r[0]: r[3] for r in records}
    child_groups = defaultdict(list)
    for sn in by_serial:
        binding = plan.bindings.get((session, sn))
        if binding and binding[0]["kind"] == "CARDREWARD" and binding[0].get("parent"):
            child_groups[binding[0]["stream"], binding[0]["parent"]].append(sn)
    next_pick = {a: b for group in child_groups.values() for a, b in zip(group, group[1:])}
    for sn, flow in flows.items():
        key = session, sn
        bound = plan.bindings.get(key)
        if not bound:
            continue
        event = bound[0]
        if sn in next_pick:
            # A reroll/multi-pick changes the offer before the reward closes.
            # Never charge the entire transaction to an intermediate input.
            if not verify_state(event.get("after"), by_serial[next_pick[sn]], schema, vocab):
                plan.blocked[key] = "下一次选牌前的状态与操作结算不一致"
            else:
                plan.blocked[key] = "同一奖励还有后续选择，本步不单独估值"
        elif flow.status != "completed" or flow.end not in by_serial:
            plan.blocked[key] = "已记录操作，但无法确认结算边界"
        elif by_serial[flow.end].gvals[schema.G.IN_COMBAT]:
            if event["kind"] != "EVENT" or plan.settlements.get(key) != flow.end:
                plan.blocked[key] = "缺少与事件结算一致的开战记录"
        elif not verify_state(event.get("after"), by_serial[flow.end], schema, vocab):
            plan.blocked[key] = "操作结算状态与实录不一致"


def _orphan(event, why, names):
    token = identity(event)
    detail = "已记录操作，" + why + "，未计入选择损失"
    return dict(id="action/" + token, journal_id=token, session="journal-" + event["stream"],
                serial=0, step=0, act=event["act"] + 1, floor=event["floor"], won=0, combat=False, round=0,
                kind=event["kind"], decision_verb=event["verb"], chosen=label(event, names), automatic=False,
                top=[], hp=None, max_hp=None, gold=None, pwin=None, model="", replay_status=detail,
                observation="journal_only", incomplete_group=True, alternatives_blocked=True)


def timeline(plan, rows, names):
    """Insert every unobserved commit. Keep a verified prefix across a save/load."""
    indexed = []
    for row in rows:
        key = row["session"], row["serial"]
        if key not in plan.order:
            continue
        index = plan.order[key]
        if key in plan.bindings:
            event, _ = plan.bindings[key]
            row = dict(row, journal_id=identity(event), action_source="journal")
            if event["kind"] in ("REWARD", "POTION", "CRYSTAL"):
                row.update(kind=event["kind"], chosen=label(event, names))
            if (key in plan.blocked or row.get("choice_status") in ("incomplete", "cancelled")
                    or event["kind"] in DECISIONS - {"MAP"} and not row.get("choice_status")):
                row.update(observation="journal_only", alternatives_blocked=True, incomplete_group=True,
                           replay_status=plan.blocked.get(key, "已记录操作，但无法确认结算边界"),
                           choice_status="unverified", estimates=[], pwin=None, top=[])
        if key in plan.restored:
            row = dict(row, journal_recovered=True)
        indexed.append((index, row))
    for event in plan.actions:
        token = identity(event)
        if token in plan.missing:
            indexed.append((event["_capture"] + 0.5, _orphan(event, plan.missing[token], names)))
    return [r for _, r in sorted(indexed, key=lambda pair: pair[0])]


def report_summary(plan, report, complete):
    choices = [p for p in report["points"] if p.get("review_kind") in ("choice", "route")]
    valued = sum(review.complete_alternatives(p) for p in choices)
    unresolved = sum(row.get("observation") == "journal_only" for row in report["decisions"])
    report["journal"] = dict(committed=len(plan.actions), matched=len(plan.bindings), missing=len(plan.missing),
                             unverified=unresolved, recovered=len(plan.restored), replayed=len(plan.synthetic),
                             discarded=plan.discarded, conflicts=len(plan.conflicts), choices=len(choices), valued=valued,
                             reloads=len(plan.reloads), after_victory=plan.after_victory)
    warnings = report["warnings"]
    warnings.extend(w for w in plan.warnings if w not in warnings)
    if plan.reloads:
        warnings.append(f"读档 {len(plan.reloads)} 次，已排除 {plan.discarded} 次放弃的局外操作。")
    if plan.conflicts:
        warnings.append(f"{len(plan.conflicts)} 次操作与 Advisor 的动作记录不同，按已核实的游戏操作处理。")
    if unresolved:
        warnings.insert(0, f"{unresolved} 次操作已保留，但局面或结算未核实，未计入损失排行。")
    if complete:
        ids = Counter(row.get("journal_id") for row in report["decisions"])
        if any(ids[identity(e)] != 1 for e in plan.actions):
            raise JournalError("主线与操作日志数量不符，已停止保存分析。")
    return report
