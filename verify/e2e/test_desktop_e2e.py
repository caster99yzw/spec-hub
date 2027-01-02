"""Exercise desktop callbacks against real Uvicorn without opening a user window."""

import json
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from spec_hub.runtime.desktop import BUNDLED_ICON_PATH, _window_icon, launch_desktop
from spec_hub.config import resolve_paths


def test_unusable_window_icon(workbench_output_dir):
    icon = workbench_output_dir / "broken.ico"
    with patch("spec_hub.runtime.desktop.BUNDLED_ICON_PATH", icon):
        assert _window_icon() is None
        if sys.platform == "win32":
            icon.write_bytes(b"broken")
            assert _window_icon() is None


class WindowEvent:
    def __iadd__(self, handler):
        self.handler = handler
        return self


def test_desktop_close_callbacks(workbench_output_dir, isolate_environment, monkeypatch):
    events = SimpleNamespace(closing=WindowEvent(), closed=WindowEvent())
    confirmed = threading.Event()
    calls = []
    root = workbench_output_dir / "repo"
    root.mkdir()

    def create_window(**options):
        assert options["background_color"] == "#b8bec7"
        window.url = options["url"]
        return window

    def destroy():
        assert events.closing.handler()
        confirmed.set()
        events.closed.handler()

    window = SimpleNamespace(events=events, evaluate_js=calls.append, destroy=destroy,
                             create_file_dialog=lambda _: None)

    def start(*, gui, icon):
        assert Path(icon).samefile(BUNDLED_ICON_PATH)
        with httpx.Client(base_url=window.url, trust_env=False) as client:
            assert client.get("/static/spechub.ico").content == BUNDLED_ICON_PATH.read_bytes()
            assert client.get("/static/__init__.py").status_code == 404
            assert client.post("/api/pick-directory").json() == {"path": ""}
            client.post("/api/projects", json={"name": "desktop", "root_path": str(root)}).raise_for_status()
            client.post("/api/specs", json={"slug": "active", "project": "desktop", "title": "Close probe"}).raise_for_status()
            client.post("/api/specs/active/status", json={"status": "in_progress"}).raise_for_status()
            active = client.get("/api/active-work").raise_for_status().json()
            assert active["has_active"] and active["in_progress"][0]["slug"] == "active"
            assert events.closing.handler() is False
            assert client.get("/api/health").json()["ok"] and not confirmed.is_set()
            assert client.post("/api/app/confirm-close").json()["ok"]
            assert confirmed.is_set()
            assert calls and "Close probe" in calls[0]
            (workbench_output_dir / "close.json").write_text(
                json.dumps({"active": active, "modal": calls}, ensure_ascii=False), encoding="utf-8",
            )

    host = SimpleNamespace(create_window=create_window, start=start, FileDialog=SimpleNamespace(FOLDER=1))
    # Restoring all of sys.modules invalidates httptools' native exception classes
    # on the next WebSocket upgrade. Only replace the window host.
    monkeypatch.setitem(sys.modules, "webview", host)
    assert launch_desktop(resolve_paths(workbench_output_dir / "data"), port=0) == 0
    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", int(window.url.rsplit(":", 1)[1]))) != 0
