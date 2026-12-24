"""A single deck target is a child of its opening operation, never a second timeline point."""
from collections import Counter
from statistics import fmean

import review


def options(frame, s):
    if frame.kind != s.Kind.CARD_SELECT or frame.gvals[s.G.IN_COMBAT]:
        return []
    if (frame.gvals[s.G.SEL_MIN], frame.gvals[s.G.SEL_MAX], frame.gvals[s.G.SEL_COUNT]) != (1, 1, 0):
        return []
    sub = s.CardSelectSub
    if frame.gvals[s.G.KIND_SUB] not in (sub.DECK_UPGRADE, sub.DECK_REMOVAL, sub.DECK_TRANSFORM,
                                         sub.DECK_ENCHANT, sub.DECK_GENERIC):
        return []
    return [i for i, action in enumerate(frame.table(s.Table.ACTIONS))
            if action[s.ActionCol.VERB] == s.Verb.SELECT_CARD]


def labels(frame, legal, s, vocab, names):
    actions = frame.table(s.Table.ACTIONS)
    cards = frame.table(s.Table.CARDS)
    result = {}
    for i in legal:
        label = review.card_action_name(frame, actions[i], s, vocab, names)
        if label:
            card = cards[actions[i, s.ActionCol.SRC_ROW]]
            enchant = review.vocab_label(vocab, "enchantment", card[s.CardCol.ENCHANT_ID], names)
            if enchant and card[s.CardCol.ENCHANT_ID] > 0:
                label += f" · {enchant}"
        result[i] = label or f"卡牌 #{i + 1}"
    repeats = Counter(result.values())
    return {i: label if repeats[label] == 1 else f"{label}（选项 {i + 1}）" for i, label in result.items()}


def policy(result, legal):
    # Only the highest-weight legal target, not 'cancel' or a second policy recommendation.
    return next((a["row"] for a in result.get("actions", ())
                 if not a.get("banned") and a.get("row") in legal), None)


def summarize(scores, picked, ai, titles, status, conservative, conditional):
    """Compare means, never the winners of individual random draws."""
    rows = [dict(label=titles[i], action=i, played=i == picked, ai=i == ai,
                 win=fmean(values), replay_samples=len(values),
                 death_samples=getattr(values, "death_samples", 0)) for i, values in scores.items()]
    rows.sort(key=lambda r: r["win"], reverse=True)
    loss = None
    if picked is not None:
        if len(scores) == 1 and len(titles) > 1:
            status = "uncompared"
        elif status == "stable":
            loss = rows[0]["win"] - fmean(scores[picked])
        elif conservative is not None:
            status, loss = "conservative", conservative
    return dict(targets=rows, target_count=len(titles), target_comparison=status,
                target_loss=loss, conditional=conditional)
