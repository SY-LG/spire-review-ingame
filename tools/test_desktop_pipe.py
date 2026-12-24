"""Exercise the real Windows pipe and desktop worker without starting the game."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "SpireReviewInGame/bridge"))
import replay_desktop as desktop
import room_replay

if sys.platform == "win32":
    from replay_pipe import ReplayPipe


@unittest.skipUnless(sys.platform == "win32", "Windows named pipes")
class LocalPipeTests(unittest.TestCase):
    def setUp(self):
        self.secret = os.urandom(32)
        self.server = ReplayPipe(self.secret, server=True)
        self.addCleanup(self.server.close)
        self.client = ReplayPipe(self.secret, server=False)
        self.addCleanup(self.client.close)
        self.server.accept(2)

    def test_roundtrip_larger_than_buffer_and_separate_messages(self):
        message = {"frame": "A" * 400000, "evidence": {"digest": "test"}}
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.client.send, message, 5)
            self.assertEqual(self.server.receive(5), message)
            pending.result()
        self.server.send([0, 2**64 - 1, "存档"], 2)
        self.server.send(None, 2)
        self.assertEqual(self.client.receive(2), [0, 2**64 - 1, "存档"])
        self.assertIsNone(self.client.receive(2))

    def test_authentication_failure_rejected(self):
        self.client.secret = os.urandom(32)
        self.client.send({"ready": True}, 2)
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.server.receive(2)

    def test_read_timeout_drains_pending_operation(self):
        with self.assertRaises(TimeoutError):
            self.server.receive(.02)
        self.client.send("next", 2)
        self.assertEqual(self.server.receive(2), "next")

    def test_oversized_write_to_unresponsive_peer_times_out(self):
        with self.assertRaises(TimeoutError):
            self.server.send("A" * 500000, .05)

    def test_disconnect_wakes_reader(self):
        self.server.close()
        with self.assertRaises(OSError):
            self.client.receive(2)


@unittest.skipUnless(sys.platform == "win32", "Windows named pipes")
class DesktopWorkerTests(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.native.evidence = {"digest": "original"}
        self.native.request.return_value = b"\x00\xff"
        self.pool = self.enterContext(ThreadPoolExecutor(1))
        self.enterContext(patch.object(room_replay, "ReplayProcess", return_value=self.native))
        self.launch = self.enterContext(patch.object(desktop, "launch_through_explorer", side_effect=self.spawn))
        self.enterContext(patch.dict(os.environ, SPIRE_REVIEW_TRANSPORT="pipe"))
        self.worker = desktop.DesktopReplay(Path("engine"))
        self.addCleanup(self.worker.close)

    def spawn(self, executable, args, directory):
        self.assertEqual(args[-1], "pipe")
        self.job = Path(args[2])
        self.task = self.pool.submit(desktop.worker, *args[2:])

    def test_fields_and_shutdown_ack(self):
        slots = [{"pos": 0, "id": "ITEM"}]
        counters = [dict(pos=3, id="ITEM2", counter=1, was="Normal", status="Active", digest="a" * 64)]
        page = dict(eventId="EVENT", pageKey="intro", key="number", value=42, digest="a" * 64, bodySha="B" * 64)
        path = Path("test.save")
        self.assertEqual(self.worker.request(path, [1], 3, 1, 2**64 - 1, slots, counters, page), b"\x00\xff")
        self.native.request.assert_called_once_with(path, [1], 3, 1, 2**64 - 1, slots, counters, page)
        self.assertEqual(self.worker.evidence, {"digest": "original"})
        self.assertFalse(list(self.job.iterdir()))
        self.native.request.return_value = room_replay.DEATH
        self.assertIs(self.worker.request(path, [1], 3, 0), room_replay.DEATH)
        self.native.request.assert_called_with(path, [1], 3, 0, 0, [], [], None)
        self.native.evidence = None
        self.native.request.return_value = None
        self.assertIsNone(self.worker.request(path, [], 0))
        self.assertIsNone(self.worker.evidence)
        self.worker.close()
        self.native.close.assert_called_once()
        self.assertFalse(self.job.exists())
        self.task.result(timeout=3)

    def test_parent_disconnect_releases_native_host(self):
        self.worker.request(Path("test.save"), [], 0)
        self.worker.pipe.close()
        self.worker.ready = False
        self.task.result(timeout=3)
        self.native.close.assert_called_once()

    def test_start_timeout_cleans_workspace_and_is_terminal(self):
        self.launch.side_effect = None
        with patch.object(desktop, "CONNECT_TIMEOUT", .05), self.assertRaisesRegex(RuntimeError, "超时"):
            self.worker.request(Path("unopened.save"), [], 0)
        self.assertFalse(Path(self.launch.call_args.args[1][2]).exists())
        self.assertIsNone(self.worker.pipe)
        self.assertTrue(self.worker.failed)
        with self.assertRaises(RuntimeError):
            self.worker.request(Path("unopened.save"), [], 0)
        self.launch.assert_called_once()

    def test_worker_error_never_returns_previous_evidence(self):
        self.worker.request(Path("first.save"), [], 0)
        self.native.request.side_effect = RuntimeError("native failed")
        with self.assertRaisesRegex(RuntimeError, "native failed"):
            self.worker.request(Path("second.save"), [], 0)
        self.assertIsNone(self.worker.evidence)
        self.assertTrue(self.worker.failed)
        self.task.result(timeout=3)
        self.native.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
