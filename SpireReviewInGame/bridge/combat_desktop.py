"""Desktop-isolated combat replay worker using Explorer COM + ReplayPipe (avoids Steam Overlay injection)."""
from __future__ import annotations

import base64
from contextlib import suppress
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid

import combat_replay
from replay_desktop import CONNECT_TIMEOUT, SHUTDOWN_TIMEOUT, launch_through_explorer
from replay_pipe import ReplayPipe


STEP_TIMEOUT = 120


def _pick_best_action(infer_res: dict) -> int:
    if "action" in infer_res and infer_res["action"] is not None:
        return int(infer_res["action"])
    if "chosen" in infer_res and infer_res["chosen"] is not None:
        return int(infer_res["chosen"])
    for item in infer_res.get("actions") or ():
        if not item.get("banned") and item.get("row") is not None:
            return int(item["row"])
    return 0


def _action_prob(infer_res: dict, row: int) -> float:
    for item in infer_res.get("actions") or ():
        if item.get("row") == row:
            return float(item.get("prob") or 0.0)
    return 0.0


class DesktopCombatReplayClient:
    """Drop-in Steam-Overlay-safe replacement for CombatReplayClient when launched from inside the game."""

    def __init__(self, dotnet: Path, spirehost_dll: Path, game_dir: Path, vocab_dir: Path):
        self.dotnet = Path(dotnet)
        self.spirehost_dll = Path(spirehost_dll)
        self.game_dir = Path(game_dir)
        self.vocab_dir = Path(vocab_dir)
        self.job: TemporaryDirectory | None = None
        self.pipe: ReplayPipe | None = None
        self.ready = False

    def start(self):
        if self.ready and self.pipe is not None:
            return
        self.job = TemporaryDirectory(prefix="spire-review-combat-desktop-")
        workspace = Path(self.job.name)
        secret = os.urandom(32)
        self.pipe = ReplayPipe(secret, server=True)
        (workspace / "key").write_bytes(secret)
        (workspace / "config.json").write_text(
            json.dumps({
                "dotnet": str(self.dotnet),
                "spirehost_dll": str(self.spirehost_dll),
                "game_dir": str(self.game_dir),
                "vocab_dir": str(self.vocab_dir),
            }),
            encoding="utf-8",
        )
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        exe = pythonw if pythonw.is_file() else python
        args = ["-B", "-X", "utf8", str(Path(__file__).resolve()), str(workspace)]
        launch_through_explorer(exe, args, Path(__file__).resolve().parent)
        self.pipe.accept(CONNECT_TIMEOUT)
        hello = self.pipe.receive(CONNECT_TIMEOUT)
        if not isinstance(hello, dict) or not hello.get("ready"):
            err = hello.get("error") if isinstance(hello, dict) else "桌面战斗重放进程未就绪"
            self.close()
            raise RuntimeError(str(err))
        self.ready = True

    def run_baseline(
        self,
        save_path: Path,
        actions: list[dict],
        *,
        event_actions: list[int] | None = None,
        event_choice_keys: list[str] | None = None,
        disabled_melted: list[dict] | None = None,
        flags: int = 134216475,
        capture_frames: bool = False,
    ) -> tuple[dict, float]:
        self.start()
        assert self.pipe is not None
        req = {
            "mode": "baseline",
            "save": str(save_path),
            "actions": actions,
            "eventActions": event_actions or [],
            "eventChoiceKeys": event_choice_keys or [],
            "disabledMelted": disabled_melted or [],
            "flags": flags,
            "captureFrames": bool(capture_frames),
        }
        t0 = time.perf_counter()
        self.pipe.send({"cmd": "baseline", "req": req}, STEP_TIMEOUT)
        msg = self.pipe.receive(STEP_TIMEOUT)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(msg, dict) or msg.get("event") == "error":
            raise RuntimeError(str((msg or {}).get("error") or "桌面战斗基线重放失败"))
        return msg["data"], dt_ms

    def run_takeover(
        self,
        save_path: Path,
        actions: list[dict],
        engine,
        *,
        from_turn: int = 1,
        max_turns: int = 0,
        max_steps: int = 250,
        event_actions: list[int] | None = None,
        event_choice_keys: list[str] | None = None,
        disabled_melted: list[dict] | None = None,
        flags: int = 134216475,
        initial_context: dict | None = None,
        player_frames=None,
        on_heartbeat=None,
        check_cancelled=None,
    ) -> tuple[dict, float]:
        self.start()
        assert self.pipe is not None
        req = {
            "mode": "takeover",
            "save": str(save_path),
            "actions": actions,
            "fromTurn": int(from_turn),
            "maxTurns": int(max_turns),
            "maxSteps": int(max_steps),
            "eventActions": event_actions or [],
            "eventChoiceKeys": event_choice_keys or [],
            "disabledMelted": disabled_melted or [],
            "flags": flags,
        }
        game_id = f"combat-takeover-{uuid.uuid4().hex[:12]}"
        inherited_prev = combat_replay.install_context(engine, game_id, initial_context)
        req_seq = 0
        observations = []
        t0 = time.perf_counter()
        self.pipe.send({"cmd": "takeover", "req": req}, STEP_TIMEOUT)
        try:
            while True:
                msg = self.pipe.receive(STEP_TIMEOUT)
                if not isinstance(msg, dict):
                    raise RuntimeError("桌面战斗重放管道返回空消息")
                event = msg.get("event")
                if event == "heartbeat":
                    if on_heartbeat is not None:
                        on_heartbeat(msg.get("data") or {})
                    continue
                if event == "decision":
                    if check_cancelled is not None:
                        try:
                            check_cancelled()
                        except BaseException:
                            with suppress(OSError):
                                self.pipe.send({"cancel": True}, SHUTDOWN_TIMEOUT)
                                self.pipe.receive(SHUTDOWN_TIMEOUT)
                            raise
                    dec = msg["data"]
                    raw = base64.b64decode(dec["frame"])
                    prev_action = inherited_prev if req_seq == 0 else int(dec.get("prevAction", -1))
                    req_seq += 1
                    res = engine.infer(
                        req_id=req_seq,
                        game=game_id,
                        frame_bytes=raw,
                        prev_action=prev_action,
                        peek=False,
                    )
                    chosen = _pick_best_action(res)
                    observations.append((dec["step"], dec["turn"], chosen, raw, res.get("actions"), res.get("pwin")))
                    pwin = float(res.get("pwin") or 0.0)
                    prob = _action_prob(res, chosen)
                    self.pipe.send({"action": chosen, "pwin": pwin, "prob": prob}, STEP_TIMEOUT)
                    continue
                if event == "done":
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    return combat_replay.attach_model_steps(msg["data"], observations, engine, player_frames), dt_ms
                raise RuntimeError(str(msg.get("error") or f"未知战斗重放事件：{event}"))
        finally:
            combat_replay.cleanup_context(engine, game_id)

    def close(self):
        job, self.job = self.job, None
        pipe, self.pipe = self.pipe, None
        was_ready = self.ready
        self.ready = False
        try:
            if was_ready and pipe is not None:
                with suppress(OSError, TimeoutError):
                    pipe.send(None, SHUTDOWN_TIMEOUT)
                    pipe.receive(SHUTDOWN_TIMEOUT)
        finally:
            if pipe is not None:
                pipe.close()
            if job is not None:
                with suppress(OSError):
                    job.cleanup()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()


