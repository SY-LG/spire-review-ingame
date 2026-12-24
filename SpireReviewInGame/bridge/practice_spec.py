"""Build structured PracticeLaunchSpec JSON for in-game practice branch launches."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import combat_actions
import combat_observations
import practice_routes
import review
import room_replay
from reward_actions import reward_kind, special_upgrade


SPEC_SCHEMA = 1

_REWARD_TYPE_MAP = {
    "gold": "GoldReward",
    "potion": "PotionReward",
    "relic": "RelicReward",
    "card": "CardReward",
    "specialcard": "SpecialCardReward",
    "removecard": "CardRemovalReward",
    "upgradecard": "CardUpgradeReward",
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


def _validate_turn_start_advisor_frame(frames_root, session, serial, floor, target_turn, backend=None, verified=None):
    if not session or serial <= 0:
        return None
    entries = verified.get(session, ()) if verified is not None else review.frame_files(frames_root / session)
    hits = [(path, auto) for path, n, _, auto in entries if n == serial]
    if len(hits) != 1 or hits[0][1]:
        return None
    path = hits[0][0]
    try:
        be = backend or _load_recording_backend()
        if be is None:
            return None
        frame, s = be.decode(path.read_bytes()), be.schema
        if (frame.kind == s.Kind.COMBAT and frame.gvals[s.G.TOTAL_FLOOR] == floor
                and frame.gvals[s.G.IN_COMBAT] and (target_turn <= 0 or frame.gvals[s.G.COMBAT_ROUND] == target_turn)):
            return path
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        pass
    return None


def _find_frame_file(frames_root: Path, session: str, serial: int, verified=None) -> Path | None:
    """Locate the actual recorded .bin file for (session, serial) via review.frame_files (e.g. 06103-Combat.bin)."""
    if not session or serial <= 0:
        return None
    if verified is not None:
        return next((e[0] for e in verified.get(session, ()) if e[1] == serial), None)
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
    choices = practice_routes.floor_stats(run, floor).get("event_choices") or []
    keys = []
    for choice in choices:
        title = choice.get("title")
        key = title.get("key") if isinstance(title, dict) else title
        if key:
            keys.append(str(key))
    return keys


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
    verified=None,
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
        frame_file = _find_frame_file(frames_root, session, serial, verified)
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
    return _room_summary(be.decode(frame_file.read_bytes()), be)


def _room_summary(f, be):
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


def _reward_step(item, floor):
    kind = reward_kind(item.get("type"))
    if kind == "specialcard" and (special_upgrade(item) is None or item.get("skipped") or item.get("alternative")):
        raise ValueError(f"第 {floor} 层特殊卡牌奖励缺少可核实的卡牌或升级等级。")
    cards = item.get("cards") or []
    if item.get("rerolled"):
        raise ValueError(f"第 {floor} 层前序卡牌奖励包含重随操作，无法核实重随后的奖励。")
    if len(cards) > 1:
        raise ValueError(f"第 {floor} 层前序卡牌奖励包含多选（{len(cards)} 张），无法快进。")
    if kind not in _REWARD_TYPE_MAP:
        raise ValueError(f"第 {floor} 层奖励类型无法核实。")
    return dict(kind="RewardClaim", label=_REWARD_TYPE_MAP[kind], index=item.get("pos", -1),
                rewardId=item.get("id") or "", amount=int(item.get("amount") or 0), rerolled=False,
                cards=cards, subLabel=cards[0]["id"] if cards else "",
                subUpgrade=int(cards[0]["upgrade"]) if cards else 0,
                alternative=item.get("alternative") or "", skip=bool(item.get("skipped")))


def _prior_claims(ledger, floor, session, serial):
    return [item for item in ledger.claims if item.get("floor") == floor and item.get("session") == session
            and 0 < item["open_frame"] < serial and (item.get("card_frame") or 0) < serial
            and not 0 < item.get("returned_frame", 0) <= serial]


def _potion_step(event, floor):
    name = {"USE_POTION": "UsePotion", "DISCARD_POTION": "DiscardPotion"}.get(event.get("verb"))
    data = event.get("data")
    if (not name or event.get("kind") != "POTION" or event.get("floor") != floor
            or not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"].strip()
            or type(data.get("slot")) is not int or data["slot"] < 0):
        raise ValueError(f"第 {floor} 层无法核实药水操作、种类或槽位。")
    return dict(kind=name, label=data["id"], index=data["slot"])


def _extract_reward_prefix_steps(ledger, floor, session, serial, category):
    steps = []
    prior = _prior_claims(ledger, floor, session, serial)
    journal = getattr(ledger, "journal", None)
    if journal is None:
        steps = [_reward_step(item, floor) for item in prior]
    else:
        claims = {item["open_frame"]: item for item in prior}
        if len(claims) != len(prior):
            raise ValueError("同一画面对应多笔奖励，无法确认操作顺序。")
        for (name, n), (event, _) in sorted(journal.bindings.items(), key=lambda kv: journal.order[kv[0]]):
            if name != session or event["floor"] != floor or n >= serial:
                continue
            if n in claims and event["kind"] == "REWARD":
                steps.append(_reward_step(claims.pop(n), floor))
            elif event["kind"] == "POTION":
                steps.append(_potion_step(event, floor))
        if claims:
            raise ValueError("前序奖励与已核实的操作顺序不符。")
    if category in ("card", "card_reward"):
        item = next((e for e in ledger.claims if e.get("session") == session and
                     serial in e.get("card_frames", [e.get("card_frame")])), {})
        if getattr(ledger, "journal", None) is not None and (not item or item.get("card_frames", [0])[0] != serial):
            raise ValueError("无法从已核实的奖励入口直接到达这次选牌。")
        steps.append(dict(kind="OpenCardReward", label="CardReward", index=item.get("pos", -1)))
    return steps


def _room_prefix_steps(
    run: dict,
    floor: int,
    target_session: str,
    target_serial: int,
    *,
    frames_root: Path,
    ledger,
    backend=None,
    after_combat=False,
) -> tuple[list[dict], str]:
    """Replay completed choices up to the recorded screen, never the target itself."""
    if not target_session or target_serial <= 0:
        return [], ""
    folder = frames_root / target_session
    verified = getattr(ledger, "entries", None)
    if verified is None and not folder.is_dir():
        return [], f"找不到目标录制会话目录（{target_session}），无法定位第 {floor} 层中途节点。"

    entries = verified.get(target_session, ()) if verified is not None else review.frame_files(folder)
    if not entries:
        return [], f"目标录制会话（{target_session}）缺少实录帧，无法定位第 {floor} 层中途节点。"
    be = backend or _load_recording_backend()
    if be is None:
        return [], "无法加载 SpireAdvisor 词表，无法解析房间中途前序动作。"
    vocab = be.vocab()
    schema = be.schema
    decisions = getattr(ledger, "room_decisions", {}).get(target_session)
    if decisions is None:
        logs = review.picked_actions(frames_root.parent, [folder])
        decisions = review.recorded_decisions(folder, entries, be, logs, ledger=ledger, vocab=vocab)

    # The target frame itself can prove that the last submenu was cancelled.
    # Include it when resolving choices, but never replay its action.
    records = []
    target_frame = None
    for record in decisions:
        ser, _, _, frame, _, _ = record
        if ser > target_serial:
            break
        if int(frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
            continue
        if after_combat and frame.gvals[schema.G.IN_COMBAT]:
            records.clear()
            continue
        records.append(record)
        if ser == target_serial:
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

    for_map = target_frame.kind == schema.Kind.MAP
    for_rest = target_frame.kind == schema.Kind.REST
    if (for_map or for_rest) and ((for_map and len(records) == 1) or any(
        r[3].episode_id != target_frame.episode_id or r[3].gvals[schema.G.IN_COMBAT]
        or r[3].gvals[schema.G.ACT_INDEX] != target_frame.gvals[schema.G.ACT_INDEX]
        or r[0] != records[0][0] + i for i, r in enumerate(records)
    )):
        if for_rest:
            return [], f"第 {floor} 层缺少连续的火堆操作记录。"
        return [], f"第 {floor} 层缺少同一房间通往选路点的完整记录。"
    if len(records) == 1:
        return [], ""

    from choice_flow import resolve_choices
    from shop_branches import ITEM_COLUMNS, _removed_card, removal_purchase, shop_source

    previews = review.reward_previews([(ser, frame, action) for ser, _, _, frame, _, action in records], schema)
    journal = getattr(ledger, "journal", None)
    flows = resolve_choices(records, schema,
                            lambda before, picked, after: review.branch_waits(before, picked, after, be, vocab),
                            previews, journal=journal, session=target_session)
    frames = {ser: frame for ser, _, _, frame, _, _ in records}

    steps: list[dict] = []
    event_keys = [] if after_combat or journal is not None else _extract_event_choice_keys(run, floor)
    event_idx = 0

    stats = practice_routes.floor_stats(run, floor)
    claims = {}
    returned = set()
    if for_map:
        returned = {e["card_frame"] for e in ledger.claims if e.get("session") == target_session
                    and e.get("floor") == floor and 0 < e.get("returned_frame", 0) <= target_serial}
        for item in _prior_claims(ledger, floor, target_session, target_serial):
            if after_combat and item["open_frame"] < records[0][0]:
                continue
            if item.get("act") != int(target_frame.gvals[schema.G.ACT_INDEX]):
                return [], f"第 {floor} 层奖励所在章节与地图不一致。"
            claims.setdefault(item["open_frame"], []).append(item)
    chest_done = False
    for ser, _, automatic, frame, _, action in records[:-1]:
        if for_map and frame.kind == schema.Kind.TREASURE and not chest_done:
            steps.append(practice_routes.treasure_step(records[:-1], stats, schema, vocab))
            chest_done = True
        if ser in returned:
            continue
        if ser in claims:
            if frame.kind != schema.Kind.REWARD:
                raise ValueError("奖励操作与实录画面不一致。")
            steps.extend(_reward_step(item, floor) for item in claims.pop(ser))
            continue
        if automatic or action < 0 or action >= frame.n_actions:
            continue
        binding = journal.bindings.get((target_session, ser)) if journal is not None else None
        flow = flows.get(ser)
        if flow and flow.status == "cancelled":
            if binding:
                return [], f"第 {floor} 层已提交的操作与取消记录冲突，无法快进。"
            if not getattr(frame, "relic_digest", None):
                return [], f"第 {floor} 层缺少遗物状态记录，无法核实第 {ser} 帧的操作是否已取消。"
            continue
        if flow and flow.status != "completed":
            return [], f"第 {floor} 层第 {ser} 帧的选择缺少完成或取消记录，无法快进到目标节点。"
        act_row = frame.table(schema.Table.ACTIONS)[action]
        verb = int(act_row[schema.ActionCol.VERB])
        src_row = int(act_row[schema.ActionCol.SRC_ROW])

        if frame.gvals[schema.G.IN_COMBAT]:
            continue
        if verb in (int(schema.Verb.USE_POTION), int(schema.Verb.DISCARD_POTION)):
            operation = "USE_POTION" if verb == int(schema.Verb.USE_POTION) else "DISCARD_POTION"
            potions = frame.table(schema.Table.POTIONS)
            if (act_row[schema.ActionCol.SRC_TABLE] != schema.Table.POTIONS or not 0 <= src_row < len(potions)
                    or potions[src_row][schema.PotionCol.ZONE] != schema.ItemZone.OWNED):
                return [], f"第 {floor} 层无法核实药水来源。"
            slot = int(potions[src_row][schema.PotionCol.SLOT])
            if journal is not None:
                # journal_bind already matched the owned slot and the encoded potion ID.
                if (not binding or binding[1] != action or binding[0]["verb"] != operation
                        or binding[0]["data"].get("slot") != slot):
                    return [], f"第 {floor} 层药水操作未能与日志对应。"
                event = binding[0]
            else:
                name = vocab.name("potion", int(potions[src_row][schema.PotionCol.POTION_ID]))
                event = dict(floor=floor, kind="POTION", verb=operation, data=dict(id=name, slot=slot))
            steps.append(_potion_step(event, floor))
        elif after_combat:
            continue
        elif (journal is not None and frame.kind in (schema.Kind.SHOP, schema.Kind.EVENT)
              and verb == int(schema.Verb.CHOOSE_OPTION)):
            kind = "SHOP" if frame.kind == schema.Kind.SHOP else "EVENT"
            if (not binding or binding[1] != action or binding[0]["kind"] != kind
                    or binding[0]["verb"] != "CHOOSE_OPTION" or not flow or flow.end not in frames):
                return [], f"第 {floor} 层缺少已核实的商店或事件操作。"
            data = binding[0]["data"]
            pos, label, cards = data.get("pos"), data.get("id"), data.get("cards") or []
            if (type(pos) is not int or pos < 0 or not label or not isinstance(cards, list)
                    or any(not isinstance(c, dict) or not c.get("id") or type(c.get("upgrade")) is not int
                           or c["upgrade"] < 0 for c in cards)):
                return [], f"第 {floor} 层操作日志缺少选项或选牌目标。"
            # The journal records the native option position. A card or relic
            # REF_ROW is a table offset, not a merchant inventory position.
            if kind == "SHOP":
                removal = label == "CARD_REMOVAL"
                if (type(data.get("price")) is not int or data["price"] < 0 or (removal and not cards)):
                    return [], f"第 {floor} 层商店价格或删牌目标未核实。"
                steps.append(dict(kind="ShopRemoval" if removal else "ShopBuy", label=label,
                                  index=pos, price=data["price"], cards=cards))
            else:
                if not data.get("eventId"):
                    return [], f"第 {floor} 层缺少事件标识。"
                steps.append(dict(kind="EventChoose", label=label, index=pos, cards=cards,
                                  eventId=data["eventId"], eventRelicId=data.get("relicId"),
                                  historyKey=data.get("historyKey")))
        elif frame.kind == schema.Kind.SHOP:
            if verb == int(schema.Verb.CHOOSE_OPTION):
                if removal_purchase(frame, action, vocab):
                    # The first card clicked may have been cancelled before confirmation.
                    removed = _removed_card(frame, frames[flow.end]) if flow else None
                    if removed is None:
                        return [], f"第 {floor} 层无法核实商店实际移除的卡牌，无法快进到目标节点。"
                    card, _ = removed
                    rem_card = vocab.name("card", int(card[schema.CardCol.CARD_ID]))
                    if not rem_card:
                        return [], f"第 {floor} 层无法识别商店移除的卡牌，无法快进到目标节点。"
                    steps.append({
                        "kind": "ShopRemoval",
                        "label": "MerchantCardRemovalEntry",
                        "index": int(frame.table(schema.Table.OPTIONS)[src_row, schema.OptionCol.POS]),
                        "subLabel": rem_card,
                        "subUpgrade": int(card[schema.CardCol.UPGRADE_LEVEL]),
                    })
                else:
                    src = shop_source(frame, action)
                    if src is None:
                        return [], f"第 {floor} 层无法核实商店购买记录。"
                    _, option = src
                    ref_table = int(option[schema.OptionCol.REF_TABLE])
                    ref_row = int(option[schema.OptionCol.REF_ROW])
                    if ref_table not in ITEM_COLUMNS or not 0 <= ref_row < len(frame.table(ref_table)):
                        return [], f"第 {floor} 层无法核实商店购买的物品。"
                    _, _, _, id_col, category = ITEM_COLUMNS[ref_table]
                    item_name = vocab.name(category, int(frame.table(ref_table)[ref_row][id_col]))
                    if not item_name:
                        return [], f"第 {floor} 层无法识别商店购买的物品。"
                    steps.append({"kind": "ShopBuy", "label": item_name, "index": int(option[schema.OptionCol.POS])})
        elif frame.kind == schema.Kind.EVENT and verb == int(schema.Verb.CHOOSE_OPTION):
            key = event_keys[event_idx] if event_idx < len(event_keys) else ""
            event_idx += 1
            pick = practice_routes.confirmed_cards(records, ser, flow.end, schema, vocab) if for_map else {}
            steps.append({"kind": "EventChoose", "label": key, "index": src_row, **pick})
        elif frame.kind == schema.Kind.REST and verb == int(schema.Verb.CHOOSE_OPTION) and (for_map or for_rest):
            if (not flow or flow.end not in frames or act_row[schema.ActionCol.SRC_TABLE] != schema.Table.OPTIONS
                    or not 0 <= src_row < len(frame.table(schema.Table.OPTIONS))):
                return [], f"第 {floor} 层火堆选项来源不明确。"
            pick = practice_routes.confirmed_cards(records, ser, flow.end, schema, vocab)
            steps.append(practice_routes.rest_step(frame, src_row, frames[flow.end], pick, schema, vocab))
        elif not for_map and frame.kind in (schema.Kind.REST, schema.Kind.TREASURE) and verb in (
            int(schema.Verb.CHOOSE_OPTION),
            int(schema.Verb.OPEN_CHEST),
        ):
            return [], f"第 {floor} 层存在尚未支持快进的局外前序操作（{_kind_name(schema, frame.kind)}），请从该层起点节点重打。"
    if for_map:
        if claims or event_idx != len(event_keys) or any(
                step["kind"] == "EventChoose" and not step["label"] for step in steps):
            return [], f"第 {floor} 层事件或奖励记录不完整，无法恢复到选路前。"
    if for_map or for_rest:
        # The map follows all completed options. A rest target owns only the
        # earlier ones, even if the recorded run later used the remaining menu.
        done = [step["label"] for step in steps if step["kind"] == "RestOption"]
        recorded = stats.get("rest_site_choices") or []
        if done != (recorded if for_map else recorded[:len(done)]):
            return [], f"第 {floor} 层火堆操作与实际结算不一致。"
    if for_rest and steps:
        entry = records[0][3]
        if entry.kind != schema.Kind.REST:
            return [], f"第 {floor} 层缺少火堆初始画面。"
        counters = practice_routes.entry_counters(entry, schema, vocab)
        if counters:
            # Attach this check to the first replayed input. Never restore
            # an activation flag from the later, requested rest menu.
            steps[0]["restEntry"] = dict(
                floor=floor, act=int(entry.gvals[schema.G.ACT_INDEX]),
                counterStates=counters, relicDigest=entry.relic_digest,
                **_room_summary(entry, be), **practice_routes.expected_rest(entry, schema, vocab))
    return steps, ""


def _deselected_one(before, after, schema) -> bool:
    # Advisor may log an uncheck as chosen=-1. Require the same card rows
    # with exactly one selection removed, never assume -1 means cancellation.
    c = schema.CardCol
    columns = (c.SEAT, c.ZONE, c.POS, c.CARD_ID, c.UPGRADE_LEVEL)
    left, right = (f.table(schema.Table.CARDS) for f in (before, after))
    if len(left) != len(right):
        return False
    removed = 0
    for a, b in zip(left, right):
        if any(a[k] != b[k] for k in columns):
            return False
        delta = int(a[c.SEL_COUNT]) - int(b[c.SEL_COUNT])
        if delta not in (0, 1):
            return False
        removed += delta
    return removed == 1


def _same_auto_confirm(before, after, schema) -> bool:
    """An automatic single-pick confirmation can be rescanned after changing the marked card."""
    g = schema.G
    if (before.step_id != after.step_id or before.gvals[g.SEL_COUNT] != 1
            or before.gvals[g.SEL_MAX] != 1 or tuple(before.gvals) != tuple(after.gvals)):
        return False
    for frame in (before, after):
        if (frame.n_actions != 1 or frame.table(schema.Table.ACTIONS)[0][schema.ActionCol.VERB]
                != schema.Verb.CONFIRM_SELECTION):
            return False
    for table in schema.Table:
        left, right = before.table(table), after.table(table)
        if left.shape != right.shape:
            return False
        if table != schema.Table.CARDS:
            if (left != right).any():
                return False
            continue
        rows, cols = (left != right).nonzero()
        c = schema.CardCol
        if len(rows) and (len(rows) != 2 or any(col != c.SEL_COUNT for col in cols)
                          or any(left[k, c.ZONE] != schema.Zone.CHOICE for k in rows)
                          or sorted(int(left[k, c.SEL_COUNT]) - int(right[k, c.SEL_COUNT]) for k in rows) != [-1, 1]):
            return False
    return True


def _selection_opening(folder: Path, serial: int, floor: int, turn: int, backend, verified=None) -> tuple[int, Path, str]:
    """The game hands off an empty picker. The action ledger records its final click.

    Walk back only through proven consecutive picks in the same prompt. A missing
    click, rescan or different prompt must not leak selections into Advisor history.
    """
    if backend is None:
        raise ValueError("无法读取选牌录制")
    entries = {}
    source = verified.get(folder.name, ()) if verified is not None else review.frame_files(folder)
    for path, n, _, auto in source:
        entries[n] = (path, auto) if n not in entries else None
    s = backend.schema
    g = s.G
    keys = (g.KIND_SUB, g.PROMPT_KEY, g.PROMPT_SOURCE_CAT, g.PROMPT_SOURCE_ID, g.SEL_MIN, g.SEL_MAX)
    following = None
    logs = None
    following_auto = False
    while entries.get(serial):
        path, automatic = entries[serial]
        raw = path.read_bytes()
        frame = backend.decode(raw)
        vals = frame.gvals
        if (frame.kind != s.Kind.CARD_SELECT or not vals[g.IN_COMBAT]
                or vals[g.TOTAL_FLOOR] != floor or vals[g.COMBAT_ROUND] != turn):
            break
        count = int(vals[g.SEL_COUNT])
        if following is not None:
            if frame.episode_id != following.episode_id or any(vals[k] != following.gvals[k] for k in keys):
                break
            if automatic and following_auto and _same_auto_confirm(frame, following, s):
                following = frame
                serial -= 1
                continue
            if automatic or frame.step_id + 1 != following.step_id:
                break
            if logs is None:
                logs = review.picked_actions(folder.parent.parent, [folder])
            records = logs.get((folder.name, int(frame.step_id), "CARDSELECT"), ())
            action = records[0].get("chosen") if len(records) == 1 else None
            change = int(following.gvals[g.SEL_COUNT]) - count
            if change == -1 and action == -1:
                if not _deselected_one(frame, following, s):
                    break
            elif (change != 1 or type(action) is not int or not 0 <= action < frame.n_actions
                  or frame.table(s.Table.ACTIONS)[action][s.ActionCol.VERB] != s.Verb.SELECT_CARD):
                break
        if count == 0:
            if automatic or len(raw) <= s.GLOBAL_OFFSET:
                break
            # Undoing the only pick can restore the exact original scan and
            # step id. Verify both clicks before treating them as one prompt.
            while entries.get(serial - 2) and entries.get(serial - 1):
                earlier, auto = entries[serial - 2]
                middle, _ = entries[serial - 1]
                if auto:
                    break
                earlier_raw = earlier.read_bytes()
                if earlier_raw[s.GLOBAL_OFFSET:] != raw[s.GLOBAL_OFFSET:]:
                    break
                first, marked = backend.decode(earlier_raw), backend.decode(middle.read_bytes())
                if (first.step_id != frame.step_id or marked.step_id != frame.step_id + 1
                        or not first.episode_id == marked.episode_id == frame.episode_id):
                    break
                changed = combat_observations._toggle(first, marked, s)
                if not changed or changed[1] != 1:
                    break
                serial, path = serial - 2, earlier
            return serial, path, hashlib.sha256(raw[s.GLOBAL_OFFSET:]).hexdigest()
        if count < 0 or count > vals[g.SEL_MAX]:
            break
        following, following_auto = frame, automatic
        serial -= 1
    raise ValueError("无法核实本次选牌的初始画面")


def _selection_commit(actions, session, serial, folder, floor, turn, verified=None):
    """Map an intermediate click only if the entire selection contains that scan."""
    for i, action in enumerate(actions):
        if action.get("session") != session or (action.get("serial") or 0) < serial:
            continue
        end = action["serial"]
        if end == serial or action.get("verb") != "choice_result" or action.get("round") != turn:
            break
        try:
            opening = _selection_opening(folder, end, floor, turn, _load_recording_backend(), verified)
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            break
        start = opening[0]
        if start <= serial and not any(a.get("session") == session and (a.get("serial") or 0) >= start
                                       for a in actions[:i]):
            return end, opening
        break
    return serial, None


def _resolve_combat_seq_from_advisor(
    actions: list[dict],
    advisor_session: str,
    advisor_serial: int,
) -> tuple[list[dict], int, str, dict]:
    """A recorded frame denotes the first input. Reconstructed rows have their own seq.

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
        if (len(prefix) != target_seq - 1 or any(a.get("seq") != i for i, a in enumerate(prefix, 1))
                or sum(a.get("seq") == target_seq for a in actions) != 1):
            raise ValueError("战斗动作序号缺失或重复，无法定位此手。")
        if (advisor_session or advisor_serial) and (
            target_rec.get("session") != advisor_session or target_rec.get("serial") != advisor_serial
            or target_rec.get("round") != target_turn
        ):
            raise ValueError("该手操作与当前战斗的录制画面或回合不一致，无法精确重打。")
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


