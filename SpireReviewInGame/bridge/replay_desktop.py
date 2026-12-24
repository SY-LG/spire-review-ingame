"""Launch the replay worker through Windows Explorer instead of the game process."""
from __future__ import annotations

import base64
from contextlib import suppress
import ctypes
import json
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

CONNECT_TIMEOUT = 25
REQUEST_TIMEOUT = 65
SHUTDOWN_TIMEOUT = 10


def launch_through_explorer(executable, arguments, directory):
    # Find the desktop view's Application so ShellExecute runs in Explorer.
    # Creating Shell.Application and launching directly would use the caller.
    try:
        import pythoncom
        import pywintypes
        import win32com.client
        from win32com.client import VARIANT
        from win32com.shell import shellcon
    except ImportError:
        launch_through_powershell(executable, arguments, directory)
        return

    try:
        pythoncom.CoInitialize()
        try:
            windows = win32com.client.dynamic.Dispatch(pythoncom.CoCreateInstance(
                pywintypes.IID("{9BA05972-F6A8-11CF-A442-00A0C90A8F39}"), None,
                pythoncom.CLSCTX_LOCAL_SERVER, pythoncom.IID_IDispatch))
            handle = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            empty = VARIANT(pythoncom.VT_EMPTY, None)
            desktop = windows.FindWindowSW(empty, empty, shellcon.SWC_DESKTOP, handle, shellcon.SWFO_NEEDDISPATCH)
            desktop.Document.Application.ShellExecute(str(executable), subprocess.list2cmdline(arguments),
                                                      str(directory), "open", 0)
        finally:
            pythoncom.CoUninitialize()
    except (pywintypes.com_error, AttributeError) as exc:
        try:
            launch_through_powershell(executable, arguments, directory)
        except (subprocess.SubprocessError, OSError):
            raise RuntimeError(f"资源管理器未能启动桌面重放程序（0x{getattr(exc, 'hresult', 0) & 0xffffffff:08X}）") from None


def launch_through_powershell(executable, arguments, directory):
    script = """
        $ErrorActionPreference = 'Stop'
        $shell = New-Object -ComObject Shell.Application
        $window = 0
        $desktop = $shell.Windows().FindWindowSW(0, $null, 8, [ref]$window, 1)
        $desktop.Document.Application.ShellExecute(
            $env:SPIRE_REPLAY_PYTHON, $env:SPIRE_REPLAY_ARGUMENTS, $env:SPIRE_REPLAY_DIRECTORY, 'open', 0)
    """
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                   env={**os.environ, "SPIRE_REPLAY_PYTHON": str(executable),
                        "SPIRE_REPLAY_ARGUMENTS": subprocess.list2cmdline(arguments),
                        "SPIRE_REPLAY_DIRECTORY": str(directory)},
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=15)


def send(path, message):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(message), encoding="utf-8")
    until = monotonic() + 2
    while True:
        try:
            temp.replace(path)
            return
        except PermissionError:
            if monotonic() >= until:
                raise
            sleep(0.015)


def receive(path, timeout, stop=None):
    until = monotonic() + timeout
    while path.parent.is_dir() and (stop is None or not stop.exists()):
        try:
            data = path.read_bytes()
            path.unlink()
        except (FileNotFoundError, PermissionError) as error:
            if monotonic() >= until:
                if isinstance(error, PermissionError):
                    raise
                return None
            sleep(0.015)
        else:
            return json.loads(data)
    return None


