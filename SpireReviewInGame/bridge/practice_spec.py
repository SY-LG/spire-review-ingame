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
    deck_count = int(s0[int(schema.SeatCol.DECK_COUNT)])
    deck: list[str] = []
    if hasattr(schema, "Zone") and hasattr(schema.Zone, "DECK"):
        for row in f.table(int(schema.Table.CARDS)):
            if int(row[int(schema.CardCol.ZONE)]) != int(schema.Zone.DECK):
                continue
            cid = vocab.name("card", int(row[int(schema.CardCol.CARD_ID)])) or ""
            upg = int(row[int(schema.CardCol.UPGRADE_LEVEL)]) if hasattr(schema.CardCol, "UPGRADE_LEVEL") else 0
            cnt = max(1, int(row[int(schema.CardCol.COUNT)])) if hasattr(schema.CardCol, "COUNT") else 1
            if cid and cid != "<UNK>":
                deck.extend([f"{cid}+{upg}"] * cnt)
        deck.sort()
    summary: dict = {
        "hp": int(s0[int(schema.SeatCol.HP)]),
        "maxHp": int(s0[int(schema.SeatCol.MAX_HP)]),
        "gold": int(s0[int(schema.SeatCol.GOLD)]),
        "deckCount": deck_count,
        "relicCount": relic_count,
        "potions": potions,
    }
    if deck and len(deck) == deck_count:
        summary["deck"] = deck
    return summary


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


_PENDING_CHOICE_KINDS = frozenset({"CARD_SELECT", "BUNDLE", "CRYSTAL", "CONFIRM"})


