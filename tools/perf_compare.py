"""Independent checks for completed, uncached reviews. No production imports.

The raw report contains the inputs to the in-game choice ranking, not the
ranking itself. Recompute it here, keeping actual outcomes out of expected loss.
Per-draw confidence and stopping decisions require the separate replay trace.
"""
from math import isfinite


def _where(row):
    if not isinstance(row, dict):
        return ""
    parts = []
    if "floor" in row:
        parts.append(f"第 {row['floor']} 层")
    parts.extend(str(x) for x in (row.get("id"), row.get("stage") or row.get("label")) if x)
    if "action" in row:
        parts.append(f"动作 {row['action']}")
    return "（" + " · ".join(parts) + "）" if parts else ""


def compare_reports(reference, candidate) -> list[str]:
    """Strict JSON comparison, including ordering, type and all metric fields."""
    errors = []

    def walk(left, right, path):
        if len(errors) >= 30:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            for k in sorted(left.keys() | right.keys()):
                if path == "$" and k == "saved_at":
                    continue
                if k not in left or k not in right:
                    errors.append(f"{path}.{k} " + ("新增字段" if k in right else "缺少字段"))
                else:
                    walk(left[k], right[k], f"{path}.{k}")
        elif isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
            if len(left) != len(right):
                errors.append(f"{path} 数量 {len(left)} → {len(right)}")
            for i, (a, b) in enumerate(zip(left, right)):
                walk(a, b, f"{path}[{i}]{_where(a)}")
        elif type(left) is not type(right) or left != right:
            errors.append(f"{path} 基准 {repr(left)[:120]}，候选 {repr(right)[:120]}")

    walk(reference, candidate, "$")
    return errors


def _prob(value):
    return type(value) in (int, float) and 0 <= value <= 1 and isfinite(value)


def _unique_played(rows):
    if any(type(x.get("played")) is not bool for x in rows):
        raise ValueError("实选标记缺失或类型有误")
    played = [x for x in rows if x["played"]]
    if len(played) != 1:
        raise ValueError(f"应有唯一实选，实际 {len(played)} 个")
    return played[0]


def _ordered(rows):
    if any(not _prob(r.get("win")) for r in rows):
        raise ValueError("胜率缺失或越界")
    if any(a["win"] < b["win"] for a, b in zip(rows, rows[1:])):
        raise ValueError("结果未按胜率降序")


def _paired(rows):
    actions = [r.get("action") for r in rows]
    if (any(type(a) is not int or a < 0 for a in actions)
            or len(set(actions)) != len(actions)):
        raise ValueError("动作编号重复或无效")
    counts = [x.get("replay_samples") for x in rows]
    if any(type(n) is not int or n not in (4, 8, 16, 32) for n in counts) or len(set(counts)) != 1:
        raise ValueError(f"样本未成对或未在合法边界停止 {counts}")


def _loss(rows, played, state, conservative):
    gap = max(x["win"] for x in rows) - played["win"]
    if state == "conservative":
        # The exact margin requires the raw paired samples. The report alone
        # still proves that a gain above the unadjusted gap is impossible.
        if (len(rows) < 3 or rows[0]["replay_samples"] != 32
                or not _prob(conservative) or not 0 < conservative <= gap + 1e-12):
            raise ValueError("保守损失超出实选差距或样本不足")
        return conservative
    if conservative is not None:
        raise ValueError("无保守结论却存在保守损失")
    if state == "stable":
        return gap
    if state == "uncertain" and rows[0]["replay_samples"] == 32:
        return None
    raise ValueError(f"比较结论与样本不符 {state!r}")


def _targets(option):
    rows = option.get("targets", [])
    count = option.get("target_count", 0)
    if not rows and not count:
        return
    if type(count) is not int or not 0 < len(rows) <= count:
        raise ValueError("合法目标数与已评估目标数不符")
    _ordered(rows)
    _paired(rows)
    ai = [r for r in rows if r.get("ai") is True]
    if len(ai) != 1 or any(type(r.get("ai")) is not bool or type(r.get("played")) is not bool for r in rows):
        raise ValueError("目标的 AI 首选或实选标记错误")
    state = option["target_comparison"]
    loss = option.get("target_loss")
    if not option["conditional"]:
        expected = rows[0] if state == "stable" else ai[0]
        if option["win"] != expected["win"] or option["replay_samples"] != expected["replay_samples"]:
            raise ValueError("操作与同一局面下的目标估值或样本数不一致")
    if not option["played"]:
        if any(r["played"] for r in rows) or loss is not None:
            raise ValueError("未选操作含有实选目标或选牌损失")
        return
    played = _unique_played(rows)
    if len(rows) == 1 and count > 1:
        if state != "uncompared" or loss is not None:
            raise ValueError("只评估一个目标时不能确认选牌损失")
        return
    expected = _loss(rows, played, state, loss if state == "conservative" else None)
    if loss != expected or (loss is not None and not _prob(loss)):
        raise ValueError(f"选牌损失应为 {expected!r}，报告为 {loss!r}")


