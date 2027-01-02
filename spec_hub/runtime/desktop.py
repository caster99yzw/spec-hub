"""Desktop window, shared icon and Windows shortcut installation."""

from __future__ import annotations

import logging
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from spec_hub import __version_display__
from spec_hub.config import HubPaths, resolve_paths
from spec_hub_web import STATIC_DIR


BUNDLED_ICON_PATH = STATIC_DIR / "spechub.ico"


def _window_icon() -> str | None:
    path = BUNDLED_ICON_PATH.resolve()
    if path.is_file():
        if sys.platform != "win32":
            return str(path)
        import ctypes

        # WinForms rejects corrupt icon files during window creation.
        user32 = ctypes.WinDLL("user32")
        user32.LoadImageW.restype = ctypes.c_void_p
        handle = user32.LoadImageW(None, str(path), 1, 0, 0, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        if handle:
            user32.DestroyIcon(ctypes.c_void_p(handle))
            return str(path)
    logging.getLogger(__name__).warning("无法加载 %s，请修复当前安装的图标资源", path)
    return None


def install_desktop_shortcut(paths: HubPaths | None = None) -> dict[str, str]:
    """Create a Windows Desktop shortcut (`Spec Hub.lnk`) invoking the installed CLI entrypoint."""
    if sys.platform != "win32":
        raise RuntimeError("Desktop shortcut installation is only supported on Windows")

    import shutil
    import sysconfig
    from importlib.metadata import distribution

    icon_path = BUNDLED_ICON_PATH.resolve()
    if not icon_path.is_file():
        raise FileNotFoundError(f"Bundled app icon not found: {icon_path}")

    # Match the active installation even when PATH also contains an older global launcher.
    package = distribution("spec-hub").locate_file("").resolve()
    user_site = Path(sysconfig.get_path("purelib", "nt_user")).resolve()
    scripts = sysconfig.get_path("scripts", "nt_user") if package == user_site else sysconfig.get_path("scripts")
    gui_cli = shutil.which("spechub-desktop", path=scripts) or shutil.which("spechub-desktop")
    if gui_cli:
        target_exe = str(Path(gui_cli).resolve())
        arguments = ""
    else:
        cli_bin = shutil.which("spechub")
        if not cli_bin:
            raise FileNotFoundError(
                "Installed 'spechub' CLI not found in PATH. Run `pip install .` from the repo root first."
            )
        target_exe = str(Path(cli_bin).resolve())
        arguments = "desktop"

    # Resolve Desktop path via Windows Shell API (handles OneDrive / redirected desktops)
    ps_desktop = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    desktop_dir = Path(ps_desktop)
    lnk_path = desktop_dir / "Spec Hub.lnk"

    def quote(value):
        return str(value).replace("'", "''")

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{quote(lnk_path)}'); "
        f"$sc.TargetPath = '{quote(target_exe)}'; "
        f"$sc.Arguments = '{arguments}'; "
        f"$sc.IconLocation = '{quote(icon_path)},0'; "
        "$sc.Description = 'Spec Hub — Vertical Spec Workbench'; "
        "$sc.Save()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], check=True)

    return {
        "shortcut": str(lnk_path),
        "icon": str(icon_path),
        "target": target_exe,
        "arguments": arguments,
    }


def _find_free_port(preferred: int = 8770) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred


def _wait_for_health(url: str, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.08)
    return False


def launch_desktop(paths: HubPaths | None = None, *, port: int = 8770) -> int:
    """Start 127.0.0.1 FastAPI server in-process and open a native pywebview window."""
    if sys.platform == "win32":
        # Set the taskbar group before WinForms creates its first window.
        # Otherwise Windows can reuse pythonw.exe's icon for the whole group.
        import ctypes

        try:
            ctypes.OleDLL("shell32").SetCurrentProcessExplicitAppUserModelID("SpecHub.Workbench.Desktop")
        except (AttributeError, OSError):
            logging.getLogger(__name__).warning("无法设置任务栏标识，将使用系统默认分组", exc_info=True)

    import uvicorn
    import webview

    from spec_hub.app import create_app

    cfg = paths or resolve_paths()
    actual_port = _find_free_port(port)
    base_url = f"http://127.0.0.1:{actual_port}"
    app = create_app(cfg)
    app.state.sessions.server_base_url = base_url

    uv_config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=actual_port,
        log_level="warning",
        # Local 127.0.0.1 loopback: never kill WebSockets on WebView2 sleep / background throttling;
        # liveness & reconnection are managed by application-level ping/pong in core/socket.js.
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    thread = threading.Thread(target=server.run, name="spechub-uvicorn", daemon=True)
    allow_close = {"ok": False}

    def _request_close_confirm() -> bool:
        if allow_close["ok"]:
            return True
        try:
            in_progress = app.state.service.list_specs(status="in_progress", kind="spec", sync=False)
            distilling = app.state.service.list_specs(status="draft", kind="lesson", sync=False)
        except Exception:
            return True
        if not in_progress and not distilling:
            return True
        items = [
            f"开发中 · {s['code']} {s['title']}" for s in in_progress
        ] + [
            f"提炼中 · {l['code']} {l['title']}" for l in distilling
        ]
        try:
            import json as _json

            payload_js = _json.dumps(items, ensure_ascii=False)
            # Defer into the WebView dark modal instead of showing a native Win32 white MessageBox
            threading.Thread(
                target=lambda: window.evaluate_js(
                    f"window.__showCloseConfirmModal && window.__showCloseConfirmModal({payload_js});"
                ),
                daemon=True,
            ).start()
            return False
        except Exception:
            return True

    def _confirm_app_close() -> None:
        allow_close["ok"] = True
        try:
            window.destroy()
        except Exception:
            server.should_exit = True

    def _on_closed() -> None:
        server.should_exit = True

    def _pick_directory() -> str | None:
        result = window.create_file_dialog(webview.FileDialog.FOLDER)
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    thread.start()
    try:
        if not _wait_for_health(f"{base_url}/api/health", timeout=10.0) or not server.started:
            raise RuntimeError("本地工作台启动失败，请检查端口或服务日志")
        window = webview.create_window(
            title=f"Spec Hub {__version_display__}",
            url=base_url,
            width=1440,
            height=900,
            min_size=(1020, 660),
            background_color="#b8bec7",
            text_select=True,
        )

        icon_path = _window_icon()
        app.state.pick_directory = _pick_directory
        app.state.confirm_app_close = _confirm_app_close
        window.events.closing += _request_close_confirm
        window.events.closed += _on_closed
        webview.start(
            gui="edgechromium" if sys.platform == "win32" else None,
            icon=icon_path,
        )
    finally:
        server.should_exit = True
        thread.join()
    return 0
