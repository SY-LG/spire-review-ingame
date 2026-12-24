"""Per-turn combat visible-state fingerprinting, cache identity, and combat diff analysis."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

import combat_replay
import review
import room_replay


COMBAT_CACHE_SCHEMA = 9


def _card_key(card: dict) -> tuple:
    raw_vars = card.get("vars") or {}
    norm_vars = tuple(sorted((str(k), str(v)) for k, v in raw_vars.items()))
    return (
        card.get("card") or "",
        int(card.get("level") or 0),
        int(card.get("cost") or 0),
        card.get("enchant") or "",
        int(card.get("enchantAmount") or 0),
        norm_vars,
    )


def _card_seq(pile: list[dict] | None) -> list[tuple]:
    return [_card_key(c) for c in (pile or ())]


def _card_multiset(pile: list[dict] | None) -> Counter:
    return Counter(_card_key(c) for c in (pile or ()))


def _powers_key(powers: list[dict] | None) -> list[tuple]:
    items = [(p.get("id") or "", int(p.get("amount") or 0)) for p in (powers or ())]
    items.sort()
    return items


def _intents_key(intents: list[dict] | None) -> list[tuple]:
    return [
        (
            it.get("type") or "",
            it.get("name") or "",
            int(it.get("damage") if it.get("damage") is not None else -1),
            int(it.get("hits") or 0),
        )
        for it in (intents or ())
    ]


def _enemies_key(enemies: list[dict] | None) -> list[tuple]:
    out = []
    for e in enemies or ():
        out.append((
            e.get("slot") or "",
            e.get("model") or "",
            int(e.get("hp") or 0),
            int(e.get("maxHp") or 0),
            int(e.get("block") or 0),
            bool(e.get("alive")),
            tuple(_powers_key(e.get("powers"))),
            tuple(_intents_key(e.get("intents"))),
        ))
    return out


def _allies_key(allies: list[dict] | None) -> list[tuple]:
    out = []
    for a in allies or ():
        out.append((
            a.get("model") or "",
            int(a.get("hp") or 0),
            int(a.get("maxHp") or 0),
            int(a.get("block") or 0),
            bool(a.get("alive")),
            tuple(_powers_key(a.get("powers"))),
        ))
    return out


def _orbs_key(orbs: list[dict] | None) -> list[tuple]:
    return [
        (o.get("id") or "", int(o.get("passive") or 0), int(o.get("evoke") or 0))
        for o in (orbs or ())
    ]


def _relic_digest(snap: dict) -> str:
    ev = snap.get("relicEvidence") or {}
    if isinstance(ev, dict) and ev.get("digest"):
        return str(ev["digest"])
    return ""


def diff_post_turn_states(
    player_snap: dict | None,
    model_snap: dict | None,
    *,
    player_ended: bool = False,
    model_ended: bool = False,
    player_won: bool | None = None,
    model_won: bool | None = None,
) -> tuple[bool, list[str]]:
    """
    Compare visible post-turn combat state between player and model.

    Rules (verified against STS2 v0.115.0):
    - Lethal equivalence: if both ended combat on this turn with the same win/loss outcome,
      skip transient combat fields (block/energy/powers/enemies/combat piles) and compare only
      persistent out-of-combat state (hp, maxHp, gold, potions, relicEvidence, deck).
    - drawPile & hand are strictly order-sensitive; discardPile & exhaustPile are multiset (order-insensitive).
    - Card DynamicVars, enemy intents, and RelicEvidence digest are included; RNG counters are excluded.
    """
    reasons: list[str] = []
    if player_ended != model_ended:
        reasons.append("combat_ended")
        return True, reasons
    if player_ended and model_ended and player_won != model_won:
        reasons.append("combat_outcome")
        return True, reasons
    if not player_snap or not model_snap:
        return True, ["missing_snapshot"]

    # Persistent out-of-combat fields (always compared)
    for field in ("hp", "maxHp", "gold"):
        if int(player_snap.get(field) or 0) != int(model_snap.get(field) or 0):
            reasons.append(field)
    if list(player_snap.get("potions") or ()) != list(model_snap.get("potions") or ()):
        reasons.append("potions")
    if _relic_digest(player_snap) != _relic_digest(model_snap):
        reasons.append("relics")
    if _card_multiset(player_snap.get("deck")) != _card_multiset(model_snap.get("deck")):
        reasons.append("deck")

    # Lethal equivalence: stop here when both finished combat with the same outcome
    if player_ended and model_ended:
        return bool(reasons), reasons

    # Transient in-combat fields
    for field in ("block", "energy", "stars", "orbCapacity"):
        if int(player_snap.get(field) or 0) != int(model_snap.get(field) or 0):
            reasons.append(field)
    if _orbs_key(player_snap.get("orbs")) != _orbs_key(model_snap.get("orbs")):
        reasons.append("orbs")
    if _powers_key(player_snap.get("powers")) != _powers_key(model_snap.get("powers")):
        reasons.append("powers")
    if _allies_key(player_snap.get("allies")) != _allies_key(model_snap.get("allies")):
        reasons.append("allies")
    if _enemies_key(player_snap.get("enemies")) != _enemies_key(model_snap.get("enemies")):
        reasons.append("enemies")

    # Piles: drawPile & hand strictly ordered; discardPile & exhaustPile order-insensitive
    p_draw, m_draw = _card_seq(player_snap.get("drawPile")), _card_seq(model_snap.get("drawPile"))
    if p_draw != m_draw:
        if Counter(p_draw) == Counter(m_draw):
            reasons.append("drawPile_order")
        else:
            reasons.append("drawPile")
    if _card_seq(player_snap.get("hand")) != _card_seq(model_snap.get("hand")):
        reasons.append("hand")
    if _card_multiset(player_snap.get("discardPile")) != _card_multiset(model_snap.get("discardPile")):
        reasons.append("discardPile")
    if _card_multiset(player_snap.get("exhaustPile")) != _card_multiset(model_snap.get("exhaustPile")):
        reasons.append("exhaustPile")

    return bool(reasons), reasons


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def actions_sha256(actions: list[dict]) -> str:
    payload = json.dumps(actions, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_cache_identity(
    *,
    run_hash: str,
    floor: int,
    checkpoint_hash: str,
    action_prefix_hash: str,
    from_turn: int,
    max_turns: int,
    model_hash: str,
    mode: str = "takeover",
    replay_revision: int = room_replay.REVISION,
) -> dict:
    return {
        "schema": COMBAT_CACHE_SCHEMA,
        "mode": mode,
        "runHash": run_hash,
        "floor": int(floor),
        "checkpointHash": checkpoint_hash,
        "actionPrefixHash": action_prefix_hash,
        "fromTurn": int(from_turn),
        "maxTurns": int(max_turns),
        "modelHash": model_hash,
        "replayRevision": int(replay_revision),
    }


def cache_path_for(identity: dict, cache_dir: Path | None = None) -> Path:
    root = cache_dir or (review.OUTPUT / "combat-cache" / "journal-0150")
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return root / f"{digest}.json"


def load_cached(identity: dict, cache_dir: Path | None = None) -> dict | None:
    path = cache_path_for(identity, cache_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("identity") != identity:
        return None
    if data.get("status") != "completed":
        return None
    return data


def save_cached(identity: dict, payload: dict, *, status: str = "completed", cache_dir: Path | None = None) -> Path:
    """Single-writer atomic write with WinError 5 retry backoff."""
    path = cache_path_for(identity, cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"identity": identity, "status": status, "result": payload}
    raw = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".combat-cache-", suffix=".tmp", delete=False) as tf:
            tmp_path = Path(tf.name)
            tf.write(raw)
        for attempt in range(20):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                return path
            except PermissionError:
                if attempt == 19:
                    raise
                sleep(0.05)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return path


def card_signature(frame, schema, card_row: int) -> tuple | None:
    """Complete mechanical card signature from binary frame (Table.CARDS + Table.VARS slice)."""
    cards = frame.table(schema.Table.CARDS)
    if card_row < 0 or card_row >= len(cards):
        return None
    row = cards[card_row]
    var_off = int(row[schema.CardCol.VAR_OFF])
    var_cnt = int(row[schema.CardCol.VAR_CNT])
    vars_tbl = frame.table(schema.Table.VARS)
    vc = schema.VarCol
    # Exclude OWNER_TABLE and OWNER_ROW positional references so identical hand copies match
    var_slice = tuple(
        (
            int(vars_tbl[i][vc.TARGET_ROW]),
            int(vars_tbl[i][vc.VAR_ID]),
            int(vars_tbl[i][vc.SHOWN]),
            int(vars_tbl[i][vc.BASE]),
            int(vars_tbl[i][vc.ENCHANTED]),
            int(vars_tbl[i][vc.FLAGS]),
        )
        for i in range(var_off, min(len(vars_tbl), var_off + var_cnt))
    )
    # Exclude POS / LINK_ROW / SEL_COUNT positional fields so identical hand copies match
    return (
        int(row[schema.CardCol.CARD_ID]),
        int(row[schema.CardCol.UPGRADE_LEVEL]),
        int(row[schema.CardCol.ENERGY_COST]),
        int(row[schema.CardCol.COST_FLAGS]),
        int(row[schema.CardCol.STAR_COST]),
        int(row[schema.CardCol.KEYWORD_BITS]),
        int(row[schema.CardCol.ENCHANT_ID]),
        int(row[schema.CardCol.ENCHANT_AMOUNT]),
        int(row[schema.CardCol.ENCHANT_STATUS]),
        int(row[schema.CardCol.AFFLICTION_ID]),
        int(row[schema.CardCol.AFFLICTION_AMOUNT]),
        int(row[schema.CardCol.REPLAY_COUNT]),
        int(row[schema.CardCol.HAND_FLAGS]),
        var_slice,
    )


def is_identical_card_choice(frame, schema, played_row: int, ai_row: int) -> bool:
    """Return True when player and AI play mechanically identical hand cards onto the same target."""
    actions = frame.table(schema.Table.ACTIONS)
    if not (0 <= played_row < len(actions) and 0 <= ai_row < len(actions)):
        return False
    a_p, a_m = actions[played_row], actions[ai_row]
    if int(a_p[schema.ActionCol.VERB]) != int(schema.Verb.PLAY_CARD):
        return False
    if int(a_m[schema.ActionCol.VERB]) != int(schema.Verb.PLAY_CARD):
        return False
    if int(a_p[schema.ActionCol.TGT_ROW]) != int(a_m[schema.ActionCol.TGT_ROW]):
        return False
    sig_p = card_signature(frame, schema, int(a_p[schema.ActionCol.SRC_ROW]))
    sig_m = card_signature(frame, schema, int(a_m[schema.ActionCol.SRC_ROW]))
    return sig_p is not None and sig_p == sig_m


def _combat_action_equiv_key(frame, schema, action_row: int):
    actions = frame.table(schema.Table.ACTIONS)
    if not (0 <= action_row < len(actions)):
        return ("row", action_row)
    a = actions[action_row]
    if int(a[schema.ActionCol.VERB]) != int(schema.Verb.PLAY_CARD):
        return ("row", action_row)
    sig = card_signature(frame, schema, int(a[schema.ActionCol.SRC_ROW]))
    if sig is None:
        return ("row", action_row)
    return ("play", int(a[schema.ActionCol.TGT_ROW]), sig)


def merge_identical_combat_top(frame, schema, alternatives, chosen: int, label_for, prob_fn, *, limit: int = 3) -> tuple[list[dict], bool]:
    """Show the highest-weight legal copy of each play, retaining the player's marker."""
    rows = _merged_rows(frame, schema, alternatives, chosen, prob_fn)[:limit]
    identical = bool(rows and rows[0]["played"] and rows[0]["option"]["row"] != chosen)
    for row in rows:
        option = row.pop("option")
        row["label"] = label_for(option["row"], option)
    return rows, identical


