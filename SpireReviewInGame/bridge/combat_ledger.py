"""One committed action per (combat attempt, seq). Observations only enrich that list."""
from collections import Counter, defaultdict
from itertools import groupby

import combat_actions
import review


def key(record):
    return record.get("session"), record.get("serial")


def observed_input(frame, index, schema, vocab):
    """Keep the machine-readable choice until the ledger has been joined. Never compare labels."""
    if not 0 <= index < frame.n_actions:
        return {}

    def known_id(category, token):
        if vocab is not None and token >= 2:
            try:
                return vocab.name(category, int(token))
            except (KeyError, IndexError):
                pass
        return None

    row = frame.table(schema.Table.ACTIONS)[index]
    verb = schema.Verb(int(row[schema.ActionCol.VERB])).name
    fields = {"verb": verb}
    source, target = int(row[schema.ActionCol.SRC_ROW]), int(row[schema.ActionCol.TGT_ROW])
    if verb == "PLAY_CARD" and source >= 0:
        card = frame.table(schema.Table.CARDS)[source]
        fields["upgradeLevel"] = int(card[schema.CardCol.UPGRADE_LEVEL])
        fields["cardId"] = known_id("card", card[schema.CardCol.CARD_ID])
    if verb in ("USE_POTION", "DISCARD_POTION") and source >= 0:
        potion = frame.table(schema.Table.POTIONS)[source]
        fields["slot"] = int(potion[schema.PotionCol.SLOT])
        fields["potionId"] = known_id("potion", potion[schema.PotionCol.POTION_ID])
    if verb in ("PLAY_CARD", "USE_POTION"):
        fields["targetEnemyPos"] = -1
        if target >= 0:
            creature = frame.table(schema.Table.CREATURES)[target]
            if creature[schema.CreatureCol.KIND] == schema.CreatureKind.ENEMY:
                fields["targetEnemyPos"] = int(creature[schema.CreatureCol.POS])
                fields["targetModel"] = known_id("monster", creature[schema.CreatureCol.MODEL_ID])
    return fields


def matches(action, row):
    observed = row.get("_observed_input", {})
    verb = observed.get("verb", row.get("decision_verb"))
    if action["verb"] == "choice_result":
        return verb in ("SELECT_CARD", "CONFIRM_SELECTION", "SKIP")
    if verb != action["verb"].upper():
        return False
    data = action.get("data") or {}
    return all(data[field] == value for field, value in observed.items()
               if field != "verb" and value is not None and data.get(field) not in (None, ""))


def _label(action, names):
    data = action.get("data") or {}
    verb = action["verb"]
    if verb == "choice_result":
        cards = data.get("combatCards") or data.get("canonicalCards") or ()
        picked = [review.model_title(names, "card", c["cardId"]) for c in cards
                  if isinstance(c, dict) and c.get("cardId")]
        return "确认选牌" + (" " + "、".join(picked) if picked else "")
    label = review.VERBS.get(verb.upper(), verb)
    if data.get("cardId"):
        label += " " + review.model_title(names, "card", data["cardId"]) + ("+" if data.get("upgradeLevel") else "")
    if data.get("potionId"):
        label += " " + review.model_title(names, "potion", data["potionId"])
    if data.get("targetEnemyPos") is not None and data["targetEnemyPos"] >= 0 and data.get("targetModel"):
        label += " → " + review.model_title(names, "monster", data["targetModel"]) + f" #{data['targetEnemyPos'] + 1}"
    return label


def _choice_before_pwin(observations, final):
    """A turn row covers the whole submitted choice, including edits before confirmation."""
    picker = final.get("_picker")
    if picker is None or not final.get("model") or final.get("pwin") is None:
        return None
    first = final
    for row in reversed(observations):
        if row.get("observation") == "relic_counter":
            continue
        if (row.get("_picker") != picker or row["round"] != final["round"]
                or row["session"] != final["session"] or row["model"] != final["model"]):
            return None
        first = row
    # A confirmation frame with cards already marked is not an opening estimate.
    return first.get("pwin") if first.get("_selected_count") == 0 else None


