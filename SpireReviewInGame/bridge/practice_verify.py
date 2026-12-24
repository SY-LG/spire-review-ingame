"""Offline practice checks for one verified recording. No writes or live Advisor calls."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import combat_actions
import practice_advisor
import practice_spec
import recording_source
import review
import room_replay
import run_journal


class Recording:
    """One read-only run per verification. Do not replace global readers or mix generations."""
    def __init__(self, path, run, root, backend):
        if recording_source.select(path).engine != recording_source.CURRENT:
            raise ValueError("练习检查仅支持 0.15 操作日志。")
        self.run, self.backend = run, backend
        self.run_hash = practice_spec._file_sha256(path)[:16]
        self.plan = run_journal.load(review.OUTPUT, run)
        self.sessions = self.plan.sessions(root)
        self.entries = {f.name: self.plan.entries(f) for f in self.sessions}
        self.by_floor = self.plan.filter_combat(combat_actions.load(review.OUTPUT / "combat-actions.jsonl", run))
        self.ledger = practice_spec._prepare_room_ledger(self.plan, run, backend, self.sessions)
        self.ledger.room_decisions = {}
        self.advisor = {}
        vocab = backend.vocab()
        for folder in self.sessions:
            entries = self.entries[folder.name]
            logs = review.picked_actions(root.parent, [folder])
            # The Advisor saw original requests, including peeks. Room choices
            # must instead use committed actions, including synthetic entries.
            raw = {sn: path.read_bytes() for path, sn, _, _ in entries}
            decisions = list(review.recorded_decisions(folder, entries, backend, logs, vocab=vocab))
            self.advisor[folder.name] = logs, decisions, raw
            self.ledger.room_decisions[folder.name] = list(review.recorded_decisions(
                folder, self.ledger.entries.get(folder.name, ()), backend, logs, ledger=self.ledger, vocab=vocab))


_PENDING_CHOICE_KINDS = frozenset({"CARD_SELECT", "BUNDLE", "CRYSTAL", "CONFIRM"})

_KIND_TO_CALL = {
    "MAP": ("room", True, "route"),
    "REWARD": ("room", True, "reward"),
    "CARD_REWARD": ("room", True, "card"),
    "SHOP": ("room", False, "shop"),
    "EVENT": ("room", False, "event"),
    "REST": ("room", False, "rest"),
    "TREASURE": ("room", False, "treasure"),
    "COMBAT": ("combat", False, "fight"),
}


def _normalize_err(err: str) -> str:
    if not err:
        return ""
    if "缺少决策日志" in err:
        return "MISSING_DECISION_LOG"
    if "step_id 与上一层不连续" in err:
        return "FLOOR_FIRST_STEP_GAP"
    if "末条前序帧与目标帧 step_id 不连续" in err:
        return "TARGET_STEP_GAP"
    if "前序帧 step_id 不连续" in err:
        return "PREFIX_STEP_GAP"
    if "孤立选牌帧" in err:
        return "ORPHAN_CARD_SELECT"
    if "缺少有效动作索引" in err:
        return "MISSING_ACTION_INDEX"
    if "未能精确匹配" in err or "无法精确映射到已提交动作边界" in err or "找不到对应的战斗动作" in err or "缺少精确对应" in err:
        return "COMBAT_SERIAL_UNMATCHED"
    if "缺少战斗动作录制" in err:
        return "MISSING_COMBAT_ACTIONS"
    if "缺少进房存档" in err:
        return "MISSING_ROOM_ENTRY_SAVE"
    if "缺少房间完成后" in err or "缺少战后存档" in err or "包含战斗" in err:
        return "MISSING_FINISHED_ROOM_SAVE"
    if "重随" in err:
        return "UNSUPPORTED_REROLLED_REWARD"
    if "多选" in err:
        return "UNSUPPORTED_MULTIPICK_REWARD"
    if "子界面（REWARD）" in err:
        return "UNSUPPORTED_NESTED_REWARD"
    if "子界面（COMBAT）" in err:
        return "UNSUPPORTED_POST_COMBAT_EVENT"
    if "尚未支持" in err or "暂不支持" in err:
        return "UNSUPPORTED_NODE"
    if "缺少房间前序操作记录" in err or "缺少同一房间通往选路点的完整记录" in err or "缺少选路前的角色状态" in err:
        return "MISSING_NONCOMBAT_PREFIX"
    if "缺少遗物状态记录" in err or "缺少完成或取消记录" in err or "无法核实" in err or "无法确认" in err:
        return "UNVERIFIABLE_ROOM_PREFIX"
    if "事件或奖励记录不完整" in err:
        return "INCOMPLETE_EVENT_OR_REWARD_LOG"
    return f"OTHER:{err[:36]}"


def _resolve_spec_handoff(spec: dict[str, Any]) -> tuple[str, int]:
    """Mirror PracticeAdvisorController.cs handoff resolution order (gap anchor, then top-level, then combat)."""
    combat = spec.get("combat") if isinstance(spec.get("combat"), dict) else {}
    if bool(combat.get("replayBurst")):
        raw_anc = combat.get("replayAnchorSerial") or 0
        try:
            anc_ser = int(raw_anc)
        except (TypeError, ValueError):
            anc_ser = 0
        if anc_ser > 0:
            return str(combat.get("replayAnchorSession") or ""), anc_ser
    sess = str(spec.get("advisorSession") or combat.get("advisorSession") or "")
    raw_ser = spec.get("advisorSerial") or combat.get("advisorSerial") or 0
    try:
        ser = int(raw_ser)
    except (TypeError, ValueError):
        ser = 0
    return sess, ser


def _extract_frame_event(
    frame: Any,
    chosen: int,
    serial: int,
    kind_name: str,
    schema: Any,
    vocab: Any,
    *,
    auto: bool = False,
    actual: bool = True,
) -> dict[str, Any]:
    """Extract action & identity metadata from a decoded frame (tolerant only of minimal mock schemas)."""
    ev: dict[str, Any] = {
        "serial": int(serial),
        "kind": kind_name,
        "auto": bool(auto),
        "actual": bool(actual),
        "verb": None,
        "src_row": None,
        "slot": None,
        "potion_id": "",
        "rest_label": "",
        "treasure_relic": "",
        "shop_removal": False,
        "shop_item": "",
        "sel_cards": [],
    }
    n_actions = int(frame.n_actions) if hasattr(frame, "n_actions") else 0
    eff_chosen = 0 if (auto and n_actions == 1 and kind_name in ("TREASURE", "CARD_SELECT")) else chosen
    if eff_chosen < 0 or not hasattr(frame, "n_actions") or eff_chosen >= n_actions:
        return ev
    if not hasattr(frame, "table") or not hasattr(schema, "Table") or not hasattr(schema, "ActionCol") or not hasattr(schema, "Verb"):
        return ev
    act_row = frame.table(schema.Table.ACTIONS)[eff_chosen]
    verb_id = int(act_row[schema.ActionCol.VERB])
    if kind_name == "COMBAT" or (hasattr(schema.G, "IN_COMBAT") and frame.gvals[schema.G.IN_COMBAT]):
        return ev
    verb_name = schema.Verb(verb_id).name
    ev["verb"] = verb_name
    src_row = int(act_row[schema.ActionCol.SRC_ROW]) if hasattr(schema.ActionCol, "SRC_ROW") and len(act_row) > int(schema.ActionCol.SRC_ROW) else None
    ev["src_row"] = src_row

    if ev["verb"] in ("DISCARD_POTION", "USE_POTION") and src_row is not None and hasattr(schema.Table, "POTIONS"):
        potions = frame.table(schema.Table.POTIONS)
        if 0 <= src_row < len(potions):
            ev["slot"] = int(potions[src_row][schema.PotionCol.SLOT])
            if vocab is not None and hasattr(schema.PotionCol, "POTION_ID"):
                ev["potion_id"] = vocab.name("potion", int(potions[src_row][schema.PotionCol.POTION_ID])) or ""
        else:
            ev["slot"] = src_row
    elif kind_name == "REST" and ev["verb"] == "CHOOSE_OPTION" and src_row is not None:
        if vocab is not None and hasattr(schema.Table, "OPTIONS") and hasattr(schema, "OptionCol") and hasattr(schema.OptionCol, "KEY_ID"):
            opts = frame.table(schema.Table.OPTIONS)
            if 0 <= src_row < len(opts):
                ev["rest_label"] = vocab.name("rest_option", int(opts[src_row][schema.OptionCol.KEY_ID])) or ""
    elif kind_name == "TREASURE" and ev["verb"] == "CHOOSE_OPTION" and src_row is not None:
        if (
            vocab is not None
            and hasattr(schema.Table, "OPTIONS")
            and hasattr(schema.Table, "RELICS")
            and hasattr(schema, "OptionCol")
            and hasattr(schema.OptionCol, "REF_TABLE")
            and hasattr(schema.OptionCol, "REF_ROW")
            and hasattr(schema, "RelicCol")
            and hasattr(schema.RelicCol, "RELIC_ID")
        ):
            opts = frame.table(schema.Table.OPTIONS)
            if 0 <= src_row < len(opts):
                opt = opts[src_row]
                if int(opt[schema.OptionCol.REF_TABLE]) == int(schema.Table.RELICS):
                    ref_row = int(opt[schema.OptionCol.REF_ROW])
                    relics = frame.table(schema.Table.RELICS)
                    if 0 <= ref_row < len(relics):
                        ev["treasure_relic"] = vocab.name("relic", int(relics[ref_row][schema.RelicCol.RELIC_ID])) or ""
    elif kind_name == "SHOP" and ev["verb"] == "CHOOSE_OPTION":
        from shop_branches import ITEM_COLUMNS, removal_purchase, shop_source
        if removal_purchase(frame, eff_chosen, vocab):
            ev["shop_removal"] = True
        else:
            src = shop_source(frame, eff_chosen)
            if src is not None:
                _, option = src
                ref_table = int(option[schema.OptionCol.REF_TABLE])
                ref_row = int(option[schema.OptionCol.REF_ROW])
                if ref_table in ITEM_COLUMNS:
                    _, _, _, id_col, category = ITEM_COLUMNS[ref_table]
                    tbl = frame.table(ref_table)
                    if 0 <= ref_row < len(tbl):
                        ev["shop_item"] = vocab.name(category, int(tbl[ref_row][id_col])) or ""
    elif kind_name == "CARD_SELECT":
        if (
            vocab is not None
            and hasattr(schema.Table, "CARDS")
            and hasattr(schema, "CardCol")
            and hasattr(schema.CardCol, "CARD_ID")
            and hasattr(schema.CardCol, "SEL_COUNT")
            and hasattr(schema.CardCol, "ZONE")
            and hasattr(schema, "Zone")
            and hasattr(schema.Zone, "CHOICE")
        ):
            c = schema.CardCol
            cards_tbl = frame.table(schema.Table.CARDS)
            if ev["verb"] == "CONFIRM_SELECTION":
                sel: list[tuple[str, int]] = []
                for row in cards_tbl:
                    cnt = int(row[c.SEL_COUNT])
                    if row[c.ZONE] == schema.Zone.CHOICE and cnt > 0:
                        cid = vocab.name("card", int(row[c.CARD_ID])) or ""
                        upg = int(row[c.UPGRADE_LEVEL]) if hasattr(c, "UPGRADE_LEVEL") else 0
                        if cid:
                            for _ in range(cnt):
                                sel.append((cid, upg))
                ev["sel_cards"] = sel
            elif ev["verb"] == "SELECT_CARD" and src_row is not None and 0 <= src_row < len(cards_tbl):
                row = cards_tbl[src_row]
                cid = vocab.name("card", int(row[c.CARD_ID])) or ""
                upg = int(row[c.UPGRADE_LEVEL]) if hasattr(c, "UPGRADE_LEVEL") else 0
                if cid:
                    ev["sel_cards"] = [(cid, upg)]
    return ev


def _expected_room_steps_ordered(
    prior_events: list[dict[str, Any]],
    *,
    is_post_room: bool,
    expected_kind: str,
    floor: int,
    target_session: str,
    target_serial: int,
    run_reward_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Derive ordered expected key roomPrefixSteps (with identity fields) from Advisor frames & reward log."""
    rtype_map = getattr(practice_spec, "_REWARD_TYPE_MAP", {})

    def _matching_claims_by_open_frame() -> dict[int, list[dict[str, Any]]]:
        by_open: dict[int, list[dict[str, Any]]] = {}
        for rec in (run_reward_records or ()):
            rec_floor = rec.get("floor") if "floor" in rec else rec.get("Floor")
            if int(rec_floor if rec_floor is not None else -1) != floor:
                continue
            rec_session = rec.get("session") if "session" in rec else rec.get("Session")
            if target_session and rec_session and rec_session != target_session:
                continue
            open_frame = int(rec.get("open_frame") or rec.get("openFrame") or rec.get("OpenFrame") or 0)
            card_frame = int(rec.get("card_frame") or rec.get("cardFrame") or rec.get("CardFrame") or 0)
            done_frame = max(open_frame, card_frame)
            if open_frame <= 0 or done_frame >= target_serial or 0 < rec.get("returned_frame", 0) <= target_serial:
                continue
            raw_type = str(rec.get("type") or rec.get("Type") or "")
            if not raw_type:
                continue
            key = raw_type.lower()
            rtype = rtype_map.get("specialcard" if key == "special_card" else key, raw_type)
            raw_cards = rec.get("cards") or rec.get("Cards") or []
            sub_label = ""
            sub_upgrade: int | None = None
            if isinstance(raw_cards, list) and raw_cards and isinstance(raw_cards[0], dict):
                sub_label = str(raw_cards[0].get("id") or raw_cards[0].get("Id") or "")
                raw_upg = raw_cards[0].get("upgrade") if "upgrade" in raw_cards[0] else raw_cards[0].get("Upgrade")
                if isinstance(raw_upg, int) and not isinstance(raw_upg, bool):
                    sub_upgrade = raw_upg
            seq = int(rec.get("seq") or rec.get("sequence") or rec.get("Sequence") or 0)
            ts = int(rec.get("time") or rec.get("Time") or 0)
            step = {
                "kind": "RewardClaim",
                "label": rtype,
                "rewardId": str(rec.get("id") or rec.get("Id") or ""),
                "subLabel": sub_label,
            }
            if sub_upgrade is not None:
                step["subUpgrade"] = sub_upgrade
            by_open.setdefault(open_frame, []).append({
                "_order": (done_frame, seq, ts),
                "step": step,
            })
        return by_open

    if is_post_room:
        # A non-combat finished-room.save (e.g. finished Event -> MAP) already includes
        # all event rewards, so practice_spec intentionally emits empty roomPrefixSteps=[].
        if expected_kind == "MAP" and any(ev["kind"] == "EVENT" for ev in prior_events) and not any(ev["kind"] == "COMBAT" for ev in prior_events):
            return []
        # Merge verified claims and potions in chronological serial order.
        timeline: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        for items in _matching_claims_by_open_frame().values():
            for it in items:
                timeline.append((it["_order"], it["step"]))
        for ev in prior_events:
            if ev["kind"] in ("REWARD", "CARD_REWARD") and ev["verb"] in ("DISCARD_POTION", "USE_POTION"):
                step: dict[str, Any] = {"kind": "UsePotion" if ev["verb"] == "USE_POTION" else "DiscardPotion"}
                if ev["slot"] is not None:
                    step["index"] = int(ev["slot"])
                if ev.get("potion_id"):
                    step["label"] = ev["potion_id"]
                timeline.append(((int(ev["serial"]), 0, 0), step))
        timeline.sort(key=lambda item: item[0])
        ordered = [st for _, st in timeline]
        if expected_kind == "CARD_REWARD":
            ordered.append({"kind": "OpenCardReward"})
        return ordered

    # Non-combat room-entry.save: walk prior_events in exact order, handling auto reward claims,
    # auto TREASURE / CARD_SELECT single-action frames, CARD_SELECT sequences, and CANCEL.
    claims_by_open = _matching_claims_by_open_frame() if expected_kind == "MAP" else {}
    treasure_relic = ""
    treasure_skipped = False
    for pev in prior_events:
        if pev["kind"] == "TREASURE":
            if pev["verb"] == "SKIP":
                treasure_skipped = True
            elif pev["verb"] == "CHOOSE_OPTION" and pev.get("treasure_relic"):
                treasure_relic = str(pev["treasure_relic"])

    ordered: list[dict[str, Any]] = []
    n = len(prior_events)
    i = 0
    chest_emitted = False
    while i < n:
        ev = prior_events[i]
        kind = ev["kind"]
        verb = ev["verb"]
        ser = int(ev["serial"])
        if expected_kind == "MAP" and kind == "TREASURE" and not chest_emitted:
            ordered.append({
                "kind": "TreasureOpen",
                "label": treasure_relic,
                "skip": treasure_skipped,
            })
            chest_emitted = True
        if ser in claims_by_open:
            ordered.extend(it["step"] for it in claims_by_open.pop(ser))
            i += 1
            continue
        if ev.get("auto") or not ev.get("actual") or verb is None:
            i += 1
            continue

        # Consume immediately following CARD_SELECT sequence for CHOOSE_OPTION.
        cancelled = False
        sel_cards: list[tuple[str, int]] = []
        next_i = i + 1
        if verb == "CHOOSE_OPTION" and next_i < n and prior_events[next_i]["kind"] == "CARD_SELECT":
            last_picked: list[tuple[str, int]] = []
            confirmed: list[tuple[str, int]] | None = None
            j = next_i
            while j < n and prior_events[j]["kind"] == "CARD_SELECT":
                cs_ev = prior_events[j]
                j += 1
                if cs_ev["verb"] == "CANCEL":
                    cancelled = True
                    break
                if cs_ev["verb"] == "CONFIRM_SELECTION":
                    cancelled = False
                    confirmed = cs_ev["sel_cards"] if cs_ev["sel_cards"] else list(last_picked)
                    break
                if cs_ev["verb"] == "SELECT_CARD" and not cs_ev.get("auto") and cs_ev["sel_cards"]:
                    cancelled = False
                    last_picked = list(cs_ev["sel_cards"])
            sel_cards = confirmed if confirmed is not None else last_picked
            next_i = j

        if verb in ("DISCARD_POTION", "USE_POTION"):
            st: dict[str, Any] = {"kind": "UsePotion" if verb == "USE_POTION" else "DiscardPotion"}
            if ev["slot"] is not None:
                st["index"] = int(ev["slot"])
            if ev.get("potion_id"):
                st["label"] = ev["potion_id"]
            ordered.append(st)
        elif kind == "TREASURE":
            pass
        elif kind == "REST":
            if verb == "CHOOSE_OPTION" and not cancelled and expected_kind in ("MAP", "REST"):
                st = {"kind": "RestOption"}
                if ev.get("rest_label"):
                    st["label"] = ev["rest_label"]
                if ev["src_row"] is not None:
                    st["index"] = int(ev["src_row"])
                if sel_cards:
                    st["cards"] = sel_cards
                    st["subLabel"] = sel_cards[0][0]
                    st["subUpgrade"] = sel_cards[0][1]
                ordered.append(st)
        elif kind == "EVENT":
            if verb == "CHOOSE_OPTION" and not cancelled:
                st = {"kind": "EventChoose"}
                if ev["src_row"] is not None:
                    st["index"] = int(ev["src_row"])
                if expected_kind == "MAP" and sel_cards:
                    st["cards"] = sel_cards
                    st["subLabel"] = sel_cards[0][0]
                    st["subUpgrade"] = sel_cards[0][1]
                ordered.append(st)
        elif kind == "SHOP":
            if verb == "CHOOSE_OPTION" and not cancelled:
                if ev["shop_removal"]:
                    st = {"kind": "ShopRemoval"}
                    if ev["src_row"] is not None:
                        st["index"] = int(ev["src_row"])
                    if sel_cards:
                        st["subLabel"] = sel_cards[0][0]
                        st["subUpgrade"] = sel_cards[0][1]
                    ordered.append(st)
                elif ev["shop_item"]:
                    ordered.append({"kind": "ShopBuy", "label": ev["shop_item"]})
                else:
                    ordered.append({"kind": "ShopAction"})
        i = next_i

    return ordered