def _choice_loss(point):
    rows = point["choice_results"]
    route = point["review_kind"] == "route"
    if not rows:
        # Some mandatory continuations have no alternatives.
        if route or point.get("comparison") in ("stable", "uncertain", "conservative"):
            raise ValueError("有比较结论或路线却没有选项")
        return None
    chosen = _unique_played(rows)
    if point.get("replay_status") or all(r.get("win") is None for r in rows):
        if any(r.get("win") is not None for r in rows) or point.get("comparison") in ("stable", "conservative"):
            raise ValueError("重放不完整却使用了估值")
        return None
    _ordered(rows)
    if not _prob(point.get("pwin")) or not _prob(point.get("review_before")):
        raise ValueError("备选已估值但缺少操作前后胜率")
    if route:
        if chosen["win"] != point["pwin"]:
            raise ValueError("实选路线胜率与节点不一致")
        return rows[0]["win"] - chosen["win"]
    _paired(rows)
    for option in rows:
        try:
            _targets(option)
        except ValueError as exc:
            raise ValueError(_where(option) + str(exc)) from exc
    operation = _loss(rows, chosen, point["comparison"], point.get("conservative_loss"))
    if operation is None or not chosen.get("targets"):
        return operation
    # If the card comparison was inconclusive, only a known operation loss counts.
    return operation + (chosen["target_loss"] or 0)


def choice_ranking(report):
    """Positive choice losses in descending order, preserving chronological ties."""
    ranked = []
    for p in report["points"]:
        if p.get("review_kind") in ("choice", "route") and _prob(p.get("review_before")) and _prob(p.get("pwin")):
            loss = _choice_loss(p)
            if loss is not None and loss > 0:
                ranked.append((p["id"], loss))
    return sorted(ranked, key=lambda item: -item[1])


def _drops(rows, combat):
    """Recompute curve or combat drops from consecutive comparable frames."""
    result = []
    for left, right in zip(rows, rows[1:]):
        if any(left[k] != right[k] for k in ("continuity", "model")):
            continue
        if combat:
            if not left["combat"] or not left["chosen"] or left["session"] != right["session"]:
                continue
            if left["floor"] != right["floor"] or (right["combat"] and left["won"] != right["won"]):
                continue
        if _prob(left["pwin"]) and _prob(right["pwin"]) and left["pwin"] > right["pwin"]:
            result.append((left["id"], right["id"], left["pwin"], right["pwin"], left["pwin"] - right["pwin"]))
    return sorted(result, key=lambda row: -row[-1])


def validate_report(report) -> list[str]:
    """Check invariants without relying on agreement between two implementations."""
    errors = []
    path = "整局"
    try:
        if report.get("replay_failure") or report.get("cancelled"):
            return ["整局重放中断或取消"]
        if not report["points"] or not report["decisions"] or not report["model"]:
            return ["缺少节点、决策或模型"]
        frames = {}
        seen = set()
        for row in report["decisions"]:
            path = "决策" + _where(row)
            if row["id"] in frames or row["id"] != f"{row['session']}:{row['serial']}":
                errors.append(path + " 重复或错误的录制编号")
            frames[row["id"]] = row
            if not _prob(row["pwin"]) or row["model"] not in report["model"] or row["model"] == "Advisor 对局日志":
                errors.append(path + " 缺少模型估值或胜率越界")
            for option in row["top"]:
                if any(option.get(k) is not None and not _prob(option[k]) for k in ("prob", "win")):
                    errors.append(path + _where(option) + " 推荐概率或胜率越界")
        for p in report["points"]:
            path = "节点" + _where(p)
            if p["id"] in seen:
                errors.append(path + " 节点重复")
            seen.add(p["id"])
            source = frames[p.get("review_source", p["id"])]
            if source["floor"] != p["floor"] or source["session"] != p["session"]:
                errors.append(path + " 楼层或录制来源不符")
            if p["pwin"] is not None and not _prob(p["pwin"]):
                errors.append(path + " 节点胜率越界")
            if p.get("review_before") is not None and source["pwin"] != p["review_before"]:
                errors.append(path + " 操作前胜率与决策不符")
            kind = p.get("review_kind")
            if kind == "choice":
                end = f"{p['session']}:{p['serial']}"
                if source["choice_status"] != "completed" or source["choice_result"] != end or end not in frames:
                    errors.append(path + " 选择尚未完成或结算画面错误")
            elif kind == "route" and source["route_options"] != p["choice_results"]:
                errors.append(path + " 路线与对应地图决策不符")
            elif kind == "fight" and p["battle"]["actual_win"] != p["pwin"]:
                errors.append(path + " 战斗结算与节点胜率不符")
            elif kind is None and source["pwin"] != p["pwin"]:
                errors.append(path + " 入口胜率与对应画面不符")
            if kind in ("choice", "route"):
                try:
                    _choice_loss(p)
                    if p.get("initial"):
                        _choice_loss({**p, **p["initial"]})
                except ValueError as exc:
                    errors.append(path + " " + str(exc))
        for key, rows in (("combat_drops", report["decisions"]), ("run_drops", report["points"])):
            path = key
            actual = [(r["id"], r["after"], r["before"], r["value"], r["loss"]) for r in report[key]]
            if _drops(rows, key == "combat_drops") != actual:
                errors.append(key + " 降幅、动作配对或排名不符")
        if [p["battle"] for p in report["points"] if p.get("review_kind") == "fight"] != report["battles"]:
            errors.append("战斗汇总与节点明细不符")
    except (KeyError, TypeError, IndexError, AttributeError, ValueError) as exc:
        errors.append(f"{path} 数据不完整或类型错误 {exc}")
    return errors
