"""Desktop window launcher (pywebview WebView2) and Windows desktop shortcut installer."""

from __future__ import annotations

import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from pathlib import Path

from spec_hub.storage import HubPaths, resolve_paths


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
    import uvicorn
    import webview

    from spec_hub.workbench.app import create_app

    cfg = paths or resolve_paths()
    actual_port = _find_free_port(port)
    app = create_app(cfg)

    uv_config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=actual_port,
        log_level="warning",
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    thread = threading.Thread(target=server.run, name="spechub-uvicorn", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{actual_port}"
    _wait_for_health(f"{base_url}/api/health", timeout=10.0)

    def _on_closed() -> None:
        try:
            app.state.sessions.close_all()
        except Exception:
            pass
        server.should_exit = True

    window = webview.create_window(
        title="Spec Hub",
        url=base_url,
        width=1440,
        height=900,
        min_size=(1020, 660),
        background_color="#0a0b0f",
        text_select=True,
    )

    def _pick_directory() -> str | None:
        result = window.create_file_dialog(webview.FileDialog.FOLDER)
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    app.state.pick_directory = _pick_directory
    window.events.closed += _on_closed
    webview.start(gui="edgechromium" if sys.platform == "win32" else None)

    server.should_exit = True
    thread.join(timeout=3.0)
    return 0


# ── Custom Icon (.ico with embedded crisp 64x64 RGBA PNG) ────────────────

def _encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        body = ctype + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw_rows = bytearray()
    stride = width * 4
    for y in range(height):
        raw_rows.append(0)
        raw_rows.extend(rgba[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw_rows), 9))
        + _chunk(b"IEND", b"")
    )


def generate_app_icon(target_ico: Path) -> Path:
    """Generate a sleek Linear/Cursor-style dark rounded icon with geometric S/spec layers."""
    size = 64
    buf = bytearray(size * size * 4)

    def _set(x: int, y: int, r: int, g: int, b: int, a: int = 255) -> None:
        if 0 <= x < size and 0 <= y < size:
            idx = (y * size + x) * 4
            buf[idx : idx + 4] = bytes((r, g, b, a))

    radius = 14
    for y in range(size):
        for x in range(size):
            # Rounded square mask
            dx = max(radius - x, 0, x - (size - 1 - radius))
            dy = max(radius - y, 0, y - (size - 1 - radius))
            dist2 = dx * dx + dy * dy
            if dist2 > radius * radius:
                continue
            # Subtle diagonal dark-indigo gradient
            t = (x + y) / (2 * size)
            r = int(16 + 18 * t)
            g = int(19 + 24 * t)
            b = int(32 + 44 * t)
            # Subtle crisp inner border
            if dist2 > (radius - 1.5) ** 2 or x in (1, size - 2) or y in (1, size - 2):
                r, g, b = 78, 108, 210
            _set(x, y, r, g, b, 255)

    # Three sleek horizontal spec phase bars + accent dot
    bars = [
        (14, 18, 36, 6, (108, 152, 255)),  # P1 accent bar
        (14, 29, 28, 6, (218, 226, 245)),  # P2 light bar
        (14, 40, 20, 6, (72, 208, 142)),   # P3 completed green bar
    ]
    for bx, by, bw, bh, (cr, cg, cb) in bars:
        for y in range(by, by + bh):
            for x in range(bx, bx + bw):
                _set(x, y, cr, cg, cb, 255)

    # Status dot on bottom-right
    cx, cy, cr_dot = 46, 43, 5
    for y in range(cy - cr_dot, cy + cr_dot + 1):
        for x in range(cx - cr_dot, cx + cr_dot + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= cr_dot * cr_dot:
                _set(x, y, 72, 208, 142, 255)

    png_bytes = _encode_png_rgba(size, size, bytes(buf))
    # ICO header (1 image, PNG payload)
    ico_header = struct.pack("<HHH", 0, 1, 1)
    ico_entry = struct.pack(
        "<BBBBHHII", size, size, 0, 0, 1, 32, len(png_bytes), 6 + 16
    )
    target_ico.parent.mkdir(parents=True, exist_ok=True)
    target_ico.write_bytes(ico_header + ico_entry + png_bytes)
    return target_ico


def install_desktop_shortcut(paths: HubPaths | None = None) -> dict[str, str]:
    """Create a Windows Desktop shortcut (`Spec Hub.lnk`) invoking the installed CLI entrypoint."""
    if sys.platform != "win32":
        raise RuntimeError("Desktop shortcut installation is only supported on Windows")

    import shutil

    cfg = paths or resolve_paths()
    icon_path = generate_app_icon(cfg.data_dir / "spechub.ico")

    # Prefer the installed GUI CLI binary (`spechub-desktop.exe` -> zero console window),
    # falling back to `spechub.exe desktop`.
    gui_cli = shutil.which("spechub-desktop")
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

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{str(lnk_path)}'); "
        f"$sc.TargetPath = '{target_exe}'; "
        f"$sc.Arguments = '{arguments}'; "
        f"$sc.IconLocation = '{str(icon_path)},0'; "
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