def attach_relic_history(rows, attempt):
    """Join public relic events to hands within one attempt, in decision order."""
    start = (attempt.get("begin") or {}).get("relicStart") or {}
    entries = {(e["pos"], e["id"]): e for e in start.get("entries", [])}
    triggers, lost, last_armed = {}, set(), {}

    def observe(events):
        for event in events or ():
            item = event["pos"], event["id"]
            if item not in entries:
                continue
            if event.get("lost"):
                lost.add(item)
            if "triggerTurn" in event:
                triggers[item] = event["triggerTurn"]

    observe(start.get("events"))
    pending = defaultdict(list)
    for frame in attempt.get("relic_frames", ()):
        if (frame.get("floor") == attempt["floor"] and frame.get("attempt") == attempt["attempt"]
                and frame.get("session") and (frame.get("serial") or 0) > 0):
            pending[frame["session"]].append(frame)
    for changes in pending.values():
        changes.sort(key=lambda frame: frame["serial"], reverse=True)

    can_gain_gold = False
    for i, row in enumerate(rows):
        # Replayed steps may share a serial or have none. Only a real poll can
        # establish a new recorded trigger. Carry evidence across intervening steps.
        if not row.get("reconstructed"):
            changes = pending.get(row.get("session"))
            while changes and changes[-1]["serial"] <= (row.get("serial") or 0):
                observe(changes.pop().get("events"))
        context = row.get("context") or {}
        inv = context.get("inventory")
        if not inv or inv.get("relics") is None:
            continue
        can_gain_gold |= bool(inv.get("canGainGold"))
        turn = inv.get("playerTurn")
        relics = []
        for relic in inv["relics"]:
            item = relic["pos"], relic["id"]
            r = dict(relic)
            if item in entries:
                entry = entries[item]
                r["start"] = dict(spent=entry["spent"], amount=entry.get("amount"),
                                  afterRest=entry.get("afterRest"))
                if item in triggers:
                    r["triggerTurn"] = triggers[item]
                if item in lost:
                    r["lost"] = True
            # An unset bit alone is ambiguous. Keep the last positive observation
            # for this instance so the display can respect its reset interval.
            if r.get("armed") and turn and turn > 0:
                last_armed[item] = turn
            elif r.get("armed") is False and item in last_armed:
                r["lastArmedTurn"] = last_armed[item]
            relics.append(r)
        state = dict(inv, relics=relics, canGainGold=can_gain_gold, marked=start.get("marked"))
        rows[i] = dict(row, context=dict(context, inventory=state))


