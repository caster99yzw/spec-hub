"""Git checks and publication for one reviewed commit on the authorized branch."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess


def git(root, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, encoding="utf-8",
            errors="replace", timeout=120, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Git {args[0]} 超时，请检查网络及远端状态后继续") from exc
    if result.returncode:
        # Remote error text may include credentials.
        raise RuntimeError(f"Git {args[0]} 失败，请检查仓库、origin 权限和分支保护规则")
    return result.stdout.strip()


def target(root):
    root = Path(root).resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise RuntimeError("请将项目注册在 Git 仓库根目录")
    branch = git(root, "branch", "--show-current")
    if not branch or git(root, "ls-files", "-u"):
        raise RuntimeError("请先切回目标分支并解决冲突")
    urls = git(root, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or urls[0] != git(root, "remote", "get-url", "origin"):
        raise RuntimeError("origin 必须有唯一且相同的拉取与推送地址")
    url = urls[0]
    display = re.sub(r"(://)[^/]*@", r"\1", url.split("?")[0].split("#")[0])
    return {"branch": branch, "remote": display,
            "fingerprint": hashlib.sha256(url.encode()).hexdigest()}


def validate(root, job):
    if target(root) != job.get("checkout", job["target"]):
        raise RuntimeError("分支或远端已变化，停止发布")
    head = git(root, "rev-parse", "HEAD")
    if head != job["commit"] or git(root, "status", "--porcelain", "--untracked-files=all"):
        raise RuntimeError("HEAD 与审核结果不一致或工作区不干净")
    if head == job["base"]:
        if job["dirty"]:
            raise RuntimeError("本次改动尚未产生提交")
    elif git(root, "show", "-s", "--format=%P", head) != job["base"]:
        raise RuntimeError("检测到额外提交或历史变化，请人工核对")
    if head != job["base"]:
        git(root, "diff", "--check", head + "^", head)


def align_branch(root, job, *, apply=False):
    """Fast-forward an existing, unoccupied target without switching the worktree."""
    branch = job["target"]["branch"]
    checkout = job.get("checkout", job["target"])
    if checkout["branch"] == branch:
        return
    ref = "refs/heads/" + branch
    git(root, "check-ref-format", ref)
    before = git(root, "rev-parse", "--verify", ref)
    if before == job.get("commit"):
        return
    if before != job["base"]:
        raise RuntimeError(f"{branch} 在 {before[:12]}，与起点 {job['base'][:12]} 分叉。请查看差异或保留原分支，不改写历史")
    if "branch " + ref in git(root, "worktree", "list", "--porcelain").splitlines():
        raise RuntimeError(f"{branch} 已在另一工作区检出，请核对后释放或保留原分支")
    if apply:
        git(root, "update-ref", ref, job["commit"], before)


def verified_delivery(root, job):
    """Read-only reconciliation. A local tracking ref cannot prove a push succeeded."""
    head = job.get("commit") or git(root, "rev-parse", "HEAD")
    validate(root, dict(job, commit=head))
    branch = job["target"]["branch"]
    branch_ref = "refs/heads/" + branch
    if git(root, "rev-parse", "--verify", branch_ref) != head:
        raise RuntimeError(f"{branch} 与已审提交 {head[:12]} 不一致，请查看分支差异")
    if job["policy"] == "local":
        return {"branch": branch, "commit": head, "local": True, "tag": None}
    tag = job.get("tag")
    refs = {branch_ref: head}
    if job["policy"] == "release":
        if not tag:
            candidates = [t for t in git(root, "tag", "--points-at", head).splitlines()
                          if re.fullmatch(r"v\d+\.\d+\.\d+(?:-[\w.-]+)?", t)]
            if len(candidates) != 1:
                raise RuntimeError("未找到唯一的发布标签，请核对已发布版本")
            tag = candidates[0]
        ref = "refs/tags/" + tag
        if git(root, "cat-file", "-t", ref) != "tag" or git(root, "rev-parse", ref + "^{commit}") != head:
            raise RuntimeError("本地标签与交付提交不一致，已保留原结果")
        refs[ref] = git(root, "rev-parse", ref)
    actual = git(root, "ls-remote", "--refs", "origin", *refs)
    if {name: oid for oid, name in (line.split("\t") for line in actual.splitlines())} != refs:
        raise RuntimeError("远端分支或标签未匹配，未执行推送，请核对实际发布结果")
    return {"branch": branch, "commit": head, "tag": tag}


def publish(root, job, *, guard=lambda **kwargs: None):
    validate(root, job)
    guard()
    align_branch(root, job)
    head, tag = job["commit"], job["tag"]
    if job["policy"] == "local":
        guard()
        align_branch(root, job, apply=True)
        return {"branch": job["target"]["branch"], "commit": head, "local": True, "tag": None}
    branch_ref = "refs/heads/" + job["target"]["branch"]
    refs = {branch_ref: head}
    if tag:
        if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?", tag):
            raise RuntimeError("发布标签格式应为 vX.Y.Z")
        tag_ref = "refs/tags/" + tag
        if not git(root, "tag", "--list", tag):
            if job.get("remote_verified"):
                raise RuntimeError("已核验的本地标签缺失，请人工核对")
            guard()
            git(root, "tag", "-a", tag, "-m", f"{job['slug']} {tag}", head)
        if (git(root, "cat-file", "-t", tag_ref) != "tag"
                or git(root, "rev-parse", tag_ref + "^{commit}") != head):
            raise RuntimeError("同名标签不是指向本次提交的附注标签，未覆盖")
        refs[tag_ref] = git(root, "rev-parse", tag_ref)

    def remote():
        lines = git(root, "ls-remote", "--refs", "origin", *refs).splitlines()
        return {name: oid for oid, name in (line.split("\t") for line in lines)}

    existing = remote()
    if tag and tag_ref in existing and existing[tag_ref] != refs[tag_ref]:
        raise RuntimeError("远端已有不同的同名标签，未覆盖")
    if existing.get(branch_ref) not in (None, job["base"], head):
        raise RuntimeError("远端分支与归档起点不一致，请核对未推送的提交或远端更新")
    guard()
    align_branch(root, job, apply=True)
    if existing != refs:
        if job.get("remote_verified"):
            raise RuntimeError("已核验的远端结果发生变化，请人工核对")
        validate(root, job)
        guard(pushing=True)
        git(root, "push", "--atomic", "--no-follow-tags", "origin",
            *(f"{oid}:{name}" for name, oid in refs.items()))
        if remote() != refs:
            raise RuntimeError("远端校验失败，请检查分支和标签")
    return {"branch": job["target"]["branch"], "commit": head, "tag": tag}