def _merged_rows(frame, schema, alternatives, chosen, prob_fn):
    # Rank individual actions first. Stable ordering keeps Advisor's tie-break and
    # the representative's label, weight and estimate all from the same action.
    ranked = []
    for option in alternatives:
        index = option.get("row")
        if type(index) is not int or index < 0 or option.get("banned"):
            continue
        ranked.append((option, prob_fn(option.get("prob"))))
    ranked.sort(key=lambda pair: pair[1] if pair[1] is not None else -1, reverse=True)
    chosen_key = _combat_action_equiv_key(frame, schema, chosen) if type(chosen) is int and chosen >= 0 else None
    by_key = {}
    seen = set()
    for option, prob in ranked:
        index = option["row"]
        if index in seen:
            continue
        seen.add(index)
        key = _combat_action_equiv_key(frame, schema, index)
        existing = by_key.get(key)
        if existing is not None:
            existing.setdefault("copy_probs", [existing["prob"]]).append(prob)
            continue
        by_key[key] = dict(option=option, prob=prob, win=prob_fn(option.get("win")), played=key == chosen_key)
    return list(by_key.values())


def _model_choice_label(frame, schema, vocab, names, index):
    text = review.action_label(frame, index, schema, vocab, names)
    row = frame.table(schema.Table.ACTIONS)[index]
    verb = row[schema.ActionCol.VERB]
    if verb not in (schema.Verb.PLAY_CARD, schema.Verb.USE_POTION):
        return text
    enemies = frame.table(schema.Table.CREATURES)
    target = int(row[schema.ActionCol.TGT_ROW])
    col = schema.CreatureCol
    if not 0 <= target < len(enemies) or enemies[target][col.KIND] != schema.CreatureKind.ENEMY:
        return text
    def name(creature):
        return review.vocab_label(vocab, "monster", creature[col.MODEL_ID], names) or "未识别的敌人"
    target_name = name(enemies[target])
    if verb == schema.Verb.USE_POTION or " → " not in text:
        text += " → " + target_name
    # Number duplicate enemies in the same order as the pre-action panel.
    same = [i for i, creature in enumerate(enemies)
            if creature[col.KIND] == schema.CreatureKind.ENEMY and name(creature) == target_name]
    return text + (f" #{same.index(target) + 1}" if len(same) > 1 else "")