def _prepare_room_ledger(plan, run, backend, folders):
    import combat_steps
    import journal_timeline
    ledger, ledger_entries = journal_timeline.prepare(plan, run, backend, folders)
    ledger.entries = ledger_entries
    combat_steps.bind_inputs(plan, plan.filter_combat(combat_steps.load_ledger(run, [])), backend)
    return ledger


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
    attempt_id: str = "",
    advisor_session: str = "",
    advisor_serial: int = 0,
    review_source: str = "",
    review_category: str = "",
    label: str = "",
    actions_path: Path | None = None,
    reward_log_path: Path | None = None,
    archive_dir: Path | None = None,
    frames_root: Path | None = None,
    prepared=None,
) -> dict:
    """Build a PracticeLaunchSpec dictionary. Never guesses missing data; returns ok=False with Chinese error."""
    if not run_path.is_file():
        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"找不到对局历史文件：{run_path}"}
    try:
        run = prepared.run if prepared is not None else review.read_json(run_path)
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
    run_hash = prepared.run_hash if prepared is not None else _file_sha256(run_path)[:16]
    src_session, src_serial = _parse_source(review_source)
    eff_session = advisor_session or src_session
    eff_serial = advisor_serial if advisor_serial > 0 else src_serial

    plan = verified = ledger = None
    if archive_dir is None:
        import run_journal
        try:
            plan = prepared.plan if prepared is not None else run_journal.load(review.OUTPUT, run)
            folders = prepared.sessions if prepared is not None else plan.sessions(eff_frames_root)
            if kind == "room" and eff_session:
                be = prepared.backend if prepared is not None else _load_recording_backend()
                if be is None:
                    raise ValueError("无法加载 SpireAdvisor，无法核对本局操作。")
                ledger = prepared.ledger if prepared is not None else _prepare_room_ledger(plan, run, be, folders)
                verified = ledger.entries
                key = eff_session, eff_serial
                meta = plan.frames.get(key)
                if not meta or meta["floor"] != floor or key in plan.blocked or not plan.active(meta):
                    raise ValueError("目标局面或其前序操作未经主线核实，无法从此处重打。")
            else:
                verified = prepared.entries if prepared is not None else {f.name: plan.entries(f) for f in folders}
            if review_source.startswith("action/"):
                raise ValueError("该操作缺少已核实的接手局面，无法从此处重打。")
        except (ValueError, OSError, RuntimeError) as exc:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": str(exc)}

    def checkpoints(finished, act=-1):
        paths = find_room_checkpoints(ckpt_dir, floor, want_finished=finished, act=act)
        if plan is None:
            return paths
        if kind == "combat":
            attempts = plan.attempts.get(floor)
            if not attempts:
                return []
            return plan.checkpoints(paths, ("combat_begin", attempts[-1]))
        return plan.checkpoints(paths, (eff_session, eff_serial))

    if kind == "room":
        room_backend = prepared.backend if prepared is not None else None
        room_frame_file: Path | None = None
        map_state = None
        rest_frame = None
        act = -1
        route = review_category == "route"
        if route and (not eff_session or eff_serial <= 0):
            return {"schema": SPEC_SCHEMA, "ok": False, "error": "选路节点缺少实录地图，无法从此处重打。"}
        rlog = reward_log_path if reward_log_path is not None else (review.OUTPUT / "reward-actions.jsonl")
        if eff_session and eff_serial > 0:
            folder = eff_frames_root / eff_session
            if verified is None and not folder.is_dir():
                return {
                    "schema": SPEC_SCHEMA,
                    "ok": False,
                    "error": f"找不到目标录制会话目录（{eff_session}），无法定位第 {floor} 层节点。",
                }
            room_frame_file = _find_frame_file(eff_frames_root, eff_session, eff_serial, verified)
            if room_frame_file is None:
                return {
                    "schema": SPEC_SCHEMA,
                    "ok": False,
                    "error": f"未在会话 {eff_session} 中找到目标实录帧（serial={eff_serial}），无法定位第 {floor} 层节点。",
                }

            # Route rows and curve anchors must resolve the very same map.
            if not post_room or route:
                room_backend = room_backend or _load_recording_backend()
                if room_backend is None:
                    return {"schema": SPEC_SCHEMA, "ok": False, "error": "无法加载 SpireAdvisor 词表，无法核实房间起点。"}
                try:
                    target = room_backend.decode(room_frame_file.read_bytes())
                except (OSError, ValueError):
                    return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层目标实录帧无法读取，无法核实房间起点。"}
                schema = room_backend.schema
                if route and target.kind != schema.Kind.MAP:
                    return {"schema": SPEC_SCHEMA, "ok": False, "error": "选路节点对应的实录画面不是地图。"}
                if target.kind == schema.Kind.REST:
                    rest_frame = target
                    act = int(target.gvals[schema.G.ACT_INDEX])
                    if act < 0 or int(target.gvals[schema.G.TOTAL_FLOOR]) != floor or target.gvals[schema.G.IN_COMBAT]:
                        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层火堆画面与目标不符。"}
                if target.kind == schema.Kind.MAP:
                    if int(target.gvals[schema.G.TOTAL_FLOOR]) != floor or target.gvals[schema.G.IN_COMBAT]:
                        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"目标地图不属于第 {floor} 层的非战斗状态，无法回档重打。"}
                    act = int(target.gvals[schema.G.ACT_INDEX])
                    ledger = ledger or review.reward_actions.load(rlog, run)
                    recorded = ledger.frames.get((eff_session, eff_serial))
                    if act < 0 or not recorded or recorded.get("sha") != _file_sha256(room_frame_file).upper():
                        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层地图与本局录制不一致。"}
                    try:
                        map_state = practice_routes.expected_map(target, schema, room_backend.vocab())
                    except (IndexError, ValueError, KeyError, TypeError) as exc:
                        return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层地图无法核实。{exc}"}
                    open_shop = False
                    # A won fight must never fall back to room entry. Ancient events
                    # can also have a finished save, with their rewards already applied.
                    post_room = int(target.gvals[schema.G.LAST_WON_TOTAL_FLOOR]) == floor

        candidates = checkpoints(post_room or map_state is not None, act)
        if map_state is not None and not post_room:
            if candidates:
                post_room = True
            else:
                candidates = checkpoints(False, act)
        if not candidates:
            stage = "房间完成后（战后奖励/地图）" if post_room else "进房起点"
            return {
                "schema": SPEC_SCHEMA,
                "ok": False,
                "error": f"第 {floor} 层缺少{stage}存档，无法从此节点回档重打。",
            }
        save_path = candidates[0]
        act_idx, _, _ = _save_meta(save_path)
        finished_event = False
        if map_state is not None:
            checkpoint = json.loads(save_path.read_text(encoding="utf-8-sig"))
            coords = checkpoint.get("visited_map_coords") or []
            if not coords or (coords[-1].get("col"), coords[-1].get("row")) != (map_state["mapX"], map_state["mapY"]):
                return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层存档与实录地图位置不一致。"}
            # Event checkpoints are taken after applying the rewards. Combat
            # checkpoints are taken before the rewards screen.
            finished_event = (checkpoint.get("pre_finished_room") or {}).get("room_type") == "event"
        melted_refs = [(eff_session, eff_serial)] if eff_session and eff_serial > 0 else []
        disabled_melted, melted_err = _extract_disabled_melted(
            save_path, floor=floor, require_combat=False, frames_root=eff_frames_root,
            candidate_refs=melted_refs, backend=room_backend, verified=verified,
        )
        if melted_err:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": melted_err}

        room_prefix: list[dict] = []
        try:
            if ledger is None and eff_session and eff_serial > 0:
                ledger = review.reward_actions.load(rlog, run)
            if post_room and map_state is None and ledger is not None:
                room_prefix = _extract_reward_prefix_steps(ledger, floor, eff_session, eff_serial, review_category)
            elif not finished_event and ledger is not None:
                room_prefix, prefix_err = _room_prefix_steps(
                    run, floor, eff_session, eff_serial, frames_root=eff_frames_root,
                    backend=room_backend, ledger=ledger, after_combat=post_room,
                )
                if prefix_err:
                    return {"schema": SPEC_SCHEMA, "ok": False, "error": prefix_err}
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": f"无法核实第 {floor} 层前序操作。{exc}"}

        expected_state: dict = {
            "floor": floor,
            "act": act_idx,
            "inCombat": False,
        }
        # Prefer authoritative post-entry / post-prefix state from the recorded target .bin frame
        # (e.g. Act 1 Floor 1 A6+ entry HP loss or mid-shop gold/deck after prefix purchases).
        room_frame_summary = _extract_frame_room_summary(room_frame_file, backend=room_backend)
        if map_state is not None:
            if not room_frame_summary:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": "缺少选路前的角色状态。"}
            expected_state.update(map_state)
        elif rest_frame is not None and room_prefix:
            recorded = ledger.frames.get((eff_session, eff_serial))
            if not room_frame_summary or not recorded or recorded.get("sha") != _file_sha256(room_frame_file).upper():
                return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层火堆与本局录制不一致。"}
            try:
                expected_state.update(practice_routes.expected_rest(rest_frame, schema, room_backend.vocab()))
                expected_state["restBodySha"] = hashlib.sha256(rest_frame.payload[schema.GLOBAL_OFFSET:]).hexdigest()
            except (IndexError, ValueError, KeyError, TypeError) as exc:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": f"第 {floor} 层火堆无法核实。{exc}"}
        if room_frame_summary:
            expected_state.update(room_frame_summary)
        elif not room_prefix:
            save_summary = _extract_save_summary(save_path)
            # Floor 1 room-entry saves predate Ascension entry HP loss; do not falsely assert pre-entry HP.
            if floor == 1 and int(run.get("ascension") or 0) >= 6:
                save_summary.pop("hp", None)
            expected_state.update(save_summary)

        stage = " · 选路前" if map_state is not None else " · 战后" if post_room else ""
        spec_label = label or f"第 {floor} 层{stage}"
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
            "openMap": map_state is not None,
            "label": spec_label,
            "roomPrefixSteps": room_prefix,
            "eventPrefixSteps": [],
            "combat": None,
            "expectedState": expected_state,
        }

    if kind == "combat":
        candidates = checkpoints(False)
        if not candidates:
            return {
                "schema": SPEC_SCHEMA,
                "ok": False,
                "error": f"第 {floor} 层缺少进房存档（room-entry.save），无法从战斗回档重打。",
            }
        save_path = candidates[0]
        act_idx, _, _ = _save_meta(save_path)
        log_path = actions_path if actions_path is not None else (review.OUTPUT / "combat-actions.jsonl")
        by_floor = prepared.by_floor if prepared is not None else combat_actions.load(log_path, run)
        if plan is not None and prepared is None:
            by_floor = plan.filter_combat(by_floor)
        attempt = combat_actions.final_attempt(by_floor.get(floor) or [])
        if attempt_id and (not attempt or attempt.get("attempt") != attempt_id):
            return {"schema": SPEC_SCHEMA, "ok": False, "error": "该手操作与本层最后一次战斗记录不一致。"}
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
            save_path, floor=floor, require_combat=True, frames_root=eff_frames_root, candidate_refs=melted_refs,
            verified=verified, backend=prepared.backend if prepared is not None else None
        )
        if melted_err:
            return {"schema": SPEC_SCHEMA, "ok": False, "error": melted_err}

        prefix_actions: list[dict] = []
        resolved_seq = 0
        boundary_kind = "TurnStart"
        target_rec: dict | None = None
        verified_opening = None
        if attempt is not None:
            committed_serial = eff_serial
            if not target_seq and eff_session and eff_serial > 0:
                committed_serial, verified_opening = _selection_commit(
                    attempt["actions"], eff_session, eff_serial, eff_frames_root / eff_session, floor, turn, verified)
            try:
                prefix_actions, resolved_seq, boundary_kind, target_rec = _slice_combat_actions(
                    attempt["actions"],
                    target_turn=turn,
                    target_step=step,
                    target_seq=target_seq,
                    advisor_session=eff_session,
                    advisor_serial=committed_serial,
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

        # A shared frame describes the state *before* the first action only. For
        # later actions the host must verify the missing inputs before AI handoff.
        shared_with_prefix = target_frame_ser > 0 and any(
            a.get("session") == target_frame_sess and a.get("serial") == target_frame_ser
            for a in prefix_actions
        )
        target_frame_file = _find_frame_file(eff_frames_root, target_frame_sess, target_frame_ser, verified)
        choice_sha = ""
        advisor_error = ""
        anchor_session, anchor_serial = "", 0
        if target_rec and target_rec.get("serial") == 0 and boundary_kind != "PendingChoice":
            # The scan used to check history can be AFTER the target. Keep it
            # separate from the actual handoff and its expected game state.
            from practice_burst import gap_anchor
            target_frame_sess = ""
            try:
                if target_rec.get("round") != turn or target_rec.get("seq") != len(prefix_actions) + 1:
                    raise ValueError("该手操作与本次战斗的回合或序号不一致。")
                _, _, (anchor_session, anchor_serial) = gap_anchor(attempt["actions"], resolved_seq - 1)
                if not _find_frame_file(eff_frames_root, anchor_session, anchor_serial, verified):
                    raise ValueError("找不到连续操作的核对画面。")
            except ValueError as exc:
                if target_seq:
                    return {"schema": SPEC_SCHEMA, "ok": False, "error": str(exc)}
                advisor_error = str(exc)
        elif boundary_kind == "TurnStart" and not shared_with_prefix:
            target_frame_file = _validate_turn_start_advisor_frame(
                eff_frames_root, target_frame_sess, target_frame_ser, floor, turn, verified=verified,
                backend=prepared.backend if prepared is not None else None)
            if target_frame_file is None:
                advisor_error = "缺少与当前楼层和回合一致的独立战斗画面，无法恢复实时建议。"
                target_frame_sess, target_frame_ser = "", 0
        if boundary_kind == "PendingChoice":
            try:
                if target_frame_file is None or shared_with_prefix:
                    raise ValueError("缺少独立的选牌画面")
                target_frame_ser, target_frame_file, choice_sha = verified_opening or _selection_opening(
                    eff_frames_root / target_frame_sess, target_frame_ser, floor, expected_state["round"],
                    _load_recording_backend(), verified,
                )
                if any(a.get("session") == target_frame_sess and a.get("serial", 0) >= target_frame_ser
                       for a in prefix_actions):
                    raise ValueError("选牌画面与已重放的操作重叠")
            except (OSError, ValueError, IndexError, KeyError, TypeError) as exc:
                advisor_error = str(exc)
                target_frame_file = None
                target_frame_ser = 0
                choice_sha = ""
        if target_frame_file is not None:
            if not shared_with_prefix:
                frame_summary = _extract_frame_combat_summary(target_frame_file, prepared.backend if prepared is not None else None)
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
            "advisorSerial": target_frame_ser,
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
                "advisorError": advisor_error,
                "choiceBodySha": choice_sha,
                "replayBurst": (shared_with_prefix or anchor_serial > 0) and not advisor_error,
                "replayAnchorSession": anchor_session,
                "replayAnchorSerial": anchor_serial,
                "boundaryKind": boundary_kind,
                "prefixActions": prefix_actions,
            },
            "expectedState": expected_state,
        }

    return {"schema": SPEC_SCHEMA, "ok": False, "error": f"不支持的回档类型：{kind}"}
