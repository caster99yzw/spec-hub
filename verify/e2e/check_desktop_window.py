"""Explicit B24 automation using a dedicated native pywebview window."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import psutil
import pytest

from spec_hub.runtime.desktop import launch_desktop, _find_free_port


def check_picker(js, click, wait, out):
    import win32con
    import win32gui
    import win32process

    def find_dialog(hwnd, matches):
        if (win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid()
                and win32gui.GetClassName(hwnd) == "#32770" and win32gui.IsWindowVisible(hwnd)):
            buttons = {}
            def child(control, _):
                buttons[win32gui.GetDlgCtrlID(control)] = control
            win32gui.EnumChildWindows(hwnd, child, None)
            if {1152, win32con.IDOK, win32con.IDCANCEL} <= buttons.keys():
                matches.append((hwnd, buttons))
            elif win32gui.GetWindowText(hwnd) == "位置不可用":
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)

    click("#btn-manage-projects")
    js("document.querySelector('#new-proj-path').value = 'unchanged'")
    for command in [win32con.IDCANCEL, win32con.IDOK]:
        click("#btn-pick-project-dir")
        handles = []
        for _ in range(60):
            win32gui.EnumWindows(find_dialog, handles)
            if handles:
                break
            time.sleep(.1)
        assert len(handles) == 1, handles
        dialog, controls = handles[0]
        try:
            if command == win32con.IDOK:
                win32gui.SendMessage(controls[1152], win32con.WM_SETTEXT, 0, str(out / "pick"))
            button = controls[command]
            win32gui.PostMessage(button, win32con.BM_CLICK, 0, 0)
            for _ in range(50):
                if not win32gui.IsWindow(dialog):
                    break
                time.sleep(.1)
            assert not win32gui.IsWindow(dialog)
        finally:
            if win32gui.IsWindow(dialog):
                win32gui.PostMessage(dialog, win32con.WM_CLOSE, 0, 0)
        if command == win32con.IDCANCEL:
            assert js("document.querySelector('#new-proj-path').value") == "unchanged"
        else:
            wait("document.querySelector('#new-proj-path').value !== 'unchanged'")
            assert Path(js("document.querySelector('#new-proj-path').value")).samefile(out / "pick")
    click("#btn-close-projects")
    print("Native picker cancel and selection passed", flush=True)


def exercise(window, out, client):
    from System import Action
    from System.IO import File
    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat

    js = window.evaluate_js

    def wait(expr):
        for _ in range(80):
            if js(expr):
                return
            time.sleep(.1)
        if js("!!window.testEntry"):
            print(js("""(() => {
                const t = testEntry.term, b = t.buffer.active;
                return [t.cols, t.rows, b.cursorX, b.cursorY, b.baseY, b.viewportY,
                    b.getLine(b.cursorY + b.baseY)?.translateToString(true)];
            })()"""), flush=True)
        raise AssertionError((expr, js("document.body.innerText.slice(0,600)")))

    def click(selector):
        wait(f"!!document.querySelector('{selector}')")
        js(f"document.querySelector('{selector}').click()")

    def snapshot(name):
        time.sleep(.25)
        stream = File.Create(str(out / (name + ".png")))
        tasks = []
        try:
            window.native.Invoke(Action(lambda: tasks.append(
                window.native.webview.CoreWebView2.CapturePreviewAsync(
                    CoreWebView2CapturePreviewImageFormat.Png, stream))))
            assert tasks[0].Wait(5000) and stream.Length > 10000
        finally:
            stream.Dispose()

    check_picker(js, click, wait, out)
    click('[data-slug="demo"]')
    wait("!!document.querySelector('#spec-workspace:not(.hidden) .step-node')")
    click("#btn-toggle-agent")
    wait("!!document.querySelector('.slot-active .xterm-screen')")
    js("""import('/static/core/state.js' + new URL(document.querySelector('script[type=module]').src).search)
           .then(mod => window.checkState = mod.state); true""")
    wait("!!window.checkState")
    rows = []
    for width, height in [(1440,900), (1020,660)]:
        window.resize(width, height)
        time.sleep(.35)
        assert (window.width, window.height) == (width, height)
        for mode in ("light","dark"):
            click("#btn-agent-settings")
            click(f'#appearance input[value="{mode}"]')
            js("document.querySelector('#agent-settings').close()")
            wait("document.activeElement.id === 'btn-agent-settings'")
            wait(f"document.documentElement.dataset.appearance === '{mode}'")
            js("""window.dispatchEvent(new KeyboardEvent('keydown', {key:'k',ctrlKey:true})); true""")
            wait("!!document.querySelector('#palette:not(.hidden), #palette-modal:not(.hidden)')")
            js("""window.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}))
                const grip = document.querySelector('#pane-resizer')
                const x = grip.getBoundingClientRect().left
                grip.dispatchEvent(new MouseEvent('mousedown', {clientX:x}))
                window.dispatchEvent(new MouseEvent('mousemove', {clientX:x-40}))
                window.dispatchEvent(new MouseEvent('mouseup'))
                true""")
            assert js("Number(localStorage.getItem('spechub.splitRatio')) < 50")
            js("document.querySelector('#pane-resizer').dispatchEvent(new MouseEvent('dblclick')); true")
            assert js("localStorage.getItem('spechub.splitRatio') === '50'")
            js("""window.testEntry = checkState.termPool[checkState.activeSessionId]
                window.oldSocket = testEntry.ws
                document.querySelector('#search-input').focus()
                true""")
            assert js("document.activeElement.id === 'search-input'")
            js("oldSocket.close(); true")
            wait("testEntry.ws !== oldSocket && testEntry.ws?.readyState === 1")
            assert js("checkState.termPool[checkState.activeSessionId] === testEntry")
            assert js("document.activeElement.id === 'search-input'"), js("document.activeElement.outerHTML.slice(0,200)")
            # Wait for the resized prompt itself, not just the previous cursor column.
            prompt = """(() => {
                const b = testEntry.term.buffer.active;
                const size = testEntry.fitAddon.proposeDimensions();
                return size.cols === testEntry.term.cols && size.rows === testEntry.term.rows &&
                    b.cursorX === 1 && b.getLine(b.cursorY + b.baseY).translateToString(true) === '>';
            })()"""
            wait(prompt)
            # Exercise xterm's user input path, including scrollOnUserInput.
            # Sending directly to the socket skips the terminal's key handling.
            js("testEntry.term.input('echo READY'); true")
            wait("""(() => {
                const b = testEntry.term.buffer.active;
                return b.baseY === b.viewportY && b.getLine(b.cursorY + b.baseY)
                    .translateToString(true).endsWith('echo READY');
            })()""")
            for view, toggle in [("split","#btn-toggle-doc"), ("terminal","#btn-toggle-doc"),
                                 ("split","#btn-toggle-agent"), ("doc","#btn-toggle-agent")]:
                wait(f"!!document.querySelector('.view-{view}')")
                assert js("document.documentElement.scrollWidth === innerWidth")
                assert js("document.querySelector('#btn-stage-action').getBoundingClientRect().right <= innerWidth")
                if view != "doc":
                    wait("document.querySelector('.slot-active .xterm-screen').getBoundingClientRect().bottom <= innerHeight")
                snapshot(f"{width}-{mode}-{view}")
                click(toggle)
            js(r"testEntry.term.input('\r'); true")
            wait(prompt)
            rows.append([window.width, window.height, *js("[innerWidth,innerHeight,devicePixelRatio]")])
            print(width, height, rows[-1], flush=True)
            js("window.beforeCancel = document.querySelector('.slot-active .xterm-screen'); true")
            window.destroy()
            wait("!!document.querySelector('#gate-modal:not(.hidden)')")
            snapshot(f"{width}-{mode}-cancel")
            click("#btn-cancel-gate")
            wait("!!document.querySelector('#gate-modal.hidden')")
            assert client.get("/api/health").json()["ok"]
            assert js("beforeCancel === document.querySelector('.slot-active .xterm-screen')")
    active = client.get("/api/active-work").json()
    assert active["in_progress"][0]["slug"] == "demo"
    (out / "window.json").write_text(json.dumps(dict(pid=os.getpid(), sizes=rows, active=active,
        children=[p.pid for p in psutil.Process().children(recursive=True)]), ensure_ascii=False, indent=2),
        encoding="utf-8")
    window.destroy()
    wait("!!document.querySelector('#gate-modal:not(.hidden)')")
    window.run_js("document.querySelector('#btn-force-gate').click()")


def run_window(out, port):
    import webview
    from unittest.mock import patch

    project = out / "demo"
    project.mkdir()
    failures = []
    start = webview.start

    def drive():
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            try:
                webview.windows[0].events.loaded.wait(15)
                exercise(webview.windows[0], out, client)
            except Exception as error:
                failures.append(error)
                client.post("/api/app/confirm-close")

    def launch(**options):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            assert client.get("/api/health").json()["data_dir"] == str(out / "data")
            client.post("/api/projects", json={"name":"demo", "root_path":str(project)}).raise_for_status()
            client.post("/api/specs", json={"slug":"demo", "project":"demo", "title":"桌面核对", "no_hooks":True}).raise_for_status()
            client.post("/api/specs/demo/status", json={"status":"in_progress","no_hooks":True}).raise_for_status()
        start(drive, storage_path=str(out / "webview"), **options)

    with patch.object(webview, "start", launch):
        assert launch_desktop(port=port) == 0
    if failures:
        raise failures[0]


@pytest.mark.parametrize("scale", [1, 1.25, 1.5])
def test_window(workbench_output_dir, scale):
    out = workbench_output_dir
    port = _find_free_port(0)
    (out / "pick").mkdir()
    assert Path.home().resolve() == (out / "profile").resolve()
    for folder in ("Desktop", "Documents", "Downloads"):
        (Path.home() / folder).mkdir(exist_ok=True)
    env = dict(os.environ, SPECHUB_PTY_CMD="cmd.exe", PROMPT="$G", HOMEPATH=str(out / "pick"),
               WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f"--force-device-scale-factor={scale}")
    with (out / "window.log").open("wb") as log:
        proc = subprocess.run([sys.executable, __file__, str(out), str(port)], env=env, stdout=log,
                              stderr=subprocess.STDOUT, timeout=90)
    assert proc.returncode == 0, (out / "window.log").read_text("utf-8", errors="replace")
    assert "Traceback" not in (out / "window.log").read_text("utf-8", errors="replace")
    result = json.loads((out / "window.json").read_text("utf-8"))
    assert all(row[-1] == scale for row in result["sizes"])
    assert not psutil.pid_exists(result["pid"])
    _, alive = psutil.wait_procs([psutil.Process(pid) for pid in result["children"] if psutil.pid_exists(pid)], timeout=5)
    assert not alive
    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", port)) != 0


if __name__ == "__main__":
    run_window(Path(sys.argv[1]), int(sys.argv[2]))