def _desktop_worker(workspace_str: str):
    workspace = Path(workspace_str)
    pipe: ReplayPipe | None = None
    proc: subprocess.Popen | None = None
    try:
        key_file = workspace / "key"
        secret = key_file.read_bytes()
        key_file.unlink()
        cfg = json.loads((workspace / "config.json").read_text(encoding="utf-8"))
        pipe = ReplayPipe(secret, server=False)

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        kernel.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel.GetModuleHandleW.restype = ctypes.c_void_p
        if kernel.GetModuleHandleW("gameoverlayrenderer64.dll"):
            pipe.send({"error": "桌面战斗重放程序仍加载了 Steam 游戏内覆盖层"}, SHUTDOWN_TIMEOUT)
            return

        cmd = [
            cfg["dotnet"],
            cfg["spirehost_dll"],
            "--combat-replay-serve",
            "--game-dir", cfg["game_dir"],
            "--vocab-dir", cfg["vocab_dir"],
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pipe.send({"ready": True}, CONNECT_TIMEOUT)

        assert proc.stdin is not None and proc.stdout is not None
        while True:
            command = pipe.receive(None)
            if command is None:
                break
            req = command["req"]
            proc.stdin.write(json.dumps(req, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    err = proc.stderr.read() if proc.stderr else ""
                    pipe.send({"event": "error", "error": f"SpireHost 意外退出：{err[-300:]}"}, SHUTDOWN_TIMEOUT)
                    return
                if line.startswith("@combat-heartbeat "):
                    pipe.send({"event": "heartbeat", "data": json.loads(line[len("@combat-heartbeat "):])}, STEP_TIMEOUT)
                elif line.startswith("@combat-decision "):
                    pipe.send({"event": "decision", "data": json.loads(line[len("@combat-decision "):])}, STEP_TIMEOUT)
                    reply = pipe.receive(STEP_TIMEOUT)
                    proc.stdin.write(json.dumps(reply, separators=(",", ":")) + "\n")
                    proc.stdin.flush()
                elif line.startswith("@combat-replay "):
                    pipe.send({"event": "done", "data": json.loads(line[len("@combat-replay "):])}, STEP_TIMEOUT)
                    break
    except (OSError, EOFError, TimeoutError):
        return
    finally:
        if proc is not None:
            with suppress(OSError):
                if proc.stdin:
                    proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        if pipe is not None:
            with suppress(OSError, TimeoutError):
                pipe.send({"closed": True}, SHUTDOWN_TIMEOUT)
            pipe.close()


if __name__ == "__main__":
    _desktop_worker(sys.argv[1])