def _validate_turn_start_advisor_frame(
    frames_root: Path,
    session: str,
    serial: int,
    floor: int,
    boundary_kind: str,
    target_turn: int = 0,
    backend=None,
) -> Path | None:
    """Verify a turn-start Advisor frame is non-auto, on the target floor/round, in combat, and matches boundary_kind.

    Returns the validated .bin Path, or None when the serial is stale (e.g. prior-floor MAP or
    previous-turn end_turn frame), automatic (-auto.bin), missing, or mismatched so turn-start
    launch degrades safely.
    """
    if not session or serial <= 0:
        return None
    folder = frames_root / session
    if not folder.is_dir():
        return None
    entries = review.frame_files(folder)
    matched = next(((p, auto) for p, ser, _, auto in entries if ser == serial), None)
    if matched is None:
        return None
    path, is_auto = matched
    if is_auto or not path.is_file():
        return None
    be = backend or _load_recording_backend()
    if be is None:
        return None
    try:
        frame = be.decode(path.read_bytes())
    except Exception:
        return None
    schema = be.schema
    if int(frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
        return None
    if hasattr(schema.G, "IN_COMBAT") and not int(frame.gvals[schema.G.IN_COMBAT]):
        return None
    if target_turn > 0 and hasattr(schema.G, "COMBAT_ROUND") and int(frame.gvals[schema.G.COMBAT_ROUND]) != target_turn:
        return None
    kname = _kind_name(schema, frame.kind)
    if boundary_kind == "PendingChoice":
        if kname not in _PENDING_CHOICE_KINDS:
            return None
    elif kname != "COMBAT":
        return None
    return path


def _extract_reward_prefix_steps(
    reward_log_path: Path | None,
    run: dict,
    floor: int,
    target_session: str,
    target_serial: int,
    review_category: str,
    *,
    frames_root: Path | None = None,
    backend=None,
) -> tuple[list[dict], str]:
    """Build chronologically ordered RewardClaim + DiscardPotion steps prior to target_serial on the same floor."""
    timeline: list[tuple[tuple[int, int, int], dict]] = []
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
            open_frame = int(rec.get("open_frame") or rec.get("openFrame") or rec.get("OpenFrame") or 0)
            card_frame = int(rec.get("card_frame") or rec.get("cardFrame") or rec.get("CardFrame") or 0)
            done_frame = max(open_frame, card_frame)
            seq = int(rec.get("seq") or rec.get("sequence") or rec.get("Sequence") or 0)
            ts = int(rec.get("time") or rec.get("Time") or 0)
            timeline.append((
                (done_frame, seq, ts),
                {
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
                },
            ))

    # Merge Advisor-recorded DISCARD_POTION actions during post-combat reward screens in serial order.
    if frames_root is not None and target_session and target_serial > 0:
        folder = frames_root / target_session
        if folder.is_dir():
            entries = review.frame_files(folder)
            be = backend or _load_recording_backend()
            if entries and be is not None:
                schema = be.schema
                vocab = be.vocab()
                logs = review.picked_actions(frames_root.parent, [folder])
                stream: list[tuple[int, bool, object, bool, int]] = []
                target_frame = None
                for ser, _, auto, frame, actual, action in review.recorded_decisions(folder, entries, be, logs, vocab=vocab):
                    if ser > target_serial:
                        break
                    if ser == target_serial:
                        target_frame = frame
                        break
                    stream.append((int(ser), bool(auto), frame, bool(actual), int(action) if isinstance(action, int) else -1))
                if target_frame is not None and int(target_frame.gvals[schema.G.TOTAL_FLOOR]) == floor:
                    target_ep = int(target_frame.episode_id)
                    for ser, auto, frame, actual, action in stream:
                        if auto or not actual:
                            continue
                        if int(frame.episode_id) != target_ep or int(frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
                            continue
                        if frame.kind not in (schema.Kind.REWARD, schema.Kind.CARD_REWARD):
                            continue
                        if action < 0 or action >= frame.n_actions:
                            continue
                        act_row = frame.table(schema.Table.ACTIONS)[action]
                        if int(act_row[schema.ActionCol.VERB]) != int(schema.Verb.DISCARD_POTION):
                            continue
                        src_row = int(act_row[schema.ActionCol.SRC_ROW])
                        potions = frame.table(schema.Table.POTIONS)
                        slot = int(potions[src_row][schema.PotionCol.SLOT]) if 0 <= src_row < len(potions) else src_row
                        potion_id = ""
                        if 0 <= src_row < len(potions) and hasattr(schema.PotionCol, "POTION_ID"):
                            potion_id = vocab.name("potion", int(potions[src_row][schema.PotionCol.POTION_ID])) or ""
                        timeline.append((
                            (ser, 0, 0),
                            {"kind": "DiscardPotion", "label": potion_id, "index": slot},
                        ))

    timeline.sort(key=lambda item: item[0])
    steps: list[dict] = [st for _, st in timeline]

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
    elif review_category == "route":
        steps.append({
            "kind": "ProceedToMap",
            "label": "",
            "index": -1,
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
    require_non_combat: bool = False,
) -> tuple[list[dict], str]:
    """Extract mid-room Shop/Event/Rest/Treasure prefix steps prior to (target_session, target_serial).

    Returns (steps, error_message). Explicitly refuses unsupported mid-room targets, missing/corrupt
    prefix frames (step_id gaps), and unrecognized actions instead of silently skipping them.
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
    expected_non_auto_serials = {ser for _, ser, _, auto in entries if not auto and ser <= target_serial}

    all_stream: list[tuple[int, bool, object, bool, int]] = []
    seen_decoded_serials: set[int] = set()
    target_frame = None
    for ser, _, auto, frame, actual, action in review.recorded_decisions(folder, entries, be, logs, vocab=vocab):
        if ser > target_serial:
            break
        seen_decoded_serials.add(int(ser))
        if ser == target_serial:
            target_frame = frame
            break
        all_stream.append((int(ser), bool(auto), frame, bool(actual), int(action) if isinstance(action, int) else -1))

    if target_frame is None or int(target_frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
        return [], f"未在第 {floor} 层找到目标实录帧（{target_session}:{target_serial}），无法定位该中途节点。"

    # Explicitly reject unsupported mid-room sub-screens instead of silently falling back to room entry.
    if target_frame.kind in (
        schema.Kind.CARD_SELECT,
        schema.Kind.BUNDLE,
        schema.Kind.CRYSTAL,
        schema.Kind.CONFIRM,
    ):
        return [], "当前版本暂不支持直接快进到局外选牌或子确认界面，请选择该层起点节点重打。"

    target_ep = int(target_frame.episode_id)
    prior_floor_last_serial = max(
        (ser for ser, _, fr, _, _ in all_stream if int(fr.episode_id) == target_ep and int(fr.gvals[schema.G.TOTAL_FLOOR]) < floor),
        default=-1,
    )
    undecodable = sorted(
        s for s in expected_non_auto_serials
        if s > prior_floor_last_serial and s <= target_serial and s not in seen_decoded_serials
    )
    if undecodable:
        return [], f"第 {floor} 层存在解码失败的前序帧 #{undecodable[0]}，无法安全快进该房间。"

    prior_floor_last_step = max(
        (int(fr.step_id) for _, auto, fr, actual, _ in all_stream
         if int(fr.episode_id) == target_ep and int(fr.gvals[schema.G.TOTAL_FLOOR]) < floor and not auto and actual),
        default=None,
    )

    # Filter & validate floor decision chain (P1-1: no silent skipping of missing frames or step_id gaps).
    floor_trace: list[tuple[int, object, int]] = []
    seen_steps: dict[int, tuple[int, int]] = {}
    for ser, auto, frame, actual, action in all_stream:
        if int(frame.episode_id) != target_ep or int(frame.gvals[schema.G.TOTAL_FLOOR]) != floor:
            continue
        if require_non_combat and frame.kind == schema.Kind.COMBAT:
            return [], f"第 {floor} 层包含战斗且缺少战后存档（finished-room.save），无法从进房快进至地图。"
        if auto:
            continue
        if not actual:
            if frame.kind == schema.Kind.MAP:
                continue
            prev_sig = seen_steps.get(int(frame.step_id))
            if prev_sig is not None and prev_sig == (int(frame.kind), int(frame.n_actions)):
                continue
            return [], f"第 {floor} 层前序帧 #{ser}（{_kind_name(schema, frame.kind)}）缺少决策日志，无法安全快进该房间。"
        st_id = int(frame.step_id)
        if st_id in seen_steps:
            return [], f"第 {floor} 层前序帧 #{ser} 存在重复 step_id={st_id}，无法安全快进该房间。"
        if floor_trace and st_id != int(floor_trace[-1][1].step_id) + 1:
            return [], (
                f"第 {floor} 层前序帧 step_id 不连续（#{floor_trace[-1][0]} step={int(floor_trace[-1][1].step_id)} -> "
                f"#{ser} step={st_id}），疑似缺失前序动作，已拒绝快进。"
            )
        seen_steps[st_id] = (int(frame.kind), int(frame.n_actions))
        floor_trace.append((ser, frame, action))

    if prior_floor_last_step is not None:
        first_step = int(floor_trace[0][1].step_id) if floor_trace else int(target_frame.step_id)
        if first_step != prior_floor_last_step + 1:
            return [], (
                f"第 {floor} 层首帧 step_id 与上一层不连续（上一层末步 step={prior_floor_last_step} -> "
                f"本层现存首步 step={first_step}），疑似缺失楼层首帧，已拒绝快进。"
            )
    if floor_trace and int(target_frame.step_id) != int(floor_trace[-1][1].step_id) + 1:
        return [], (
            f"第 {floor} 层末条前序帧与目标帧 step_id 不连续（#{floor_trace[-1][0]} step={int(floor_trace[-1][1].step_id)} -> "
            f"目标 #{target_serial} step={int(target_frame.step_id)}），疑似缺失前序动作，已拒绝快进。"
        )

    if not floor_trace:
        if target_frame.kind == schema.Kind.MAP and require_non_combat:
            return [], f"第 {floor} 层缺少房间前序操作记录，无法直接从进房起点快进至地图。"
        return [], ""

    from shop_branches import ITEM_COLUMNS, removal_purchase, shop_source

    steps: list[dict] = []
    event_keys = _extract_event_choice_keys(run, floor)
    event_idx = 0

    i = 0
    while i < len(floor_trace):
        ser, frame, action = floor_trace[i]
        if action < 0 or action >= frame.n_actions:
            return [], f"第 {floor} 层前序帧 #{ser}（{_kind_name(schema, frame.kind)}）缺少有效动作索引（action={action}），已拒绝快进。"
        act_row = frame.table(schema.Table.ACTIONS)[action]
        verb = int(act_row[schema.ActionCol.VERB])
        src_row = int(act_row[schema.ActionCol.SRC_ROW])

        if verb == int(schema.Verb.DISCARD_POTION):
            potions = frame.table(schema.Table.POTIONS)
            slot = int(potions[src_row][schema.PotionCol.SLOT]) if 0 <= src_row < len(potions) else src_row
            potion_id = ""
            if 0 <= src_row < len(potions) and hasattr(schema.PotionCol, "POTION_ID"):
                potion_id = vocab.name("potion", int(potions[src_row][schema.PotionCol.POTION_ID])) or ""
            steps.append({"kind": "DiscardPotion", "label": potion_id, "index": slot})
            i += 1
            continue

        if frame.kind == schema.Kind.SHOP:
            if verb == int(schema.Verb.CHOOSE_OPTION):
                if removal_purchase(frame, action, vocab):
                    sel_cards, cancelled, next_i = _consume_card_select_sequence(floor_trace, i + 1, schema, vocab)
                    i = next_i
                    if cancelled:
                        continue
                    rem_card = sel_cards[0]["cardId"] if sel_cards else ""
                    rem_upg = sel_cards[0]["upgrade"] if sel_cards else 0
                    steps.append({
                        "kind": "ShopRemoval",
                        "label": "MerchantCardRemovalEntry",
                        "index": src_row,
                        "subLabel": rem_card,
                        "subUpgrade": rem_upg,
                        "cards": sel_cards,
                    })
                    continue
                else:
                    src = shop_source(frame, action)
                    if src is None:
                        return [], f"第 {floor} 层商店前序帧 #{ser} 无法解析目标商品，已拒绝快进。"
                    _, option = src
                    ref_table = int(option[schema.OptionCol.REF_TABLE])
                    ref_row = int(option[schema.OptionCol.REF_ROW])
                    if ref_table not in ITEM_COLUMNS:
                        return [], f"第 {floor} 层商店前序帧 #{ser} 包含不支持的商品类型，已拒绝快进。"
                    _, _, _, id_col, category = ITEM_COLUMNS[ref_table]
                    tbl = frame.table(ref_table)
                    if not (0 <= ref_row < len(tbl)):
                        return [], f"第 {floor} 层商店前序帧 #{ser} 商品索引越界，已拒绝快进。"
                    item_name = vocab.name(category, int(tbl[ref_row][id_col])) or ""
                    if not item_name:
                        return [], f"第 {floor} 层商店前序帧 #{ser} 无法解析商品名称，已拒绝快进。"
                    steps.append({"kind": "ShopBuy", "label": item_name, "index": ref_row})
            elif verb == int(schema.Verb.PROCEED):
                steps.append({"kind": "ProceedToMap", "label": "", "index": -1})
            else:
                return [], f"第 {floor} 层商店前序帧 #{ser} 包含不支持的操作（verb={verb}），已拒绝快进。"
        elif frame.kind == schema.Kind.EVENT:
            if verb == int(schema.Verb.CHOOSE_OPTION):
                key = event_keys[event_idx] if event_idx < len(event_keys) else ""
                event_idx += 1
                sel_cards, cancelled, next_i = _consume_card_select_sequence(floor_trace, i + 1, schema, vocab)
                i = next_i
                if cancelled:
                    continue
                steps.append({"kind": "EventChoose", "label": key, "index": src_row, "cards": sel_cards})
                continue
            elif verb == int(schema.Verb.PROCEED):
                steps.append({"kind": "ProceedToMap", "label": "", "index": -1})
            else:
                return [], f"第 {floor} 层事件前序帧 #{ser} 包含不支持的操作（verb={verb}），已拒绝快进。"
        elif frame.kind == schema.Kind.REST:
            if verb == int(schema.Verb.CHOOSE_OPTION):
                sel_cards, cancelled, next_i = _consume_card_select_sequence(floor_trace, i + 1, schema, vocab)
                i = next_i
                if cancelled:
                    continue
                steps.append({"kind": "RestOption", "label": "", "index": src_row, "cards": sel_cards})
                continue
            elif verb == int(schema.Verb.PROCEED):
                steps.append({"kind": "ProceedToMap", "label": "", "index": -1})
            else:
                return [], f"第 {floor} 层火堆前序帧 #{ser} 包含不支持的操作（verb={verb}），已拒绝快进。"
        elif frame.kind == schema.Kind.TREASURE:
            if verb == int(schema.Verb.OPEN_CHEST):
                steps.append({"kind": "TreasureOpenChest", "label": "", "index": -1})
            elif verb == int(schema.Verb.CHOOSE_OPTION):
                steps.append({"kind": "TreasurePickRelic", "label": "", "index": src_row})
            elif verb == int(schema.Verb.SKIP):
                steps.append({"kind": "TreasureSkipRelic", "label": "", "index": -1})
            elif verb == int(schema.Verb.PROCEED):
                steps.append({"kind": "ProceedToMap", "label": "", "index": -1})
            else:
                return [], f"第 {floor} 层宝箱前序帧 #{ser} 包含不支持的操作（verb={verb}），已拒绝快进。"
        elif frame.kind == schema.Kind.CARD_SELECT:
            return [], f"第 {floor} 层出现孤立选牌帧 #{ser}（缺少触发该选牌的前序操作），已拒绝快进。"
        else:
            return [], f"第 {floor} 层存在尚未支持从进房快进的子界面（{_kind_name(schema, frame.kind)}），请从该层起点节点重打。"
        i += 1

    if target_frame is not None and target_frame.kind == schema.Kind.MAP:
        if not steps or steps[-1]["kind"] != "ProceedToMap":
            steps.append({"kind": "ProceedToMap", "label": "", "index": -1})

    return steps, ""


def _extract_sel_count_cards(frame, schema, vocab) -> list[dict]:
    """Extract confirmed selected cards from CardCol.SEL_COUNT > 0 on a CARD_SELECT frame."""
    if not hasattr(schema.CardCol, "SEL_COUNT"):
        return []
    cards_tbl = frame.table(schema.Table.CARDS)
    out: list[dict] = []
    for row_idx in range(len(cards_tbl)):
        cnt = int(cards_tbl[row_idx][schema.CardCol.SEL_COUNT])
        if cnt <= 0:
            continue
        cid = vocab.name("card", int(cards_tbl[row_idx][schema.CardCol.CARD_ID])) or ""
        upg = int(cards_tbl[row_idx][schema.CardCol.UPGRADE_LEVEL]) if hasattr(schema.CardCol, "UPGRADE_LEVEL") else 0
        if cid:
            for _ in range(cnt):
                out.append({"cardId": cid, "upgrade": upg})
    return out


def _consume_card_select_sequence(
    floor_trace: list[tuple[int, object, int]],
    start_idx: int,
    schema,
    vocab,
) -> tuple[list[dict], bool, int]:
    """Consume any consecutive CARD_SELECT frames starting at start_idx.

    Returns (selected_cards, cancelled, next_idx). Uses CardCol.SEL_COUNT on CONFIRM_SELECTION
    frames so tentative picks that were later deselected are ignored; returns cancelled=True
    if the player cancelled the selection screen.
    """
    idx = start_idx
    if idx >= len(floor_trace) or floor_trace[idx][1].kind != schema.Kind.CARD_SELECT:
        return [], False, idx

    last_picked: list[dict] = []
    confirmed_cards: list[dict] | None = None
    cancelled = False

    while idx < len(floor_trace) and floor_trace[idx][1].kind == schema.Kind.CARD_SELECT:
        _, cs_frame, cs_act = floor_trace[idx]
        idx += 1
        if cs_act < 0 or cs_act >= cs_frame.n_actions:
            continue
        cs_row = cs_frame.table(schema.Table.ACTIONS)[cs_act]
        cs_verb = int(cs_row[schema.ActionCol.VERB])
        if cs_verb == int(schema.Verb.CANCEL):
            cancelled = True
            confirmed_cards = None
            last_picked = []
            break
        elif cs_verb == int(schema.Verb.CONFIRM_SELECTION):
            cancelled = False
            sel = _extract_sel_count_cards(cs_frame, schema, vocab)
            confirmed_cards = sel if sel else list(last_picked)
            break
        elif cs_verb == int(schema.Verb.SELECT_CARD):
            cancelled = False
            cid, upg = _resolve_selected_card(cs_frame, cs_act, schema, vocab)
            if cid:
                last_picked = [{"cardId": cid, "upgrade": upg}]

    final_cards = confirmed_cards if confirmed_cards is not None else last_picked
    return final_cards, cancelled, idx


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
        effective_post_room = post_room
        route_from_entry = False
        candidates = find_room_checkpoints(ckpt_dir, floor, want_finished=post_room)
        if not candidates and post_room and review_category == "route" and eff_session and eff_serial > 0:
            # Non-combat rooms (RestSite, Shop, non-combat Event, Treasure) do not emit finished-room.save
            # in STS2; fall back to room-entry.save and fast-forward the room prefix to the Map screen.
            entry_candidates = find_room_checkpoints(ckpt_dir, floor, want_finished=False)
            if entry_candidates:
                candidates = entry_candidates
                effective_post_room = False
                route_from_entry = True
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

        if effective_post_room:
            rlog = reward_log_path if reward_log_path is not None else (review.OUTPUT / "reward-actions.jsonl")
            room_prefix, rw_err = _extract_reward_prefix_steps(
                rlog, run, floor, eff_session, eff_serial, review_category, frames_root=eff_frames_root
            )
            if rw_err:
                return {"schema": SPEC_SCHEMA, "ok": False, "error": rw_err}
        elif eff_session and eff_serial > 0:
            room_prefix, prefix_err = _extract_shop_and_event_prefix_steps(
                run_path, run, floor, eff_session, eff_serial, review_category,
                frames_root=eff_frames_root, require_non_combat=route_from_entry,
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
            "postRoom": effective_post_room,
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

        # Validate turn-start Advisor frame before using it for expectedState or Advisor handoff:
        # stale prior-floor MAP frames or -auto.bin frames must safely degrade to no-Advisor handoff.
        target_frame_file: Path | None = None
        if target_frame_sess and target_frame_ser > 0:
            if not (eff_session and eff_serial > 0):
                target_frame_file = _validate_turn_start_advisor_frame(
                    eff_frames_root,
                    target_frame_sess,
                    target_frame_ser,
                    floor,
                    boundary_kind,
                    target_turn=int(expected_state["round"]),
                )
                if target_frame_file is None:
                    target_frame_sess = ""
                    target_frame_ser = 0
            else:
                target_frame_file = _find_frame_file(eff_frames_root, target_frame_sess, target_frame_ser)

        # Enrich expectedState with full hand/enemies/potions/relics/piles from the recorded .bin frame
        # only when the target action's serial is uniquely owned by that action (or first in a burst).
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
