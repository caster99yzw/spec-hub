"""In-process checks for the provider-independent terminal stream."""

import asyncio
import unittest
from collections import deque
from unittest.mock import patch

from spec_hub.runtime.terminal import OutputStream, TerminalProcess
from tests.fakes import FakePtyProcess


class TestOutputStream(unittest.IsolatedAsyncioTestCase):
    async def test_unsubscribe_and_late_exit(self):
        stream = OutputStream()
        loop = asyncio.get_running_loop()
        first = stream.subscribe(loop)
        second = stream.subscribe(loop)
        stream.unsubscribe(first)
        stream.append_output("hello")
        stream.broadcast(None)
        stream.broadcast(None)
        await asyncio.sleep(0)
        self.assertTrue(first.empty())
        self.assertEqual(second.get_nowait(), {"type": "output", "data": "hello", "seq": 1})
        self.assertIsNone(second.get_nowait())
        self.assertTrue(second.empty())
        late = stream.subscribe(loop)
        self.assertIsNone(late.get_nowait())
        self.assertEqual(stream.snapshot_since(1), ("", 1, False))

    def test_chunk_and_character_eviction(self):
        stream = OutputStream(ring_buffer=deque(maxlen=2), max_buffer_chars=6)
        for chunk in ("abcd", "bc", "de", "fg"):
            stream.append_output(chunk)
        self.assertEqual(stream.buffer_chars, 4)
        self.assertEqual(stream.snapshot_since(1), ("defg", 4, True))
        self.assertEqual(stream.snapshot_since(2), ("defg", 4, False))
        self.assertEqual(stream.snapshot_since(3), ("fg", 4, False))
        stream.append_output("12345")
        self.assertEqual(stream.snapshot_since(3), ("12345", 5, True))


class TestTerminalCleanup(unittest.TestCase):
    def test_denied_signal_waits_for_exit_before_final_close(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        with (
            patch.object(terminal.pty, "close", side_effect=[PermissionError("exiting"), None]) as close,
            patch.object(terminal.pty, "terminate", side_effect=PermissionError("already exiting")) as terminate,
            patch.object(terminal.pty, "isalive", side_effect=[True, False]) as alive,
            patch("spec_hub.runtime.terminal.time.sleep"),
        ):
            terminal.stop()
            self.assertEqual(alive.call_count, 2)
            self.assertEqual(close.call_count, 2)
            terminate.assert_not_called()
        self.assertTrue(terminal.stream.closed)

    def test_denied_signal_with_live_child_remains_retryable(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        with (
            patch.object(terminal.pty, "close", side_effect=PermissionError("denied")),
            patch("spec_hub.runtime.terminal.time.monotonic", side_effect=[0, 10]),
            self.assertRaises(PermissionError),
        ):
            terminal.stop()
        self.assertTrue(terminal.is_alive())
        self.assertFalse(terminal.stream.closed)
        terminal.stop()
        self.assertTrue(terminal.stream.closed)

    def test_retry_after_reader_cleanup_failure_notifies_exit_once(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        alive_at_exit = []
        with (
            patch.object(terminal.pty, "read", side_effect=OSError("pipe closed")),
            patch.object(terminal.pty, "close", side_effect=OSError("close failed")),
            patch.object(terminal.pty, "terminate", return_value=False),
            self.assertLogs("spec_hub.runtime.terminal", level="ERROR"),
        ):
            terminal.start(on_exit=lambda: alive_at_exit.append(terminal.is_alive()))
            terminal.wait()
        self.assertEqual(alive_at_exit, [])
        self.assertFalse(terminal.stream.closed)
        terminal.stop()
        terminal.stop()
        self.assertEqual(alive_at_exit, [False])
        self.assertTrue(terminal.stream.closed)

    def test_read_error_reaps_child_before_exit_notification(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        alive_at_exit = []
        with patch.object(terminal.pty, "read", side_effect=OSError("pipe closed")):
            terminal.start(on_exit=lambda: alive_at_exit.append(terminal.is_alive()))
            terminal.wait()
        self.assertEqual(alive_at_exit, [False])
        self.assertTrue(terminal.stream.closed)

    def test_stop_before_start_releases_connection_once(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        with patch.object(terminal.pty, "close", wraps=terminal.pty.close) as close:
            terminal.stop()
            terminal.stop()
            close.assert_called_once_with(force=True)

    def test_failed_termination_does_not_publish_exit_and_can_retry(self):
        with patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn):
            terminal = TerminalProcess("cmd.exe", cwd=".", env={})
        with (
            patch.object(terminal.pty, "close", side_effect=OSError("close failed")),
            patch.object(terminal.pty, "terminate", return_value=False),
            self.assertRaises(OSError),
        ):
            terminal.stop()
        self.assertTrue(terminal.pty.isalive())
        self.assertFalse(terminal.stream.closed)
        terminal.stop()
        self.assertFalse(terminal.pty.isalive())
        self.assertTrue(terminal.stream.closed)
