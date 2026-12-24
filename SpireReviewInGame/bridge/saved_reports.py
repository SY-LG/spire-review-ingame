"""Keep the last completed analysis for an exact finished run."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import recording_source
import review


FORMAT = recording_source.CURRENT_FORMAT


def path_for(run):
    with run.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return review.OUTPUT / "reports" / "battle-inventory" / f"{digest}.json"


def has_model_estimates(report):
    return any(row.get("pwin") is not None and row.get("model") not in (None, "", review.RECORDED_MODEL)
               for row in report.get("decisions", []) if isinstance(row, dict))


def load(path):
    try:
        data = review.read_json(path)
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("cache_format") != FORMAT
            or not isinstance(data.get("saved_at"), str)
            or not all(isinstance(data.get(key), list) for key in ("points", "decisions", "model", "warnings"))
            or not has_model_estimates(data)):
        return None
    return {**data, "from_cache": True}


def save(path, report):
    saved = {**report, "cache_format": FORMAT, "saved_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=f".{path.stem}-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(saved, stream, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return saved
