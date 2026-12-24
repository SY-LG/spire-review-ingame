"""Local post-run review for Slay the Spire 2."""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import itertools
import hashlib
import json
import math
import os
import re
import struct
import subprocess
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import combat_actions
import reward_actions

HERE = Path(__file__).resolve().parent
LOCAL = Path(os.environ.get("LOCALAPPDATA", Path.home()))
ROAMING = Path(os.environ.get("APPDATA", Path.home()))
ADVISOR = LOCAL / "SpireAdvisor"
OUTPUT = LOCAL / "SpireReview"
RECORDED_MODEL = "Advisor 对局日志"
SETTINGS = {
    "log_decisions": True,
    "dump_frames": True,
    "start_visible": False,
    "show_topbar_winrate": False,
    "highlight_enabled": False,
    "assist_click_enabled": False,
    "autoplay_enabled": False,
    "auto_manage_server": True,
}
ROOM = {
    "monster": "普通战斗", "elite": "精英", "boss": "首领",
    "rest_site": "火堆", "rest": "火堆", "shop": "商店",
    "ancient": "远古之灵", "event": "事件", "unknown": "未知房间",
    "treasure": "宝箱", "treasure_room": "宝箱",
}
KINDS = {
    "COMBAT": "战斗", "CARDSELECT": "选卡", "CARDREWARD": "选牌奖励",
    "MAP": "路线", "SHOP": "商店", "REST": "火堆", "EVENT": "事件",
    "REWARD": "战斗奖励", "CONFIRM": "确认", "TREASURE": "宝箱",
    "BUNDLE": "牌组奖励", "CRYSTAL": "水晶",
}
CHARACTERS = {
    "IRONCLAD": "铁甲战士", "SILENT": "静默猎手", "DEFECT": "故障机器人",
    "REGENT": "储君", "NECROBINDER": "亡灵契约师", "FOOL": "愚者",
}
FRAME_FILE = re.compile(r"^(\d+)-(.+?)(-auto)?\.bin$")
SESSION = re.compile(r"^[0-9a-fA-F]{8}-\d+$")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, data, *, compact=False):
    temporary = path.with_name(path.name + ".spire-review-tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False,
                                    indent=None if compact else 2,
                                    separators=(",", ":") if compact else None), encoding="utf-8")
    temporary.replace(path)


def asset_name(value):
    if isinstance(value, dict):
        value = value.get("id") or value.get("choice") or value.get("model_id")
    if value is None:
        return ""
    id_ = str(value).split(".")[-1]
    return id_.replace("_", " ").title() if id_.isupper() else id_


