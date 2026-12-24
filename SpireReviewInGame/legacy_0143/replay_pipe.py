"""One local, authenticated, message-mode pipe per desktop replay worker (Windows)."""
import _winapi as win
import ctypes
import hashlib
import hmac
import json
from math import ceil
from time import monotonic


# Win32 flags not exposed by _winapi. The client allows no server impersonation.
PIPE_REJECT_REMOTE_CLIENTS = 0x8
SECURITY_SQOS_PRESENT = 0x100000
BUFFER = 64 * 1024
MAX_MESSAGE = 16 * 1024 * 1024


def _finish(operation, deadline):
    """Cancel and drain outstanding I/O before the buffer or handle can disappear."""
    try:
        timeout = win.INFINITE if deadline is None else max(0, ceil((deadline - monotonic()) * 1000))
        if win.WaitForSingleObject(operation.event, timeout) != win.WAIT_OBJECT_0:
            raise TimeoutError("桌面重放管道等待超时")
    except BaseException:
        operation.cancel()
        operation.GetOverlappedResult(True)
        raise
    return operation.GetOverlappedResult(True)


class ReplayPipe:
    def __init__(self, secret, *, server):
        if len(secret) != 32:
            raise ValueError("重放管道启动信息无效")
        address = r"\\.\pipe\SpireReview-" + hashlib.sha256(secret).hexdigest()
        self.secret = secret
        if server:
            self.handle = win.CreateNamedPipe(
                address, win.PIPE_ACCESS_DUPLEX | win.FILE_FLAG_OVERLAPPED | getattr(win, "FILE_FLAG_FIRST_PIPE_INSTANCE", 0x80000),
                win.PIPE_TYPE_MESSAGE | win.PIPE_READMODE_MESSAGE | PIPE_REJECT_REMOTE_CLIENTS,
                1, BUFFER, BUFFER, 0, win.NULL)
        else:
            self.handle = win.CreateFile(
                address, win.GENERIC_READ | win.GENERIC_WRITE, 0, win.NULL, win.OPEN_EXISTING,
                win.FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT, win.NULL)
            try:
                win.SetNamedPipeHandleState(self.handle, win.PIPE_READMODE_MESSAGE, None, None)
            except BaseException:
                self.close()
                raise

    def accept(self, timeout):
        operation = win.ConnectNamedPipe(self.handle, overlapped=True)
        _, error = _finish(operation, monotonic() + timeout)
        if error:
            raise ctypes.WinError(error)

    def send(self, message, timeout):
        payload = json.dumps(message, separators=(",", ":")).encode()
        data = hmac.digest(self.secret, payload, "sha256") + payload
        if len(data) > MAX_MESSAGE:
            raise ValueError("桌面重放消息过长")
        operation, _ = win.WriteFile(self.handle, data, overlapped=True)
        written, error = _finish(operation, monotonic() + timeout)
        if error:
            raise ctypes.WinError(error)
        if written != len(data):
            raise OSError("桌面重放管道写入不完整")

    def receive(self, timeout):
        deadline = None if timeout is None else monotonic() + timeout
        data = bytearray()
        while True:
            operation, _ = win.ReadFile(self.handle, BUFFER, overlapped=True)
            _, error = _finish(operation, deadline)
            if error not in (0, win.ERROR_MORE_DATA):
                raise ctypes.WinError(error)
            data.extend(operation.getbuffer())
            if len(data) > MAX_MESSAGE:
                raise ValueError("桌面重放消息过长")
            if not error:
                break
        payload = data[32:]
        if not hmac.compare_digest(data[:32], hmac.digest(self.secret, payload, "sha256")):
            raise ValueError("桌面重放消息校验失败")
        return json.loads(payload)

    def close(self):
        if self.handle is not None:
            win.CloseHandle(self.handle)
            self.handle = None
