"""Persist the reviewed commit before handing it to Git. Never publish from terminal text."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from spec_hub.runtime.session import AgentTurn

if TYPE_CHECKING:
    from spec_hub.runtime.agent import AgentRuntime
    from spec_hub.runtime.session import AgentSession

from spec_hub.runtime.git import git, publish, target
from spec_hub.core.delivery import archive_blocker, document_key
from spec_hub.core.workflow_store import WorkflowStore
from spec_hub.config import ASSETS_DIR
from spec_hub.database import utc_now_iso


def owner_alive(pid):
    """Do not interrupt another workbench using the same data directory."""
    if not pid:
        return False
    try:
        if os.name == "nt":
            import _winapi
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
            try:
                return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            finally:
                _winapi.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def check_spec(spec):
    if spec["kind"] != "spec" or spec["status"] != "in_progress":
        raise RuntimeError("只有开发中的 Spec 可发布")
    phases = spec["phases"]
    if not phases or any(not p["total"] or p["done"] != p["total"] for p in phases):
        raise RuntimeError("请完成全部阶段 TODO 后发布")


class ArchiveService:
    def __init__(self, service, sessions: AgentRuntime, verify_recovery, distiller):
        self.service = service
        self.store = service.store
        self.sessions = sessions
        self.verify_recovery = verify_recovery
        self.distiller = distiller
        self.lock = threading.RLock()
        self.workers = set()
        with self.store.connect() as conn:
            for row in conn.execute("SELECT * FROM archive_jobs WHERE state IN ('reviewing','publishing')"):
                data = json.loads(row["data"])
                if not owner_alive(data.get("owner")):
                    data["error"] = "上一次归档中断，请核对后继续"
                    conn.execute("UPDATE archive_jobs SET state='paused', data=? WHERE spec_id=? AND data=?",
                                 (json.dumps(data), row["spec_id"], row["data"]))

    def jobs(self, spec_id=None):
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM archive_jobs WHERE spec_id=?" if spec_id is not None
                else "SELECT * FROM archive_jobs WHERE state!='done'",
                (spec_id,) if spec_id is not None else (),
            ).fetchall()
        return {r["spec_id"]: {**json.loads(r["data"]), "state": r["state"]} for r in rows}

    def save(self, job, state, error=""):
        job.update(state=state, error=error, owner=os.getpid())
        try:
            with self.store.connect() as conn:
                result = conn.execute(
                    """INSERT INTO archive_jobs VALUES(?,?,?,?,?)
                       ON CONFLICT(spec_id) DO UPDATE SET state=excluded.state,
                       data=excluded.data, updated_at=excluded.updated_at
                       WHERE archive_jobs.state='paused'
                          OR json_extract(archive_jobs.data,'$.owner')=json_extract(excluded.data,'$.owner')""",
                    (job["id"], job["project_id"], state, json.dumps(job), utc_now_iso()),
                )
                if not result.rowcount:
                    raise RuntimeError("另一个工作台正在执行归档")
        except sqlite3.IntegrityError as exc:
            raise RuntimeError("该项目已有归档任务运行中") from exc

    def _checked(self, slug):
        spec = self.service.sync_spec(slug, force=True, include_content=True)
        check_spec(spec)
        state = WorkflowStore(self.store).get_state(spec["slug"])
        blocker = archive_blocker(state)
        if blocker:
            raise RuntimeError(blocker)
        return spec, document_key(spec["content"]), str(state.version)

    def preview(self, slug, *, include_local=False):
        spec, document, version = self._checked(slug)
        try:
            dest = target(spec["project_root_path"])
        except RuntimeError as exc:
            if not include_local:
                raise
            return {"target": None, "local_reason": str(exc)}
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT data FROM archive_jobs WHERE project_id=? ORDER BY updated_at DESC LIMIT 1",
                (spec["project_id"],),
            ).fetchone()
        last = json.loads(row[0]) if row else {}
        default = last.get("policy", "release") if last.get("target") == dest else "release"
        return {"target": dict(dest, document=document, workflow=version, repository=spec["project_root_path"]), "policy": default}

    def prompt(self, spec, job):
        with self.store.connect() as conn:
            context = {
                "开发记录": [r[0] for r in conn.execute(
                    "SELECT transcript_path FROM spec_claude_sessions WHERE spec_id=? AND transcript_path!=''"
                    " ORDER BY id DESC LIMIT 5", (spec["id"],))],
                "验证目录": [r[0] for r in conn.execute(
                    "SELECT output_dir FROM sessions WHERE spec_id=? AND mode='verify' AND output_dir IS NOT NULL"
                    " ORDER BY started_at DESC LIMIT 10", (spec["id"],))],
                "工作流": [r[0] for r in conn.execute(
                    "SELECT state_json FROM workflow_states WHERE slug=?", (spec["slug"],))],
                "最近审核": [r[0] for r in conn.execute(
                    "SELECT payload_json FROM workflow_events WHERE slug=? AND event_type LIKE '%Review%' "
                    "ORDER BY seq DESC LIMIT 3", (spec["slug"],))],
            }
        release = job["policy"] == "release"
        guide = (ASSETS_DIR / "archive.md").read_text(encoding="utf-8")
        preferences = self.store.paths.data_dir / "archives" / f"{spec['project']}.md"
        if preferences.is_file():
            guide += "\n项目补充规范（不可放宽上述限制）\n" + preferences.read_text(encoding="utf-8")
        return (
            f"{guide}\n\n本次任务 {spec['slug']}，文档 {spec['file_path']}，分支 {job['target']['branch']}，"
            f"起点 {job['base']}。策略为{'正式发布' if release else '常规推送'}。"
            f"参考资料 {json.dumps(context, ensure_ascii=False)[:5000]}\n"
            f"成功时最后一行严格输出 [ARCHIVE_READY {job['nonce']} <完整提交哈希> "
            f"{'vX.Y.Z' if release else '-'}]，用真实值替换占位符。"
        )

    def start(self, slug, authorized, policy, hook_base_url):
        with self.lock:
            spec, document, version = self._checked(slug)
            root = spec["project_root_path"]
            current = target(root)
            if authorized != dict(current, document=document, workflow=version, repository=root) or policy not in ("release", "push"):
                raise RuntimeError("发布目标或策略已变化，请重新确认")
            job = self.jobs(spec["id"]).get(spec["id"])
            if job and job["state"] in ("reviewing", "publishing"):
                raise RuntimeError("归档任务正在运行")
            if job and job.get("document") not in (None, document) and job.get("commit"):
                raise RuntimeError("文档已变化，请先核对已审核提交和远端结果")
            if job and (job["target"] != current or job["policy"] != policy):
                raise RuntimeError("请使用原分支、远端和策略继续任务")
            if any(s["status"] in ("running", "waiting") for s in self.sessions.list_sessions_for_spec(slug)):
                raise RuntimeError("请先完成或停止项目中正在执行的会话")
            if not job:
                job = dict(id=spec["id"], project_id=spec["project_id"], slug=slug,
                           base=git(root, "rev-parse", "HEAD"), policy=policy, target=current,
                           dirty=bool(git(root, "status", "--porcelain", "--untracked-files=all")))
            job.update(document=document, workflow=version)
            if job.get("commit"):
                self.dispatch(job)
                return job
            if job.get("session_id"):
                old = self.sessions.get_session(job["session_id"])
                if old and old.role == "archive":
                    old.on_turn_end = None
                    self.sessions.stop_session(old.session_id)
            job.update(nonce=uuid.uuid4().hex, session_id=None)
            self.save(job, "reviewing")
            try:
                session = self.sessions.start_session(
                    project_id=spec["project_id"], project_name=spec["project"], cwd=root,
                    spec_id=spec["id"], spec_slug=slug, mode="chat", role="archive", label="归档",
                    reuse_existing=False, hook_base_url=hook_base_url,
                    append_system_prompt=self.prompt(spec, job),
                    initial_input="现在执行本次 Spec 归档任务。先核对项目和改动范围，再按归档规范完成本地交付。\r",
                    on_turn_end=self.complete_turn,
                )
                job["session_id"] = session.session_id
                self.save(job, "reviewing")
            except Exception as exc:
                self.save(job, "paused", str(exc))
                raise RuntimeError(str(exc)) from exc
            return job

    def complete_turn(self, session: AgentSession, turn: AgentTurn):
        with self.lock:
            job = self.jobs(session.spec_id).get(session.spec_id)
            if not job or job["session_id"] != session.session_id or job["state"] != "reviewing":
                return
            message = turn.last_assistant_text.strip()
            marker = re.search(r"\[ARCHIVE_READY " + job["nonce"] +
                               r" ([0-9a-f]{40}|[0-9a-f]{64}) (v\d+\.\d+\.\d+(?:-[\w.-]+)?|-)\]$", message)
            if (turn.user_interrupted or not marker
                    or (marker[2] == "-") != (job["policy"] == "push")):
                self.save(job, "paused", "归档审核未完成，请查看归档终端")
                return
            job.update(commit=marker[1], tag=None if marker[2] == "-" else marker[2])
            self.dispatch(job)

    def dispatch(self, job):
        self.save(job, "publishing")
        worker = threading.Thread(target=self.finish, args=(job,), name="archive-" + job["slug"])
        self.workers.add(worker)
        worker.start()

    def finish(self, job):
        try:
            def deliver():
                spec, document, version = self._checked(job["slug"])
                if (document, version) != (job["document"], job["workflow"]):
                    raise RuntimeError("文档或审查结果已变化，已停止发布")
                result = publish(spec["project_root_path"], job)
                job["remote_verified"] = True
                self.save(job, "publishing")
                return result

            archived = self.service.archive_spec(job["slug"], publish=deliver)
            self.save(job, "done")
            self.after_publish(archived)
        except Exception as exc:
            if job["state"] != "done":
                step = ("远端已核验，本地归档未完成" if job.get("remote_verified") else
                        "已记录审核提交，远端结果待核对")
                self.save(job, "paused", f"{step}。{exc}")
            else:
                logging.getLogger(__name__).exception("Archive post-processing failed")
        finally:
            with self.lock:
                self.workers.discard(threading.current_thread())

    def close(self):
        with self.lock:
            workers = list(self.workers)
        for worker in workers:
            worker.join()

    def after_archive(self, archived):
        if archived.get("id") is not None:
            self.verify_recovery.mark_spec_verify_sessions_closed(archived["id"])
            if (
                archived.get("kind") != "lesson"
                and not (archived.get("ext_data") or {}).get("exclude_from_search")
            ):
                self.distiller.enqueue_pending_for_spec(archived["id"])

    def after_publish(self, archived):
        for item in self.sessions.list_sessions_for_spec(archived["slug"]):
            if item["status"] in ("idle", "exited"):
                try:
                    self.sessions.stop_session(item["session_id"])
                except OSError:
                    logging.getLogger(__name__).error(
                        "Unable to stop terminal %s after publish", item["session_id"]
                    )
        self.after_archive(archived)