def _room_step_matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    exp_k = expected["kind"]
    act_k = str(actual.get("kind") or "")
    if exp_k == "ShopAction":
        if act_k not in ("ShopBuy", "ShopRemoval"):
            return False
    elif act_k != exp_k:
        return False

    if "index" in expected and expected["index"] is not None:
        if actual.get("index") != expected["index"]:
            return False
    if exp_k == "TreasureOpen":
        if "label" in expected and str(actual.get("label") or "") != str(expected["label"] or ""):
            return False
        if "skip" in expected and bool(actual.get("skip", False)) != bool(expected["skip"]):
            return False
    elif expected.get("label"):
        if str(actual.get("label") or "") != expected["label"]:
            return False
    if expected.get("rewardId"):
        if str(actual.get("rewardId") or "") != expected["rewardId"]:
            return False
    cards = actual.get("cards") or []
    if not isinstance(cards, list) or any(not isinstance(c, dict) or type(c.get("upgrade")) is not int
                                         or c["upgrade"] < 0 for c in cards):
        return False
    picks = [(c.get("id") or c.get("cardId"), c["upgrade"]) for c in cards]
    if expected.get("cards") and picks != expected["cards"]:
        return False
    # Event and merchant selections are now recorded as a list of deck targets.
    label, upgrade = actual.get("subLabel"), actual.get("subUpgrade")
    if not label and picks and act_k in ("EventChoose", "ShopRemoval", "RestOption"):
        label, upgrade = picks[0]
    if expected.get("subLabel") and label != expected["subLabel"]:
        return False
    if expected.get("subUpgrade") is not None and (type(upgrade) is not int or upgrade != expected["subUpgrade"]):
        return False
    return True


