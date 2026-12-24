"""Compare the two verified outcomes at the first unclaimed reward.

Imported only after recording selection. Both replay clients (including the
frozen one) pass their observations through the same Advisor interface.
"""
import base64
import hashlib
import uuid

import combat_actions
import combat_replay


def reusable(values):
    # Keep the diagnostic with the replay, but let a later request retry a
    # missing or failed estimate instead of treating it as a complete cache hit.
    return (isinstance(values, dict) and "error" not in values
            and isinstance(values.get("attempt"), str) and bool(values["attempt"])
            and type(values.get("victory")) is bool
            and all(type(values.get(k)) in (float, int) and 0 <= values[k] <= 1 for k in ("player", "ai")))


class Observations:
    """Collect the AI's own inputs without changing its choices or running it twice."""

    def __init__(self, engine, model):
        self.engine = engine
        self.expected = model
        self.frames = []
        self.valid = True

    def __getattr__(self, name):
        return getattr(self.engine, name)

    def infer(self, **kwargs):
        result = self.engine.infer(**kwargs)
        self.valid &= _matching_model(result, self.expected)
        self.frames.append(kwargs["frame_bytes"])
        return result


def _matching_model(result, model):
    return (result.get("ok") is True and result.get("model") == model
            and not result.get("character_mismatch") and result.get("reset_flags") == 134216475)


def _victory(run, floor, attempt, journal):
    acts = run.get("map_point_history") or []
    if run.get("win") is not True or floor != sum(map(len, acts)):
        return False
    if journal is not None:
        if combat_actions.confirmed_victory(run, {floor: [attempt]}, journal=journal):
            return True
    elif acts and acts[-1]:
        # The frozen analyzer predates terminal victory points. Require the
        # recorded end and the last official boss room to agree, including HP.
        last = acts[-1][-1]
        rooms, stats = last.get("rooms") or [], last.get("player_stats") or []
        if (run.get("was_abandoned") is False and len(run.get("players") or []) == 1
                and run.get("killed_by_encounter") in (None, "NONE.NONE")
                and last.get("map_point_type") == "boss" and rooms and rooms[-1].get("room_type") == "boss"
                and str(rooms[-1].get("model_id") or "").startswith("ENCOUNTER.")
                and len(stats) == 1 and stats[0].get("current_hp") == attempt["end"]["hp"] > 0
                and all(row and row.get("seed") == run.get("seed") and row.get("start") == run.get("start_time")
                        and row.get("floor") == floor and row.get("act") == len(acts) - 1
                        and row.get("attempt") == attempt["attempt"] for row in (attempt.get("begin"), attempt["end"]))):
            return True
    raise ValueError("未核实最终首领战的结算")


def _estimate(observed, replay, steps, floor, victory):
    hp = (replay.get("finalSnapshot") or {}).get("hp")
    won = replay.get("combatWon")
    if (not replay.get("combatFinished") or type(won) is not bool
            or type(hp) is not int or won != (hp > 0)):
        raise ValueError("战斗结果与剩余生命不符")
    if not won or victory:
        return float(won)

    from spire import schema
    from spire.proto import parse_frame
    encoded = replay.get("rewardFrame")
    if not encoded:
        raise ValueError("未取得领取奖励前的画面")
    raw = base64.b64decode(encoded, validate=True)
    frame = parse_frame(raw, verify_hashes=True)
    seats = frame.table(schema.Table.SEATS)
    if (frame.kind != schema.Kind.REWARD or frame.gvals[schema.G.IN_COMBAT]
            or frame.gvals[schema.G.TOTAL_FLOOR] != floor or len(seats) != 1
            or int(seats[0, schema.SeatCol.HP]) != hp):
        raise ValueError("战后奖励画面与结算不符")

    # Snapshot precisely before this observation, using only this branch's history.
    engine = observed.engine
    boundary = len(steps)
    frames = steps + [dict(frame=encoded, action=-1)]
    context = combat_replay.build_turn_contexts(engine, frames, capture_steps={boundary})[boundary]
    game = "post-combat-" + uuid.uuid4().hex
    try:
        prev = combat_replay.install_context(engine, game, context)
        result = engine.infer(req_id=boundary + 1, game=game, frame_bytes=raw, prev_action=prev, peek=True)
        q = result.get("pwin")
        if not _matching_model(result, observed.expected) or type(q) not in (int, float) or not 0 <= q <= 1:
            raise ValueError("战后模型或估值未核实")
        return float(q)
    finally:
        combat_replay.cleanup_context(engine, game)


def compare(run, floor, attempt, journal, baseline, takeover, observed):
    end = attempt.get("end") or {}
    if (not attempt.get("attempt") or attempt.get("floor") != floor
            or type(end.get("won")) is not bool or end["won"] is not baseline.get("combatWon")
            or end.get("hp") != (baseline.get("finalSnapshot") or {}).get("hp")
            or not end["won"] and not combat_actions.confirmed_death(run, {floor: [attempt]})):
        raise ValueError("实战结算未核实")
    player = baseline.get("stepFrames") or []
    actions = [(t["turn"], a["row"]) for t in takeover["turns"] for a in t["actions"]]
    if (not player or not actions or not observed.valid or len(actions) != len(observed.frames)
            or len(actions) != takeover.get("modelSteps")
            or [s["action"] for s in player] != baseline.get("resolvedHostActions")
            or baseline.get("openingDigest") != hashlib.sha256(observed.frames[0][64:]).hexdigest().upper()):
        raise ValueError("双方开局、模型或操作序列未核实")
    ai = [dict(turn=t, action=row, frame=base64.b64encode(raw).decode("ascii"))
          for (t, row), raw in zip(actions, observed.frames)]
    victory = _victory(run, floor, attempt, journal)
    return dict(attempt=attempt["attempt"], victory=victory,
                player=_estimate(observed, baseline, player, floor, victory),
                ai=_estimate(observed, takeover, ai, floor, victory))
