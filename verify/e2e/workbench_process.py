"""Own only our CLI and its descendants, including after an abrupt server exit."""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import httpx
import psutil


def listeners(port):
    return [c.pid for c in psutil.net_connections(kind="tcp4")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == port]


def snapshot(directory, event, port, processes, **extra):
    record = dict(event=event, port=port, listeners=listeners(port),
                  alive=[p.pid for p in processes if p.is_running()], **extra)
    with (directory / "processes.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(record), file=stream)
    return record


def _job(name):
    import win32job

    job = win32job.CreateJobObject(None, name)
    info_class = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, info_class)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_class, limits)
    return job


@contextmanager
def serve(root: Path, directory: Path, port: int, env: dict, *, launcher: Path | None = None):
    data = directory / "data"
    log = directory / "server.log"
    url = f"http://127.0.0.1:{port}"
    cmd = [str(launcher)] if launcher else [sys.executable, "-m", "spec_hub.cli"]
    job = None
    if sys.platform == "win32":
        # Join before importing the CLI. The venv launcher may itself be a parent process.
        name = f"spechub-{uuid.uuid4()}"
        job = _job(name)
        cmd = [sys.executable, str(Path(__file__).resolve()), name]
        if launcher:
            cmd += ["--launcher", str(launcher)]
    cmd += ["--data-dir", str(data), "ui", "--port", str(port), "--no-browser"]
    with log.open("ab") as stream:
        proc = subprocess.Popen(cmd, cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=sys.platform != "win32")
    tree = []
    try:
        parent = psutil.Process(proc.pid)
        tree.append(parent)
        pid = None
        deadline = time.monotonic() + 20
        with httpx.Client(base_url=url, trust_env=False, timeout=1) as client:
            while time.monotonic() < deadline and proc.poll() is None:
                owners = listeners(port)
                if owners:
                    tree = [parent, *parent.children(recursive=True)]
                    if not set(owners).issubset(p.pid for p in tree):
                        # Give the losing CLI time to log its bind error.
                        with suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=3)
                        break
                    try:
                        health = client.get("/api/health").json()
                    except httpx.TransportError:
                        health = {}
                    if health.get("ok") and health.get("data_dir") == str(data):
                        pid = owners[0]
                        snapshot(directory, "ready", port, tree, pid=pid)
                        break
                time.sleep(0.1)
        if pid is None:
            error = snapshot(directory, "startup-error", port, tree)
            with log.open("a", encoding="utf-8") as stream:
                print(error, file=stream)
            raise RuntimeError(f"Startup failed on {port}, {error}\n"
                               + log.read_text(encoding="utf-8", errors="replace")[-2000:])
        yield pid
    finally:
        try:
            if tree:
                with suppress(psutil.NoSuchProcess):
                    tree = [parent, *parent.children(recursive=True)]
            snapshot(directory, "stopping", port, tree)
        finally:
            if job:
                job.Close()
            else:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        psutil.wait_procs(tree, timeout=5)
        result = snapshot(directory, "stopped", port, tree, exit_code=proc.returncode)
        assert not result["alive"], result
        assert not set(result["listeners"]).intersection(p.pid for p in tree), result


if __name__ == "__main__":
    import win32api
    import win32job

    handle = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, sys.argv.pop(1))
    win32job.AssignProcessToJobObject(handle, win32api.GetCurrentProcess())
    handle.Close()
    if sys.argv[1] == "--launcher":
        sys.exit(subprocess.call(sys.argv[2:]))
    sys.path.insert(0, os.getcwd())
    from spec_hub.cli import main

    sys.exit(main())