def char_key(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").split(".")[-1].upper())


def kind_key(value):
    return re.sub(r"[^A-Z0-9]", "", str(value).upper())


def probability(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return min(1.0, max(0.0, float(value)))
    return None


def preferred_action(actions, count):
    # Preserve Advisor's order on equal weights. An action belongs to exactly
    # one decision frame; the next frame's recommendations are unrelated.
    best, weight = None, 0.0
    for item in actions:
        index = item.get("row")
        if item.get("banned") or type(index) is not int or not 0 <= index < count:
            continue
        prob = probability(item.get("prob"))
        if prob is not None and prob > weight:
            best, weight = index, prob
    return best


def search_game():
    candidates = []
    configured = os.environ.get("SPIRE_REVIEW_GAME")
    if configured:
        candidates.append(Path(configured))
    try:
        import winreg

        for hive, key, name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    steam = Path(winreg.QueryValueEx(handle, name)[0])
            except OSError:
                continue
            libraries = [steam]
            list_path = steam / "steamapps" / "libraryfolders.vdf"
            if list_path.is_file():
                entries = re.findall(r'"path"\s+"([^"]+)"', list_path.read_text(encoding="utf-8", errors="replace"))
                libraries.extend(Path(item.replace("\\\\", "\\")) for item in entries)
            candidates.extend(lib / "steamapps/common/Slay the Spire 2" for lib in libraries)
    except ImportError:
        pass
    for game in dict.fromkeys(candidates):
        mod = game / "mods/SpireAdvisor"
        if (mod / "server/infer.py").is_file():
            return mod
    return None


def review_ready(mod):
    if mod is None:
        return False
    cfg = mod / "SpireAdvisor.config.json"
    try:
        settings = read_json(cfg)
        return settings.get("dump_frames") is True and settings.get("log_decisions") is True
    except (OSError, ValueError):
        return False


def edit_recording(restore=False):
    mod = search_game()
    if mod is None:
        raise RuntimeError("没有找到本地安装的 SpireAdvisor。")
    if os.name == "nt":
        processes = subprocess.run(
            ["tasklist.exe", "/FI", "IMAGENAME eq SlayTheSpire2.exe", "/NH"],
            capture_output=True, text=True, errors="replace", check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if re.search(r"(?im)^SlayTheSpire2\.exe\s", processes.stdout):
            raise RuntimeError("先彻底退出游戏，再运行这个文件。")
    cfg = mod / "SpireAdvisor.config.json"
    settings = read_json(cfg) if cfg.exists() else {}
    backup = OUTPUT / "advisor-settings-backup.json"
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if restore:
        if not backup.exists():
            raise RuntimeError("没有找到要恢复的设置备份。")
        original = read_json(backup)
        for key in SETTINGS:
            if key in original:
                settings[key] = original[key]
            else:
                settings.pop(key, None)
        write_json(cfg, settings)
        backup.unlink()
        return "已恢复开启录制前的设置。已有的复盘记录仍可打开。"
    if not backup.exists():
        write_json(backup, {key: settings[key] for key in SETTINGS if key in settings})
    settings.update(SETTINGS)
    write_json(cfg, settings)
    if not review_ready(mod):
        raise RuntimeError("录制设置写入后校验失败。")
    return "录制已开启。以后直接开游戏，打完从「打开复盘」查看。"


def list_runs(limit=None):
    root = ROAMING / "SlayTheSpire2/steam"
    if not root.exists():
        return []
    files = []
    for path in root.rglob("*.run"):
        relative = path.relative_to(root)
        if relative.parts and relative.parts[0].isdigit():
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
    return [item[1] for item in sorted(files, key=lambda item: item[0], reverse=True)[:limit]]


def historic_floors(run, names=None):
    names = names or {}
    rows = []
    for act_index, act in enumerate(run.get("map_point_history") or [], 1):
        for entry in act:
            stats = next(iter(entry.get("player_stats") or []), {})
            room_types = entry.get("rooms") or []
            rkind = str(entry.get("map_point_type") or "")
            items = []
            for field, label in (
                ("event_choices", "事件"), ("rest_site_choices", "火堆"),
                ("bought_relics", "购买遗物"), ("bought_colorless", "购买无色牌"),
                ("upgraded_cards", "升级"), ("cards_removed", "移除"),
                ("potion_used", "用药"),
            ):
                values = [asset_name(item) or str(item) for item in (stats.get(field) or [])]
                if values:
                    items.append({"label": label, "text": "、".join(values)})
            cards = [
                {"name": asset_name(item.get("card")), "picked": bool(item.get("was_picked"))}
                for item in stats.get("card_choices") or []
            ]
            encounters = []
            for room in room_types:
                model = str(room.get("model_id") or "")
                if not model.startswith("ENCOUNTER."):
                    continue
                monsters = [model_title(names, "monster", str(item).split(".")[-1]) for item in room.get("monster_ids", [])]
                encounters.append(names.get("encounter", {}).get(model.split(".")[-1]) or "、".join(dict.fromkeys(monsters)))
            upgrades = [(model_title(names, "card", str(card).split(".")[-1]), "upgrade")
                        for card in stats.get("upgraded_cards", [])]
            rows.append(dict(
                floor=len(rows) + 1, act=act_index, kind=ROOM.get(rkind, rkind or "房间"),
                rooms=[asset_name(room.get("model_id")) for room in room_types if room.get("model_id")],
                hp=stats.get("current_hp"), max_hp=stats.get("max_hp"), gold=stats.get("current_gold"),
                damage=stats.get("damage_taken"), healed=stats.get("hp_healed"),
                choices=items, cards=cards, encounters=encounters, map_actions=upgrades,
            ))
    return rows


def find_sessions(run, path, frames_root):
    start = run.get("start_time")
    if not isinstance(start, (int, float)) or not frames_root.is_dir():
        return []
    end = path.stat().st_mtime
    if end < start:
        return []
    candidates = []
    for folder in frames_root.iterdir():
        if not folder.is_dir() or not SESSION.fullmatch(folder.name):
            continue
        files = frame_files(folder)
        if not files:
            continue
        first = files[0][0].stat().st_mtime
        last = files[-1][0].stat().st_mtime
        if start - 15 <= first <= end + 15 and start - 15 <= last <= end + 15:
            candidates.append((first, folder))
    return [folder for _, folder in sorted(candidates)]


def frame_files(folder):
    files = []
    for p in folder.glob("*.bin"):
        match = FRAME_FILE.fullmatch(p.name)
        if match:
            files.append((p, int(match[1]), kind_key(match[2]), bool(match[3])))
    return sorted(files, key=lambda item: item[1])


def picked_actions(root, sessions):
    rows = defaultdict(list)
    names = {folder.name for folder in sessions}
    for file in sorted(root.glob("decisions-*.jsonl")):
        with file.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get("game") in names:
                    rows[(item["game"], item.get("step"), kind_key(item.get("kind", "")))].append(item)
    return rows


class SpireNetBackend:
    def __init__(self, mod, models):
        if mod is None:
            raise RuntimeError("缺少已安装的 SpireAdvisor。")
        sys.path.insert(0, str(mod / "server"))
        from infer import AdvisorEngine
        from spire.proto import parse_frame
        from spire import schema
        import torch

        self.engine_type = AdvisorEngine
        import decision_results
        self.live = decision_results.Results(OUTPUT)
        self.parse = parse_frame
        self.schema = schema
        self.mod = mod
        self.models = models
        self.engine = None
        self.checkpoints = sorted(models.glob("*.pt"))
        if not self.checkpoints:
            raise RuntimeError("没有找到 SpireNet 的 .pt 权重。")
        torch.set_num_threads(min(4, max(1, (os.cpu_count() or 2) // 2)))

    def decode(self, data):
        return self.parse(data)

    def prepare(self, expected):
        if self.engine is None:
            preferred = next((p for p in self.checkpoints if p.name.upper().startswith(expected + "-")), None)
            self.engine = self.engine_type(
                preferred or self.checkpoints[0], device="cpu", vocab_dir=self.mod / "vocab",
                models_dir=self.models, auto_switch_models=True,
            )
        return self.engine

    def recorded_result(self, folder, frame, tracker, serial, previous, automatic, expected):
        import decision_results
        engine = self.prepare(expected)
        checkpoint = engine.model.ckpt_path
        if not checkpoint.name.upper().startswith(expected + "-"):
            return None
        result = self.live.lookup(folder.name, serial, frame, automatic, checkpoint)
        if result and decision_results.observe(engine, tracker, frame, previous, automatic, result, self.schema):
            return result
        return None

    def evaluate(self, frame, payload, session, serial, previous, automatic, expected):
        self.prepare(expected)
        result = self.engine.infer(
            req_id=serial, game=session, frame_bytes=payload, prev_action=previous, peek=automatic,
        )
        if not result.get("ok") or result.get("character_mismatch"):
            return {"notes": result.get("error") or "模型角色与局面不符"}
        return result

    def vocab(self):
        return self.engine.model.vocab if self.engine is not None else None


class JsonBackend:
    """Alternate AI exchange format. Records are keyed by Advisor session and frame serial."""
    def __init__(self, source, mod):
        if mod is None:
            raise RuntimeError("解码 Advisor 录制仍需本机的 SpireAdvisor。")
        sys.path.insert(0, str(mod / "server"))
        from spire.proto import parse_frame
        from spire import schema
        from spire.vocab import Vocab

        self.parse = parse_frame
        self.schema = schema
        self.vocab_obj = Vocab.load(mod / "vocab/vocab.json")
        self.records = {}
        data = read_json(source)
        for item in data.get("frames", []):
            self.records[(str(item["session"]), int(item["serial"]))] = item

    def decode(self, data):
        return self.parse(data)

    def evaluate(self, frame, payload, session, serial, previous, automatic, expected):
        return self.records.get((session, serial), {})

    def vocab(self):
        return self.vocab_obj


class RecordingBackend(JsonBackend):
    def __init__(self, mod):
        self.mod = mod
        sys.path.insert(0, str(mod / "server"))
        from spire import schema
        from spire.proto import parse_frame
        from spire.vocab import Vocab

        self.parse = parse_frame
        self.schema = schema
        self.vocab_obj = Vocab.load(mod / "vocab/vocab.json")
        self.records = {}


VERBS = {
    "PLAY_CARD": "打出", "END_TURN": "结束回合", "UNDO_END_TURN": "撤销结束回合",
    "USE_POTION": "喝下", "DISCARD_POTION": "弃置药水", "TRAVEL": "前往",
    "SELECT_CARD": "选择卡牌", "PICK_OFFER_CARD": "领取卡牌", "CONFIRM_SELECTION": "确认",
    "CHOOSE_OPTION": "选择选项", "SKIP": "跳过", "PROCEED": "继续",
    "OPEN_CHEST": "开宝箱", "CANCEL": "取消", "CRYSTAL_CLICK": "点击水晶",
}


def model_title(names, category, key):
    # Segmented enemies can share a localized title, with position stored in
    # the model ID. Keep the position when rendering a replayed target.
    if category == "monster" and isinstance(key, str) and key not in names.get(category, {}):
        base, _, part = key.rpartition("_")
        suffix = {"FRONT": "前", "MIDDLE": "中", "BACK": "后"}.get(part)
        title = names.get(category, {}).get(base)
        if suffix and title:
            return f"{title}·{suffix}"
    return names.get(category, {}).get(key) or asset_name(key)


def vocab_label(vocab, category, id_, names=None):
    if vocab is None or id_ < 2:
        return ""
    try:
        return model_title(names or {}, category, vocab.name(category, int(id_)))
    except (KeyError, IndexError):
        return ""


def potion_action_name(frame, action, schema, vocab, names):
    potions = frame.table(schema.Table.POTIONS)
    index = int(action[schema.ActionCol.SRC_ROW])
    if 0 <= index < len(potions):
        return vocab_label(vocab, "potion", potions[index][schema.PotionCol.POTION_ID], names)
    return ""


def card_action_name(frame, action, schema, vocab, names):
    if action[schema.ActionCol.SRC_TABLE] != schema.Table.CARDS:
        return ""
    index = int(action[schema.ActionCol.SRC_ROW])
    cards = frame.table(schema.Table.CARDS)
    if not 0 <= index < len(cards):
        return ""
    card = cards[index]
    name = vocab_label(vocab, "card", card[schema.CardCol.CARD_ID], names)
    return name + "+" * int(card[schema.CardCol.UPGRADE_LEVEL]) if name else ""


def room_inventory(frame, schema, vocab, names):
    return dict(
        deck_state=[
            [vocab_label(vocab, "card", card[schema.CardCol.CARD_ID], names),
             int(card[schema.CardCol.UPGRADE_LEVEL]),
             vocab_label(vocab, "enchantment", card[schema.CardCol.ENCHANT_ID], names),
             int(card[schema.CardCol.COUNT])]
            for card in frame.table(schema.Table.CARDS) if card[schema.CardCol.ZONE] == schema.Zone.DECK
        ],
        relic_state=[vocab_label(vocab, "relic", row[schema.RelicCol.RELIC_ID], names)
                     for row in frame.table(schema.Table.RELICS) if row[schema.RelicCol.ZONE] == schema.ItemZone.OWNED],
        potion_state=[vocab_label(vocab, "potion", row[schema.PotionCol.POTION_ID], names)
                      for row in frame.table(schema.Table.POTIONS) if row[schema.PotionCol.ZONE] == schema.ItemZone.OWNED],
    )


def choice_outcome(before, after, schema, vocab, names, cards=()):
    from review_nodes import effects

    seats = after.table(schema.Table.SEATS)
    if not len(seats) or vocab is None or "deck_state" not in before:
        return None
    seat = seats[0]
    state = room_inventory(after, schema, vocab, names)
    state.update(hp=int(seat[schema.SeatCol.HP]), max_hp=int(seat[schema.SeatCol.MAX_HP]),
                 gold=int(seat[schema.SeatCol.GOLD]))
    return dict(cards=list(cards), effects=effects(before, state))


def action_label(frame, idx, schema, vocab, names=None):
    actions = frame.table(schema.Table.ACTIONS)
    if idx < 0 or idx >= len(actions):
        return ""
    row = actions[idx]
    try:
        verb = schema.Verb(int(row[schema.ActionCol.VERB])).name
    except ValueError:
        return f"动作 #{idx + 1}"
    label = VERBS.get(verb, asset_name(verb))
    if verb in {"SELECT_CARD", "PICK_OFFER_CARD"}:
        name = card_action_name(frame, row, schema, vocab, names)
        if name:
            return f"{label} {name}"
    if verb == "PLAY_CARD":
        cards = frame.table(schema.Table.CARDS)
        card_row = int(row[schema.ActionCol.SRC_ROW])
        if 0 <= card_row < len(cards):
            card = cards[card_row]
            text = vocab_label(vocab, "card", card[schema.CardCol.CARD_ID], names)
            if text:
                label += " " + text + ("+" if card[schema.CardCol.UPGRADE_LEVEL] else "")
        creatures = frame.table(schema.Table.CREATURES)
        target = int(row[schema.ActionCol.TGT_ROW])
        if 0 <= target < len(creatures):
            name = vocab_label(vocab, "monster", creatures[target][schema.CreatureCol.MODEL_ID], names)
            if name:
                label += " → " + name
        return label
    if verb in {"USE_POTION", "DISCARD_POTION"}:
        name = potion_action_name(frame, row, schema, vocab, names)
        if name:
            return f"{label} {name}"
    return label if verb in {"END_TURN","UNDO_END_TURN","SKIP","PROCEED","CANCEL","CONFIRM_SELECTION","OPEN_CHEST"} else f"{label} #{idx + 1}"


@lru_cache(maxsize=2)
def game_choice_titles(game):
    paths = {f"localization/zhs/{category}s.json": category
             for category in ("card", "relic", "potion", "monster", "encounter", "event", "enchantment", "affliction", "power", "intent")}
    titles = {}
    try:
        with (game / "SlayTheSpire2.pck").open("rb") as stream:
            magic, format_, _, _, _, flags, base, directory = struct.unpack("<4sIIIIIQQ", stream.read(40))
            if (magic, format_, flags) != (b"GDPC", 3, 2):
                return titles
            stream.seek(directory)
            count, = struct.unpack("<I", stream.read(4))
            entries = []
            for _ in range(count):
                length, = struct.unpack("<I", stream.read(4))
                name = stream.read(length).rstrip(b"\0").decode("utf-8")
                offset, size, _, entry_flags = struct.unpack("<QQ16sI", stream.read(36))
                if name in paths and not entry_flags:
                    entries.append((paths[name], base + offset, size))
            for category, offset, size in entries:
                stream.seek(offset)
                data = json.loads(stream.read(size))
                suffix = ".name" if category == "monster" else ".title"
                titles[category] = {key.removesuffix(suffix): value for key, value in data.items()
                                    if key.endswith(suffix)}
    except (OSError, ValueError, struct.error):
        pass
    return titles


@lru_cache(maxsize=2)
def official_label_pattern(game):
    data = {}
    for kind, category in game_choice_titles(game).items():
        if kind in ("power", "intent", "affliction"):
            continue
        for asset, title in category.items():
            if "." not in asset:
                data[asset_name(asset).casefold()] = re.sub(r"\[/?[^\]]+\]", "", title)
    if not data:
        return None, data
    names = sorted(data, key=len, reverse=True)
    return re.compile(r"(?<![a-zA-Z])(?:" + "|".join(map(re.escape, names)) + r")(?![a-zA-Z])", re.I), data


def translate_label(game, label):
    if game is None or not label:
        return label
    pattern, titles = official_label_pattern(game)
    return pattern.sub(lambda match: titles[match.group(0).casefold()], label) if pattern else label


def card_reward_options(frame, schema):
    return [index for index, action in enumerate(frame.table(schema.Table.ACTIONS))
            if action[schema.ActionCol.VERB] in (schema.Verb.PICK_OFFER_CARD, schema.Verb.CHOOSE_OPTION, schema.Verb.SKIP)]


def branch_label(frame, index, schema, vocab, names):
    def title(category, id_):
        key = vocab.name(category, int(id_))
        return names.get(category, {}).get(key) or asset_name(key)

    if frame.kind == schema.Kind.BUNDLE:
        action = frame.table(schema.Table.ACTIONS)[index]
        if action[schema.ActionCol.VERB] == schema.Verb.SKIP:
            return "跳过卡牌包"
        option = frame.table(schema.Table.OPTIONS)[action[schema.ActionCol.SRC_ROW]]
        group = int(option[schema.OptionCol.GROUP])
        cards = [title("card", card[schema.CardCol.CARD_ID]) + "+" * int(card[schema.CardCol.UPGRADE_LEVEL])
                 for card in frame.table(schema.Table.CARDS)
                 if card[schema.CardCol.ZONE] == schema.Zone.OFFER and card[schema.CardCol.AUX] == group]
        return f"卡牌包 {group + 1}" + (" · " + "、".join(cards) if cards else "")
    if frame.kind == schema.Kind.CARD_REWARD:
        action = frame.table(schema.Table.ACTIONS)[index]
        if action[schema.ActionCol.VERB] == schema.Verb.SKIP:
            return "跳过卡牌奖励"
        if action[schema.ActionCol.VERB] == schema.Verb.CHOOSE_OPTION:
            option = frame.table(schema.Table.OPTIONS)[action[schema.ActionCol.SRC_ROW]]
            name = vocab_label(vocab, "card_reward_alt", option[schema.OptionCol.KEY_ID], names)
            return "跳过卡牌奖励" if name.upper() == "SKIP" else (name or action_label(frame, index, schema, vocab, names))
        name = card_action_name(frame, action, schema, vocab, names)
        return f"选牌 {name}" if name else action_label(frame, index, schema, vocab, names)
    if frame.kind == schema.Kind.SHOP:
        from shop_branches import ITEM_COLUMNS, shop_source

        if index == -1:
            return "暂不购买"
        _, option = shop_source(frame, index)
        table, row = map(int, option[[schema.OptionCol.REF_TABLE, schema.OptionCol.REF_ROW]])
        if table in ITEM_COLUMNS:
            _, _, _, column, category = ITEM_COLUMNS[table]
            item = frame.table(table)[row]
            label = title(category, item[column])
            if table == schema.Table.CARDS and item[schema.CardCol.UPGRADE_LEVEL]:
                label += "+"
            return f"购买 {label} ({int(option[schema.OptionCol.PRICE])}金)"
        return "移除卡牌"
    from event_branches import event_actions

    row, key = event_actions(frame, vocab)[index]
    if key == "RELIC_OPTION":
        from journal_bind import referenced_relic
        offered = referenced_relic(frame, row, schema, vocab)
        if offered:
            return model_title(names, "relic", offered)
    if frame.gvals[schema.G.EVENT_FLAGS] & schema.EventFlag.ANCIENT:
        action = frame.table(schema.Table.ACTIONS)[index]
        option = frame.table(schema.Table.OPTIONS)[action[schema.ActionCol.SRC_ROW]]
        if option[schema.OptionCol.REF_TABLE] == schema.Table.RELICS:
            relic = frame.table(schema.Table.RELICS)[option[schema.OptionCol.REF_ROW]]
            return title("relic", relic[schema.RelicCol.RELIC_ID])
    option_title = names.get("event", {}).get(key)
    if option_title:
        return option_title
    key = key.split(".")[-1]
    events = {"NAB_THE_MAP": "顺走地图", "SLOWLY_FIND_AN_EXIT": "耐心寻找出口",
              "EXTRACT_CURRENT_PRIZE_1": "采集花蜜", "EXTRACT_CURRENT_PRIZE_2": "采集花蜜",
              "EXTRACT_INSTEAD": "采集花蜜", "POLLINOUS_CORE": "抵达核心",
              "REACH_DEEPER_1": "深入探索", "REACH_DEEPER_2": "深入探索"}
    return events.get(key, asset_name(key))


def branch_waits(before, picked, following, backend, recording_vocab=None):
    from branch_frames import same_room
    from choice_flow import menu_phase

    return same_room(before, following) and menu_phase(before.kind, following, backend.schema) == "child"


def capture_branch_context(backend, session):
    from infer import _snapshot_cycle

    context = copy.copy(backend.engine.games[session])
    if context.history is not None:
        context.history = context.history.fork()
    context.cycle = _snapshot_cycle(context.cycle)
    return context


def room_choice_actions(frame, schema):
    if frame.kind in (schema.Kind.CARD_REWARD, schema.Kind.BUNDLE):
        return card_reward_options(frame, schema)
    verbs = {schema.Verb.CHOOSE_OPTION, schema.Verb.PICK_OFFER_CARD}
    # A rest site can still offer another operation when leaving becomes legal.
    if frame.kind in (schema.Kind.SHOP, schema.Kind.REST):
        verbs.add(schema.Verb.PROCEED)
    return [i for i, action in enumerate(frame.table(schema.Table.ACTIONS))
            if action[schema.ActionCol.VERB] in verbs]


def forced_event(records, pos, end, schema):
    """Potion actions do not create event alternatives. A deck target can."""
    import single_target

    if len(room_choice_actions(records[pos][3], schema)) != 1:
        return False
    for i in range(pos + 1, len(records)):
        if records[i][0] == end:
            return True
        if single_target.options(records[i][3], schema):
            return False
    return False


def iter_choice_scores(backend, pending, following, session, serial, expected, replay=None, folder=None, entries=(), logs=None):
    observed = pending[3]
    if replay is None:
        # An immediate forced continuation has neither an alternative nor a target menu.
        if serial == observed["serial"] + 1 and len(room_choice_actions(pending[0], backend.schema)) < 2:
            return []
        observed["replay_status"] = "缺少可验证的房间重放，备选未估值"
        return []
    try:
        results = yield from replay.choices(backend, pending, following, session, serial, expected,
                                            folder, entries, logs)
        if results:
            legal = room_choice_actions(pending[0], backend.schema)
            if Counter(c.get("action") for c in results) != Counter(legal):
                observed["replay_status"] = "备选估值与原始菜单的可选操作不符"
                observed["alternatives_blocked"] = True
                return []
        return results
    except (OSError, ValueError, IndexError, KeyError, RuntimeError):
        observed["replay_status"] = replay.client.error or "房间重放未完成，备选未估值"
        return []


def iter_route_scores(backend, frame, choices, picked, row, context, expected):
    from route_branches import route_payloads

    key = f"{row['id']}:routes"
    backend.engine.games[key] = context
    estimates = []
    try:
        for index, payload in route_payloads(frame, choices):
            result = backend.evaluate(backend.decode(payload), payload, key, row["serial"], -1, True, expected)
            score = probability(result.get("pwin"))
            if score is None or result.get("model") != row["model"]:
                return []
            estimates.append(dict(label=choices[index][1], win=score, played=index == picked,
                                  ai=index == row.get("ai_action")))
            yield
    finally:
        backend.engine.games.pop(key, None)
    return sorted(estimates, key=lambda item: item["win"], reverse=True)


def finish_scores(work):
    while True:
        try:
            next(work)
        except StopIteration as completion:
            return completion.value


def recorded_decisions(folder, entries, backend, logs, errors=None, ledger=None, vocab=None):
    used = defaultdict(int)
    plan = getattr(ledger, "journal", None)
    for path, serial, kind, automatic in entries:
        try:
            frame = backend.decode(path.read_bytes())
        except (OSError, ValueError) as exc:
            if errors is not None and len(errors) < 3:
                errors.append(f"有画面无法读取（{type(exc).__name__}）。")
            continue
        if plan is not None:
            from journal_timeline import attach
            frame = attach(plan, folder.name, serial, frame, backend, vocab)
            if frame is None:
                continue
        elif ledger is not None:
            frame = ledger.attach(frame, folder.name, serial, backend, vocab)
        key = (folder.name, int(frame.step_id), kind)
        matches = logs.get(key, ())
        actual = {}
        if (not automatic and used[key] < len(matches)
                and (plan is None or (folder.name, serial) not in plan.synthetic)):
            actual = matches[used[key]]
            used[key] += 1
        chosen = actual.get("chosen", -1)
        chosen = chosen if isinstance(chosen, int) else -1
        if plan is not None:
            from journal_timeline import action_for
            actual, chosen = action_for(plan, folder, serial, frame, kind, actual, chosen, backend.schema)
            if (folder.name, serial) in plan.bindings:
                automatic = False
        elif ledger is not None and kind in ("REWARD", "CARDREWARD"):
            chosen = ledger.resolve(frame, folder.name, serial, chosen, backend.schema, vocab)
        yield serial, kind, automatic, frame, actual, chosen


def reward_return_visits(trace, schema):
    """Find menu/map visits that return to the byte-identical reward list."""
    visits = set()
    for (_, before, _), (serial, frame, action), (_, after, _) in zip(trace, trace[1:], trace[2:]):
        if before.kind != schema.Kind.REWARD or after.kind != schema.Kind.REWARD:
            continue
        verb = (frame.table(schema.Table.ACTIONS)[action, schema.ActionCol.VERB]
                if 0 <= action < frame.n_actions else None)
        returned = ((frame.kind == schema.Kind.CARD_REWARD and verb in (schema.Verb.SKIP, schema.Verb.CHOOSE_OPTION))
                    or (frame.kind == schema.Kind.MAP and action < 0))
        if (returned and before.vocab_hash == after.vocab_hash and
                before.payload[schema.GLOBAL_OFFSET:] == after.payload[schema.GLOBAL_OFFSET:]):
            visits.add(serial)
    return visits


def offer_content(frame, schema):
    from spire.proto import card_content_key

    variables = frame.table(schema.Table.VARS)
    offered = []
    for card in frame.table(schema.Table.CARDS):
        if card[schema.CardCol.ZONE] == schema.Zone.OFFER:
            begin, count = (int(card[col]) for col in (schema.CardCol.VAR_OFF, schema.CardCol.VAR_CNT))
            offered.append(card_content_key(card, variables[begin:begin + count] if count > 0 else None))
    return tuple(offered)


def reward_previews(trace, schema):
    """Cancel earlier close actions once the player returns to the same offer."""
    returns = reward_return_visits(trace, schema)
    if not returns:
        return set()
    open_visits = defaultdict(list)
    previews = set()
    for index, (serial, frame, _) in enumerate(trace):
        if frame.kind not in (schema.Kind.REWARD, schema.Kind.CARD_REWARD, schema.Kind.MAP):
            open_visits.clear()
            continue
        if frame.kind != schema.Kind.CARD_REWARD or not index:
            continue
        _, reward, opened = trace[index - 1]
        if reward.kind != schema.Kind.REWARD:
            continue
        offer = offer_content(frame, schema)
        if not offer:
            continue
        key = int(frame.gvals[schema.G.TOTAL_FLOOR]), offer
        state = reward.payload[schema.GLOBAL_OFFSET:]
        still_open = []
        for earlier, earlier_reward, earlier_opened in open_visits[key]:
            if state == earlier_reward and earlier_opened >= 0 and opened >= 0 and earlier_opened != opened:
                # Identical-looking offers can belong to distinct reward entries.
                still_open.append((earlier, earlier_reward, earlier_opened))
            else:
                previews.add(earlier)
        if serial in returns:
            still_open.append((serial, state, opened))
        open_visits[key] = still_open
    return previews


def seat_context(frame, schema, vocab, names, seat):
    """Cards, potions and resources visible in one pre-action observation."""
    context = {}
    if seat is not None:
        hand = frame.table(schema.Table.CARDS)
        context["energy"] = int(seat[schema.SeatCol.ENERGY])
        context["hand_count"] = int(seat[schema.SeatCol.HAND_COUNT])
        context["potions"] = [
            vocab_label(vocab, "potion", potion[schema.PotionCol.POTION_ID], names)
            or "未识别的药水"
            for potion in frame.table(schema.Table.POTIONS)
            if potion[schema.PotionCol.ZONE] == schema.ItemZone.OWNED
            and potion[schema.PotionCol.SEAT] == seat[schema.SeatCol.SEAT]
        ]
        try:
            hand_zone = int(schema.Zone.HAND)
            context["hand"] = [
                (vocab_label(vocab, "card", card[schema.CardCol.CARD_ID], names) or
                 f"卡牌 #{int(card[schema.CardCol.CARD_ID])}") +
                ("+" if card[schema.CardCol.UPGRADE_LEVEL] else "")
                for card in hand if int(card[schema.CardCol.ZONE]) == hand_zone
                and card[schema.CardCol.SEAT] == seat[schema.SeatCol.SEAT]
            ]
        except AttributeError:
            pass
    return context


def combat_inventory(frame, schema, vocab, names, seat):
    """One seat's public decision frame. Never use a simulator snapshot or hidden draw order."""
    s, c, r = schema.SeatCol, schema.CardCol, schema.RelicCol
    if seat is None or int(seat[s.PRIVATE_VISIBLE]) != 1 or vocab is None:
        return None
    viewer = int(seat[s.SEAT])

    def key(category, value):
        try:
            return vocab.name(category, int(value)) if int(value) >= 2 else ""
        except (KeyError, IndexError):
            return ""

    def modifier(row, category, id_col, amount_col):
        if not row[id_col]:
            return None
        name = key(category, row[id_col])
        return dict(id=name, name=model_title(names, category, name) if name else "未识别",
                    amount=int(row[amount_col]))

    relics = []
    for row in frame.table(schema.Table.RELICS):
        if row[r.SEAT] != viewer or row[r.ZONE] != schema.ItemZone.OWNED:
            continue
        rid = key("relic", row[r.RELIC_ID])
        flags = int(row[r.FLAGS])
        relics.append(dict(id=rid, name=model_title(names, "relic", rid) if rid else "未识别的遗物",
                           pos=int(row[r.POS]), counter=int(row[r.COUNTER]) if row[r.COUNTER] >= 0 else None,
                           status=key("enum:RelicStatus", row[r.STATUS]),
                           armed=bool(flags & schema.RelicFlag.TRIGGER_ARMED),
                           used=bool(flags & schema.RelicFlag.USED_UP), melted=bool(flags & schema.RelicFlag.MELTED)))
    result = {"relics": sorted(relics, key=lambda item: item["pos"])}
    result["roomType"] = key("enum:RoomType", frame.gvals[schema.G.ROOM_TYPE])
    # Extra turns advance the player's turn without advancing the combat round.
    result["playerTurn"] = int(seat[s.TURN_NUMBER])
    result["playerPhase"] = key("enum:PlayerTurnPhase", frame.gvals[schema.G.PLAYER_PHASE])
    # Only already-owned combat cards count, never previews or reward offers.
    gold_blocked = any(r["id"] == "ECTOPLASM" and not r["melted"] and not r["used"] for r in relics)
    gold_zones = (schema.Zone.HAND, schema.Zone.PLAY, schema.Zone.DRAW, schema.Zone.DISCARD)
    result["canGainGold"] = False
    piles = {schema.Zone.DRAW: ("draw", s.DRAW_COUNT), schema.Zone.DISCARD: ("discard", s.DISCARD_COUNT),
             schema.Zone.EXHAUST: ("exhaust", s.EXHAUST_COUNT)}
    for name, _ in piles.values():
        result[name] = []
    for row in frame.table(schema.Table.CARDS):
        zone = int(row[c.ZONE])
        if row[c.SEAT] != viewer or (zone not in gold_zones and zone not in piles):
            continue
        cid = key("card", row[c.CARD_ID])
        if not gold_blocked and zone in gold_zones and cid == "HAND_OF_GREED":
            result["canGainGold"] = True
        if zone not in piles:
            continue
        name, _ = piles[zone]
        flags = int(row[c.COST_FLAGS])
        # OBS already merges equivalent copies. COUNT is the number of cards, not the number of rows.
        card = dict(id=cid, name=model_title(names, "card", cid) if cid else "未识别的卡牌",
                    count=int(row[c.COUNT]), level=int(row[c.UPGRADE_LEVEL]),
                    cost="X" if flags & schema.CostFlag.COSTS_X else str(int(row[c.ENERGY_COST])))
        if flags & schema.CostFlag.STAR_VISIBLE:
            card["stars"] = "X" if flags & schema.CostFlag.STAR_X else str(int(row[c.STAR_COST]))
        if zone == schema.Zone.DRAW and row[c.POS] >= 0:
            card["pos"] = int(row[c.POS])
        if row[c.ENCHANT_ID]:
            card["enchant"] = modifier(row, "enchantment", c.ENCHANT_ID, c.ENCHANT_AMOUNT)
        if row[c.AFFLICTION_ID]:
            card["affliction"] = modifier(row, "affliction", c.AFFLICTION_ID, c.AFFLICTION_AMOUNT)
        result[name].append(card)
    for name, count_col in piles.values():
        cards, total = result[name], int(seat[count_col])
        known = [item["pos"] for item in cards if "pos" in item]
        if (total < 0 or any(item["count"] < 1 or ("pos" in item and item["count"] != 1) for item in cards)
                or sum(item["count"] for item in cards) != total or len(set(known)) != len(known)
                or any(pos >= total for pos in known)):
            result[name] = None  # Never present a partial pile as complete or empty.
        else:
            cards.sort(key=lambda item: (item.get("pos", total), item["name"], -item["level"], item["id"]))
    return result


def combat_context(frame, schema, vocab, names, seat):
    """Visible combat state from this exact pre-action frame, never a replay forecast."""
    creatures = frame.table(schema.Table.CREATURES)
    powers = frame.table(schema.Table.POWERS)
    intents = frame.table(schema.Table.INTENTS)
    viewer = int(seat[schema.SeatCol.SEAT]) if seat is not None else None

    def enum_name(category, value):
        if vocab is None or int(value) < 2:
            return ""
        try:
            return vocab.name(category, int(value))
        except (KeyError, IndexError):
            return ""

    def buffs(owner):
        if viewer is None:
            return None
        result = []
        for power in powers:
            if int(power[schema.PowerCol.OWNER_ROW]) != owner or not int(power[schema.PowerCol.VISIBLE_MASK]) & (1 << viewer):
                continue
            name = vocab_label(vocab, "power", power[schema.PowerCol.POWER_ID], names) or "未识别的状态"
            stack = enum_name("enum:PowerStackType", power[schema.PowerCol.STACK_TYPE])
            result.append(name if stack == "None" else f"{name} {int(power[schema.PowerCol.AMOUNT])}")
        return result

    def intentions(owner):
        result = []
        for intent in intents:
            if int(intent[schema.IntentCol.OWNER_ROW]) != owner:
                continue
            kind = enum_name("enum:IntentType", intent[schema.IntentCol.INTENT_TYPE])
            key = re.sub(r"(?<!^)(?=[A-Z])", "_", kind).upper()
            label = {"Attack": "攻击", "Debuff": "施加负面状态", "DebuffStrong": "施加强力负面状态",
                     "StatusCard": "添加状态牌", "Hidden": "隐藏", "Unknown": "未知"}.get(kind)
            label = label or names.get("intent", {}).get(key) or "未识别的意图"
            if kind not in ("Hidden", "Unknown"):
                hits = int(intent[schema.IntentCol.HITS])
                damage = int(intent[int(schema.IntentCol.DMG_SEAT0) + viewer]) if viewer is not None and 0 <= viewer < 4 else -1
                if hits > 0 and damage >= 0:
                    label += f" {damage}" + (f"×{hits}" if hits > 1 else "")
                elif kind in ("Attack", "DeathBlow"):
                    label += "（数值未记录）"
                if kind == "StatusCard" and int(intent[schema.IntentCol.CARD_COUNT]) > 0:
                    label += f" {int(intent[schema.IntentCol.CARD_COUNT])} 张"
            result.append(label)
        return result

    enemies = []
    for owner, creature in enumerate(creatures):
        if creature[schema.CreatureCol.KIND] != schema.CreatureKind.ENEMY:
            continue
        alive = bool(creature[schema.CreatureCol.ALIVE])
        display = enum_name("enum:HpDisplay", creature[schema.CreatureCol.HP_DISPLAY])
        hp, maximum = int(creature[schema.CreatureCol.HP]), int(creature[schema.CreatureCol.MAX_HP])
        health = {"Normal": f"{hp} / {maximum}", "InfiniteWithNumbers": f"{hp} / ∞",
                  "InfiniteWithoutNumbers": "∞"}.get(display, "未记录")
        enemies.append(dict(name=vocab_label(vocab, "monster", creature[schema.CreatureCol.MODEL_ID], names) or "未识别的敌人",
                            health=health, block=int(creature[schema.CreatureCol.BLOCK]), alive=alive,
                            buffs=buffs(owner), intents=intentions(owner) if alive else []))
    counts = defaultdict(int)
    for enemy in enemies:
        name = enemy["name"]
        if sum(item["name"] == name for item in enemies) > 1:
            counts[name] += 1
            enemy["number"] = counts[name]
    player = int(seat[schema.SeatCol.CREATURE_ROW]) if seat is not None else -1
    return dict(enemies=enemies, buffs=buffs(player) if 0 <= player < len(creatures) else None,
                block=int(seat[schema.SeatCol.BLOCK]) if seat is not None else None)


def hand_stars(seat, schema):
    """Spendable stars before this action. A hidden resource is distinct from zero."""
    if seat is None or int(seat[schema.SeatCol.PRIVATE_VISIBLE]) != 1:
        return None
    stars = int(seat[schema.SeatCol.STARS])
    return stars if stars >= 0 else None


def scan_frames(folder, entries, backend, logs, expected, errors, *, tracker=None, defer=False, replay=None,
                ledger=None, ledger_vocab=None, route_picks=None, prepared=None):
    from combat_ledger import observed_input
    from choice_flow import resolve_choices
    from route_branches import landing_action, route_choices

    game_dir = backend.mod.parent.parent if getattr(backend, "mod", None) else None
    names = game_choice_titles(game_dir) if game_dir else {}
    tracker = tracker or folder.name
    if entries or prepared:
        schema = backend.schema
        records = prepared or list(recorded_decisions(folder, entries, backend, logs, errors,
                                          ledger=ledger, vocab=ledger_vocab))
        previews = reward_previews([(serial, frame, chosen) for serial, _, _, frame, _, chosen in records], schema)
        plan = getattr(ledger, "journal", None)
        flows = resolve_choices(records, schema,
                                lambda before, picked, after: branch_waits(before, picked, after, backend, ledger_vocab),
                                previews, journal=plan, session=folder.name)
        if plan is not None:
            from journal_timeline import verify_results
            verify_results(plan, records, flows, folder.name, schema, ledger_vocab)
        previous = -1
        pending_by_end = defaultdict(list)
        for pos, (serial, kind, automatic, frame, actual, chosen) in enumerate(records):
            blocked = plan is not None and (folder.name, serial) in plan.blocked
            binding = plan.bindings.get((folder.name, serial)) if plan is not None else None
            screen_kind = kind
            if binding and binding[0]["kind"] == "POTION":
                kind = "POTION"
                flows.pop(serial, None)
            if plan is None and kind == "MAP" and not automatic and chosen == -1:
                # The full scan sees the next floor. A later per-floor scan can
                # reuse only this confirmed action, keyed by session and serial.
                key = (folder.name, serial)
                confirmed = route_picks.get(key) if route_picks is not None else None
                if confirmed is None and pos + 1 < len(records) and records[pos + 1][0] == serial + 1:
                    confirmed = landing_action(frame, records[pos + 1][3], schema)
                    if confirmed is not None and route_picks is not None:
                        route_picks[key] = confirmed
                if confirmed is not None:
                    chosen = confirmed
            payload = frame.payload
            seats = frame.table(schema.Table.SEATS)
            seat = seats[0] if len(seats) else None
            hp = int(seat[schema.SeatCol.HP]) if seat is not None else None
            health = int(seat[schema.SeatCol.MAX_HP]) if seat is not None else None
            game = frame.gvals
            jobs = []
            for pending in pending_by_end.pop(serial, ()):
                origin = pending[3]
                work = iter_choice_scores(backend, pending, frame, tracker, serial, expected,
                                          replay, folder, entries, logs)
                if defer:
                    jobs.append((origin["id"], "estimates", work))
                else:
                    origin["estimates"] = finish_scores(work)
            live = None
            peek = automatic or (plan is not None and plan.frames[folder.name, serial].get("peek", False))
            try:
                if hasattr(backend, "recorded_result") and (plan is None or (folder.name, serial) not in plan.synthetic):
                    live = backend.recorded_result(folder, frame, tracker, serial, previous, peek, expected)
                result = live or backend.evaluate(frame, payload, tracker, serial, previous, peek, expected)
            except Exception as exc:
                result = {}
                if len(errors) < 3:
                    errors.append(f"有画面未取得模型估值（{type(exc).__name__}: {exc}）。")
            if result.get("notes") and len(errors) < 3:
                errors.append(str(result["notes"]))
            pwin = probability(result.get("pwin"))
            model = result.get("model") or ("外部估值" if pwin is not None else "")
            if pwin is None:
                pwin = probability(actual.get("pwin"))
                if pwin is not None:
                    model = RECORDED_MODEL
            vocab = backend.vocab()
            prior_labels = {item["row"]: translate_label(game_dir, item.get("label"))
                            for item in actual.get("top3", []) if "row" in item}
            alternatives = [] if automatic else result.get("actions") or actual.get("top3", [])
            top = []
            identical_card = False
            if game[schema.G.IN_COMBAT] and alternatives:
                import combat_diff as _cd
                top, identical_card = _cd.merge_identical_combat_top(
                    frame,
                    schema,
                    alternatives,
                    chosen,
                    lambda idx, opt: translate_label(game_dir, opt.get("label")) or prior_labels.get(idx) or action_label(frame, idx, schema, vocab, names),
                    probability,
                    limit=3,
                )
            else:
                for option in alternatives:
                    index = option.get("row")
                    if not isinstance(index, int) or index < 0 or option.get("banned"):
                        continue
                    top.append(dict(
                        label=translate_label(game_dir, option.get("label")) or prior_labels.get(index) or action_label(frame, index, schema, vocab, names),
                        prob=probability(option.get("prob")), win=probability(option.get("win")), played=index == chosen,
                    ))
                    if len(top) == 3:
                        break
            context = seat_context(frame, schema, vocab, names, seat)
            mark = {}
            if live:
                mark["live_result"] = True
            if game[schema.G.IN_COMBAT] and not automatic and not (0 <= chosen < frame.n_actions):
                # Retain the original ranking only until missing actions are verified.
                mark["_unmatched_result"] = result
            elif game[schema.G.IN_COMBAT]:
                mark["_chosen_index"] = chosen
            if not game[schema.G.IN_COMBAT]:
                mark["ai_action"] = preferred_action(alternatives, frame.n_actions)
                # Exclude transport/session headers, retain every observed game
                # field, table and trailer. Only identical states prove a rollback.
                mark["state_fingerprint"] = hashlib.sha256(
                    str(frame.vocab_hash).encode("ascii") + b":" + payload[schema.GLOBAL_OFFSET:]
                ).hexdigest()
            if game[schema.G.IN_COMBAT]:
                index = 0 if automatic and frame.n_actions == 1 else chosen
                mark["_observed_input"] = observed_input(frame, index, schema, vocab)
                if kind == "CARDSELECT":
                    g = schema.G
                    mark["_picker"] = tuple(int(game[k]) for k in (
                        g.KIND_SUB, g.PROMPT_KEY, g.PROMPT_SOURCE_CAT, g.PROMPT_SOURCE_ID, g.SEL_MIN, g.SEL_MAX))
                    mark["_selected_count"] = int(game[g.SEL_COUNT])
                if identical_card:
                    mark["identical_card"] = True
                context.update(combat_context(frame, schema, vocab, names, seat))
                context["inventory"] = combat_inventory(frame, schema, vocab, names, seat)
                if expected == "REGENT":
                    context["stars"] = hand_stars(seat, schema)
                mark["encounter"] = "、".join(dict.fromkeys(
                    vocab_label(vocab, "monster", creature[schema.CreatureCol.MODEL_ID], names)
                    or "未识别的敌人"
                    for creature in frame.table(schema.Table.CREATURES)
                    if creature[schema.CreatureCol.KIND] == schema.CreatureKind.ENEMY
                ))
            flow = flows.get(serial)
            forced = (binding is not None and kind == "EVENT" and not blocked
                      and flow is not None and flow.status == "completed"
                      and forced_event(records, pos, flow.end, schema))
            if forced:
                mark["forced_continuation"] = True
            if flow is not None:
                mark["choice_status"] = flow.status
                if flow.end is not None:
                    mark["choice_result"] = f"{folder.name}:{flow.end}"
                if flow.status == "incomplete":
                    mark["replay_status"] = "未录到选择完成或取消后的画面，当前版本无法复盘此选择"
            if kind == "EVENT" and game[schema.G.EVENT_FLAGS] & schema.EventFlag.ANCIENT:
                mark["ancient"] = True
            if not game[schema.G.IN_COMBAT] and kind != "COMBAT" and vocab is not None:
                mark.update(room_inventory(frame, schema, vocab, names))
            chosen_label = ""
            if 0 <= chosen < frame.n_actions:
                choice = frame.table(schema.Table.ACTIONS)[chosen]
                mark["decision_verb"] = schema.Verb(int(choice[schema.ActionCol.VERB])).name
                chosen_label = translate_label(game_dir, actual.get("chosen_label")) or action_label(frame, chosen, schema, vocab, names)
                if actual.get("_journal") and kind in ("CARDREWARD", "BUNDLE"):
                    chosen_label = branch_label(frame, chosen, schema, vocab or ledger_vocab, names)
                if game[schema.G.IN_COMBAT] and mark["decision_verb"] == "USE_POTION":
                    mark["used_potion"] = potion_action_name(frame, choice, schema, vocab, names) or "药水"
                if kind == "SHOP":
                    from shop_branches import removal_purchase, shop_source

                    mark["shop_purchase"] = shop_source(frame, chosen) is not None
                    mark["shop_removal"] = mark["shop_purchase"] and removal_purchase(frame, chosen, vocab)
                if mark.get("ancient") and mark["decision_verb"] == "CHOOSE_OPTION":
                    src = int(choice[schema.ActionCol.SRC_ROW])
                    option = frame.table(schema.Table.OPTIONS)[src]
                    if option[schema.OptionCol.REF_TABLE] == schema.Table.RELICS:
                        relic = frame.table(schema.Table.RELICS)[option[schema.OptionCol.REF_ROW]]
                        mark["ancient_choice"] = vocab_label(vocab, "relic", relic[schema.RelicCol.RELIC_ID], names)
            row = dict(
                serial=serial, id=f"{folder.name}:{serial}", session=folder.name, step=int(frame.step_id),
                kind=kind, act=int(game[schema.G.ACT_INDEX]) + 1, floor=int(game[schema.G.TOTAL_FLOOR]),
                won=int(game[schema.G.COMBATS_WON]), combat=bool(game[schema.G.IN_COMBAT]),
                round=int(game[schema.G.COMBAT_ROUND]), automatic=automatic,
                hp=hp, max_hp=health, predicted_hp=probability(result.get("hp_pred")), pwin=pwin, model=model,
                chosen=chosen_label, gold=int(seat[schema.SeatCol.GOLD]) if seat is not None else None,
                top=top, context=context, **mark,
            )
            if kind == "POTION":
                # The action can share an observation with the preceding purchase's result.
                row["screen_kind"] = screen_kind
            if mark.get("ancient") and not automatic and vocab is not None and mark.get("decision_verb") == "CHOOSE_OPTION":
                from event_branches import event_actions
                from review_nodes import clean_choice

                row["ancient_options"] = [
                    dict(label=clean_choice(prior_labels.get(index) or branch_label(frame, index, schema, vocab, names)),
                         played=index == chosen, ai=index == row.get("ai_action"))
                    for index in event_actions(frame, vocab)
                ]
            if kind in ("CARDREWARD", "BUNDLE") and not automatic and vocab is not None:
                row["card_options"] = [
                    dict(label=branch_label(frame, index, schema, vocab, names), played=index == chosen,
                         ai=index == row.get("ai_action"))
                    for index in card_reward_options(frame, schema)
                ]
            if kind == "MAP" and not automatic and not blocked:
                choices = route_choices(frame, chosen, schema, vocab or getattr(backend, "vocab_obj", None))
                if choices:
                    if actual.get("chosen", -1) == -1:
                        row["chosen"] = choices[chosen][1]
                        row["route_confirmed_by_landing"] = True
                    row["route_options"] = [dict(label=label, played=index == chosen, ai=index == row.get("ai_action"))
                                            for index, (_, label) in choices.items()]
                    if isinstance(backend, SpireNetBackend) and pwin is not None and result.get("model") == model:
                        context = capture_branch_context(backend, tracker)
                        work = iter_route_scores(backend, frame, choices, chosen, row, context, expected)
                        if defer:
                            jobs.append((row["id"], "route_options", work))
                        else:
                            try:
                                estimates = finish_scores(work)
                                if estimates:
                                    row["route_options"] = estimates
                            except (IndexError, KeyError, ValueError, RuntimeError) as exc:
                                if len(errors) < 3:
                                    errors.append(f"有路线未完成估值（{type(exc).__name__}）。")
            if (not blocked and not forced and flow is not None and flow.status == "completed"
                    and isinstance(backend, SpireNetBackend) and pwin is not None):
                labels = {**prior_labels, chosen: row["chosen"]}
                if kind == "BUNDLE" and vocab is not None:
                    labels = {index: branch_label(frame, index, schema, vocab, names)
                              for index in card_reward_options(frame, schema)}
                    row["chosen"] = labels.get(chosen, row["chosen"])
                pending_by_end[flow.end].append((frame, chosen, labels, row,
                                                 capture_branch_context(backend, tracker)))
            if not peek:
                previous = chosen
            yield row, jobs


def process_frames(sessions, backend, advisor, expected, progress, ledger=None, ledger_vocab=None):
    logs = picked_actions(advisor, sessions)
    rows = []
    errors = []
    groups = {folder: frame_files(folder) for folder in sessions}
    total = sum(map(len, groups.values()))
    for folder, entries in groups.items():
        for row, _ in scan_frames(folder, entries, backend, logs, expected, errors,
                                  ledger=ledger, ledger_vocab=ledger_vocab):
            rows.append(row)
            if len(rows) == 1 or len(rows) % 15 == 0 or len(rows) == total:
                progress(f"正在分析 {len(rows)} / {total} 个决策画面…")
    return rows, errors


def visible_steps(rows):
    """Keep the exact observations for audit, use stable frames for transitions."""
    return [r for r in rows if r.get("observation") != "relic_counter"]


def review_path(rows, *, journal=None):
    """Discard superseded actions only when a new session proves a rollback."""
    retained = []
    restarted = []
    for session, group in itertools.groupby(rows, key=lambda row: row["session"]):
        attempt = list(group)
        first = attempt[0]
        continuity = session
        if first.get("reloaded") and retained:
            continuity = retained[-1]["continuity"]
        if retained and journal is None:
            previous = retained[-1]
            fingerprint = first.get("state_fingerprint")
            if not first["combat"] and first["step"] == 1 and fingerprint:
                # A room can resume part way through a menu chain. Match the
                # latest identical state, not merely the floor or translated name,
                # so earlier purchases/choices that survived remain in the path.
                match = next((i for i in range(len(retained) - 1, -1, -1)
                              if not retained[i]["combat"]
                              and (retained[i]["act"], retained[i]["floor"], retained[i]["won"])
                              == (first["act"], first["floor"], first["won"])
                              and retained[i].get("state_fingerprint") == fingerprint), None)
                if match is not None:
                    replaced = retained[match:]
                    if any(row.get("chosen") for row in replaced):
                        first["room_reloaded"] = True
                    # A resume can start AFTER an earlier purchase/menu action.
                    # Keep that exact result frame as the previous action's
                    # endpoint, but suppress its now-superseded outgoing action.
                    boundary = None
                    if (match and retained[match - 1]["session"] == retained[match]["session"]
                            and retained[match - 1]["floor"] == first["floor"]):
                        boundary = dict(retained[match], chosen="", top=[], decision_verb="",
                                        route_options=[], path_boundary=True)
                        boundary.pop("action_after_hp", None)
                        boundary.pop("action_after_pwin", None)
                    del retained[match:]
                    if boundary is not None:
                        retained.append(boundary)
            previous = retained[-1] if retained else None
            fight = (first["act"], first["floor"], first["won"])
            if (previous and previous["combat"] and first["combat"] and first["round"] == 1 and
                    fight == (previous["act"], previous["floor"], previous["won"])):
                continuity = previous["continuity"]
                while retained:
                    row = retained[-1]
                    if not row["combat"] or (row["act"], row["floor"], row["won"]) != fight:
                        break
                    retained.pop()
                restarted.append(first["floor"])
                first["reloaded"] = True
        for row in attempt:
            row["continuity"] = continuity
        retained.extend(attempt)
    visible = visible_steps(retained)
    for row, following in zip(visible, visible[1:]):
        if row["chosen"] and not row.get("incomplete_group") and row["session"] == following["session"]:
            row["action_after_hp"] = following["hp"]
            if row["model"] == following["model"]:
                row["action_after_pwin"] = following["pwin"]
    return retained, restarted


def build_report(run_path, *, advisor=ADVISOR, mod=None, sessions_override=None, progress=print):
    import progressive
    return progressive.analyze(run_path, mod, lambda report: None, lambda: (None, None), progress,
                               advisor=advisor, sessions_override=sessions_override)


def complete_alternatives(point):
    """Count outer operations only. Card targets belong to their parent."""
    options = point.get("choice_results") or ()
    return (not point.get("replay_status") and len(options) >= 2
            and all(probability(option.get("win")) is not None for option in options))


def alternative_warning(points, finished_sources=None):
    """Count only final-path decisions, never their room anchors or in-flight jobs."""
    failures = {}
    for point in points:
        if point.get("review_kind") not in ("choice", "route"):
            continue
        source = point["review_source"]
        if finished_sources is not None and source not in finished_sources:
            continue
        if not complete_alternatives(point):
            failures[source] = point["floor"]
    if failures:
        return (f"{len(failures)} 个选择的备选估值不完整，最早在第 {min(failures.values())} 层。"
                "这些选择未计入损失排行。")
    return ""


def _settle_combat(visible, attempt):
    """Bind the terminal outcome after rollback, without fabricating an Advisor decision."""
    if not attempt or not visible or not attempt["actions"]:
        return None
    tail, action, end = visible[-1], attempt["actions"][-1], attempt["end"]
    hand = tail
    # A recorded zero-HP boundary may already follow the last committed action.
    if not tail["combat"]:
        if end["won"] or len(visible) < 2 or tail["floor"] != attempt["floor"] or tail["hp"] != 0:
            return None
        hand = visible[-2]
        if tail["session"] != hand["session"] or tail["won"] != hand["won"]:
            return None
    if (not hand["combat"] or hand["floor"] != attempt["floor"]
            or hand.get("combat_attempt") != attempt["attempt"]
            or hand.get("combat_seq") != len(attempt["actions"])):
        return None
    # A known outcome does not make an unverified or missing last input comparable.
    if (hand.get("chosen") and not hand.get("incomplete_group") and hand.get("pwin") is not None
            and action.get("seq") == hand["combat_seq"] and action.get("attempt") == attempt["attempt"]
            and hand["session"] == action.get("session") == end.get("session")
            and end.get("serial") is not None and end["serial"] in (action.get("serial"), tail.get("serial"))):
        hand.update(action_after_hp=end["hp"], action_after_pwin=float(end["won"]))
    return dict(id=hand["id"], hp=end["hp"], won=end["won"])


def _logged_fight(attempts, encounters, terminal):
    """A fight can end before the player has any input. Keep it out of the decision list."""
    att = combat_actions.final_attempt(attempts)
    fl = att["floor"]
    names = encounters.get(fl, [])
    name = names[0] if names else f"第 {fl} 层战斗"
    label = f"战斗 · {name}"
    win = None
    if att is terminal:
        label += " · 通关" if att["won"] else " · 死亡"
        win = float(att["won"])
    hp = (att.get("end") or {}).get("hp")
    source = f"combat-ledger-{fl}"
    return {
        "id": source, "floor": fl, "stage": label if att is terminal else name, "review_label": label, "hp": hp,
        "encounter": name, "review_kind": "fight", "review_category": "fight", "review_source": source,
        "combat": True, "round": max((int(a.get("round") or 0) for a in att["actions"]), default=1),
        "won": int(att["won"]), "continuity": "", "model": "", "pwin": win, "reloaded": len(attempts) > 1,
        "battle": {
            "id": source, "floor": fl, "start_hp": att["begin"].get("hp"),
            "actual": hp, "actual_win": win, "potions_used": [],
        },
        "choice_results": [], "effects": [], "shop_purchases": [],
    }


def assemble_report(run, run_path, history, sessions, rows, warnings, reward_log=(), *,
                    finished_sources=None, combat_log=None, journal=None):
    from review_nodes import timeline as review_timeline

    warnings = list(warnings)
    if combat_log is None:
        import combat_steps
        combat_log = combat_steps.load_ledger(run, warnings)
    terminal = combat_actions.confirmed_death(run, combat_log)
    if run.get("win") is True:
        terminal = journal.victory if journal is not None else combat_actions.confirmed_victory(run, combat_log)
        if terminal and journal is None:
            # Direct reports can also include reward observations after the final hand.
            last = next((i for i in reversed(range(len(rows))) if rows[i]["combat"]), None)
            if last is not None and rows[last].get("combat_attempt") == terminal["attempt"]:
                rows = rows[:last + 1]
    rows = [dict(row) for row in rows]
    player = next(iter(run.get("players") or []), {})
    name = char_key(player.get("character"))
    if rows and rows[0]["floor"] > 1:
        warnings.append(f"最早可用的录制在第 {rows[0]['floor']} 层。")
    rows, restarted = review_path(rows, journal=journal)
    # Report missing choice results only after rollback has selected the final
    # path. Abandoned choices and preserved result-only boundaries are not errors.
    for row in rows:
        if row.get("choice_status") == "incomplete" and row.get("chosen") and not row.get("path_boundary"):
            message = f"第 {row['floor']} 层：{row['replay_status']}。"
            if message not in warnings:
                warnings.append(message)
    encounters = {item["floor"]: item.get("encounters", []) for item in history}
    for row in rows:
        names = encounters.get(row["floor"], [])
        if row["combat"] and len(names) == 1:
            row["encounter"] = names[0]
    visible = visible_steps(rows)
    outcome = _settle_combat(visible, terminal)
    points, battles = review_timeline(visible, history, outcome=outcome)
    if not points and combat_log:
        points = [_logged_fight(attempts, encounters, terminal)
                  for _, attempts in sorted(combat_log.items()) if attempts]
        battles = [p["battle"] for p in points]
        if "这局没有匹配的决策录制。" in warnings:
            warnings.remove("这局没有匹配的决策录制。")
        warnings.insert(0, f"未开启 Advisor 静默录制，已从战斗录制载入 {len(points)} 场战斗（可直接运行模型重打与逐回合分歧分析）。")
    elif terminal and not terminal["actions"] and not any(b["floor"] == terminal["floor"] for b in battles):
        point = _logged_fight(combat_log[terminal["floor"]], encounters, terminal)
        points.append(point)
        battles.append(point["battle"])
    for row in (*points, *rows):
        if row.get("review_kind") != "choice":
            row.pop("comparison", None)
            row.pop("conservative_loss", None)
        for internal in ("deck_state", "relic_state", "potion_state", "used_potion", "actual_win", "estimates",
                         "ai_action", "_unmatched_result", "_chosen_index", "_observed_input",
                         "_picker", "_selected_count"):
            row.pop(internal, None)
    restarted.extend(r["floor"] for r in rows if r.get("reloaded"))
    if restarted:
        floors = "、".join(map(str, dict.fromkeys(restarted)))
        warnings.insert(0, f"第 {floors} 层战斗读档重打，已按最后一次计入。")
    revisited = list(dict.fromkeys(row["floor"] for row in rows if row.get("room_reloaded")))
    if revisited:
        floors = "、".join(map(str, revisited))
        warnings.insert(0, f"第 {floors} 层房间重新进入，已按最后一次选择计入。")
    if summary := alternative_warning(points, finished_sources):
        warnings.insert(0, summary)
    when = run.get("start_time")
    stamp = dt.datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M") if isinstance(when, (int, float)) else run_path.stem
    return dict(
        title=f"{CHARACTERS.get(name, asset_name(player.get('character')) or '对局')} · A{run.get('ascension', '—')}",
        result="弃局" if run.get("was_abandoned") else "通关" if run.get("win") else "未通关",
        date=stamp, version=run.get("build_id") or "", character=name, points=points,
        history=history, decisions=rows, battles=battles, warnings=warnings, rewards=reward_log,
        live_results=sum(bool(row.get("live_result")) for row in rows),
        reconstructed_steps=sum(bool(row.get("reconstructed")) for row in rows),
        combat_actions=sum("combat_seq" in row for row in rows),
        unvalued_actions=sum(row.get("observation") == "action_only" for row in rows),
        model=sorted({row["model"] for row in rows if row["model"]}),
        sessions=[folder.name for folder in sessions],
    )