def model_recommendations(frame, schema, vocab, names, candidates, chosen, actual):
    """Use the same single-action ranking as the real hand. Keep both confirmed picks."""
    if not 0 <= chosen < frame.n_actions:
        raise ValueError("AI 操作不在当前画面中")
    rows = _merged_rows(frame, schema, candidates, chosen, review.probability)
    top = []
    for rank, row in enumerate(rows):
        index = row["option"]["row"]
        if index >= frame.n_actions:
            raise ValueError("AI 备选操作不在当前画面中")
        played = actual is not None and (actual == index or is_identical_card_choice(frame, schema, actual, index))
        if rank >= 3 and not row["played"] and not played:
            continue
        item = dict(label=_model_choice_label(frame, schema, vocab, names, index), prob=row["prob"])
        if "copy_probs" in row:
            item["copy_probs"] = row["copy_probs"]
        if row["played"]:
            item["ai"] = True
        if played:
            item["played"] = True
        top.append(item)
    return top


def analyze_combat_turns(
    save_path: Path,
    recorded_actions: list[dict],
    client: combat_replay.CombatReplayClient,
    engine,
    *,
    attempt: dict | None = None,
    frames_root: Path | None = None,
    event_actions: list[int] | None = None,
    event_choice_keys: list[str] | None = None,
    disabled_melted: list[dict] | None = None,
    on_turn_done=None,
    check_cancelled=None,
) -> dict:
    """Run verified baseline + per-turn isolated model replay (max_turns=1) with inherited inference context."""
    baseline, base_ms = client.run_baseline(
        save_path,
        recorded_actions,
        event_actions=event_actions,
        event_choice_keys=event_choice_keys,
        disabled_melted=disabled_melted,
        capture_frames=True,
    )
    gate = combat_replay.verify_baseline(
        baseline,
        attempt=attempt,
        frames_root=frames_root,
    )
    if not gate["ok"]:
        return {
            "ok": False,
            "error": gate["error"] or "player baseline replay failed",
            "baseline": baseline,
            "gate": gate,
            "turns": [],
        }

    return compare_verified_turns(
        save_path, recorded_actions, client, engine, baseline, base_ms,
        event_actions=event_actions, event_choice_keys=event_choice_keys, disabled_melted=disabled_melted,
        on_turn_done=on_turn_done, check_cancelled=check_cancelled,
    )


