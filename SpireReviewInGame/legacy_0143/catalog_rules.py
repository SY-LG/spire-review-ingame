"""Classify catalog entries by what they do, so branch valuation never keys on specific ids.

The review has to rebuild the state after a choice it did not see.  That is only safe
when every owned relic behaves the same way for the alternative as it did for the real
choice.  Rather than keeping a hand-written list of "known" relics (which silently goes
stale whenever the game adds one), read the relic's own description from the catalog and
ask whether it reacts to a card being added to the deck.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

_MARKUP = re.compile(r"\[/?[a-zA-Z0-9_]+\]")
_TEMPLATE = re.compile(r"\{[^{}]*\}")
#: ``{Cards:plural:card|cards}`` hides the noun the description is talking about; keep
#: the plural word instead of dropping the whole placeholder.
_PLURAL = re.compile(r"\{[^{}]*:plural:([^{}|]*)\|([^{}]*)\}")

#: Descriptions that make a relic react when a card enters the deck.  The added card can
#: be upgraded, enchanted, copied, or trigger HP/gold; all of them change the state in a
#: way the alternative frame cannot reproduce from the real one.
CARD_ADD_PATTERNS = tuple(map(re.compile, (
    r"\bwhenever you add\b",
    r"\bwhen you add\b",
    r"\bcards? you add\b",
    r"\badd (?:one )?additional cop(?:y|ies)\b",
    r"\bwhenever you (?:obtain|gain) a card\b",
)))

#: Reactions that depend on *which* card is added (type, block, keywords).  A reaction
#: without one of these clues only depends on "a card was added", so the real choice's
#: state already tells us what will happen to every alternative.
CARD_ADD_CONDITION = re.compile(
    r"\b(?:attack|skill|power)\b|\bthat gains\b|\bif\b|\bwhile\b|\bunless\b|\bwith\b")


def plain_text(text: object) -> str:
    """Lower-case description with UI markup and template placeholders removed."""
    plural_words = _PLURAL.sub(r"\2", str(text or ""))
    without_markup = _MARKUP.sub("", plural_words)
    without_templates = _TEMPLATE.sub(" ", without_markup)
    return re.sub(r"\s+", " ", without_templates).strip().lower()


def relic_changes_card_on_add(catalog, relic_id: int) -> bool | None:
    """Whether a relic reacts to a card being added to the deck.

    ``None`` means the catalog has no usable description for the relic; callers must
    treat that as unsafe rather than guessing.
    """
    if catalog is None:
        return None
    record = catalog.entry("relic", int(relic_id))
    if not isinstance(record, Mapping):
        return None
    text = plain_text(record.get("text"))
    if not text:
        return None
    return any(pattern.search(text) for pattern in CARD_ADD_PATTERNS)


def card_add_effect(catalog, relic_id: int) -> bool | str | None:
    """Classify a relic's reaction to a card being added.

    ``False``: no reaction; ``"count"``: reacts to any added card, so the real choice
    already produced the same reaction for every alternative; ``"conditional"``: the
    reaction depends on the card's own properties and cannot be copied; ``None``: the
    catalog has no description, which callers must treat as unsafe.
    """
    changes = relic_changes_card_on_add(catalog, relic_id)
    if changes is not True:
        return changes
    text = plain_text(catalog.entry("relic", int(relic_id)).get("text"))
    return "conditional" if CARD_ADD_CONDITION.search(text) else "count"
