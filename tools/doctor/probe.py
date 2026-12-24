"""Embedded in the Windows tool. Emit only typed observations, never exception messages."""
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time

cfg = json.loads(os.environ.pop("SPIRE_REVIEW_PROBE"))


def emit(key, value):
    print("@sr " + key + "=" + str(value), flush=True)


def category(exc):
    if isinstance(exc, ModuleNotFoundError):
        return "missing" if exc.name in ("numpy", "torch") else "dependency"
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, TimeoutError) or "超时" in str(exc):
        return "timeout"
    if isinstance(exc, (EOFError, BrokenPipeError)):
        return "closed"
    if isinstance(exc, (ImportError, OSError)):
        return "native" if "DLL" in str(exc) or getattr(exc, "winerror", 0) in (126, 127, 193) else "io"
    if isinstance(exc, MemoryError):
        return "memory"
    if isinstance(exc, (ValueError, TypeError)):
        return "format"
    return "error"


def environment():
    emit("version", ".".join(map(str, sys.version_info[:3])))
    emit("bits", struct.calcsize("P") * 8)
    for name in ("numpy", "torch"):
        emit("stage", name)
        try:
            emit(name, importlib.import_module(name).__version__)
        except Exception as exc:
            emit(name, category(exc))


def models():
    advisor = Path(cfg["advisor"])
    root = advisor / "server"
    # Only import the supported v1.9.0 inference implementation. Never import arbitrary
    # scripts from an alternate or nested mod tree when diagnosing path problems.
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    if digest.hexdigest() != "e8af4b7e13aebfbf96a6b4a528d8dfb49a2c9232d60589c208f4175407687dd9":
        emit("server", "different")
        return
    sys.path.insert(0, str(root))
    emit("stage", "advisor")
    from infer import AdvisorEngine
    import torch
    torch.set_num_threads(2)
    emit("server", "ok")
    files = sorted(Path(cfg["models"]).glob("*.pt"))
    for role in cfg["roles"]:
        emit("stage", role)
        path = next((p for p in files if p.name.upper().startswith(role + "-")), None)
        if not path:
            emit(role, "missing")
            continue
        try:
            # Explicit manual selection: a fallback to a different checkpoint is not a pass.
            engine = AdvisorEngine(path, device="cpu", vocab_dir=advisor / "vocab",
                                   auto_switch_models=False, selection_mode="manual")
            emit(role, "ok" if engine.model.ckpt_path.resolve() == path.resolve() else "different")
            del engine
        except Exception as exc:
            emit(role, category(exc))
        gc.collect()


def listing():
    import runpy
    bridge = Path(cfg["bridge"])
    sys.path.insert(0, str(bridge))
    with tempfile.TemporaryDirectory(prefix="spire-review-doctor-") as tmp:
        result = Path(tmp) / "list.json"
        sys.argv = [str(bridge / "bridge.py"), "list", "--output", str(result)]
        emit("stage", "list")
        runpy.run_path(sys.argv[0], run_name="__main__")
        emit("stage", "decode")
        data = json.loads(result.read_text(encoding="utf-8-sig"))
        if not isinstance(data.get("runs"), list):
            raise ValueError()
        emit("count", len(data["runs"]))
        emit("captured", sum(r.get("captured") is True for r in data["runs"]))


def replay():
    base = Path(cfg["base"])
    sys.path.insert(0, str(base / "bridge"))
    import replay_desktop
    import replay_pipe
    mode = cfg["mode"]
    start = time.monotonic()

    def mark(name):
        emit("stage", name)
        emit(name, int((time.monotonic() - start) * 1000))

    class WatchedPipe(replay_pipe.ReplayPipe):
        def accept(self, timeout):
            mark("connect")
            super().accept(timeout)
            mark("ready")

        def send(self, message, timeout):
            mark("shutdown" if message is None else "request")
            super().send(message, timeout)
            if message is not None:
                mark("reply")

    replay_pipe.ReplayPipe = WatchedPipe

    class TestReplay(replay_desktop.DesktopReplay):
        def _start(self):
            mark("launch")
            super()._start()
            mark("request")

    def test(engine):
        worker = TestReplay(engine)
        worker.transport = mode
        try:
            worker.request(engine / "startup-check.save", [], 0)
        finally:
            if not worker.failed:
                mark("shutdown")
            worker.close()
        mark("closed")

    if cfg["staged"]:
        # Prepare an isolated copy, never call install() or edit the user's mod.
        import shutil
        sys.path.insert(0, str(base.parent))
        import install
        with tempfile.TemporaryDirectory(prefix="spire-review-doctor-") as tmp:
            mark("prepare")
            staged = Path(tmp) / "SpireReviewInGame"
            shutil.copytree(base / "replay-engine", staged / "replay-engine")
            test(install.prepare_replay(staged, Path(cfg["game"]), Path(cfg["advisor"])))
    else:
        test(base / "replay-engine")


try:
    {"env": environment, "models": models, "list": listing, "replay": replay}[cfg["task"]]()
    emit("result", "ok")
except Exception as exc:
    emit("result", category(exc))
    sys.exit(1)
