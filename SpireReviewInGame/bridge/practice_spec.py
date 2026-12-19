"""Build structured PracticeLaunchSpec JSON for in-game practice branch launches."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import combat_actions
import review
import room_replay


SPEC_SCHEMA = 1

_REWARD_TYPE_MAP = {
    "gold": "GoldReward",
    "potion": "PotionReward",
    "relic": "RelicReward",
    "card": "CardReward",
    "special_card": "SpecialCardReward",
}


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_source(source: str) -> tuple[str, int]:
    """Parse '<session>:<serial>[/...]' into (session, serial), or ('', 0)."""
    if not source:
        return "", 0
    head = source.split("/", 1)[0]
    session, sep, tail = head.rpartition(":")
    if not sep or not session or not tail.isdecimal():
        return "", 0
    return session, int(tail)


def _save_meta(save_path: Path) -> tuple[int, int, bool]:
    """Return (act_index, floor, is_finished_room) for a checkpoint .save file."""
    data = json.loads(save_path.read_text(encoding="utf-8-sig"))
    act = int(data.get("current_act_index", -1))
    history = data.get("map_point_history") or []
    visited = sum(len(a) for a in history if isinstance(a, list))
    is_finished = data.get("pre_finished_room") is not None
    floor = visited if is_finished else visited + 1
    return act, floor, is_finished


def _load_recording_backend():
    advisor_mod = review.search_game()
    if advisor_mod is None or not (advisor_mod / "vocab" / "vocab.json").is_file():
        return None
    return review.RecordingBackend(advisor_mod)


def _find_frame_file(frames_root: Path, session: str, serial: int) -> Path | None:
    """Locate the actual recorded .bin file for (session, serial) via review.frame_files (e.g. 06103-Combat.bin)."""
    if not session or serial <= 0:
        return None
    folder = frames_root / session
    if not folder.is_dir():
        return None
    for path, ser, _, _ in review.frame_files(folder):
        if ser == serial:
            return path
    return None


def find_room_checkpoints(archive_dir: Path | None, floor: int, *, want_finished: bool, act: int = -1) -> list[Path]:
    """Find candidate room-entry or finished-room .save files for (act, floor), newest first."""
    if not archive_dir or not archive_dir.is_dir():
        return []
    pattern = "*-finished-room-*.save" if want_finished else "*-room-entry-*.save"
    candidates: list[Path] = []
    for path in sorted(archive_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            s_act, s_floor, is_fin = _save_meta(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if is_fin != want_finished:
            continue
        if s_floor == floor and (act < 0 or s_act == act):
            candidates.append(path)
    return candidates


def _run_character(run: dict) -> str:
    players = run.get("players")
    if isinstance(players, list) and players and isinstance(players[0], dict):
        cid = str(players[0].get("character") or players[0].get("character_id") or "").strip()
        if cid:
            return cid.rsplit(".", 1)[-1].upper()
    return ""


def _extract_event_choice_keys(run: dict, floor: int) -> list[str]:
    history = run.get("map_point_history") or []
    cur = 0
    for act_entries in history:
        if not isinstance(act_entries, list):
            continue
        for entry in act_entries:
            cur += 1
            if cur != floor or not isinstance(entry, dict):
                continue
            stats = entry.get("player_stats") or []
            if not stats or not isinstance(stats[0], dict):
                return []
            choices = stats[0].get("event_choices") or []
            keys: list[str] = []
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                title = ch.get("title")
                if isinstance(title, dict) and title.get("key"):
                    keys.append(str(title["key"]))
                elif isinstance(title, str) and title:
                    keys.append(title)
            return keys
    return []


def _kind_name(schema, raw_kind: int) -> str:
    try:
        return schema.Kind(int(raw_kind)).name
    except (ValueError, TypeError):
        return str(raw_kind)


def _extract_disabled_melted(
    save_path: Path,
    *,
    floor: int,
    require_combat: bool,
    frames_root: Path,
    candidate_refs: list[tuple[str, int]],
    backend=None,
) -> tuple[list[dict], str]:
    """Identify melted wax relics that are Disabled in live recorded frames.

    Validates that the candidate .bin frame actually belongs to the requested floor (and
    combat boundary when require_combat=True) so prior-floor map frames like 06102-Map.bin
    are never mistaken for current-floor combat frames.
    """
    save_data = json.loads(save_path.read_text(encoding="utf-8-sig"))
    players = save_data.get("players") or []
    if not players or not isinstance(players[0], dict):
        return [], ""
    relics = players[0].get("relics") or []
    melted_slots: list[dict] = []
    for pos, r in enumerate(relics):
        if not isinstance(r, dict):
            continue
        props = r.get("props") or {}
        bools = props.get("bools") or []
        is_wax = any(isinstance(b, dict) and b.get("name") == "IsWax" and b.get("value") is True for b in bools)
        is_melted = any(isinstance(b, dict) and b.get("name") == "IsMelted" and b.get("value") is True for b in bools)
        if is_wax and is_melted:
            rid = str(r.get("id") or "")
            if rid.startswith("RELIC."):
                rid = rid[len("RELIC."):]
            melted_slots.append({"pos": pos, "id": rid})
    if not melted_slots:
        return [], ""

    be = backend or _load_recording_backend()
    if be is None:
        return [], "本层存档包含熔化蜡制遗物，但无法加载 SpireAdvisor 词表以解析实录帧状态。"
    schema = be.schema

    verified_frame = None
    seen_files: set[Path] = set()
    for session, serial in candidate_refs:
        frame_file = _find_frame_file(frames_root, session, serial)
        if frame_file is None or frame_file in seen_files:
            continue
        seen_files.add(frame_file)
        f = be.decode(frame_file.read_bytes())
        if int(f.gvals[schema.G.TOTAL_FLOOR]) != floor:
            continue
        if require_combat and not int(f.gvals[schema.G.IN_COMBAT]):
            continue
        verified_frame = f
        break

    if verified_frame is None:
        return [], f"第 {floor} 层存档包含熔化蜡制遗物，但缺少属于本层的实录帧以核实其失效状态，已拒绝启动以避免状态偏差。"

    rt = verified_frame.table(int(schema.Table.RELICS))
    disabled: list[dict] = []
    melted_by_pos = {m["pos"]: m["id"] for m in melted_slots}
    for row in rt:
        if int(row[int(schema.RelicCol.ZONE)]) != int(schema.ItemZone.OWNED):
            continue
        pos = int(row[int(schema.RelicCol.POS)])
        if pos in melted_by_pos and int(row[int(schema.RelicCol.STATUS)]) == 4:
            disabled.append({"pos": pos, "id": melted_by_pos[pos]})
    return disabled, ""


def _strip_prefix(raw: str, prefix: str) -> str:
    return raw[len(prefix):] if raw.startswith(prefix) else raw


def _extract_save_summary(save_path: Path) -> dict:
    """Extract deterministic out-of-combat baseline summary from a .save file."""
    data = json.loads(save_path.read_text(encoding="utf-8-sig"))
    players = data.get("players") or []
    if not players or not isinstance(players[0], dict):
        return {}
    p0 = players[0]
    potions: list[str] = []
    for pot in p0.get("potions") or []:
        if isinstance(pot, dict) and pot.get("id"):
            potions.append(_strip_prefix(str(pot["id"]), "POTION."))
    return {
        "hp": int(p0.get("current_hp", -1)),
        "maxHp": int(p0.get("max_hp", -1)),
        "gold": int(p0.get("gold", -1)),
        "deckCount": len(p0.get("deck") or []),
        "relicCount": len(p0.get("relics") or []),
        "potions": potions,
    }


def _extract_frame_room_summary(frame_file: Path | None, backend=None) -> dict:
    """Extract authoritative post-entry / post-prefix out-of-combat summary from a recorded .bin frame."""
    if frame_file is None or not frame_file.is_file():
        return {}
    be = backend or _load_recording_backend()
    if be is None:
        return {}
    f = be.decode(frame_file.read_bytes())
    schema = be.schema
    vocab = be.vocab()
    if int(f.gvals[schema.G.IN_COMBAT]):
        return {}
    seats = f.table(int(schema.Table.SEATS))
    if len(seats) == 0:
        return {}
    s0 = seats[0]
    potions: list[str] = []
    for row in f.table(int(schema.Table.POTIONS)):
        if int(row[int(schema.PotionCol.ZONE)]) != int(schema.ItemZone.OWNED):
            continue
        pid = vocab.name("potion", int(row[int(schema.PotionCol.POTION_ID)])) or ""
        if pid:
            potions.append(pid)
    relic_count = sum(
        1 for row in f.table(int(schema.Table.RELICS))
        if int(row[int(schema.RelicCol.ZONE)]) == int(schema.ItemZone.OWNED)
    )
    return {
        "hp": int(s0[int(schema.SeatCol.HP)]),
        "maxHp": int(s0[int(schema.SeatCol.MAX_HP)]),
        "gold": int(s0[int(schema.SeatCol.GOLD)]),
        "deckCount": int(s0[int(schema.SeatCol.DECK_COUNT)]),
        "relicCount": relic_count,
        "potions": potions,
    }


def _extract_frame_combat_summary(frame_file: Path | None, backend=None) -> dict:
    """Extract authoritative hand/enemies/potions/relics/piles summary from a recorded Advisor .bin frame."""
    if frame_file is None or not frame_file.is_file():
        return {}
    be = backend or _load_recording_backend()
    if be is None:
        return {}
    f = be.decode(frame_file.read_bytes())
    schema = be.schema
    vocab = be.vocab()
    if not int(f.gvals[schema.G.IN_COMBAT]):
        return {}

    hand: list[dict] = []
    for row in f.table(int(schema.Table.CARDS)):
        zone = int(row[int(schema.CardCol.ZONE)])
        if zone == int(schema.Zone.HAND):
            cid = vocab.name("card", int(row[int(schema.CardCol.CARD_ID)])) or ""
            upg = int(row[int(schema.CardCol.UPGRADE_LEVEL)]) if hasattr(schema.CardCol, "UPGRADE_LEVEL") else 0
            hand.append({"cardId": cid, "upgrade": upg})

    enemies: list[dict] = []
    if hasattr(schema.Table, "CREATURES"):
        for row in f.table(int(schema.Table.CREATURES)):
            if int(row[int(schema.CreatureCol.KIND)]) != int(schema.CreatureKind.ENEMY):
                continue
            if not int(row[int(schema.CreatureCol.ALIVE)]):
                continue
            hp = int(row[int(schema.CreatureCol.HP)])
            if hp <= 0:
                continue
            mid = vocab.name("monster", int(row[int(schema.CreatureCol.MODEL_ID)])) or ""
            enemies.append({
                "model": mid,
                "hp": hp,
                "maxHp": int(row[int(schema.CreatureCol.MAX_HP)]),
                "block": int(row[int(schema.CreatureCol.BLOCK)]),
            })

    potions: list[str] = []
    for row in f.table(int(schema.Table.POTIONS)):
        if int(row[int(schema.PotionCol.ZONE)]) != int(schema.ItemZone.OWNED):
            continue
        pid = vocab.name("potion", int(row[int(schema.PotionCol.POTION_ID)])) or ""
        if pid:
            potions.append(pid)

    relic_count = sum(
        1 for row in f.table(int(schema.Table.RELICS))
        if int(row[int(schema.RelicCol.ZONE)]) == int(schema.ItemZone.OWNED)
    )

    seats = f.table(int(schema.Table.SEATS))
    max_hp = int(seats[0, int(schema.SeatCol.MAX_HP)]) if len(seats) > 0 else -1
    hp_seat = int(seats[0, int(schema.SeatCol.HP)]) if len(seats) > 0 else -1
    draw_cnt = int(seats[0, int(schema.SeatCol.DRAW_COUNT)]) if len(seats) > 0 else -1
    discard_cnt = int(seats[0, int(schema.SeatCol.DISCARD_COUNT)]) if len(seats) > 0 else -1
    exhaust_cnt = int(seats[0, int(schema.SeatCol.EXHAUST_COUNT)]) if len(seats) > 0 else -1

    return {
        "maxHp": max_hp,
        "frameHp": hp_seat,
        "hand": hand,
        "enemies": enemies,
        "potions": potions,
        "relicCount": relic_count,
        "drawCount": draw_cnt,
        "discardCount": discard_cnt,
        "exhaustCount": exhaust_cnt,
    }


def _extract_reward_prefix_steps(
    reward_log_path: Path | None,
    run: dict,
    floor: int,
    target_session: str,
    target_serial: int,
    review_category: str,
) -> tuple[list[dict], str]:
    """Build ordered RewardClaim steps prior to target_serial on the same floor."""
    steps: list[dict] = []
    if reward_log_path is not None and reward_log_path.is_file() and target_serial > 0:
        seed = str(run.get("seed") or "")
        start = run.get("start_time")
        matched: list[dict] = []
        with reward_log_path.open("r", encoding="utf-8-sig") as stream:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("type") == "frame":
                    continue
                rec_seed = rec.get("seed") if "seed" in rec else rec.get("Seed")
                if seed and rec_seed != seed:
                    continue
                rec_start = rec.get("start") if "start" in rec else rec.get("Started")
                if start is not None and rec_start not in (None, 0, start):
                    continue
                rec_floor = rec.get("floor") if "floor" in rec else rec.get("Floor")
                if int(rec_floor if rec_floor is not None else -1) != floor:
                    continue
                rec_session = rec.get("session") if "session" in rec else rec.get("Session")
                if target_session and rec_session and rec_session != target_session:
                    continue
                open_frame = int(
                    rec.get("open_frame") or rec.get("openFrame") or rec.get("OpenFrame") or 0
                )
                card_frame = int(
                    rec.get("card_frame") or rec.get("cardFrame") or rec.get("CardFrame") or 0
                )
                done_frame = max(open_frame, card_frame)
                if open_frame <= 0 or done_frame >= target_serial:
                    continue
                matched.append(rec)
        matched.sort(
            key=lambda r: (
                int(r.get("seq") or r.get("sequence") or r.get("Sequence") or 0),
                int(r.get("time") or r.get("Time") or 0),
            )
        )
        for rec in matched:
            raw_type = str(rec.get("type") or rec.get("Type") or "")
            if not raw_type:
                continue
            rtype = _REWARD_TYPE_MAP.get(raw_type.lower(), raw_type)
            rerolled = bool(rec.get("rerolled") or rec.get("Rerolled") or False)
            raw_cards = rec.get("cards") or rec.get("Cards") or []
            cards_out: list[dict] = []
            if isinstance(raw_cards, list):
                for c in raw_cards:
                    if isinstance(c, dict):
                        cards_out.append({
                            "id": str(c.get("id") or c.get("Id") or ""),
                            "upgrade": int(
                                c.get("upgrade")
                                if "upgrade" in c
                                else (c.get("upgradeLevel") or c.get("UpgradeLevel") or 0)
                            ),
                        })
            if rerolled:
                return [], f"第 {floor} 层前序卡牌奖励包含重随操作，当前版本暂不支持自动快进重随后的奖励。"
            if len(cards_out) > 1:
                return [], f"第 {floor} 层前序卡牌奖励包含多选（{len(cards_out)} 张），当前版本暂不支持自动快进多选卡牌奖励。"
            sub_label = cards_out[0]["id"] if cards_out else ""
            sub_upg = cards_out[0]["upgrade"] if cards_out else 0
            steps.append({
                "kind": "RewardClaim",
                "label": rtype,
                "index": -1,
                "rewardId": str(rec.get("id") or rec.get("Id") or ""),
                "amount": int(rec.get("amount") or rec.get("Amount") or 0),
                "rerolled": rerolled,
                "cards": cards_out,
                "subLabel": sub_label,
                "subUpgrade": sub_upg,
                "alternative": str(rec.get("alternative") or rec.get("Alternative") or ""),
                "skip": bool(rec.get("skipped") or rec.get("Skipped") or False),
            })

    if review_category in ("card", "card_reward"):
        steps.append({
            "kind": "OpenCardReward",
            "label": "CardReward",
            "index": -1,
            "rewardId": "",
            "amount": 0,
            "rerolled": False,
            "cards": [],
            "subLabel": "",
            "subUpgrade": 0,
            "alternative": "",
            "skip": False,
        })
    return steps, ""


def _extract_shop_and_event_prefix_steps(
    run_path: Path,
    run: dict,
    floor: int,
    target_session: str,
    target_serial: int,
    review_category: str,
    *,
    frames_root: Path,
    backend=None,
) -> tuple[list[dict], str]:
    """Extract mid-room Shop or Event prefix steps prior to (target_session, target_serial).

    Returns (steps, error_message). Explicitly refuses unsupported mid-room targets (such as
    out-of-combat CARD_SELECT / REST mid-choice) instead of silently returning an empty prefix.
    """
    if not target_session or target_serial <= 0:
        return [], ""
    folder = frames_root / target_session
    if not folder.is_dir():
        return [], f"找不到目标录制会话目录（{target_session}），无法定位第 {floor} 层中途节点。"

    entries = review.frame_files(folder)
    if not entries:
        return [], f"目标录制会话（{target_session}）缺少实录帧，无法定位第 {floor} 层中途节点。"
    be = backend or _load_recording_backend()
    if be is None:
        return [], "无法加载 SpireAdvisor 词表，无法解析房间中途前序动作。"
    vocab = be.vocab()
    schema = be.schema
    logs = review.picked_actions(review.ADVISOR, [folder])

    floor_trace: list[tuple[int, object, int]] = []
    target_frame = None
    for ser, _, _, frame, _, action in review.recorded_decisions(folder, entries, be, logs, vocab=vocab):
        if int(frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
            continue
        if ser < target_serial:
            floor_trace.append((ser, frame, action))
        elif ser == target_serial:
            target_frame = frame
            break

    if target_frame is None:
        return [], f"未在第 {floor} 层找到目标实录帧（{target_session}:{target_serial}），无法定位该中途节点。"

    # Explicitly reject unsupported mid-room sub-screens instead of silently falling back to room entry.
    if target_frame is not None and target_frame.kind in (
        schema.Kind.CARD_SELECT,
        schema.Kind.BUNDLE,
        schema.Kind.CRYSTAL,
        schema.Kind.CONFIRM,
    ):
        return [], "当前版本暂不支持直接快进到局外选牌或子确认界面，请选择该层起点节点重打。"

    if not floor_trace:
        return [], ""

    from shop_branches import ITEM_COLUMNS, removal_purchase, shop_source

    steps: list[dict] = []
    event_keys = _extract_event_choice_keys(run, floor)
    event_idx = 0

    i = 0
    while i < len(floor_trace):
        _, frame, action = floor_trace[i]
        if action < 0 or action >= frame.n_actions:
            i += 1
            continue
        act_row = frame.table(schema.Table.ACTIONS)[action]
        verb = int(act_row[schema.ActionCol.VERB])
        src_row = int(act_row[schema.ActionCol.SRC_ROW])

        if frame.kind == schema.Kind.SHOP:
            if verb == int(schema.Verb.DISCARD_POTION):
                potions = frame.table(schema.Table.POTIONS)
                slot = int(potions[src_row][schema.PotionCol.SLOT]) if 0 <= src_row < len(potions) else src_row
                steps.append({"kind": "DiscardPotion", "label": "", "index": slot})
            elif verb == int(schema.Verb.CHOOSE_OPTION):
                if removal_purchase(frame, action, vocab):
                    rem_card, rem_upg = "", 0
                    if i + 1 < len(floor_trace) and floor_trace[i + 1][1].kind == schema.Kind.CARD_SELECT:
                        _, cs_frame, cs_act = floor_trace[i + 1]
                        rem_card, rem_upg = _resolve_selected_card(cs_frame, cs_act, schema, vocab)
                        i += 1
                    steps.append({
                        "kind": "ShopRemoval",
                        "label": "MerchantCardRemovalEntry",
                        "index": src_row,
                        "subLabel": rem_card,
                        "subUpgrade": rem_upg,
                    })
                else:
                    src = shop_source(frame, action)
                    if src is not None:
                        _, option = src
                        ref_table = int(option[schema.OptionCol.REF_TABLE])
                        ref_row = int(option[schema.OptionCol.REF_ROW])
                        if ref_table in ITEM_COLUMNS:
                            _, _, _, id_col, category = ITEM_COLUMNS[ref_table]
                            tbl = frame.table(ref_table)
                            if 0 <= ref_row < len(tbl):
                                item_name = vocab.name(category, int(tbl[ref_row][id_col])) or ""
                                if item_name:
                                    steps.append({"kind": "ShopBuy", "label": item_name, "index": ref_row})
        elif frame.kind == schema.Kind.EVENT and verb == int(schema.Verb.CHOOSE_OPTION):
            key = event_keys[event_idx] if event_idx < len(event_keys) else ""
            event_idx += 1
            steps.append({"kind": "EventChoose", "label": key, "index": src_row})
        elif frame.kind in (schema.Kind.REST, schema.Kind.TREASURE) and verb in (
            int(schema.Verb.CHOOSE_OPTION),
            int(schema.Verb.OPEN_CHEST),
        ):
            return [], f"第 {floor} 层存在尚未支持快进的局外前序操作（{_kind_name(schema, frame.kind)}），请从该层起点节点重打。"
        i += 1
    return steps, ""


def _resolve_selected_card(frame, action: int, schema, vocab) -> tuple[str, int]:
    if action < 0 or action >= frame.n_actions:
        return "", 0
    act_row = frame.table(schema.Table.ACTIONS)[action]
    src_row = int(act_row[schema.ActionCol.SRC_ROW])
    cards = frame.table(schema.Table.CARDS)
    if 0 <= src_row < len(cards):
        row = cards[src_row]
        cid = vocab.name("card", int(row[schema.CardCol.CARD_ID])) or ""
        upg = int(row[schema.CardCol.UPGRADE_LEVEL]) if hasattr(schema.CardCol, "UPGRADE_LEVEL") else 0
        return cid, upg
    return "", 0


def _resolve_combat_seq_from_advisor(
    actions: list[dict],
    advisor_session: str,
    advisor_serial: int,
) -> tuple[list[dict], int, str, dict]:
    """Strictly map an Advisor (session, serial) frame to a unique committed action boundary.

    No fuzzy serial >= fallback: if no committed action carries the exact (session, serial),
    explicitly fail and instruct the player to use turn-start launch instead.
    """
    exact = [
        a for a in actions
        if str(a.get("session") or "") == advisor_session and int(a.get("serial") or 0) == advisor_serial
    ]
    if exact:
        target_rec = exact[0]
        target_seq = int(target_rec.get("seq") or 0)
        prefix = [a for a in actions if int(a.get("seq") or 0) < target_seq]
        boundary = "PendingChoice" if target_rec.get("verb") == "choice_result" else "BeforeAction"
        return prefix, target_seq, boundary, target_rec

    raise ValueError(
        f"该战斗画面（{advisor_session}:{advisor_serial}）无法精确映射到已提交动作边界，请改用「从本回合初重打」。"
    )


def _slice_combat_actions(
    actions: list[dict],
    *,
    target_turn: int,
    target_step: int,
    target_seq: int,
    advisor_session: str = "",
    advisor_serial: int = 0,
) -> tuple[list[dict], int, str, dict | None]:
    """Slice committed combat actions up to the requested boundary."""
    if target_seq > 0:
        prefix: list[dict] = []
        target_rec: dict | None = None
        for act in actions:
            seq = int(act.get("seq") or 0)
            if seq < target_seq:
                prefix.append(act)
            elif seq == target_seq:
                target_rec = act
                break
        if target_rec is None:
            raise ValueError(f"未在战斗动作日志中找到目标序号 seq={target_seq}。")
        verb = str(target_rec.get("verb") or "")
        boundary = "PendingChoice" if verb == "choice_result" else "BeforeAction"
        return prefix, target_seq, boundary, target_rec

    if advisor_session and advisor_serial > 0:
        return _resolve_combat_seq_from_advisor(actions, advisor_session, advisor_serial)

    if target_turn <= 1 and target_step <= 0:
        first_rec = actions[0] if actions else None
        first_seq = int(first_rec.get("seq") or 0) if first_rec else 0
        boundary = "PendingChoice" if (first_rec and first_rec.get("verb") == "choice_result") else "TurnStart"
        return [], first_seq, boundary, first_rec

    prefix = []
    step_in_turn = 0
    for act in actions:
        rnd = int(act.get("round") or 0)
        verb = str(act.get("verb") or "")
        seq = int(act.get("seq") or 0)
        if rnd < target_turn:
            prefix.append(act)
            continue
        if rnd == target_turn:
            if target_step <= 0:
                boundary = "PendingChoice" if verb == "choice_result" else "TurnStart"
                return prefix, seq, boundary, act
            if verb != "choice_result":
                if step_in_turn == target_step:
                    return prefix, seq, "BeforeAction", act
                step_in_turn += 1
            prefix.append(act)
            continue
        break

    if target_step <= 0:
        return prefix, 0, "TurnStart", None
    raise ValueError(f"第 {target_turn} 回合不存在第 {target_step + 1} 步已提交动作。")


def build_practice_spec(
    run_path: Path,
    *,
    kind: str,
    floor: int,
    post_room: bool = False,
    open_shop: bool = False,
    turn: int = 1,
    step: int = 0,
    target_seq: int = 0,
    advisor_session: str = "",
    advisor_serial: int = 0,
    review_source: str = "",
    review_category: str = "",
    label: str = "",
    actions_path: Path | None = None,
    reward_log_path: Path | None = None,
    archive_dir: Path | None = None,
    frames_root: Path | None = None,
) -> dict:
    """Build a PracticeLaunchSpec dictionary. Never guesses missing data; returns ok=False with Chinese error."""
    if not run_path.is_file():
        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"找不到对局历史文件：{run_path}"}
    try:
        run = review.read_json(run_path)
    except Exception as ex:
        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"读取对局历史文件失败：{ex}"}

    unsupported = combat_actions.unsupported_run_reason(run)
    if unsupported:
        return {"schema": SPEC_SCHEMA, "ok": False, "error": unsupported}
    if floor <= 0:
        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"非法楼层：{floor}"}

    ckpt_dir = archive_dir if archive_dir is not None else room_replay.archive_for(run)
    if ckpt_dir is None or not ckpt_dir.is_dir():
        return {"schema": SPEC_SCHEMA, "ok": False, "error": "本局缺少房间存档（checkpoints），当前版本无法回档重打。"}

    eff_frames_root = frames_root if frames_root is not None else (review.ADVISOR / "frames")
    run_hash = _file_sha256(run_path)[:16]
    src_session, src_serial = _parse_source(review_source)
    eff_session = advisor_session or src_session
    eff_serial = advisor_serial if advisor_serial > 0 else src_serial

    if kind == "room":
        candidates = find_room_checkpoints(ckpt_dir, floor, want_finished=post_room)
        if not candidates:
            stage = "房间完成后（战后奖励/地图）" if post_room else "进房起点"
            return {
                "schema": SPEC_SCHEMA,
                "ok": False,
                "error": f"第 {floor} 层缺少{stage}存档，无法从此节点回档重打。",
            }
        save_path = candidates[0]
        act_idx, _, _ = _save_meta(save_path)
        melted_refs = [(eff_session, eff_serial)] if eff_session and eff_serial > 0 else []
        disabled_melted, melted_err = _extract_disabled_melted(
            save_path, floor=floor, require_combat=False, frames_root=eff_frames_root, candidate_refs=melted_refs
        )
        if melted_err:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": melted_err}

        room_prefix: list[dict] = []
        room_frame_file: Path | None = None
        if eff_session and eff_serial > 0:
            folder = eff_frames_root / eff_session
            if not folder.is_dir():
                return {
                    "schema": SPEC_SCHEMA,
                    "ok": False,
                    "error": f"找不到目标录制会话目录（{eff_session}），无法定位第 {floor} 层节点。",
                }
            room_frame_file = _find_frame_file(eff_frames_root, eff_session, eff_serial)
            if room_frame_file is None:
                return {
                    "schema": SPEC_SCHEMA,
                    "ok": False,
                    "error": f"未在会话 {eff_session} 中找到目标实录帧（serial={eff_serial}），无法定位第 {floor} 层节点。",
                }

        if post_room:
            rlog = reward_log_path if reward_log_path is not None else (review.OUTPUT / "reward-actions.jsonl")
            room_prefix, rw_err = _extract_reward_prefix_steps(rlog, run, floor, eff_session, eff_serial, review_category)
            if rw_err:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": rw_err}
        elif eff_session and eff_serial > 0:
            room_prefix, prefix_err = _extract_shop_and_event_prefix_steps(
                run_path, run, floor, eff_session, eff_serial, review_category, frames_root=eff_frames_root
            )
            if prefix_err:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": prefix_err}

        expected_state: dict = {
            "floor": floor,
            "act": act_idx,
            "inCombat": False,
        }
        # Prefer authoritative post-entry / post-prefix state from the recorded target .bin frame
        # (e.g. Act 1 Floor 1 A6+ entry HP loss or mid-shop gold/deck after prefix purchases).
        room_frame_summary = _extract_frame_room_summary(room_frame_file) if room_frame_file is not None else {}
        if room_frame_summary:
            expected_state.update(room_frame_summary)
        elif not room_prefix:
            save_summary = _extract_save_summary(save_path)
            # Floor 1 room-entry saves predate Ascension entry HP loss; do not falsely assert pre-entry HP.
            if floor == 1 and int(run.get("ascension") or 0) >= 6:
                save_summary.pop("hp", None)
            expected_state.update(save_summary)

        spec_label = label or (f"第 {floor} 层 · 战后" if post_room else f"第 {floor} 层")
        return {
            "schema": SPEC_SCHEMA,
            "ok": True,
            "error": "",
            "kind": "room",
            "character": _run_character(run),
            "advisorSession": eff_session,
            "advisorSerial": eff_serial,
            "runHash": run_hash,
            "checkpointPath": str(save_path),
            "checkpointHash": _file_sha256(save_path),
            "disabledMelted": disabled_melted,
            "floor": floor,
            "act": act_idx,
            "postRoom": post_room,
            "openShopInventory": open_shop,
            "label": spec_label,
            "roomPrefixSteps": room_prefix,
            "eventPrefixSteps": [],
            "combat": None,
            "expectedState": expected_state,
        }

    if kind == "combat":
        candidates = find_room_checkpoints(ckpt_dir, floor, want_finished=False)
        if not candidates:
            return {
                "schema": SPEC_SCHEMA,
                "ok": False,
                "error": f"第 {floor} 层缺少进房存档（room-entry.save），无法从战斗回档重打。",
            }
        save_path = candidates[0]
        act_idx, _, _ = _save_meta(save_path)
        log_path = actions_path if actions_path is not None else (review.OUTPUT / "combat-actions.jsonl")
        by_floor = combat_actions.load(log_path, run)
        attempt = combat_actions.final_attempt(by_floor.get(floor) or [])
        need_prefix = target_seq > 0 or turn > 1 or step > 0 or (bool(eff_session) and eff_serial > 0)
        if need_prefix and attempt is None:
            return {
                "schema": SPEC_SCHEMA,
                "ok": False,
                "error": f"第 {floor} 层缺少战斗动作录制（combat-actions.jsonl），无法快进至目标战斗节点。",
            }

        event_keys = _extract_event_choice_keys(run, floor)
        event_steps = [{"kind": "EventChoose", "label": k, "index": -1} for k in event_keys]

        melted_refs: list[tuple[str, int]] = []
        if attempt is not None:
            # Prefer committed combat actions first (combat_begin serial can still be prior floor's Map frame!)
            for a in (attempt.get("actions") or [])[:5]:
                if a.get("session") and int(a.get("serial") or 0) > 0:
                    melted_refs.append((str(a["session"]), int(a["serial"])))
            begin = attempt.get("begin") or {}
            if begin.get("session") and int(begin.get("serial") or 0) > 0:
                melted_refs.append((str(begin["session"]), int(begin["serial"])))
        if eff_session and eff_serial > 0:
            melted_refs.append((eff_session, eff_serial))

        disabled_melted, melted_err = _extract_disabled_melted(
            save_path, floor=floor, require_combat=True, frames_root=eff_frames_root, candidate_refs=melted_refs
        )
        if melted_err:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": melted_err}

        prefix_actions: list[dict] = []
        resolved_seq = 0
        boundary_kind = "TurnStart"
        target_rec: dict | None = None
        if attempt is not None:
            try:
                prefix_actions, resolved_seq, boundary_kind, target_rec = _slice_combat_actions(
                    attempt["actions"],
                    target_turn=turn,
                    target_step=step,
                    target_seq=target_seq,
                    advisor_session=eff_session,
                    advisor_serial=eff_serial,
                )
            except ValueError as ex:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": str(ex)}

        expected_state = {
            "floor": floor,
            "act": act_idx,
            "inCombat": True,
            "round": turn,
        }
        target_frame_sess = ""
        target_frame_ser = 0
        if target_rec is not None:
            if target_rec.get("round") is not None:
                expected_state["round"] = int(target_rec["round"])
            if target_rec.get("hp") is not None:
                expected_state["hp"] = int(target_rec["hp"])
            pre_block = target_rec.get("preBlock")
            block = pre_block if isinstance(pre_block, int) and pre_block >= 0 else target_rec.get("block")
            if isinstance(block, int) and block >= 0:
                expected_state["block"] = block
            pre_energy = target_rec.get("preEnergy")
            energy = pre_energy if isinstance(pre_energy, int) and pre_energy >= 0 else target_rec.get("energy")
            if isinstance(energy, int) and energy >= 0:
                expected_state["energy"] = energy
            target_frame_sess = str(target_rec.get("session") or "")
            target_frame_ser = int(target_rec.get("serial") or 0)
        elif attempt is not None and attempt.get("begin"):
            begin = attempt["begin"]
            if begin.get("hp") is not None:
                expected_state["hp"] = int(begin["hp"])
            target_frame_sess = str(begin.get("session") or "")
            target_frame_ser = int(begin.get("serial") or 0)

        # Enrich expectedState with full hand/enemies/potions/relics/piles from the recorded .bin frame
        # only when the target action's serial is uniquely owned by that action (or first in a burst).
        target_frame_file = _find_frame_file(eff_frames_root, target_frame_sess, target_frame_ser)
        if target_frame_file is not None:
            # Verify no earlier prefix action shared this exact (session, serial) (mid-burst frame would be stale).
            shared_with_prefix = any(
                str(a.get("session") or "") == target_frame_sess and int(a.get("serial") or 0) == target_frame_ser
                for a in prefix_actions
            )
            if not shared_with_prefix:
                frame_summary = _extract_frame_combat_summary(target_frame_file)
                if frame_summary:
                    if frame_summary.get("maxHp", -1) > 0:
                        expected_state["maxHp"] = frame_summary["maxHp"]
                    if "hand" in frame_summary:
                        expected_state["hand"] = frame_summary["hand"]
                    if frame_summary.get("enemies"):
                        expected_state["enemies"] = frame_summary["enemies"]
                    expected_state["potions"] = frame_summary.get("potions", [])
                    expected_state["relicCount"] = frame_summary.get("relicCount", -1)
                    expected_state["drawCount"] = frame_summary.get("drawCount", -1)
                    expected_state["discardCount"] = frame_summary.get("discardCount", -1)
                    expected_state["exhaustCount"] = frame_summary.get("exhaustCount", -1)

        spec_label = label or (
            f"第 {floor} 层 · 第 {expected_state['round']} 回合（seq {resolved_seq}）"
            if resolved_seq > 0 and (eff_serial > 0 or step > 0 or target_seq > 0)
            else f"第 {floor} 层 · 第 {expected_state['round']} 回合"
        )
        return {
            "schema": SPEC_SCHEMA,
            "ok": True,
            "error": "",
            "kind": "combat",
            "character": _run_character(run),
            "advisorSession": target_frame_sess or eff_session,
            "advisorSerial": target_frame_ser or eff_serial,
            "runHash": run_hash,
            "checkpointPath": str(save_path),
            "checkpointHash": _file_sha256(save_path),
            "disabledMelted": disabled_melted,
            "floor": floor,
            "act": act_idx,
            "postRoom": False,
            "openShopInventory": False,
            "label": spec_label,
            "roomPrefixSteps": [],
            "eventPrefixSteps": event_steps,
            "combat": {
                "attemptId": attempt["attempt"] if attempt else "",
                "targetTurn": int(expected_state["round"]),
                "targetStepInTurn": step,
                "targetSeq": resolved_seq,
                "advisorSession": target_frame_sess,
                "advisorSerial": target_frame_ser,
                "boundaryKind": boundary_kind,
                "prefixActions": prefix_actions,
            },
            "expectedState": expected_state,
        }

    return {"schema": SPEC_SCHEMA, "ok": False, "error": f"不支持的回档类型：{kind}"}