def _validate_ordered_room_steps(actual_steps: list[dict[str, Any]], expected_steps: list[dict[str, Any]], tag: str) -> list[str]:
    """Strictly compare full roomPrefixSteps sequence (exact length, chronological order, and step identity)."""
    errs: list[str] = []
    if len(actual_steps) != len(expected_steps):
        got_kinds = [str(s.get("kind") or "") for s in actual_steps]
        exp_kinds = [str(s.get("kind") or "") for s in expected_steps]
        errs.append(
            f"{tag}: roomPrefixSteps length mismatch (got {len(actual_steps)} {got_kinds} != expected {len(expected_steps)} {exp_kinds})"
        )
        return errs
    for idx, (act_st, exp_st) in enumerate(zip(actual_steps, expected_steps)):
        if not _room_step_matches(act_st, exp_st):
            errs.append(f"{tag}: roomPrefixSteps step #{idx} mismatch (got {act_st} != expected {exp_st})")
            break
    return errs


def _derive_expected_combat_per_action(
    attempt: dict[str, Any] | None,
    advisor_session: str,
    advisor_serial: int,
) -> dict[str, Any] | None:
    """Independently derive expected combat targetSeq, boundaryKind, and prefix (seq, verb) for a per-action launch."""
    if not attempt:
        return None
    actions = attempt.get("actions") or []
    exact = [
        a for a in actions
        if str(a.get("session") or "") == advisor_session and int(a.get("serial") or 0) == advisor_serial
    ]
    if not exact:
        return None
    target_rec = exact[0]
    target_seq = int(target_rec.get("seq") or 0)
    prefix = [(int(a.get("seq") or 0), str(a.get("verb") or "")) for a in actions if int(a.get("seq") or 0) < target_seq]
    boundary = "PendingChoice" if str(target_rec.get("verb") or "") == "choice_result" else "BeforeAction"
    return {
        "targetSeq": target_seq,
        "boundaryKind": boundary,
        "prefix": prefix,
    }


