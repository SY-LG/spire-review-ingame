"""Identify the recording before importing an analyzer. Never try another engine on failure."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re

import run_journal


LEGACY = "0.14.3"
CURRENT = "0.15.0"
UNKNOWN = "无法确认录制版本。缺少本局操作日志、旧版奖励记录或可核实的报告，当前版本无法复盘。"
CURRENT_FORMAT = 24
JOURNAL_BUCKET = "journal-0150"
BUCKET = {LEGACY: "legacy-0143", CURRENT: f"{JOURNAL_BUCKET}/{CURRENT_FORMAT}"}
# 0.14.3-dev, 013d6f187afd6af6efe48ac748b86eec388f5a99, bridge/*.py, normalized LF/EOF.
FROZEN_HASH = "f47e240ce8adf08809e96aba5fb2d6e254f6f20844d95b9f1cee8bd6a89a5b48"


def frozen_path():
    folder = Path(__file__).resolve().parents[1] / "legacy_0143"
    digest = hashlib.sha256()
    for path in sorted(folder.glob("*.py"), key=lambda p: p.name):
        digest.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    if digest.hexdigest() != FROZEN_HASH:
        raise RuntimeError("0.14.3 分析器文件不完整或已改变，请重新安装尖塔复盘。")
    return folder


def marker(root, seed, start):
    key = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16].upper()
    return root / "recordings" / f"{start}-{key}.journal"


def report_name(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() + ".json"


def _read(path, formats):
    try:
        with path.open(encoding="utf-8-sig") as stream:
            data = json.load(stream)
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    if (isinstance(data, dict) and data.get("cache_format") in formats
            and isinstance(data.get("saved_at"), str) and data["saved_at"]
            and all(isinstance(data.get(k), list) for k in ("model", "decisions", "points", "warnings"))
            and any(isinstance(row, dict) and row.get("pwin") is not None
                    and row.get("model") not in (None, "", "Advisor 对局日志") for row in data["decisions"])):
        return data
    return None


@dataclass
class Source:
    engine: str
    bucket: str = ""
    saved: dict | None = None

    @property
    def format(self):
        return self.saved["cache_format"] if self.saved else 0


class Index:
    """Scan the two append-only logs at most once per request, including a whole history list."""
    def __init__(self, root):
        self.root = Path(root)
        self.journal = set()
        self.damaged = set()
        self.legacy = set()
        self._scanned = set()

    def _scan(self, journal):
        if journal in self._scanned:
            return
        name = "run-journal.jsonl" if journal else "reward-actions.jsonl"
        try:
            with (self.root / name).open("rb") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        if journal:
                            self.damaged.update(re.findall(rb'"start"\s*:\s*(\d+)', line))
                        continue
                    if not isinstance(event, dict):
                        continue
                    seed, start = event.get("seed"), event.get("start")
                    if not isinstance(seed, str) or not seed or not run_journal.positive(start):
                        if journal and run_journal.positive(start):
                            self.damaged.add(str(start).encode())
                        continue
                    # Even an isolated load/end or an unknown schema excludes the old analyzer.
                    if journal:
                        self.journal.add((seed, start))
                    elif ((event.get("type") == "frame" and event.get("session")
                           and run_journal.positive(event.get("serial")) and run_journal.valid_hash(event.get("sha")))
                          or (event.get("instance") and type(event.get("seq")) is int)):
                        self.legacy.add((seed, start))
        except FileNotFoundError:
            pass
        self._scanned.add(journal)

    def identify(self, path, run):
        seed, start = run.get("seed"), run.get("start_time")
        reports = self.root / "reports"
        name = report_name(path)
        valid = isinstance(seed, str) and seed and run_journal.positive(start)
        current = reports / BUCKET[CURRENT] / name
        if current.is_file():
            return Source(CURRENT, BUCKET[CURRENT], _read(current, (CURRENT_FORMAT,)))
        # Older journal reports contain summed weights. Keep them readable and
        # separate from rebuilt reports, including when the recording is gone.
        old = reports / JOURNAL_BUCKET / name
        if old.is_file():
            return Source(CURRENT, JOURNAL_BUCKET, _read(old, (23,)))
        # The first journal build and the last 14.x release used the same directory.
        shared = _read(reports / "battle-inventory" / name, (22, 23))
        if shared and shared["cache_format"] == 23:
            return Source(CURRENT, "battle-inventory", shared)
        if valid:
            if marker(self.root, seed, start).is_file():
                return Source(CURRENT)
            self._scan(True)
            if (seed, start) in self.journal or str(start).encode() in self.damaged:
                return Source(CURRENT)
        previous = _read(reports / BUCKET[LEGACY] / name, (22,))
        if previous:
            return Source(LEGACY, BUCKET[LEGACY], previous)
        if shared:
            return Source(LEGACY, "battle-inventory", shared)
        original = _read(reports / name, (12, 13, 17))
        if original:
            return Source(LEGACY, "original", original)
        if valid:
            self._scan(False)
            if (seed, start) in self.legacy:
                return Source(LEGACY)
        return Source("")


def select(run_path):
    root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SpireReview"
    with run_path.open(encoding="utf-8-sig") as stream:
        run = json.load(stream)
    source = Index(root).identify(run_path, run)
    if not source.engine:
        raise RuntimeError(UNKNOWN)
    return source
