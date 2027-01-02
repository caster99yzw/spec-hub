"""PTY lifecycle and output replay independent of CLI providers."""

from __future__ import annotations

import asyncio
import collections
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class OutputStream:
    """Bounded replay history with independent subscribers per terminal."""
    ring_buffer: collections.deque[tuple[int, str]] = field(
        default_factory=lambda: collections.deque(maxlen=20_000)
    )
    output_seq: int = 0
    buffer_chars: int = 0
    max_buffer_chars: int = 2_000_000
    subscribers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False

    def broadcast(self, event: dict[str, Any] | None) -> None:
        with self.lock:
            if self.closed:
                return
            if event is None:
                self.closed = True
            subscribers = list(self.subscribers.items())
        for q, loop in subscribers:
            try:
                loop.call_soon_threadsafe(self._safe_put, q, event)
            except RuntimeError:
                self.unsubscribe(q)

    def append_output(self, chunk: str) -> None:
        if not chunk:
            return
        with self.lock:
            if self.closed:
                return
            if len(self.ring_buffer) == self.ring_buffer.maxlen:
                self.buffer_chars -= len(self.ring_buffer.popleft()[1])
            self.output_seq += 1
            seq = self.output_seq
            self.ring_buffer.append((seq, chunk))
            self.buffer_chars += len(chunk)
            while self.buffer_chars > self.max_buffer_chars and len(self.ring_buffer) > 1:
                _, dropped = self.ring_buffer.popleft()
                self.buffer_chars -= len(dropped)
        self.broadcast({"type": "output", "data": chunk, "seq": seq})

    def snapshot_buffer(self) -> str:
        with self.lock:
            return "".join(chunk for _, chunk in self.ring_buffer)

    def snapshot_since(self, since_seq: int) -> tuple[str, int, bool]:
        """Return `(data, latest_seq, truncated)` for chunks strictly newer than `since_seq`.

        If `since_seq <= 0`, returns the full ring buffer with `truncated=False`.
        If `since_seq` is older than the earliest retained chunk, returns the full
        retained ring buffer with `truncated=True` so the client can reset and repaint.
        """
        with self.lock:
            latest = self.output_seq
            if since_seq <= 0:
                return "".join(chunk for _, chunk in self.ring_buffer), latest, False
            if since_seq >= latest or not self.ring_buffer:
                return "", latest, False
            earliest_seq = self.ring_buffer[0][0]
            if since_seq < earliest_seq - 1:
                return "".join(chunk for _, chunk in self.ring_buffer), latest, True
            chunks = [chunk for seq, chunk in self.ring_buffer if seq > since_seq]
            return "".join(chunks), latest, False

    def subscribe(
        self, loop: asyncio.AbstractEventLoop
    ) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        with self.lock:
            if self.closed:
                q.put_nowait(None)
            else:
                self.subscribers[q] = loop
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self.lock:
            self.subscribers.pop(q, None)

    @staticmethod
    def _safe_put(
        q: asyncio.Queue[dict[str, Any] | None], item: dict[str, Any] | None
    ) -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(item)
            except Exception:
                pass


def _spawn_pty(
    spawn_cmd: str | list[str],
    *,
    cwd: str,
    dimensions: tuple[int, int],
    env: dict[str, str],
) -> Any:
    """Thin seam around ConPTY `PtyProcess.spawn` (replaceable by `FakePtyProcess` in unit tests)."""
    from winpty import PtyProcess

    return PtyProcess.spawn(spawn_cmd, cwd=cwd, dimensions=dimensions, env=env)


class TerminalProcess:
    def __init__(self, command: str | list[str], *, cwd: str, env: dict[str, str],
                 cols: int = 120, rows: int = 32):
        self.cols, self.rows = self.dimensions(cols, rows)
        self.stream = OutputStream()
        self.stop_event = threading.Event()
        self._close_lock = threading.Lock()
        self._released = False
        self._on_exit: Callable[[], None] | None = None
        self.reader_thread: threading.Thread | None = None
        self.pty = _spawn_pty(command, cwd=cwd, dimensions=(self.rows, self.cols), env=env)

    @staticmethod
    def dimensions(cols: int, rows: int) -> tuple[int, int]:
        return max(20, min(int(cols or 120), 400)), max(5, min(int(rows or 32), 150))

    @property
    def pid(self) -> int | None:
        return getattr(self.pty, "pid", None)

    def is_alive(self) -> bool:
        with self._close_lock:
            return not self._released and self.pty.isalive()

    def start(self, on_output: Callable[[str], None] | None = None,
              on_exit: Callable[[], None] | None = None) -> None:
        if self.reader_thread is not None:
            raise RuntimeError("Terminal reader already started")
        self._on_exit = on_exit
        self.reader_thread = threading.Thread(target=self._read, args=(on_output,),
                                              name=f"spechub-pty-{self.pid or id(self)}", daemon=True)
        self.reader_thread.start()

    def _read(self, on_output) -> None:
        pty = self.pty
        try:
            while not self.stop_event.is_set():
                try:
                    data = pty.read(4096)
                except (EOFError, OSError):
                    break
                if not data:
                    if not self.is_alive():
                        break
                    time.sleep(0.02)
                    continue
                if on_output:
                    on_output(data)
                self.stream.append_output(data)
        finally:
            self.stop_event.set()
            try:
                self._release()
            except OSError:
                logging.getLogger(__name__).error("PTY cleanup failed, terminal remains open for retry")
            else:
                self._publish_exit()

    def _publish_exit(self) -> None:
        # A retry may finish cleanup after the reader has already returned.
        with self._close_lock:
            on_exit, self._on_exit = self._on_exit, None
        try:
            if on_exit:
                on_exit()
        finally:
            self.stream.broadcast(None)

    def write(self, data: str) -> None:
        self.pty.write(data)

    def resize(self, cols: int, rows: int) -> None:
        new_cols, new_rows = self.dimensions(cols, rows)
        if self.cols == new_cols and self.rows == new_rows:
            return
        self.cols = new_cols
        self.rows = new_rows
        try:
            self.pty.setwinsize(self.rows, self.cols)
        except Exception:
            pass

    def _release(self) -> None:
        with self._close_lock:
            if self._released:
                return
            try:
                self._close_connection()
            except PermissionError:
                # Windows can reject a second signal while the first is taking effect.
                # Only finish releasing the handles after observing the child exit.
                deadline = time.monotonic() + 1.0
                while self.pty.isalive():
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
                self._close_connection()
            except OSError:
                # A failed close can leave both the child and its sockets open.
                if self.pty.terminate(force=True) is False and self.pty.isalive():
                    raise OSError("PTY child is still running") from None
                self._close_connection()
            self._released = True

    def _close_connection(self) -> None:
        # pywinpty.isalive() marks an exited child closed before close()
        # has released the reader and listener sockets.
        if getattr(self.pty, "closed", False) and getattr(self.pty, "fd", -1) != -1:
            self.pty.closed = False
        self.pty.close(force=True)

    def stop(self) -> None:
        self.stop_event.set()
        self._release()
        self.wait()
        if self.reader_thread is None or not self.reader_thread.is_alive():
            self._publish_exit()

    def wait(self, timeout: float = 2) -> None:
        reader = self.reader_thread
        if reader and reader is not threading.current_thread():
            reader.join(timeout=timeout)