def _derive_expected_combat_turn_start(attempt: dict[str, Any], turn: int) -> dict[str, Any]:
    """Independently derive expected combat boundary, prefixActions, and Advisor handoff for a turn-start launch."""
    actions = attempt.get("actions") or []
    if turn <= 1:
        target_rec = actions[0] if actions else None
        prefix: list[tuple[int, str]] = []
    else:
        prefix = [(int(a.get("seq") or 0), str(a.get("verb") or "")) for a in actions if int(a.get("round") or 0) < turn]
        target_rec = next((a for a in actions if int(a.get("round") or 0) == turn), None)

    target_seq = int(target_rec.get("seq") or 0) if target_rec else 0
    boundary = "PendingChoice" if (target_rec and str(target_rec.get("verb") or "") == "choice_result") else "TurnStart"
    if target_rec is not None:
        exp_sess = str(target_rec.get("session") or "")
        exp_ser = int(target_rec.get("serial") or 0)
    elif attempt.get("begin"):
        begin = attempt["begin"]
        exp_sess = str(begin.get("session") or "")
        exp_ser = int(begin.get("serial") or 0)
    else:
        exp_sess, exp_ser = "", 0
    shared_with_prefix = bool(
        exp_sess
        and exp_ser > 0
        and any(
            str(a.get("session") or "") == exp_sess and int(a.get("serial") or 0) == exp_ser
            for a in actions
            if int(a.get("round") or 0) < turn
        )
    )
    gap_anchor: tuple[str, int] | None = None
    if target_rec is not None and exp_ser == 0 and boundary != "PendingChoice":
        target_idx = next((i for i, a in enumerate(actions) if a is target_rec), -1)
        if target_idx >= 0:
            left, right = target_idx, target_idx + 1
            while left > 0 and int(actions[left - 1].get("serial") or 0) == 0:
                left -= 1
            while right < len(actions) and int(actions[right].get("serial") or 0) == 0:
                right += 1
            if not (left == 0 and right == len(actions)) and not any(
                a.get("verb") == "choice_result" or "queuedFromPick" in a
                for a in actions[left:right]
            ):
                neighbor = actions[left - 1] if left > 0 else actions[right]
                n_sess = str(neighbor.get("session") or "")
                n_ser = int(neighbor.get("serial") or 0)
                if n_sess and n_ser > 0:
                    gap_anchor = (n_sess, n_ser)
    return {
        "targetSeq": target_seq,
        "boundaryKind": boundary,
        "prefix": prefix,
        "advisorSession": exp_sess,
        "advisorSerial": exp_ser,
        "sharedWithPrefix": shared_with_prefix,
        "gapAnchor": gap_anchor,
    }