def compare_verified_turns(
    save_path, recorded_actions, client, engine, baseline, base_ms, *,
    event_actions=None, event_choice_keys=None, disabled_melted=None, on_turn_done=None, check_cancelled=None,
):
    """Each simulated turn inherits the player's history, never the whole-fight AI history."""
    turn_contexts = combat_replay.build_turn_contexts(engine, baseline.get("stepFrames") or [])
    player_frames = combat_replay.player_frame_index(baseline.get("stepFrames"))
    turn_snaps_raw = baseline.get("turnStartSnapshots") or {}
    turns = sorted(int(k) for k in turn_snaps_raw.keys())
    player_final = baseline.get("finalSnapshot")
    player_won = baseline.get("combatWon")

    # Group recorded player actions by round
    player_actions_by_turn: dict[int, list[dict]] = {}
    for a in recorded_actions:
        r = int(a.get("round") or 0)
        player_actions_by_turn.setdefault(r, []).append(a)

    turn_results = []
    diff_count = 0
    for idx, t in enumerate(turns):
        if check_cancelled is not None:
            check_cancelled()
        is_last_player_turn = (idx == len(turns) - 1)
        if is_last_player_turn:
            p_post = player_final
            p_ended = True
        else:
            p_post = turn_snaps_raw.get(str(turns[idx + 1]))
            p_ended = False

        turn_ctx = turn_contexts.get(t)
        if t > 1 and turn_ctx is None:
            raise RuntimeError(f"缺少第 {t} 回合推理上下文，无法执行逐回合对比。")

        res, dt_ms = client.run_takeover(
            save_path,
            recorded_actions,
            engine,
            from_turn=t,
            max_turns=1,
            event_actions=event_actions,
            event_choice_keys=event_choice_keys,
            disabled_melted=disabled_melted,
            initial_context=turn_ctx,
            player_frames=player_frames,
            check_cancelled=check_cancelled,
        )
        m_ended = bool(res.get("combatFinished")) and not bool(res.get("stoppedAtTurnLimit"))
        m_post = res.get("finalSnapshot") if m_ended else res.get("postTurnSnapshot")
        m_won = res.get("combatWon") if m_ended else None

        turn_ok = bool(res.get("ok"))
        turn_error = res.get("error")
        if turn_ok:
            is_diff, reasons = diff_post_turn_states(
                p_post,
                m_post,
                player_ended=p_ended,
                model_ended=m_ended,
                player_won=player_won if p_ended else None,
                model_won=m_won,
            )
            if reasons == ["missing_snapshot"]:
                # Missing snapshot means unverifiable, NOT a real gameplay divergence;
                # mark turn failed so it is excluded from diffTurns and never cached as completed.
                turn_ok = False
                turn_error = "missing_snapshot"
                is_diff = False
        else:
            is_diff, reasons = False, ["takeover_error:" + str(turn_error or "unknown")]

        if turn_ok and is_diff:
            diff_count += 1

        model_turn_actions = []
        for tlog in res.get("turns") or ():
            if int(tlog.get("turn") or 0) == t:
                model_turn_actions = tlog.get("actions") or []
                break

        entry = {
            "turn": t,
            "ok": turn_ok,
            "error": turn_error,
            "isDiff": is_diff,
            "reasons": reasons,
            "playerEnded": p_ended,
            "modelEnded": m_ended,
            "modelWon": m_won,
            "playerHpAfter": (p_post or {}).get("hp"),
            "modelHpAfter": (m_post or {}).get("hp"),
            "playerActions": player_actions_by_turn.get(t, []),
            "modelActions": model_turn_actions,
            "elapsedMs": round(dt_ms, 1),
        }
        turn_results.append(entry)
        if on_turn_done is not None:
            on_turn_done(entry, len(turn_results), len(turns))

    return {
        "ok": all(tr["ok"] for tr in turn_results),
        "baselineMs": round(base_ms, 1),
        "totalTurns": len(turns),
        "diffTurns": diff_count,
        "playerWon": player_won,
        "playerFinalHp": (player_final or {}).get("hp"),
        "turnStartSnapshots": turn_snaps_raw,
        "turns": turn_results,
    }