class DesktopReplay:
    def __init__(self, directory):
        self.directory = directory
        self.job = None
        self.transport = os.environ.get("SPIRE_REVIEW_TRANSPORT", "pipe")
        self.pipe = None
        self.ready = False
        self.failed = False
        self.error = ""
        self.evidence = None

    def _start(self):
        self.job = TemporaryDirectory(prefix="spire-review-desktop-")
        workspace = Path(self.job.name)
        if self.transport == "pipe":
            from replay_pipe import ReplayPipe

            # Only the bootstrap file is shared. Never put the secret on the
            # command line, or rely on Explorer inheriting our environment.
            secret = os.urandom(32)
            self.pipe = ReplayPipe(secret, server=True)
            (workspace / "key").write_bytes(secret)
        elif self.transport == "file":
            self.inbox = workspace / "request.json"
            self.outbox = workspace / "response.json"
        else:
            raise ValueError("SPIRE_REVIEW_TRANSPORT 只支持 pipe 或 file")
        interpreter = Path(sys.executable).with_name("pythonw.exe")
        launch_through_explorer(interpreter,
                                ["-B", str(Path(__file__).resolve()), self.job.name, str(self.directory), self.transport],
                                workspace.parent)
        if self.pipe:
            self.pipe.accept(CONNECT_TIMEOUT)
            info = self.pipe.receive(CONNECT_TIMEOUT)
        else:
            info = receive(self.outbox, CONNECT_TIMEOUT)
        if info is None:
            raise RuntimeError("桌面重放程序启动超时")
        if not info.get("ready"):
            raise RuntimeError(info.get("error") or "桌面重放程序未就绪")
        self.ready = True

    def request(self, file, actions, flags, fork=-1, seed=0, disabled_melted=(), counter_states=(), page_number=None):
        from room_replay import decode_response

        if self.failed:
            raise RuntimeError(self.error)
        self.evidence = None
        try:
            if self.job is None:
                self._start()
            command = [str(file), actions, flags, fork, seed, disabled_melted, counter_states, page_number]
            if self.pipe:
                self.pipe.send(command, REQUEST_TIMEOUT)
                result = self.pipe.receive(REQUEST_TIMEOUT)
            else:
                send(self.inbox, command)
                result = receive(self.outbox, REQUEST_TIMEOUT)
            if result is None:
                raise RuntimeError("桌面重放程序未返回结果")
            if result.get("error"):
                raise RuntimeError(result["error"])
            self.evidence = result.get("evidence")
            return decode_response(result)
        except (EOFError, OSError, ValueError, RuntimeError) as exc:
            self._fail(str(exc))
        except Exception as exc:
            self._fail(f"桌面重放程序启动失败（{type(exc).__name__}）")

    def _fail(self, message):
        self.failed = True
        self.error = message or "桌面重放程序提前退出"
        with suppress(OSError, RuntimeError):
            self.close()
        raise RuntimeError(self.error) from None

    def close(self):
        job, self.job = self.job, None
        if job is None:
            return
        workspace = Path(job.name)
        try:
            if self.ready:
                if self.pipe:
                    self.pipe.send(None, SHUTDOWN_TIMEOUT)
                    ack = self.pipe.receive(SHUTDOWN_TIMEOUT)
                else:
                    (workspace / "stop").touch()
                    ack = receive(workspace / "closed.json", SHUTDOWN_TIMEOUT)
                if ack != {"closed": True}:
                    raise RuntimeError("等待桌面重放进程释放文件超时")
        except OSError as exc:
            raise RuntimeError(f"桌面重放进程关闭失败（{exc}）") from exc
        finally:
            self.ready = False
            if self.pipe:
                self.pipe.close()
                self.pipe = None
            with suppress(OSError):
                job.cleanup()


def worker(job, directory, transport):
    from room_replay import DEATH, ReplayProcess

    replay = ReplayProcess(Path(directory))
    workspace = Path(job)
    inbox = workspace / "request.json"
    outbox = workspace / "response.json"
    stop = workspace / "stop"
    pipe = None

    def respond(message):
        if pipe:
            pipe.send(message, REQUEST_TIMEOUT)
        else:
            send(outbox, message)

    try:
        if transport == "pipe":
            from replay_pipe import ReplayPipe

            key = workspace / "key"
            pipe = ReplayPipe(key.read_bytes(), server=False)
            key.unlink()
        elif transport != "file":
            raise ValueError("未知的桌面重放通信方式")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        kernel.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel.GetModuleHandleW.restype = ctypes.c_void_p
        if kernel.GetModuleHandleW("gameoverlayrenderer64.dll"):
            respond({"error": "桌面重放程序仍加载了 Steam 游戏内覆盖层"})
            return
        respond({"ready": True})
        while True:
            # A long combat-only floor can leave a worker idle. Losing the pipe
            # wakes the reader immediately even if the parent was force-closed.
            command = pipe.receive(None) if pipe else receive(inbox, 90, stop)
            if command is None:
                break
            path, actions, flags, fork, seed, disabled_melted, counter_states, page_number = command
            try:
                data = replay.request(Path(path), actions, flags, fork, seed, disabled_melted, counter_states, page_number)
            except RuntimeError as exc:
                respond({"error": str(exc)})
                return
            respond({"frame": base64.b64encode(data).decode("ascii") if isinstance(data, bytes) else None,
                     "evidence": replay.evidence, "death": data is DEATH})
    except (OSError, EOFError):
        return
    finally:
        try:
            replay.close()
            # Acknowledge only after the native process released the runtime DLLs.
            with suppress(OSError):
                if pipe:
                    pipe.send({"closed": True}, SHUTDOWN_TIMEOUT)
                elif transport == "file":
                    send(workspace / "closed.json", {"closed": True})
        finally:
            if pipe:
                pipe.close()


if __name__ == "__main__":
    worker(*sys.argv[1:])