def _validate_spec_and_handoff(
    *,
    spec: dict[str, Any],
    expected_kind: str,
    expected_spec_kind: str,
    expected_floor: int,
    expected_session: str,
    expected_serial: int,
    expected_char: str,
    expected_prefix_pairs: list[tuple[int, int]] | None,
    expected_room_steps: list[dict[str, Any]] | None,
    expected_combat_info: dict[str, Any] | None,
    ckpt_dir: Path,
    prepared: Recording,
    tag: str,
) -> tuple[list[str], list[str], dict[str, Any] | None]:
    """Validate spec invariants, checkpoint identity, ordered room/combat prefix completeness, actual handoff fields, and Advisor prefix.

    Returns (invariant_errors, handoff_errors, extracted_prefix_or_none).
    """
    inv_errs: list[str] = []
    ho_errs: list[str] = []

    ckpt_str = str(spec.get("checkpointPath") or "")
    ckpt_p = Path(ckpt_str) if ckpt_str else None
    if ckpt_p is None or not ckpt_p.is_file():
        inv_errs.append(f"{tag}: checkpointPath missing ({ckpt_str!r})")
    else:
        try:
            ckpt_p.resolve().relative_to(ckpt_dir.resolve())
        except ValueError:
            inv_errs.append(f"{tag}: checkpointPath outside run ckpt_dir ({ckpt_p})")
        try:
            ckpt_act, ckpt_floor, ckpt_finished = practice_spec._save_meta(ckpt_p)
            if ckpt_floor != expected_floor:
                inv_errs.append(f"{tag}: checkpoint floor={ckpt_floor} != expected {expected_floor}")
            if ckpt_finished != bool(spec.get("postRoom")):
                inv_errs.append(f"{tag}: checkpoint finished={ckpt_finished} != spec.postRoom={bool(spec.get('postRoom'))}")
            spec_act = spec.get("act")
            if isinstance(spec_act, int) and ckpt_act >= 0 and ckpt_act != spec_act:
                inv_errs.append(f"{tag}: checkpoint act={ckpt_act} != spec.act={spec_act}")
        except Exception as exc:
            inv_errs.append(f"{tag}: checkpoint metadata unreadable ({type(exc).__name__}: {exc})")

    if str(spec.get("kind") or "") != expected_spec_kind:
        inv_errs.append(f"{tag}: spec.kind={spec.get('kind')!r} != {expected_spec_kind!r}")
    if int(spec.get("floor") or 0) != expected_floor:
        inv_errs.append(f"{tag}: spec.floor={spec.get('floor')!r} != {expected_floor}")

    steps = spec.get("roomPrefixSteps") or []
    if expected_kind == "MAP":
        if not spec.get("openMap"):
            inv_errs.append(f"{tag}: MAP spec missing openMap=True")

    # Exact room-prefix sequence & identity check (catches dropped, reordered, or extra inserted room steps).
    if expected_spec_kind == "room" and expected_room_steps is not None:
        inv_errs.extend(_validate_ordered_room_steps(steps, expected_room_steps, tag))

    # Combat per-action prefix completeness check (also fails if an unmappable frame was erroneously accepted).
    if expected_spec_kind == "combat":
        if expected_combat_info is None:
            inv_errs.append(
                f"{tag}: combat spec accepted unmappable frame {expected_session}:{expected_serial} (no exact committed action in final attempt)"
            )
        else:
            combat_obj = spec.get("combat") or {}
            if int(combat_obj.get("targetSeq") or 0) != expected_combat_info["targetSeq"]:
                inv_errs.append(
                    f"{tag}: combat.targetSeq={combat_obj.get('targetSeq')} != expected {expected_combat_info['targetSeq']}"
                )
            if str(combat_obj.get("boundaryKind") or "") != expected_combat_info["boundaryKind"]:
                inv_errs.append(
                    f"{tag}: combat.boundaryKind={combat_obj.get('boundaryKind')!r} != expected {expected_combat_info['boundaryKind']!r}"
                )
            got_prefix = [
                (int(a.get("seq") or 0), str(a.get("verb") or ""))
                for a in (combat_obj.get("prefixActions") or ())
                if isinstance(a, dict)
            ]
            if got_prefix != expected_combat_info["prefix"]:
                inv_errs.append(
                    f"{tag}: combat.prefixActions mismatch (got len={len(got_prefix)} vs expected len={len(expected_combat_info['prefix'])})"
                )

    exp = spec.get("expectedState") or {}
    if "deck" in exp and "deckCount" in exp and len(exp["deck"]) != exp["deckCount"]:
        inv_errs.append(f"{tag}: deck len {len(exp['deck'])} != deckCount {exp['deckCount']}")

    # Extract handoff coordinates strictly from the returned spec (never fall back to inputs).
    ho_sess, ho_ser = _resolve_spec_handoff(spec)
    ho_floor = int(spec.get("floor") or 0)
    if ho_sess != expected_session or ho_ser != expected_serial:
        ho_errs.append(
            f"{tag}: handoff mismatch (spec={ho_sess}:{ho_ser} vs expected={expected_session}:{expected_serial})"
        )
        return inv_errs, ho_errs, None

    # Extract Advisor prefix strictly using the spec's handoff fields.
    adv_res, adv_err = practice_advisor.extract_floor_prefix(ho_sess, ho_floor, ho_ser, prepared=prepared)
    if adv_res is None or adv_err:
        ho_errs.append(f"{tag}: advisor prefix failed ({adv_err or 'unknown'})")
        return inv_errs, ho_errs, None

    if int(adv_res.get("targetSerial") or 0) != ho_ser:
        ho_errs.append(f"{tag}: prefix targetSerial={adv_res.get('targetSerial')} != {ho_ser}")
    if str(adv_res.get("targetKind") or "") != expected_kind:
        ho_errs.append(f"{tag}: prefix targetKind={adv_res.get('targetKind')!r} != {expected_kind!r}")
    if int(adv_res.get("floor") or 0) != ho_floor:
        ho_errs.append(f"{tag}: prefix floor={adv_res.get('floor')} != {ho_floor}")
    if expected_char and str(adv_res.get("character") or "").upper() != expected_char:
        ho_errs.append(f"{tag}: prefix character={adv_res.get('character')!r} != {expected_char!r}")

    if expected_prefix_pairs is not None:
        got_pairs = [(int(x["serial"]), int(x["chosen"])) for x in (adv_res.get("prefix") or ())]
        if got_pairs != expected_prefix_pairs:
            ho_errs.append(
                f"{tag}: prefix sequence mismatch (got len={len(got_pairs)} {got_pairs[:3]} vs expected len={len(expected_prefix_pairs)} {expected_prefix_pairs[:3]})"
            )

    return inv_errs, ho_errs, adv_res


