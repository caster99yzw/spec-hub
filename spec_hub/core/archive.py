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

from spec_hub.runtime.git import align_branch, git, publish, target, verified_delivery
from spec_hub.core.delivery import archive_blocker, document_key
from spec_hub.core.workflow_store import WorkflowStore
from spec_hub.config import ASSETS_DIR
from spec_hub.database import utc_now_iso


POLICIES = {"local": "仅本地提交", "push": "提交并推送", "release": "正式发布"}


def revised_plan(text, job):
    """Match complete directives only. Questions, quoted history and conflicts cannot grant scope."""
    policy = job["policy"]
    branch = job["target"]["branch"]
    choice = None
    requested = None
    if text.rstrip("？?") in {"你帮我做不行吗", "没事，你确保完成活就行了", "你确保完成活就行了"}:
        text = "继续"
    for clause in re.split("[，,。；;]", text):
        part = clause.strip()
        if not part:
            raise RuntimeError("交付指令不完整，请核对后继续")
        if part in {"别切分支", "不切分支", "不要切分支"}:
            continue
        if part == "保留原分支":
            original = job.get("checkout", job["target"])["branch"]
            if requested and requested != original:
                raise RuntimeError("目标分支不唯一，请指定一个分支")
            requested = original
            continue
        if part in {"继续", "继续吧", "继续归档", "继续执行", "提交呀", "提交", "修复", "那你修复呀", "继续整改"}:
            if job.get("hold"):
                raise RuntimeError("之前的要求尚未确定，请明确目标和交付策略")
            continue
        local = re.fullmatch(r"(?:先)?(?:仅|只)?(?:在)?本地(?:先在本地)?(?:提(?:交)?到[ \t]*([\w./-]+?)[ \t]*分支上?|提交)?", part)
        move = re.fullmatch(r"(?:直接)?(?:改到|改投|提交到|切换到)[ \t]*([\w./-]+?)(?:[ \t]*分支上?)?", part)
        if move or (local and local[1]):
            name = (move or local)[1]
            name = "master" if name.lower() == "master" else name
            if requested and requested != name:
                raise RuntimeError("目标分支不唯一，请指定一个分支")
            requested = name
            if move:
                continue
        if local or part in {"别推送", "别去推送", "不要推送", "不推送", "暂不推送", "先别推送", "仅提交"}:
            value = "local"
        elif part in {"打标签推送", "打标签并推送", "正式发布", "发布并归档"}:
            value = "release"
        elif part in {"推送", "提交并推送", "推送并归档"}:
            value = "push"
        else:
            raise RuntimeError("未能确定交付范围。请说明目标分支、仅本地提交、提交并推送或打标签推送")
        if choice and choice != value:
            raise RuntimeError("交付要求冲突，请确认是否推送或打标签")
        choice = value
    if job.get("hold") and not choice:
        raise RuntimeError("请明确本次交付策略")
    return choice or policy, requested or branch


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
                else "SELECT * FROM archive_jobs WHERE state!='done' OR json_extract(data,'$.policy')='local'",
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
                       WHERE archive_jobs.state='paused' OR (archive_jobs.state='done' AND json_extract(archive_jobs.data,'$.policy')='local' AND json_extract(excluded.data,'$.followup')=1)
                          OR json_extract(archive_jobs.data,'$.owner')=json_extract(excluded.data,'$.owner')""",
                    (job["id"], job["project_id"], state, json.dumps(job), utc_now_iso()),
                )
                if not result.rowcount:
                    raise RuntimeError("另一个工作台正在执行归档")
        except sqlite3.IntegrityError as exc:
            raise RuntimeError("该项目已有归档任务运行中") from exc

    def reconcile(self, slug, content):
        with self.lock:
            spec = self.service.sync_spec(slug, force=True, include_content=True)
            job = self.jobs(spec["id"]).get(spec["id"])
            if (not job or job["state"] != "paused" or spec["status"] != "archived"
                    or not content or spec["content"] != content or spec["ext_data"].get("forced_archive")):
                raise RuntimeError("归档记录发生变化，请重新核对")
            data = spec["ext_data"]
            if data.get("archive_source_key") and (
                data["archive_source_key"] != job["document"] or data["archive_result_key"] != document_key(content)
            ):
                raise RuntimeError("暂停期间正文已变化，不能沿用原交付确认，请先核对差异")
            release = verified_delivery(spec["project_root_path"], job)
            latest = self.service.show_spec(slug)
            prior = latest["ext_data"].get("release")
            if latest["content"] != content or (prior and prior != release):
                raise RuntimeError("正文或交付记录与外部结果冲突，请保留现状并查看差异")
            job.update(commit=release["commit"], tag=release["tag"], archived_document=document_key(content),
                       remote_verified=not release.get("local"))
            self.service.specs.merge_ext_data(slug, ext_data={"release": release})
            self.save(job, "done")
            return release

    def _checked(self, slug):
        spec = self.service.sync_spec(slug, force=True, include_content=True)
        if spec["status"] == "archived":
            job = self.jobs(spec["id"]).get(spec["id"])
            if not job or not job.get("archived_document"):
                raise RuntimeError("未找到待发布的本地交付")
            self._prepare_followup(job)
            return spec, job["document"], job["commit"]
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
        job = self.jobs(spec["id"]).get(spec["id"])
        if job and job.get("checkout") == dest:
            dest = job["target"]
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
            f"起点 {job['base']}。策略为{POLICIES[job['policy']]}。"
            f"参考资料 {json.dumps(context, ensure_ascii=False)[:5000]}\n"
            f"成功时最后一行严格输出 [ARCHIVE_READY {job['nonce']} <完整提交哈希> "
            f"{'vX.Y.Z' if release else '-'}]，用真实值替换占位符。"
        )

    def start(self, slug, authorized, policy, hook_base_url):
        with self.lock:
            spec, document, version = self._checked(slug)
            root = spec["project_root_path"]
            current = target(root)
            job = self.jobs(spec["id"]).get(spec["id"])
            dest = job["target"] if job and job.get("checkout") == current else current
            if authorized != dict(dest, document=document, workflow=version, repository=root) or policy not in POLICIES:
                raise RuntimeError("发布目标或策略已变化，请重新确认")
            if spec["status"] == "archived":
                if policy == "local":
                    raise RuntimeError("本地交付已经完成")
                self._prepare_followup(job)
            if job and job["state"] in ("reviewing", "publishing"):
                raise RuntimeError("归档任务正在运行")
            if job and job.get("commit") and job.get("workflow") not in (None, version) and not job.get("followup"):
                raise RuntimeError("审查结果已变化，请先核对已审提交")
            if job and job.get("document") not in (None, document) and job.get("commit"):
                raise RuntimeError("文档已变化，请先核对已审核提交和远端结果")
            if job and job.get("checkout", job["target"]) != current:
                raise RuntimeError("工作区或远端已变化，请先核对")
            if job and policy != job["policy"]:
                self._check_inflight(root, job)
            if job and job.get("remote_verified") and policy != job["policy"]:
                raise RuntimeError("远端已核验，请先完成本地归档")
            if job:
                job.pop("hold", None)
                job.update(policy=policy)
                if policy != "release":
                    job["tag"] = None
            if any(s["status"] in ("running", "waiting") for s in self.sessions.list_sessions_for_spec(slug)):
                raise RuntimeError("请先完成或停止项目中正在执行的会话")
            if not job:
                job = dict(id=spec["id"], project_id=spec["project_id"], slug=slug,
                           base=git(root, "rev-parse", "HEAD"), policy=policy, target=current,
                           dirty=bool(git(root, "status", "--porcelain", "--untracked-files=all")))
            job.update(document=document, workflow=version)
            if job.get("commit") and (policy != "release" or job.get("tag")):
                self.dispatch(job)
                return job
            if job.get("session_id"):
                old = self.sessions.get_session(job["session_id"])
                if old and old.role == "archive":
                    if old.compute_live_status() == "idle" and not old.pending_input and job.get("owner") == os.getpid():
                        self.save(job, "reviewing")
                        try:
                            self.sessions.submit_line(old.session_id,
                                f"本次策略为{POLICIES[policy]}，先核对已有结果，仅补缺项，按原格式交接。\r",
                                wait_for_enter=True)
                        except Exception as exc:
                            self.save(job, "paused", "继续指令送达未知，请核对终端")
                            raise RuntimeError(job["error"]) from exc
                        return job
                    if old.compute_live_status() != "exited":
                        raise RuntimeError("归档终端有未处理输入，请先核对")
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

    def change_request(self, session, text):
        """Only native user prompts in the bound archive terminal can amend a job."""
        text = text.strip().rstrip("。！!")
        if not text or text == "现在执行本次 Spec 归档任务。先核对项目和改动范围，再按归档规范完成本地交付":
            return ""
        with self.lock:
            job = self.jobs(session.spec_id).get(session.spec_id)
            if not job or job.get("session_id") != session.session_id or job.get("owner") != os.getpid():
                return "原任务已变化，请停止交付。"
            if text == f"本次策略为{POLICIES[job['policy']]}，先核对已有结果，仅补缺项，按原格式交接":
                return ""
            if job["state"] == "done" and job["policy"] != "local":
                return "交付已经完成，不重复执行。"
            if job["state"] == "publishing":
                job["hold"] = True
                job.pop("pending_policy", None)
                try:
                    policy, branch = revised_plan(text, job)
                    if branch == job["target"]["branch"] and policy == "local":
                        job["pending_policy"] = policy
                except RuntimeError:
                    pass
                self.save(job, "publishing", "已停止后续动作，正在核对在途结果")
                return "操作在途，请先核对实际结果，再确认剩余要求。"
            if job["state"] == "paused" and not job.get("archived_document"):
                spec = self.service.show_spec(job["slug"])
                if spec["status"] == "archived":
                    try:
                        if text not in {"继续", "继续吧", "继续执行", "继续归档"} or not spec["ext_data"].get("archive_source_key"):
                            raise RuntimeError("已由其他会话归档，请先核对外部交付，不重复发布")
                        release = self.reconcile(job["slug"], spec["content"])
                    except RuntimeError as exc:
                        self.save(job, "paused", str(exc))
                        return f"待处理：{exc}。仅核对差异，不重新交付。"
                    return f"外部交付已核验，提交 {release['commit']}。不重复提交、发布、归档或提炼。"
            try:
                root = session.cwd
                current = target(root)
                checkout = job.get("checkout", job["target"])
                if current != checkout:
                    raise RuntimeError("工作区分支或远端已变化，请核对实际仓库和结果")
                conflict = re.fullmatch(
                    r"([\w./-]+?)[ \t]*(?:分支)?(?:有|如果有|若有)冲突(?:[，,]就把[ \t]*\1[ \t]*冲突的那个[ \t]*(?:[Cc]ommit|提交)[ \t]*干掉)?", text
                )
                if conflict:
                    branch = conflict[1]
                    if branch.lower() == "master":
                        branch = "master"
                    ref = "refs/heads/" + branch
                    git(root, "check-ref-format", ref)
                    tip = git(root, "rev-parse", "--verify", ref)
                    if tip not in (job["base"], job.get("commit")):
                        extra = git(root, "rev-list", "--max-count=5", "--abbrev-commit", tip, "--not", job["base"])
                        commits = "、".join(extra.splitlines()) or "无，目标落后于起点"
                        raise RuntimeError(f"{branch} 与起点不同，目标独有提交（最多五条）{commits}。"
                                           "不删除提交，可保留原目标或先整合差异后重验")
                    return (f"{branch} 与起点或已审提交一致，无冲突，不删除提交。"
                            "保留原任务状态和授权，不改变目标。")
                policy, branch = revised_plan(text, job)
                if (branch, policy) != (job["target"]["branch"], job["policy"]):
                    self._check_inflight(root, job)
                if job.get("remote_verified") and (branch != job["target"]["branch"] or policy != job["policy"]):
                    raise RuntimeError("推送已经完成，无法撤回。请先核对远端结果")
                if job.get("archived_document"):
                    local_branch = self._prepare_followup(job)
                    if policy == "local":
                        if job["policy"] != "local":
                            self._cancel_followup(job, local_branch)
                            return f"已取消接续发布，保留 {local_branch} 本地提交 {job['commit']} 和归档结果。"
                        return "本地提交和归档均已完成，无需重复操作。"
                updated = dict(job, target=dict(current, branch=branch), checkout=current, policy=policy)
                align_branch(root, updated)
                if job.get("commit") and git(root, "rev-parse", "HEAD") != job["commit"]:
                    raise RuntimeError("已审提交与当前 HEAD 不一致，请核对差异")
                if policy != "release":
                    updated["tag"] = None
                updated.pop("hold", None)
                self.save(updated, "reviewing")
                return f"当前目标 {branch}，策略 {POLICIES[policy]}。保留已有提交、验证和构建，仅补缺项。"
            except RuntimeError as exc:
                job["hold"] = True
                self.save(job, "done" if job["state"] == "done" else "paused", str(exc))
                return f"待处理：{exc}。停止交付，只核对差异并说明可选操作。"

    @staticmethod
    def _check_inflight(root, job):
        if not job.get("push_started") or job.get("remote_verified"):
            return
        ref = "refs/heads/" + job["target"]["branch"]
        refs = [ref]
        if job.get("tag"):
            refs.append("refs/tags/" + job["tag"])
        actual = git(root, "ls-remote", "--refs", "origin", *refs)
        existing = {name: oid for oid, name in (line.split("\t") for line in actual.splitlines())}
        if existing.get(ref) == job["commit"] or any(name != ref for name in existing):
            verified_delivery(root, job)
            job["remote_verified"] = True
        elif existing.get(ref) in (None, job["base"]):
            job["push_started"] = False
        else:
            raise RuntimeError("远端分支有其他提交，请核对差异后更新目标")

    def _prepare_followup(self, job):
        spec = self.service.show_spec(job["slug"])
        release = spec["ext_data"].get("release") or {}
        if (spec["status"] != "archived" or not release.get("local")
                or release.get("commit") != job.get("commit") or not spec["content"]
                or document_key(spec["content"]) != job.get("archived_document")):
            raise RuntimeError("已归档正文或交付结果发生变化，请先核对")
        job.update(followup=True, document=job["archived_document"])
        return release["branch"]

    def _cancel_followup(self, job, local_branch):
        # A late ready marker must not reopen an already archived delivery.
        job.update(policy="local", tag=None, target=dict(job["target"], branch=local_branch))
        for key in ("followup", "hold", "pending_policy"):
            job.pop(key, None)
        self.save(job, "done")

    def complete_turn(self, session: AgentSession, turn: AgentTurn):
        with self.lock:
            job = self.jobs(session.spec_id).get(session.spec_id)
            if not job or job["session_id"] != session.session_id or job["state"] != "reviewing" or job.get("hold"):
                return
            message = turn.last_assistant_text.strip()
            marker = re.search(r"\[ARCHIVE_READY " + job["nonce"] +
                               r" ([0-9a-f]{40}|[0-9a-f]{64}) (v\d+\.\d+\.\d+(?:-[\w.-]+)?|-)\]$", message)
            if (turn.user_interrupted or not marker
                    or (marker[2] == "-") != (job["policy"] != "release")):
                self.save(job, "paused", "归档审核未完成，请查看归档终端")
                return
            if job.get("commit") and job["commit"] != marker[1]:
                self.save(job, "paused", "审核提交已变化，请核对原结果")
                return
            job.update(commit=marker[1], tag=None if marker[2] == "-" else marker[2])
            self.dispatch(job)

    def dispatch(self, job):
        self.save(job, "publishing")
        worker = threading.Thread(target=self.finish, args=(job,), name="archive-" + job["slug"])
        self.workers.add(worker)
        worker.start()

    def finish(self, job):
        local_branch = None
        try:
            def guard(*, pushing=False):
                with self.lock:
                    current = self.jobs(job["id"])[job["id"]]
                    if current.get("hold") or current["state"] != "publishing":
                        raise RuntimeError("收到新要求，已暂停。请核对在途操作和实际引用后继续")
                    if pushing:
                        job["push_started"] = True
                        self.save(job, "publishing")

            def deliver():
                spec, document, version = self._checked(job["slug"])
                if (document, version) != (job["document"], job["workflow"]):
                    raise RuntimeError("文档或审查结果已变化，已停止发布")
                result = publish(spec["project_root_path"], job, guard=guard)
                job["remote_verified"] = job["policy"] != "local"
                with self.lock:
                    guard()
                    self.save(job, "publishing")
                return result

            if job.get("followup"):
                local_branch = self._prepare_followup(job)
                spec = self.service.show_spec(job["slug"])
                release = publish(spec["project_root_path"], job, guard=guard)
                self.service.specs.merge_ext_data(job["slug"], ext_data={"release": release})
                self.save(job, "done")
                return
            archived = self.service.archive_spec(job["slug"], publish=deliver)
            if job["policy"] == "local":
                job["archived_document"] = document_key(self.service.show_spec(job["slug"])["content"])
            self.save(job, "done")
            if job["policy"] == "local":
                self.after_archive(archived)
            else:
                self.after_publish(archived)
        except Exception as exc:
            if job["state"] != "done":
                step = ("远端已核验，本地归档未完成" if job.get("remote_verified") else
                        "已记录审核提交，远端结果待核对")
                if job["policy"] == "local":
                    step = "仅本地提交，未发起推送"
                with self.lock:
                    current = self.jobs(job["id"])[job["id"]]
                    if current.get("hold"):
                        if (current.get("pending_policy") == "local" and not job.get("push_started")
                                and not job.get("remote_verified")):
                            if local_branch:
                                self._cancel_followup(job, local_branch)
                                return
                            if not job.get("followup"):
                                job.update(policy="local", tag=None)
                                self.dispatch(job)
                                return
                        job["hold"] = True
                    self.save(job, "paused", f"{step}。{exc}")
            else:
                logging.getLogger(__name__).exception("Archive post-processing failed")
        finally:
            with self.lock:
                self.workers.discard(threading.current_thread())

    def close(self):
        while True:
            with self.lock:
                workers = list(self.workers)
            if not workers:
                return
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
