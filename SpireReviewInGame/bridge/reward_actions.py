"""Completed reward transactions and exact recording-frame identities."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path


def reward_kind(name):
    return "specialcard" if name == "special_card" else name


def special_upgrade(item):
    """None means unproven, distinct from a verified level zero."""
    key, cards = item.get("id"), item.get("cards")
    if (not isinstance(key, str) or not key.strip() or not isinstance(cards, list) or len(cards) != 1
            or not isinstance(cards[0], dict) or cards[0].get("id") != key):
        return None
    value = cards[0].get("upgrade")
    return value if type(value) is int and 0 <= value <= 2147483647 else None


def special_title(item, names):
    from review import model_title
    if not item.get("id"):
        return "未识别卡牌"
    level = special_upgrade(item)
    suffix = "（等级未核实）" if level is None else "+" * level if level <= 3 else f"+{level}"
    return model_title(names, "card", item.get("id")) + suffix


class DecisionFrame:
    """A normal parsed OBS frame plus the independently recorded save-state identity."""
    def __init__(self, frame, digest, raw_sha):
        self.frame = frame
        self.relic_digest = digest
        self.raw_sha = raw_sha

    def __getattr__(self, name):
        return getattr(self.frame, name)


def certified_frame(frame, evidence, backend, vocab=None):
    from branch_frames import pack
    schema = backend.schema
    if not evidence or frame.gvals[schema.G.IN_COMBAT] or frame.gvals[schema.G.N_SEATS] != 1:
        return frame
    ids, counters, digest = (evidence.get(k) for k in ("ids", "counters", "digest"))
    if not isinstance(digest, str) or len(digest) != 64 or not isinstance(ids, list) or not isinstance(counters, list):
        return frame
    rows = frame.table(schema.Table.RELICS)
    owned = [r for r in rows if r[schema.RelicCol.ZONE] == schema.ItemZone.OWNED]
    vocab = vocab if vocab is not None else backend.vocab()
    if vocab is None or len(owned) != len(ids) or len(ids) != len(counters):
        return frame
    changes = {}
    seen = set()
    for r in owned:
        pos = int(r[schema.RelicCol.POS])
        if pos in seen or not 0 <= pos < len(ids) or vocab.name("relic", int(r[schema.RelicCol.RELIC_ID])) != ids[pos]:
            return frame
        seen.add(pos)
        raw, stable = int(r[schema.RelicCol.COUNTER]), counters[pos]
        if type(stable) is not int or (raw < 0) != (stable < 0):
            return frame
        if raw != stable:
            changes[pos] = stable
    raw_sha = hashlib.sha256(frame.payload).hexdigest().upper()
    if changes:
        tables = {k: frame.table(k).copy() for k in schema.Table}
        for r in tables[schema.Table.RELICS]:
            pos = int(r[schema.RelicCol.POS])
            if r[schema.RelicCol.ZONE] == schema.ItemZone.OWNED and pos in changes:
                r[schema.RelicCol.COUNTER] = changes[pos]
        frame = backend.decode(pack(frame, tables))
    return DecisionFrame(frame, digest, raw_sha)


def load(path, run):
    frames, claims, seen = {}, [], set()
    try:
        stream = Path(path).open(encoding="utf-8-sig")
    except FileNotFoundError:
        return RewardLedger(frames, claims)
    with stream:
        for line in stream:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict) or not run.get("seed") or item.get("seed") != run["seed"]:
                continue
            if not run.get("start_time") or item.get("start") != run["start_time"]:
                continue
            if item.get("type") == "frame":
                frames[item["session"], item["serial"]] = item
            elif item.get("instance") and type(item.get("seq")) is int:
                key = (item["instance"], item["seq"])
                if key not in seen:
                    claims.append(item)
                    seen.add(key)
    claims.sort(key=lambda e: (e["time"], e["instance"], e["seq"]))
    return RewardLedger(frames, claims)


class RewardLedger:
    def __init__(self, frames, claims):
        self.frames = frames
        self.claims = claims
        self.by_frame = defaultdict(list)
        for item in claims:
            for field in ("open_frame", "card_frame"):
                if item.get(field):
                    self.by_frame[item["session"], item[field], field].append(item)

    def attach(self, frame, session, serial, backend, vocab=None):
        item = self.frames.get((session, serial))
        if item and hashlib.sha256(frame.payload).hexdigest().upper() == item["sha"]:
            return certified_frame(frame, item["evidence"], backend, vocab)
        return frame

    def resolve(self, frame, session, serial, chosen, schema, vocab):
        if chosen >= 0 or vocab is None:
            return chosen
        anchor = self.frames.get((session, serial))
        raw_sha = getattr(frame, "raw_sha", None) or hashlib.sha256(frame.payload).hexdigest().upper()
        if not anchor or anchor["sha"] != raw_sha:
            return chosen
        field = "card_frame" if frame.kind == schema.Kind.CARD_REWARD else "open_frame"
        candidates = self.by_frame.get((session, serial, field), ())
        if len(candidates) != 1:
            return chosen
        item = candidates[0]
        if (item["floor"], item["act"]) != (frame.gvals[schema.G.TOTAL_FLOOR], frame.gvals[schema.G.ACT_INDEX]):
            return chosen
        matches = [i for i, row in enumerate(frame.table(schema.Table.ACTIONS))
                   if _matches(frame, row, item, schema, vocab)]
        return matches[0] if len(matches) == 1 else chosen

    def labels(self, names):
        from review import model_title
        result = []
        for item in self.claims:
            kind, key = reward_kind(item["type"]), item.get("id")
            if kind == "gold":
                label = f"领取 {item['amount']} 金币"
            elif kind == "specialcard":
                label = "领取卡牌「" + special_title(item, names) + "」"
            elif kind in ("removecard", "upgradecard"):
                label = "移除卡牌" if kind == "removecard" else "升级卡牌"
            elif kind in ("relic", "potion"):
                word = "遗物" if kind == "relic" else "药水"
                label = "领取" + word + ("「" + model_title(names, kind, key) + "」" if key else "（物品未识别）")
            elif kind == "card":
                cards = [model_title(names, "card", c["id"]) + "+" * c.get("upgrade", 0)
                         for c in item.get("cards", []) if c.get("id")]
                prefix = "重掷后" if item.get("rerolled") else ""
                label = prefix + ("选择「" + "、".join(cards) + "」" if cards else
                                  "跳过选牌" if item.get("skipped") else "完成卡牌奖励（未录到具体选项）")
            else:
                label = "领取奖励 · " + kind
            result.append({"floor": item["floor"], "label": label, "session": item.get("session", ""),
                           "sequence": item["seq"], "instance": item["instance"]})
        return result


def _matches(frame, action, item, s, vocab):
    verb, table, index = map(int, action[[s.ActionCol.VERB, s.ActionCol.SRC_TABLE, s.ActionCol.SRC_ROW]])
    if frame.kind == s.Kind.CARD_REWARD:
        if item["type"] != "card":
            return False
        if item.get("skipped") and verb == s.Verb.SKIP:
            return True
        if verb == s.Verb.PICK_OFFER_CARD and table == s.Table.CARDS:
            cards = item.get("cards") or []
            if len(cards) != 1 or not cards[0].get("id") or not 0 <= index < len(frame.table(table)):
                return False
            card = frame.table(table)[index]
            return (cards[0]["id"] == vocab.name("card", int(card[s.CardCol.CARD_ID]))
                    and cards[0]["upgrade"] == card[s.CardCol.UPGRADE_LEVEL])
        if verb == s.Verb.CHOOSE_OPTION and table == s.Table.OPTIONS and item.get("skipped") and 0 <= index < len(frame.table(table)):
            o = frame.table(table)[index]
            return o[s.OptionCol.KIND] == s.OptionKind.CARD_REWARD_ALT and vocab.name("card_reward_alt", int(o[s.OptionCol.KEY_ID])) == "SKIP"
        return False
    if frame.kind != s.Kind.REWARD or verb != s.Verb.CHOOSE_OPTION or table != s.Table.OPTIONS:
        return False
    if not 0 <= index < len(frame.table(table)):
        return False
    o = frame.table(table)[index]
    if o[s.OptionCol.KIND] != s.OptionKind.REWARD_ITEM:
        return False
    kind = reward_kind(vocab.name("enum:RewardType", int(o[s.OptionCol.KEY_ID])).lower())
    if kind != reward_kind(item["type"]):
        return False
    if kind == "specialcard":
        level, pos = special_upgrade(item), item.get("pos", -1)
        ref = int(o[s.OptionCol.REF_ROW])
        if (level is None or type(pos) is not int or pos < -1 or (pos >= 0 and pos != o[s.OptionCol.POS])
                or o[s.OptionCol.REF_TABLE] != s.Table.CARDS or not 0 <= ref < len(frame.table(s.Table.CARDS))):
            return False
        card = frame.table(s.Table.CARDS)[ref]
        return (vocab.name("card", int(card[s.CardCol.CARD_ID])) == item["id"]
                and level == card[s.CardCol.UPGRADE_LEVEL])
    if kind == "gold":
        return item.get("amount") == o[s.OptionCol.AMOUNT]
    if kind == "card":
        return True
    cols = {"potion": (s.Table.POTIONS, s.PotionCol.POTION_ID), "relic": (s.Table.RELICS, s.RelicCol.RELIC_ID)}
    if kind not in cols or not item.get("id"):
        return False
    tab, col = cols[kind]
    ref = int(o[s.OptionCol.REF_ROW])
    return (o[s.OptionCol.REF_TABLE] == tab and 0 <= ref < len(frame.table(tab))
            and vocab.name(kind, int(frame.table(tab)[ref, col])) == item["id"])
