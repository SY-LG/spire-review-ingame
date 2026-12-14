"""Reconstruct room estimates from raw probe events without importing the solver."""
from collections import defaultdict
from hashlib import sha256
from math import log2, sqrt
from statistics import fmean, stdev


BOUNDARIES = (4, 8, 16, 32)


def _series(draws, source, row):
    """Use the public seed schedule, never the order in which workers finished."""
    n = len(draws)
    if n not in BOUNDARIES or row["replay_samples"] != n:
        raise ValueError(f"{row['label']} 实际样本 {n} 组，报告 {row['replay_samples']} 组")
    result = []
    for i in range(n):
        seed = int.from_bytes(sha256(f"{source}:{i}".encode()).digest()[:8], "little")
        if not draws.get(seed):
            raise ValueError(f"{row['label']} 第 {i + 1} 组缺少种子 {seed} 或模拟失败")
        result.append(draws[seed])
    return result


def _advantage(a, b, alternatives):
    differences = [x[0] - y[0] for x, y in zip(a, b)]
    half = len(differences) // 2
    if fmean(differences[:half]) <= 0 or fmean(differences[half:]) <= 0:
        return 0.
    penalty = (3. + log2(alternatives) / 4) * stdev(differences) / sqrt(len(differences))
    return max(0., fmean(differences) - max(.001, penalty))


def _average(draws):
    return fmean(value for value, _ in draws)


def _stable(series, *, require_margin=False):
    # Each draw includes its entire trajectory. A tie in final scores alone
    # cannot authorize stopping after four samples.
    if not require_margin and all(all(x == draws[0] for x in draws) for draws in series.values()):
        return True
    best = max(series, key=lambda i: _average(series[i]))
    return len(series[best]) >= 8 and all(
        _advantage(series[best], draws, len(series) - 1) > 0
        for action, draws in series.items() if action != best)


def _verify(series, rows, state, loss, *, targets=0, staged=False, independent=False):
    n = len(next(iter(series.values())))
    for row in rows:
        draws = series[row["action"]]
        if len(draws) != n:
            raise ValueError(f"{row['label']} 样本未与其他选项配对")
        actual = _average(draws)
        if actual != row["win"]:
            raise ValueError(f"{row['label']} 样本均值 {actual!r}，报告 {row['win']!r}")
    # Independent menus can stop as soon as they stabilize. Shared menus may
    # need further draws to stay paired with a parent or another child.
    if independent:
        for k in BOUNDARIES:
            if k < n and _stable({a: seq[:k] for a, seq in series.items()}):
                raise ValueError(f"第 {k} 组已可停止，却模拟了 {n} 组")
    selected = next((r["action"] for r in rows if r["played"]), None)
    stable = _stable(series, require_margin=staged and n > 4)
    expected = "stable" if stable else "uncertain"
    expected_loss = None
    if not stable and n != 32:
        raise ValueError(f"第 {n} 组仍有波动却已停止")
    if selected is not None:
        if targets > 1 and len(series) == 1:
            expected = "uncompared"
        elif stable and targets:
            expected_loss = max(map(_average, series.values())) - _average(series[selected])
        elif not stable and len(series) >= 3:
            gain = max(_advantage(seq, series[selected], len(series) - 1)
                       for action, seq in series.items() if action != selected)
            if gain > 0:
                expected, expected_loss = "conservative", gain
    if (state, loss) != (expected, expected_loss):
        raise ValueError(f"比较结论与损失应为 {(expected, expected_loss)}，报告为 {(state, loss)}")
    return stable