class Plan:
    """Build the final attempt in ledger order, including inputs before the first poll."""
    def __init__(self, attempts, rows, names):
        self.attempt = attempt = combat_actions.final_attempt(attempts)
        self.reloaded = len(attempts) > 1
        self.actions = actions = attempt["actions"]
        self.floor = attempt["floor"]
        self.names = names
        self.resolved = {}
        self.failures = {}
        self.by_key = defaultdict(list)
        for i, action in enumerate(actions):
            self.by_key[key(action)].append(i)
        # combat_begin and zero-serial actions may still carry the abandoned session.
        # Never bind a zero to the preceding room or manufacture an Advisor serial.
        refs = [a for a in actions if a.get("session") and (a.get("serial") or 0) > 0]
        begin, end = attempt.get("begin") or {}, attempt.get("end") or {}
        session = refs[0]["session"] if refs else end.get("session")
        low = begin.get("serial", 0) if begin.get("session") == session else 0
        high = end.get("serial") if end.get("session") == session else None
        self.source = [r for r in rows if r["combat"] and r["floor"] == self.floor and r["session"] == session
                       and low < r["serial"] and (high is None or r["serial"] <= high)]
        self.session = session if self.source else f"combat-{attempt['attempt']}"
        self.won = self.source[0]["won"] if self.source else 0
        counts = Counter(map(key, self.source))
        self.anchors = {key(r): r for r in self.source if counts[key(r)] == 1}
        self.auxiliary = {}
        self.invalid = any(a.get("seq") != i or a.get("floor") != self.floor
                           or a.get("attempt") != attempt["attempt"] for i, a in enumerate(actions, 1))
        if self.invalid:
            self.failures = dict.fromkeys(range(len(actions)), "战斗操作序号缺失或重复")
        elif (any(a["session"] != session for a in refs)
              or any(a["serial"] > b["serial"] for a, b in zip(refs, refs[1:]))):
            self.invalid = True
            self.failures = dict.fromkeys(range(len(actions)), "战斗录制会话或画面顺序不一致")

    def bind(self):
        """Reserve all direct observations before asking the host for any missing inputs."""
        if self.invalid:
            return
        for ref, offsets in self.by_key.items():
            row = self.anchors.get(ref)
            if not row or len(offsets) != 1:
                continue
            i = offsets[0]
            action = self.actions[i]
            if row["round"] != action["round"] or not matches(action, row):
                continue
            if row["automatic"] and not row["chosen"]:
                verb = row.get("_observed_input", {}).get("verb", row.get("decision_verb"))
                label = "确认选牌" if verb == "CONFIRM_SELECTION" else _label(action, self.names)
                row = dict(row, chosen=label + "（唯一可选）", decision_verb=verb, top=[])
            if row["chosen"] and row.get("pwin") is not None:
                self.resolved[i] = row

    def gaps(self):
        """Consecutive missing observations have one pair of real boundaries, even across serials."""
        for missing, indices in groupby(range(len(self.actions)),
                                        lambda i: key(self.actions[i]) not in self.anchors):
            if missing:
                yield list(indices)

    def anchored_gaps(self):
        """A shared frame needs replay even if its first action looks like a match."""
        return {ref: indices for ref, indices in self.by_key.items()
                if ref in self.anchors and indices[0] not in self.resolved}

    def identity(self, i):
        return f"combat/{self.attempt['attempt']}/action/{i + 1}"

    def _unvalued(self, i, reason):
        a = self.actions[i]
        begin = self.attempt.get("begin") or {}
        data = a.get("data") or {}
        row = dict(id=self.identity(i), session=self.session, serial=0, step=0,
                   floor=self.floor, act=self.attempt["act"] + 1, won=self.won, round=a["round"],
                   combat=True, kind="CARDSELECT" if a["verb"] == "choice_result" else "COMBAT",
                   decision_verb=a["verb"].upper(), chosen=_label(a, self.names), automatic=False,
                   hp=a.get("hp"), max_hp=begin.get("maxHp"), gold=None, pwin=None, predicted_hp=None,
                   model="", top=[], observation="action_only", incomplete_group=True, replay_status=reason)
        if a["verb"] == "use_potion" and data.get("potionId"):
            row["used_potion"] = review.model_title(self.names, "potion", data["potionId"])
        return row

    def render(self, errors, *, preview=False):
        # A picker can have edits/confirmations in addition to its single committed
        # result. Keep those observations, but do not count them as ledger actions.
        extra = iter(r for r in self.source if key(r) not in self.by_key)
        pending = next(extra, None)
        rows = []
        missing = defaultdict(list)
        for i, action in enumerate(self.actions):
            start = len(rows)
            while pending and pending["serial"] < (action.get("serial") or 0):
                r = self.auxiliary.get(pending["id"], pending)
                if r["kind"] == "CARDSELECT" or r.get("observation"):
                    rows.append(r)
                pending = next(extra, None)
            row = self.resolved.get(i)
            if row is None:
                reason = "正在核对实战操作" if preview else self.failures.get(i, "缺少可核实的实战局面")
                row = self._unvalued(i, reason)
                missing[action["round"], reason].append(action["seq"])
            committed = dict(row, combat_seq=action["seq"], combat_attempt=self.attempt["attempt"])
            if action["verb"] == "choice_result":
                committed["choice_before_pwin"] = _choice_before_pwin(rows[start:], row)
            rows.append(committed)
        if self.reloaded and rows:
            rows[0] = dict(rows[0], reloaded=True)
        if not self.invalid:
            attach_relic_history(rows, self.attempt)
        if not preview:
            for (turn, reason), seqs in missing.items():
                labels = "、".join(map(str, seqs))
                errors.append(f"第 {self.floor} 层第 {turn} 回合，战斗操作 {labels} 已记录，无法估值（{reason}）。")
        return rows


def merge(rows, plans, errors, *, preview=False):
    """Replace each recorded fight once, including floors with no Advisor combat rows."""
    plans = list(plans)
    blocks = {p.floor: p.render(errors, preview=preview) for p in plans}
    # A reload may be preceded by more non-combat events on the same floor.
    # Insert at the final attempt's first observation, not at an abandoned fight.
    starts = {p.floor: p.source[0]["id"] for p in plans if p.source}
    remaining = sorted(blocks, reverse=True)
    result = []
    for row in rows:
        floor = row["floor"]
        while remaining and remaining[-1] < floor:
            result.extend(blocks[remaining.pop()])
        if row["combat"] and floor in blocks:
            if remaining and remaining[-1] == floor and starts.get(floor, row["id"]) == row["id"]:
                result.extend(blocks[remaining.pop()])
            continue
        result.append(row)
    for floor in reversed(remaining):
        result.extend(blocks[floor])
    return result
