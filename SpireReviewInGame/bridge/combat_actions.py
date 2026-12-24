"""Load committed combat action logs and validate supported game modes."""
from __future__ import annotations

import json
from pathlib import Path


_MODE_LABELS = {
    "blitz": "极速模式 (Blitz)",
    "daily": "每日挑战 (Daily)",
    "dread": "恐惧模式 (Dread)",
    "custom": "自定义模式 (Custom)",
}


def unsupported_run_reason(run: dict) -> str:
    """Return a clear Chinese reason if SpireNet does not support this run mode, else ''."""
    if not isinstance(run, dict):
        return ""
    players = run.get("players") or []
    if len(players) > 1:
        return "当前模型仅支持单人标准模式，暂不支持多人联机对局。"
    mode = str(run.get("game_mode") or "standard").strip().lower()
    modifiers = [m for m in (run.get("modifiers") or []) if m]
    ascension = run.get("ascension")
    is_custom = bool(run.get("custom"))
    if mode and mode != "standard":
        label = _MODE_LABELS.get(mode, mode)
        return f"当前模型仅支持单人标准模式，暂不支持 {label} 对局。"
    if modifiers:
        return f"当前模型不支持带自定义词条的对局（共 {len(modifiers)} 项词条）。"
    if is_custom and ascension != 10:
        return "当前模型仅支持无词条标准对局或 A10 自定义种子对局。"
    return ""


def _matches_run(record: dict, seed: str, start: int | None) -> bool:
    if seed and record.get("seed") != seed:
        return False
    if start is not None and record.get("start") not in (None, 0, start):
        return False
    return True


def load(path: Path, run: dict) -> dict[int, list[dict]]:
    """
    Load combat-actions.jsonl for one run, grouped by floor.

    Returns {floor: [attempt_dict, ...]} in chronological order.
    Each attempt_dict has:
      attempt: str (combatAttemptId)
      combat: int
      act: int
      floor: int
      begin: dict | None
      end: dict | None
      won: bool
      actions: list[dict]  (sorted by seq, strictly committed actions)
      relic_evidence: dict | None
    """
    if not path.is_file():
        return {}
    seed = str(run.get("seed") or "")
    start = run.get("start_time")
    attempts_by_id: dict[str, dict] = {}
    order: list[str] = []

    with path.open("r", encoding="utf-8-sig") as stream:
        for raw in stream:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or not _matches_run(rec, seed, start):
                continue
            attempt_id = str(rec.get("attempt") or "")
            if not attempt_id:
                continue
            entry = attempts_by_id.get(attempt_id)
            if entry is None:
                entry = {
                    "attempt": attempt_id,
                    "combat": int(rec.get("combat") or 0),
                    "act": int(rec.get("act") if rec.get("act") is not None else -1),
                    "floor": int(rec.get("floor") if rec.get("floor") is not None else -1),
                    "begin": None,
                    "end": None,
                    "won": False,
                    "actions": [],
                    "relic_evidence": None,
                }
                attempts_by_id[attempt_id] = entry
                order.append(attempt_id)

            kind = rec.get("type")
            if kind == "combat_begin":
                entry["begin"] = rec
                if rec.get("floor") is not None:
                    entry["floor"] = int(rec["floor"])
                if rec.get("act") is not None:
                    entry["act"] = int(rec["act"])
                if rec.get("relicEvidence") is not None:
                    entry["relic_evidence"] = rec["relicEvidence"]
            elif kind == "combat_end":
                entry["end"] = rec
                if rec.get("won"):
                    entry["won"] = True
            elif kind == "action":
                entry["actions"].append(rec)
            elif kind == "relic_bar":
                entry.setdefault("relic_frames", []).append(rec)

    by_floor: dict[int, list[dict]] = {}
    for attempt_id in order:
        entry = attempts_by_id[attempt_id]
        if entry["begin"] is None:
            continue
        entry["actions"].sort(key=lambda a: (int(a.get("seq") or 0), int(a.get("time") or 0)))
        fl = entry["floor"]
        if fl >= 0:
            by_floor.setdefault(fl, []).append(entry)
    return by_floor


def final_attempt(attempts: list[dict]) -> dict | None:
    """Return the final (post-SL) combat attempt for a floor."""
    if not attempts:
        return None
    return attempts[-1]


def confirmed_death(run: dict, by_floor: dict[int, list[dict]]) -> dict | None:
    """Require both the official defeat and the matching final combat's explicit end."""
    if (run.get("win") is not False or run.get("was_abandoned") is not False
            or len(run.get("players") or []) != 1):
        return None
    acts = run.get("map_point_history") or []
    killer = run.get("killed_by_encounter")
    if not acts or not acts[-1] or not isinstance(killer, str) or not killer.startswith("ENCOUNTER."):
        return None
    last = acts[-1][-1]
    rooms, stats = last.get("rooms") or [], last.get("player_stats") or []
    if (not rooms or rooms[-1].get("model_id") != killer or len(stats) != 1
            or type(stats[0].get("current_hp")) is not int or stats[0]["current_hp"] != 0):
        return None

    return _final_combat(run, by_floor, won=False)


def confirmed_victory(run: dict, by_floor: dict[int, list[dict]], *, journal=None) -> dict | None:
    """A won fight is terminal only at the last boss of a completed solo run."""
    if (run.get("win") is not True or run.get("was_abandoned") is not False
            or len(run.get("players") or []) != 1 or run.get("killed_by_encounter") not in (None, "NONE.NONE")):
        return None
    acts = run.get("map_point_history") or []
    if not acts or not acts[-1]:
        return None
    last = acts[-1][-1]
    rooms, stats = last.get("rooms") or [], last.get("player_stats") or []
    if (last.get("map_point_type") != "boss" or not rooms or rooms[-1].get("room_type") != "boss"
            or not str(rooms[-1].get("model_id") or "").startswith("ENCOUNTER.") or len(stats) != 1
            or type(stats[0].get("current_hp")) is not int or stats[0]["current_hp"] <= 0):
        return None
    attempt = _final_combat(run, by_floor, won=True)
    if not attempt:
        return None
    # The history includes later healing. Only an audited journal can account for it.
    if journal is None:
        return attempt if attempt["end"]["hp"] == stats[0]["current_hp"] else None
    if journal.confirm_victory(run, attempt, rooms[-1]["model_id"], stats[0]["current_hp"]):
        return attempt
    return None


def _final_combat(run, by_floor, *, won):
    acts = run["map_point_history"]
    floor = sum(map(len, acts))
    attempt = final_attempt(by_floor.get(floor, []))
    if not attempt or attempt.get("won") is not won or not attempt.get("attempt"):
        return None
    end = attempt.get("end") or {}
    # A missing end also leaves attempt["won"] false. The recorder uses -1 for unknown HP.
    if (end.get("won") is not won or type(end.get("hp")) is not int
            or (end["hp"] <= 0 if won else end["hp"] != 0)):
        return None
    if won and "maxHp" in end and (type(end["maxHp"]) is not int or end["hp"] > end["maxHp"]):
        return None
    seed, start = run.get("seed"), run.get("start_time")
    if not seed or type(start) is not int or start <= 0:
        return None
    for record in (attempt.get("begin") or {}, end):
        if (record.get("seed") != seed or record.get("start") != start
                or record.get("act") != len(acts) - 1 or record.get("floor") != floor
                or record.get("attempt") != attempt["attempt"]):
            return None
    return attempt