def _check_point(point, events):
    source = point["review_source"]
    rows = point["choice_results"]
    parents, children = defaultdict(dict), defaultdict(dict)
    prefixes = set()
    for (context, serial, prefix, index, seed, fork, target), result in events:
        if target:
            if not prefix or fork not in (None, len(prefix) - 1):
                raise ValueError("目标缺少父操作或分叉点错误")
            draws = children[prefix[-1], fork is None, index]
            prefixes.add(tuple(prefix[:-1]))
        else:
            if fork is not None:
                raise ValueError("父操作分叉点错误")
            draws = parents[index]
            prefixes.add(tuple(prefix))
        if seed in draws:
            raise ValueError(f"动作 {index} 重复模拟种子 {seed}")
        draws[seed] = result
    if len(prefixes) != 1 or set(parents) != {r["action"] for r in rows}:
        raise ValueError("操作样本缺失、动作集合或动作前缀错误")
    raw = {r["action"]: _series(parents[r["action"]], source, r) for r in rows}
    n = len(next(iter(raw.values())))
    if any(len(seq) != n for seq in raw.values()) or (n < 32 and not _stable(raw)):
        raise ValueError(f"操作未配对或过早停止于第 {n} 组")
    effective = raw.copy()
    menus = {}
    for row in rows:
        options = row.get("targets")
        if not options:
            continue
        action, conditional = row["action"], row["conditional"]
        origin = f"{source}:target:{action}" if conditional else source
        cards = {}
        for card in options:
            i = card["action"]
            if card["ai"] and not conditional:
                # The parent followed the AI's policy on this same menu.
                if any(len(path) < 2 or path[1][0] != i for _, path in raw[action]):
                    raise ValueError(f"{row['label']} 父操作未走 AI 首选目标 {i}")
                samples = parents[action]
            else:
                samples = children.pop((action, conditional, i), {})
            cards[i] = _series(samples, origin, card)
            if not conditional and len(cards[i]) != n:
                raise ValueError(f"{row['label']} 目标样本与父操作未配对")
        stable = _verify(cards, options, row["target_comparison"], row["target_loss"],
                         targets=row["target_count"], independent=conditional)
        if not conditional:
            menus[action] = cards
            if stable:
                # Use the complete series of one best card, never per-seed maxima.
                effective[action] = max(cards.values(), key=_average)
    for action, conditional, card in children:
        # A later sample may reveal a different menu. Obsolete shared draws
        # cannot enter the new conditional comparison or the parent average.
        row = next((x for x in rows if x["action"] == action), None)
        if row is None or conditional or (row.get("targets") and not row["conditional"]):
            raise ValueError(f"操作 {action} 多出未使用的目标 {card}")
    conditional_menu = any(row.get("conditional") for row in rows)
    if menus and not conditional_menu and not children:
        # A shared comparison may extend a stable parent, but only up to
        # the earliest boundary where all layers were simultaneously stable.
        for k in BOUNDARIES:
            if k >= n:
                break
            prefix = {a: seq[:k] for a, seq in raw.items()}
            if not _stable(prefix):
                continue
            for action, group in menus.items():
                candidates = {i: seq[:k] for i, seq in group.items()}
                if not _stable(candidates):
                    break
                prefix[action] = max(candidates.values(), key=_average)
            else:
                if _stable(prefix, require_margin=k > 4):
                    raise ValueError(f"操作和目标在第 {k} 组已可共同停止")
    _verify(effective, rows, point["comparison"], point.get("conservative_loss"),
            staged=bool(menus) or conditional_menu,
            independent=not menus and not conditional_menu and not children)


def validate_samples(report, events) -> list[str]:
    """Validate final-path scored choices. Rolled-back and failed jobs may have partial traces."""
    errors = []
    grouped = defaultdict(list)
    native, inference = set(), set()
    try:
        for kind, _, key, value in events:
            if kind == "_score_branch":
                grouped[key[0], key[1]].append((key, value))
            elif kind == "_native" and value:
                native.add((tuple(key[1]), key[2], key[3], *value))
            elif kind == "evaluate" and ":native:" in key[0]:
                inference.add((key[0], key[1], key[2], key[-1], value[1]))
        for samples in grouped.values():
            for (ctx, serial, prefix, index, seed, fork, _), draw in samples:
                if draw is None:
                    continue
                score, path = draw
                if not 0 <= score <= 1 or not path or path[0][0] != index:
                    errors.append(f"{ctx} 种子 {seed} 分支分数或首动作无效")
                    continue
                actions = list(prefix)
                split = len(prefix) if fork is None else fork
                for action, digest, relic in path:
                    actions.append(action)
                    if native and (tuple(actions), split, seed, digest, relic) not in native:
                        errors.append(f"{ctx} 种子 {seed} 轨迹 {actions} 未匹配重放证据")
                if inference and (ctx, serial, path[-1][0], path[-1][1], score) not in inference:
                    errors.append(f"{ctx} 种子 {seed} 末帧未匹配模型分数")
        for p in report["points"]:
            if p.get("review_kind") != "choice" or p.get("comparison") not in ("stable", "uncertain", "conservative"):
                continue
            session, before = p["review_source"].rsplit(":", 1)
            context = f"{session}:floor:{p['floor']}:native:{before}"
            try:
                _check_point(p, grouped[context, p["serial"]])
            except ValueError as exc:
                errors.append(f"第 {p['floor']} 层 {p.get('stage', '')}（{p['review_source']}）{exc}")
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        errors.append(f"分支样本数据不完整或格式无效 {exc}")
    return errors