def verify_run(
    run_path: Path,
    backend,
    *,
    max_combat_per_floor: int = 3,
    frames_root: Path | None = None,
    archive_dir: Path | None = None,
) -> dict[str, Any]:
    eff_frames_root = frames_root if frames_root is not None else (review.ADVISOR / "frames")
    try:
        run = review.read_json(run_path)
    except Exception as exc:
        return {"status": "skip", "reason": f"READ_ERROR: {type(exc).__name__}", "run": run_path.name}

    unsupported = combat_actions.unsupported_run_reason(run)
    if unsupported:
        return {"status": "skip", "reason": f"UNSUPPORTED_MODE: {unsupported[:28]}", "run": run_path.name}

    ckpt_dir = archive_dir if archive_dir is not None else room_replay.archive_for(run)
    if ckpt_dir is None or not ckpt_dir.is_dir() or not list(ckpt_dir.glob("*.save")):
        return {"status": "skip", "reason": "NO_CHECKPOINTS", "run": run_path.name}

    try:
        prepared = Recording(run_path, run, eff_frames_root, backend)
        sessions = prepared.sessions
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        return {"status": "error", "reason": str(exc), "run": run_path.name}
    if not sessions:
        return {"status": "skip", "reason": "NO_ADVISOR_SESSIONS", "run": run_path.name}

    players = run.get("players") or [{}]
    char = review.char_key(players[0].get("character")).upper() or "UNKNOWN"
    schema = backend.schema
    vocab = backend.vocab()

    generated: Counter[str] = Counter()
    verified: Counter[str] = Counter()
    degraded: Counter[str] = Counter()
    invariant_failed: Counter[str] = Counter()
    handoff_failed: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    reject_reasons: Counter[tuple[str, str]] = Counter()
    reject_examples: dict[tuple[str, str], str] = {}
    invariant_errors: list[str] = []
    handoff_errors: list[str] = []
    unexpected_rejections: list[str] = []
    unexpected_errors: list[str] = []
    loss_stats: Counter[str] = Counter()

    by_floor = prepared.by_floor
    final_attempt_by_floor = {
        int(fl): combat_actions.final_attempt(attempts or [])
        for fl, attempts in by_floor.items()
    }
    run_reward_records = prepared.ledger.claims
    frame_by_sess_serial: dict[tuple[str, int], tuple[bool, Any]] = {}

    for folder in sessions:
        _, decisions, _ = prepared.advisor[folder.name]
        if not decisions:
            loss_stats["empty_session_folder"] += 1
            continue
        combat_seen_by_floor: Counter[int] = Counter()
        logged_prefix_by_ep_floor: dict[tuple[int, int], list[tuple[int, int]]] = {}
        room_events_by_ep_floor: dict[tuple[int, int], list[dict[str, Any]]] = {}

        for ser, _, auto, frame, actual, chosen in decisions:
            frame_by_sess_serial[(folder.name, int(ser))] = (bool(auto), frame)
            fl = int(frame.gvals[schema.G.TOTAL_FLOOR])
            ep = int(getattr(frame, "episode_id", 0))
            ch_int = int(chosen) if isinstance(chosen, int) else -1
            kind_name = schema.Kind(int(frame.kind)).name
            ev_info = _extract_frame_event(
                frame, ch_int, int(ser), kind_name, schema, vocab, auto=bool(auto), actual=bool(actual)
            )

            # Separate game room-event history (includes auto reward claims / single-action confirms)
            # from Advisor inference context history (strictly non-auto and logged).
            prior_events = list(room_events_by_ep_floor.get((ep, fl), ()))
            room_events_by_ep_floor.setdefault((ep, fl), []).append(ev_info)
            if auto:
                loss_stats["auto_skipped"] += 1
                continue
            if not actual:
                loss_stats["unlogged_skipped"] += 1
                continue

            prior_pairs = list(logged_prefix_by_ep_floor.get((ep, fl), ()))
            logged_prefix_by_ep_floor.setdefault((ep, fl), []).append((int(ser), ch_int))

            if kind_name not in _KIND_TO_CALL:
                loss_stats[f"unsupported_kind:{kind_name}"] += 1
                continue
            if fl <= 0:
                continue
            if kind_name == "COMBAT":
                combat_seen_by_floor[fl] += 1
                if max_combat_per_floor > 0 and combat_seen_by_floor[fl] > max_combat_per_floor:
                    loss_stats["combat_sampled_out"] += 1
                    continue

            spec_kind, post_room, rev_cat = _KIND_TO_CALL[kind_name]
            tag = f"{run_path.name} ({char}) fl={fl} {folder.name}:{ser}"
            try:
                spec = practice_spec.build_practice_spec(
                    run_path,
                    kind=spec_kind,
                    floor=fl,
                    post_room=post_room,
                    open_shop=(kind_name == "SHOP"),
                    review_source=f"{folder.name}:{ser}",
                    review_category=rev_cat,
                    prepared=prepared,
                    frames_root=eff_frames_root,
                )
            except Exception as exc:
                unexpected_errors.append(f"{tag}: build_practice_spec raised {type(exc).__name__}: {exc}")
                continue

            if not spec.get("ok"):
                rejected[kind_name] += 1
                err = str(spec.get("error") or "unknown")
                code = _normalize_err(err)
                rk = (kind_name, code)
                reject_reasons[rk] += 1
                reject_examples.setdefault(rk, f"{tag} -> {err}")
                if code.startswith("OTHER:"):
                    unexpected_rejections.append(f"{tag} ({kind_name}): {err}")
                continue

            generated[kind_name] += 1
            exp_room_steps = (
                _expected_room_steps_ordered(
                    prior_events,
                    is_post_room=bool(spec.get("postRoom")),
                    expected_kind=kind_name,
                    floor=fl,
                    target_session=folder.name,
                    target_serial=int(ser),
                    run_reward_records=run_reward_records,
                )
                if spec_kind == "room"
                else None
            )
            exp_combat_info = (
                _derive_expected_combat_per_action(final_attempt_by_floor.get(fl), folder.name, int(ser))
                if spec_kind == "combat"
                else None
            )
            try:
                inv_e, ho_e, _ = _validate_spec_and_handoff(
                    spec=spec,
                    expected_kind=kind_name,
                    expected_spec_kind=spec_kind,
                    expected_floor=fl,
                    expected_session=folder.name,
                    expected_serial=int(ser),
                    expected_char=char,
                    expected_prefix_pairs=prior_pairs,
                    expected_room_steps=exp_room_steps,
                    expected_combat_info=exp_combat_info,
                    ckpt_dir=ckpt_dir,
                    prepared=prepared,
                    tag=tag,
                )
            except Exception as exc:
                unexpected_errors.append(f"{tag}: validation raised {type(exc).__name__}: {exc}")
                continue

            if inv_e:
                invariant_failed[kind_name] += 1
                invariant_errors.extend(inv_e)
            if ho_e:
                handoff_failed[kind_name] += 1
                handoff_errors.extend(ho_e)
            if not inv_e and not ho_e:
                verified[kind_name] += 1

    # Also verify ordinary Turn-Start combat entry ("从第 T 回合初重打", without review_source/advisor_serial).
    for fl, att in sorted(final_attempt_by_floor.items()):
        if not att:
            continue
        rounds = sorted({1} | {int(a.get("round") or 1) for a in (att.get("actions") or ()) if int(a.get("round") or 0) >= 1})
        for turn in rounds:
            tag = f"{run_path.name} ({char}) fl={fl} turn={turn} [COMBAT_TURN]"
            try:
                spec = practice_spec.build_practice_spec(
                    run_path,
                    kind="combat",
                    floor=int(fl),
                    turn=turn,
                    prepared=prepared,
                    frames_root=eff_frames_root,
                )
            except Exception as exc:
                unexpected_errors.append(f"{tag}: build_practice_spec raised {type(exc).__name__}: {exc}")
                continue

            if not spec.get("ok"):
                rejected["COMBAT_TURN"] += 1
                err = str(spec.get("error") or "unknown")
                code = _normalize_err(err)
                rk = ("COMBAT_TURN", code)
                reject_reasons[rk] += 1
                reject_examples.setdefault(rk, f"{tag} -> {err}")
                if code.startswith("OTHER:"):
                    unexpected_rejections.append(f"{tag}: {err}")
                continue

            generated["COMBAT_TURN"] += 1
            inv_e: list[str] = []
            ho_e: list[str] = []
            is_degraded = False
            ckpt_str = str(spec.get("checkpointPath") or "")
            ckpt_p = Path(ckpt_str) if ckpt_str else None
            if ckpt_p is None or not ckpt_p.is_file():
                inv_e.append(f"{tag}: checkpointPath missing ({ckpt_str!r})")
            else:
                try:
                    _, ckpt_fl, ckpt_fin = practice_spec._save_meta(ckpt_p)
                    if ckpt_fl != int(fl) or ckpt_fin:
                        inv_e.append(f"{tag}: checkpoint meta mismatch (fl={ckpt_fl}, fin={ckpt_fin})")
                except Exception as exc:
                    inv_e.append(f"{tag}: checkpoint metadata unreadable ({exc})")

            exp_turn = _derive_expected_combat_turn_start(att, turn)
            combat_obj = spec.get("combat") or {}
            if int(combat_obj.get("targetTurn") or 0) != turn:
                inv_e.append(f"{tag}: targetTurn={combat_obj.get('targetTurn')} != {turn}")
            if int(combat_obj.get("targetSeq") or 0) != exp_turn["targetSeq"]:
                inv_e.append(f"{tag}: targetSeq={combat_obj.get('targetSeq')} != expected {exp_turn['targetSeq']}")
            if str(combat_obj.get("boundaryKind") or "") != exp_turn["boundaryKind"]:
                inv_e.append(
                    f"{tag}: boundaryKind={combat_obj.get('boundaryKind')!r} != expected {exp_turn['boundaryKind']!r}"
                )
            got_prefix = [
                (int(a.get("seq") or 0), str(a.get("verb") or ""))
                for a in (combat_obj.get("prefixActions") or ())
                if isinstance(a, dict)
            ]
            if got_prefix != exp_turn["prefix"]:
                inv_e.append(
                    f"{tag}: prefixActions mismatch (got len={len(got_prefix)} vs expected len={len(exp_turn['prefix'])})"
                )

            is_replay_burst = bool(combat_obj.get("replayBurst")) and bool(exp_turn["sharedWithPrefix"])

            def _turn_frame_round_error(sess_name: str, ser_num: int, *, allow_prev_round: bool = False) -> str | None:
                rec = frame_by_sess_serial.get((sess_name, ser_num))
                if rec is None:
                    return None
                is_auto, fr = rec
                if is_auto and not (allow_prev_round and getattr(fr, "n_actions", 0) == 1):
                    return f"{sess_name}:{ser_num} is an -auto frame"
                if int(fr.gvals[schema.G.TOTAL_FLOOR]) != fl:
                    return f"{sess_name}:{ser_num} belongs to another floor"
                if hasattr(schema.G, "IN_COMBAT") and not int(fr.gvals[schema.G.IN_COMBAT]):
                    return f"{sess_name}:{ser_num} has IN_COMBAT=0"
                if not allow_prev_round and hasattr(schema.G, "COMBAT_ROUND"):
                    fr_round = int(fr.gvals[schema.G.COMBAT_ROUND])
                    if fr_round != turn:
                        return f"{sess_name}:{ser_num} COMBAT_ROUND={fr_round} != expected turn {turn}"
                return None

            ho_sess, ho_ser = _resolve_spec_handoff(spec)
            exp_sess = exp_turn["advisorSession"]
            exp_ser = exp_turn["advisorSerial"]
            if exp_sess and exp_ser > 0:
                if ho_ser <= 0:
                    # Spec degraded Advisor handoff: verify the raw source serial was genuinely invalid
                    # (e.g. stale prior-floor MAP, unshared previous-turn end_turn frame, or -auto.bin).
                    raw_round_err = _turn_frame_round_error(
                        exp_sess, exp_ser, allow_prev_round=bool(exp_turn["sharedWithPrefix"])
                    )
                    if raw_round_err is not None:
                        is_degraded = True
                        loss_stats["turn_start_invalid_serial_degraded"] += 1
                    else:
                        raw_res, raw_err = practice_advisor.extract_floor_prefix(exp_sess, int(fl), exp_ser, prepared=prepared, burst=is_replay_burst)
                        raw_tk = str(raw_res.get("targetKind") or "") if (raw_res is not None and not raw_err) else ""
                        raw_valid = (
                            raw_res is not None
                            and not raw_err
                            and (
                                (raw_tk in _PENDING_CHOICE_KINDS)
                                if exp_turn["boundaryKind"] == "PendingChoice"
                                else (raw_tk == "COMBAT")
                            )
                        )
                        if raw_valid:
                            ho_e.append(
                                f"{tag}: turn-start handoff mismatch (spec={ho_sess}:{ho_ser} dropped valid source {exp_sess}:{exp_ser})"
                            )
                        else:
                            is_degraded = True
                            loss_stats["turn_start_invalid_serial_degraded"] += 1
                elif ho_sess != exp_sess or (
                    ho_ser != exp_ser
                    and not (exp_turn["boundaryKind"] == "PendingChoice" and 0 < ho_ser <= exp_ser)
                ):
                    ho_e.append(
                        f"{tag}: turn-start handoff mismatch (spec={ho_sess}:{ho_ser} vs expected={exp_sess}:{exp_ser})"
                    )
                else:
                    round_err = _turn_frame_round_error(ho_sess, ho_ser, allow_prev_round=is_replay_burst)
                    if round_err is not None:
                        ho_e.append(f"{tag}: turn-start advisor frame mismatch ({round_err})")
                    else:
                        adv_res, adv_err = practice_advisor.extract_floor_prefix(ho_sess, int(fl), ho_ser, prepared=prepared, burst=is_replay_burst)
                        if adv_res is None or adv_err:
                            ho_e.append(f"{tag}: turn-start advisor prefix failed ({adv_err or 'unknown'})")
                        else:
                            tk = str(adv_res.get("targetKind") or "")
                            if exp_turn["boundaryKind"] == "PendingChoice":
                                if tk not in _PENDING_CHOICE_KINDS:
                                    ho_e.append(
                                        f"{tag}: PendingChoice turn-start advisor serial {ho_sess}:{ho_ser} is {tk!r}, not in {sorted(_PENDING_CHOICE_KINDS)}"
                                    )
                            elif tk != "COMBAT":
                                ho_e.append(
                                    f"{tag}: turn-start advisor serial {ho_sess}:{ho_ser} is {tk!r}, not COMBAT"
                                )
            else:
                exp_gap = exp_turn.get("gapAnchor")
                replay_burst = bool(combat_obj.get("replayBurst"))
                anc_sess = str(combat_obj.get("replayAnchorSession") or "")
                try:
                    anc_ser = int(combat_obj.get("replayAnchorSerial") or 0)
                except (TypeError, ValueError):
                    anc_ser = 0
                if exp_gap is not None:
                    if anc_ser > 0:
                        if not replay_burst:
                            ho_e.append(f"{tag}: gap_anchor set ({anc_sess}:{anc_ser}) but replayBurst is false")
                        if (anc_sess, anc_ser) != exp_gap:
                            ho_e.append(
                                f"{tag}: gap_anchor mismatch (spec={anc_sess}:{anc_ser} vs expected={exp_gap[0]}:{exp_gap[1]})"
                            )
                        else:
                            anc_rec = frame_by_sess_serial.get((anc_sess, anc_ser))
                            if anc_rec is not None and hasattr(schema.G, "IN_COMBAT") and not int(anc_rec[1].gvals[schema.G.IN_COMBAT]):
                                ho_e.append(f"{tag}: gap_anchor frame mismatch ({anc_sess}:{anc_ser} has IN_COMBAT=0)")
                            else:
                                adv_res, adv_err = practice_advisor.extract_floor_prefix(anc_sess, int(fl), anc_ser, prepared=prepared, burst=True)
                                if adv_res is None or adv_err:
                                    ho_e.append(f"{tag}: gap_anchor advisor prefix failed ({adv_err or 'unknown'})")
                    elif ho_ser > 0:
                        ho_e.append(
                            f"{tag}: unexpected turn-start handoff {ho_sess}:{ho_ser} when source action has no Advisor serial"
                        )
                    else:
                        anc_rec = frame_by_sess_serial.get(exp_gap)
                        anc_in_combat = anc_rec is not None and (
                            not hasattr(schema.G, "IN_COMBAT") or int(anc_rec[1].gvals[schema.G.IN_COMBAT]) != 0
                        )
                        if anc_in_combat:
                            anc_res, anc_err = practice_advisor.extract_floor_prefix(exp_gap[0], int(fl), exp_gap[1], prepared=prepared, burst=True)
                            if anc_res is not None and not anc_err:
                                ho_e.append(f"{tag}: missing gap_anchor (expected {exp_gap[0]}:{exp_gap[1]})")
                            else:
                                is_degraded = True
                                loss_stats["turn_start_no_advisor"] += 1
                        else:
                            is_degraded = True
                            loss_stats["turn_start_no_advisor"] += 1
                elif ho_ser > 0 or anc_ser > 0:
                    ho_e.append(
                        f"{tag}: unexpected turn-start handoff {ho_sess}:{ho_ser} when source action has no Advisor serial"
                    )
                else:
                    is_degraded = True
                    loss_stats["turn_start_no_advisor"] += 1

            if inv_e:
                invariant_failed["COMBAT_TURN"] += 1
                invariant_errors.extend(inv_e)
            if ho_e:
                handoff_failed["COMBAT_TURN"] += 1
                handoff_errors.extend(ho_e)
            if not inv_e and not ho_e:
                if is_degraded:
                    degraded["COMBAT_TURN"] += 1
                else:
                    verified["COMBAT_TURN"] += 1

    total_nodes = sum(generated.values()) + sum(rejected.values()) + len(unexpected_errors)
    if total_nodes == 0:
        return {"status": "empty", "reason": "ZERO_CANDIDATE_NODES", "run": run_path.name, "char": char, "loss": dict(loss_stats)}

    return {
        "status": "ok",
        "run": run_path.name,
        "char": char,
        "generated": dict(generated),
        "verified": dict(verified),
        "degraded": dict(degraded),
        "invariant_failed": dict(invariant_failed),
        "handoff_failed": dict(handoff_failed),
        "rejected": dict(rejected),
        "reject_reasons": {f"{k}|{r}": c for (k, r), c in reject_reasons.items()},
        "reject_examples": {f"{k}|{r}": ex for (k, r), ex in reject_examples.items()},
        "invariant_errors": invariant_errors,
        "handoff_errors": handoff_errors,
        "unexpected_rejections": unexpected_rejections,
        "unexpected_errors": unexpected_errors,
        "loss": dict(loss_stats),
    }
