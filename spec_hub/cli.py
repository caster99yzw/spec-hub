"""Global CLI entrypoint (`spechub`) — thin command router over business domains."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.agents.codex import executable as codex_executable
from spec_hub.agents.settings import Profile, load_settings
from spec_hub.intake import IntakeRepository, VALID_ORDER_STATUSES, pull_intake_plugins
from spec_hub.plugins import HookBlockedError, HookDispatcher, PluginRegistry
from spec_hub.reviews import load_preferences
from spec_hub.specs import SpecService
from spec_hub.storage import resolve_paths
from spec_hub.verifies import (
    VERIFY_OUTPUT_DIR_ENV,
    VerifyScanner,
    parse_csv_names,
    parse_verify_ref,
    prepare_verify_output_dir,
)
from spec_hub.workbench.prompts import (
    render_create_spec_prompt,
    render_implement_phase_prompt,
    render_review_coding_prompt,
    render_review_lesson_prompt,
    render_review_spec_prompt,
    render_verify_case_prompt,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_error(
    message: str,
    *,
    as_json: bool,
    code: int = 1,
    extra: dict[str, Any] | None = None,
) -> int:
    if as_json:
        payload: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            payload.update(extra)
        _print_json(payload)
    else:
        print(f"Error: {message}", file=sys.stderr)
    return code


def _launch_agent_cli(
    cwd: str,
    initial_prompt: str | None = None,
    *,
    profile: Profile,
    extra_env: dict[str, str] | None = None,
) -> int:
    binary = shutil.which(profile.agent)
    if not binary:
        raise FileNotFoundError(f"{profile.agent} CLI not found in PATH")
    if profile.agent == "codex":
        binary = codex_executable(binary)
    cmd = [binary, *profile.cli_args()]
    if initial_prompt:
        if profile.agent == "codex":
            cmd.append("--")
        cmd.append(initial_prompt)
    env = {**os.environ, **extra_env} if extra_env else None
    return subprocess.run(cmd, cwd=cwd, env=env).returncode


def _repository_version() -> str | None:
    try:
        with Path("pyproject.toml").open("rb") as source:
            project = tomllib.load(source).get("project")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read pyproject.toml: {exc}") from exc
    if not isinstance(project, dict) or project.get("name") != "spec-hub":
        return None
    version = project.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Missing or invalid [project].version in pyproject.toml")
    return version


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spechub",
        description="Spec Hub — CLI-First vertical Spec lifecycle manager",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override Spec Hub data directory (default: SPECHUB_DATA_DIR or <repo>/data)",
    )
    parser.add_argument("--version", action="version", version=f"spechub {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_version = sub.add_parser("version", help="Show tool and current Spec Hub repository versions")
    p_version.add_argument("--json", action="store_true", dest="as_json")

    # ── project ───────────────────────────────────────────────────────────
    p_proj = sub.add_parser("project", help="Manage registered projects")
    p_proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)

    p_proj_add = p_proj_sub.add_parser("add", help="Register a project")
    p_proj_add.add_argument("name")
    p_proj_add.add_argument("root_path")
    p_proj_add.add_argument("--json", action="store_true", dest="as_json")

    p_proj_list = p_proj_sub.add_parser("list", help="List registered projects")
    p_proj_list.add_argument("--json", action="store_true", dest="as_json")

    p_proj_rm = p_proj_sub.add_parser("remove", help="Remove a registered project from Spec Hub")
    p_proj_rm.add_argument("name")
    p_proj_rm.add_argument("--json", action="store_true", dest="as_json")

    p_proj_imp = p_proj_sub.add_parser(
        "import-specs", help="Read-only import existing .claude/spec/ into linked mode"
    )
    p_proj_imp.add_argument("name")
    p_proj_imp.add_argument("--json", action="store_true", dest="as_json")

    # ── search / list / show ──────────────────────────────────────────────
    p_search = sub.add_parser("search", help="Full-text FTS5 search across specs")
    p_search.add_argument("query")
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--status", default=None)
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true", dest="as_json")

    p_list = sub.add_parser("list", help="List specs")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--json", action="store_true", dest="as_json")

    p_show = sub.add_parser("show", help="Show spec details and content")
    p_show.add_argument("slug")
    p_show.add_argument("--no-content", action="store_true")
    p_show.add_argument("--json", action="store_true", dest="as_json")

    # ── catalog / lesson ─────────────────────────────────────────────────────
    p_cat = sub.add_parser(
        "catalog",
        help="Compact cross-project semantic catalog of SPEC + LESSON assets",
    )
    p_cat.add_argument("--project", default=None)
    p_cat.add_argument(
        "--kind",
        choices=["all", "spec", "lesson"],
        default="all",
        help="Filter asset kind (default: all)",
    )
    p_cat.add_argument("--status", default=None)
    p_cat.add_argument(
        "--path",
        default=None,
        dest="path_substr",
        help="Filter items whose touched_paths contain this substring",
    )
    p_cat.add_argument(
        "--query",
        "-q",
        default=None,
        help="Case-insensitive keyword filter across title, summaries, category, and paths",
    )
    p_cat.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact fields only (omit boundary_summary and verbose metadata to save tokens)",
    )
    p_cat.add_argument("--json", action="store_true", dest="as_json")

    p_les = sub.add_parser("lesson", help="Inspect independent LESSON-NNN assets")
    p_les_sub = p_les.add_subparsers(dest="lesson_cmd", required=True)

    p_les_list = p_les_sub.add_parser("list", help="List lessons")
    p_les_list.add_argument("--project", default=None)
    p_les_list.add_argument("--status", default=None)
    p_les_list.add_argument("--json", action="store_true", dest="as_json")

    p_les_show = p_les_sub.add_parser("show", help="Show a lesson by code or slug")
    p_les_show.add_argument("ref", help="Lesson code (e.g. LESSON-001) or slug")
    p_les_show.add_argument("--no-content", action="store_true")
    p_les_show.add_argument("--json", action="store_true", dest="as_json")

    p_les_distill = p_les_sub.add_parser(
        "distill",
        help="Distill linked Claude sessions of a spec into LESSON-NNN assets (for prompt tuning / backfill)",
    )
    p_les_distill.add_argument("slug", help="Spec slug or code (e.g. SPEC-042)")
    p_les_distill.add_argument(
        "--session",
        default=None,
        dest="claude_session_id",
        help="Specific Claude session UUID to distill (defaults to all linked sessions)",
    )
    p_les_distill.add_argument(
        "--force",
        action="store_true",
        help="Re-distill even if session was already marked done/skipped",
    )
    p_les_distill.add_argument("--json", action="store_true", dest="as_json")

    p_sess = sub.add_parser(
        "sessions",
        help="List all Claude sessions linked to a spec (append-only, survives /clear)",
    )
    p_sess.add_argument("slug", help="Spec slug or code")
    p_sess.add_argument("--json", action="store_true", dest="as_json")

    # ── phases / todo ─────────────────────────────────────────────────────
    p_phases = sub.add_parser("phases", help="Show P1/P2/P3 phases and TODO counts")
    p_phases.add_argument("slug")
    p_phases.add_argument("--json", action="store_true", dest="as_json")

    p_todo = sub.add_parser("todo", help="Check or uncheck a TODO item in a spec")
    p_todo_sub = p_todo.add_subparsers(dest="todo_cmd", required=True)
    for action_name in ("check", "uncheck"):
        pt = p_todo_sub.add_parser(action_name, help=f"{action_name.title()} a TODO item")
        pt.add_argument("slug")
        pt.add_argument("phase")
        pt.add_argument("index", type=int)
        pt.add_argument("--no-hooks", action="store_true")
        pt.add_argument("--json", action="store_true", dest="as_json")

    # ── new / register / status / archive ─────────────────────────────────
    p_new = sub.add_parser("new", help="Create a new centralized spec draft")
    p_new.add_argument("slug")
    p_new.add_argument("--project", required=True)
    p_new.add_argument("--title", default=None)
    p_new.add_argument("--no-hooks", action="store_true")
    p_new.add_argument("--json", action="store_true", dest="as_json")

    p_reg = sub.add_parser("register", help="Register an existing spec file (linked mode)")
    p_reg.add_argument("file")
    p_reg.add_argument("--project", required=True)
    p_reg.add_argument("--slug", default=None)
    p_reg.add_argument("--status", default=None)
    p_reg.add_argument("--no-hooks", action="store_true")
    p_reg.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", help="Transition spec status (draft|saved|in_progress|done)")
    p_status.add_argument("slug")
    p_status.add_argument("new_status", choices=["draft", "saved", "in_progress", "done"])
    p_status.add_argument("--no-hooks", action="store_true")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_move = sub.add_parser("move", help="Move a spec to another registered project")
    p_move.add_argument("slug")
    p_move.add_argument("--project", required=True)
    p_move.add_argument("--no-hooks", action="store_true")
    p_move.add_argument("--json", action="store_true", dest="as_json")

    p_archive = sub.add_parser("archive", help="Archive a spec to central archive/<project>/")
    p_archive.add_argument("slug")
    p_archive.add_argument("--no-hooks", action="store_true")
    p_archive.add_argument("--json", action="store_true", dest="as_json")

    # ── open-dir / open-doc ───────────────────────────────────────────────
    p_odir = sub.add_parser("open-dir", help="Open project directory in file explorer")
    p_odir.add_argument("slug")
    p_odir.add_argument("--json", action="store_true", dest="as_json")

    p_odoc = sub.add_parser("open-doc", help="Open spec file in default editor")
    p_odoc.add_argument("slug")
    p_odoc.add_argument("--json", action="store_true", dest="as_json")

    # ── claude / create-session / ui ──────────────────────────────────────
    p_claude = sub.add_parser("agent", aliases=["claude", "codex"], help="Launch configured agent or explicit CLI in project cwd")
    p_claude.add_argument("--model")
    p_claude.add_argument("--effort")
    p_claude.add_argument("slug")
    p_claude.add_argument("--phase", default=None)
    p_claude.add_argument("--print-prompt", action="store_true")
    p_claude.add_argument("--json", action="store_true", dest="as_json")

    p_cs = sub.add_parser(
        "create-session",
        help="Launch a create-spec Claude session with autonomous `spechub catalog` recall",
    )
    p_cs.add_argument("--project", required=True)
    p_cs.add_argument("--query", default="")
    p_cs.add_argument("--print-prompt", action="store_true")
    p_cs.add_argument("--json", action="store_true", dest="as_json")

    p_ui = sub.add_parser("ui", help="Start the local 127.0.0.1 Spec Hub Web workbench")
    p_ui.add_argument("--port", type=int, default=8770)
    p_ui.add_argument("--no-browser", action="store_true")

    p_desk = sub.add_parser("desktop", help="Launch Spec Hub as a native desktop window (pywebview)")
    p_desk.add_argument("--port", type=int, default=8770)

    p_sc = sub.add_parser("install-shortcut", help="Create a Spec Hub desktop shortcut icon (Windows)")
    p_sc.add_argument("--json", action="store_true", dest="as_json")

    # ── verify ────────────────────────────────────────────────────────────
    p_ver = sub.add_parser("verify", help="Discover and run permanent repository verify/*.md cases")
    p_ver_sub = p_ver.add_subparsers(dest="verify_cmd", required=True)

    p_ver_list = p_ver_sub.add_parser("list", help="List permanent verify/*.md cases")
    p_ver_list.add_argument(
        "--project",
        action="append",
        default=None,
        help="Comma-separated project names (repeatable; defaults to all registered projects)",
    )
    p_ver_list.add_argument("--json", action="store_true", dest="as_json")

    p_ver_run = p_ver_sub.add_parser("run", help="Launch an independent Verify Claude session for a spec")
    p_ver_run.add_argument("slug", help="Target spec slug or code (e.g. SPEC-027)")
    p_ver_run.add_argument(
        "--verify",
        required=True,
        dest="verify_ref",
        help="Verify case reference in '<project>:<name>' format",
    )
    p_ver_run.add_argument(
        "--changed-projects",
        action="append",
        default=None,
        help="Comma-separated changed project names (defaults to the spec's own project)",
    )
    p_ver_run.add_argument("--note", default="", help="Optional supplementary focus/note for verification")
    p_ver_run.add_argument("--print-prompt", action="store_true")
    p_ver_run.add_argument("--json", action="store_true", dest="as_json")

    # ── plugin ────────────────────────────────────────────────────────────
    p_plg = sub.add_parser("plugin", help="Manage lifecycle hook plugins")
    p_plg_sub = p_plg.add_subparsers(dest="plugin_cmd", required=True)

    p_plg_inst = p_plg_sub.add_parser("install", help="Install a plugin from local path or git URL")
    p_plg_inst.add_argument("source")
    p_plg_inst.add_argument("--ref", default=None)
    p_plg_inst.add_argument("--projects", default=None, help="Comma-separated project whitelist")
    p_plg_inst.add_argument("--json", action="store_true", dest="as_json")

    p_plg_uninst = p_plg_sub.add_parser("uninstall", help="Uninstall a plugin")
    p_plg_uninst.add_argument("name")
    p_plg_uninst.add_argument("--json", action="store_true", dest="as_json")

    p_plg_en = p_plg_sub.add_parser("enable", help="Enable a plugin")
    p_plg_en.add_argument("name")
    p_plg_en.add_argument("--json", action="store_true", dest="as_json")

    p_plg_dis = p_plg_sub.add_parser("disable", help="Disable a plugin")
    p_plg_dis.add_argument("name")
    p_plg_dis.add_argument("--json", action="store_true", dest="as_json")

    p_plg_scope = p_plg_sub.add_parser("scope", help="Configure plugin project whitelist")
    p_plg_scope.add_argument("name")
    scope_grp = p_plg_scope.add_mutually_exclusive_group(required=True)
    scope_grp.add_argument("--projects", default=None, help="Comma-separated project names")
    scope_grp.add_argument("--all", action="store_true", dest="all_projects")
    p_plg_scope.add_argument("--json", action="store_true", dest="as_json")

    p_plg_list = p_plg_sub.add_parser("list", help="List installed plugins")
    p_plg_list.add_argument("--json", action="store_true", dest="as_json")

    p_plg_test = p_plg_sub.add_parser("test", help="Test a plugin hook against a spec")
    p_plg_test.add_argument("name")
    p_plg_test.add_argument("event")
    p_plg_test.add_argument("slug")
    p_plg_test.add_argument("--json", action="store_true", dest="as_json")

    # ── pref / review ─────────────────────────────────────────
    p_pref = sub.add_parser("pref", help="Inspect engineering review preferences (spec_hub/reviews/preferences/)")
    p_pref_sub = p_pref.add_subparsers(dest="pref_cmd", required=True)

    p_pref_list = p_pref_sub.add_parser("list", help="List active preferences with optional project overlay")
    p_pref_list.add_argument("--project", default=None, help="Apply project overlay from preferences/<project>/")
    p_pref_list.add_argument(
        "--scope",
        choices=["spec", "coding", "lesson", "all"],
        default="all",
        help="Filter by review scope (default: all)",
    )
    p_pref_list.add_argument("--json", action="store_true", dest="as_json")

    p_rev = sub.add_parser("review", help="Render Review prompts for spec, coding, or lesson domains")
    p_rev_sub = p_rev.add_subparsers(dest="review_cmd", required=True)

    p_rev_prompt = p_rev_sub.add_parser("prompt", help="Render a review prompt for a spec or lesson")
    p_rev_prompt.add_argument("domain", choices=["spec", "coding", "lesson"])
    p_rev_prompt.add_argument("slug", help="Spec/Lesson slug or code (e.g. SPEC-047 or LESSON-002)")
    p_rev_prompt.add_argument("--phase", default=None, help="Optional phase id (e.g. P1) for coding review")
    p_rev_prompt.add_argument("--json", action="store_true", dest="as_json")
    p_record = p_rev_sub.add_parser("record", help="Save coding review findings and verification evidence")
    p_record.add_argument("slug")
    p_record.add_argument("--phase", required=True)
    p_record.add_argument("--issues", required=True)
    p_record.add_argument("--evidence", required=True)
    p_record.add_argument("--json", action="store_true", dest="as_json")
    for review_parser in (p_rev_prompt, p_record):
        review_parser.add_argument("--round", type=int, required=review_parser is p_record, help="Coding review round (1-based)")
        review_parser.add_argument("--series", help="Unique manual coding review series ID outside an active workflow")

    # ── intake ───────────────────────────────────────────────────────────────
    p_intake = sub.add_parser("intake", help="Inspect and pull from local intake source plugins")
    p_intake_sub = p_intake.add_subparsers(dest="intake_cmd", required=True)

    p_in_list = p_intake_sub.add_parser("list", help="List orders in the intake pool")
    p_in_list.add_argument("--status", choices=list(VALID_ORDER_STATUSES), default=None)
    p_in_list.add_argument("--project", default=None)
    p_in_list.add_argument("--json", action="store_true", dest="as_json")

    p_in_pull = p_intake_sub.add_parser("pull", help="Pull new orders from enabled intake_pull plugins")
    p_in_pull.add_argument("--plugin", default=None, help="Only pull from the named plugin")
    p_in_pull.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "as_json", False))

    try:
        if args.command == "version":
            repo_version = _repository_version()
            if as_json:
                _print_json({
                    "tool_version": __version__,
                    "release_date": __release_date__,
                    "repo_version": repo_version,
                })
            else:
                print(f"Tool: {__version_display__}")
                print(f"Repository: {('v' + repo_version) if repo_version else 'N/A'}")
            return 0

        paths = resolve_paths(args.data_dir)
        service = SpecService(paths)
        cmd = args.command

        if cmd == "project":
            pc = args.project_cmd
            if pc == "add":
                res = service.add_project(args.name, args.root_path)
                if as_json:
                    _print_json(res)
                else:
                    print(f"Registered project '{res['name']}' -> {res['root_path']}")
                return 0
            if pc == "list":
                res = service.list_projects()
                if as_json:
                    _print_json(res)
                else:
                    if not res:
                        print("No projects registered.")
                    for p in res:
                        print(f"- {p['name']} ({p['spec_count']} specs) -> {p['root_path']}")
                return 0
            if pc == "remove":
                res = service.remove_project(args.name)
                if as_json:
                    _print_json(res)
                else:
                    print(f"Removed project '{res['name']}' ({res['removed_specs']} indexed specs removed)")
                return 0
            if pc == "import-specs":
                res = service.import_project_specs(args.name)
                if as_json:
                    _print_json(res)
                else:
                    print(f"Imported {res['count']} specs for '{res['project']}':")
                    for item in res["imported"]:
                        print(f"  [{item['status']}] {item['slug']} — {item['title']}")
                return 0

        elif cmd == "search":
            res = service.search_specs(
                args.query, project=args.project, status=args.status, limit=args.limit
            )
            if as_json:
                _print_json(res)
            else:
                if not res:
                    print("No matching specs.")
                for r in res:
                    print(f"[{r['project']}][{r['status']}] {r['slug']} — {r['title']}")
                    if r.get("snippet"):
                        print(f"    {r['snippet']}")
            return 0

        elif cmd == "list":
            res = service.list_specs(project=args.project, status=args.status)
            if as_json:
                _print_json(res)
            else:
                if not res:
                    print("No specs found.")
                for r in res:
                    p_summary = " ".join(
                        f"{ph['id']}:{ph['done']}/{ph['total']}" for ph in r["phases"]
                    )
                    suffix = f" ({p_summary})" if p_summary else ""
                    print(f"[{r['status']:11}] [{r['project']}] {r['slug']} — {r['title']}{suffix}")
            return 0

        elif cmd == "show":
            res = service.show_spec(args.slug, include_content=not args.no_content)
            if as_json:
                _print_json(res)
            else:
                print(f"# {res['title']} ({res['slug']})")
                print(f"Project: {res['project']} | Status: {res['status']} | Mode: {res['storage_mode']}")
                print(f"File: {res['file_path']}")
                if res.get("ext_links"):
                    links = ", ".join(f"{l['label']}: {l['url']}" for l in res["ext_links"])
                    print(f"Links: {links}")
                if not args.no_content and res.get("content"):
                    print("\n" + res["content"])
            return 0

        elif cmd == "catalog":
            res = service.catalog(
                project=args.project,
                kind=args.kind,
                status=args.status,
                path_substr=args.path_substr,
                query=args.query,
                compact=bool(args.compact),
            )
            if as_json:
                _print_json(res)
            else:
                if not res:
                    print("No catalog entries found.")
                for item in res:
                    print(
                        f"[{item['kind'].upper():6}] [{item['code']}] [{item['project']}] "
                        f"[{item['status']}] {item['title']}"
                    )
                    if item.get("goal_summary"):
                        print(f"    Goal: {item['goal_summary']}")
                    if item.get("boundary_summary"):
                        print(f"    Boundary: {item['boundary_summary']}")
                    if item.get("touched_paths"):
                        shown = ", ".join(item["touched_paths"][:6])
                        extra = (
                            f" (+{len(item['touched_paths']) - 6})"
                            if len(item["touched_paths"]) > 6
                            else ""
                        )
                        print(f"    Paths: {shown}{extra}")
            return 0

        elif cmd == "lesson":
            lc = args.lesson_cmd
            if lc == "list":
                res = service.list_lessons(project=args.project, status=args.status)
                if as_json:
                    _print_json(res)
                else:
                    if not res:
                        print("No lessons found.")
                    for r in res:
                        print(
                            f"[{r['code']}] [{r['project']}] [{r['status']}] "
                            f"{r['doc_date']} {r['title']}"
                        )
                return 0
            if lc == "show":
                res = service.show_lesson(args.ref, include_content=not args.no_content)
                if as_json:
                    _print_json(res)
                else:
                    print(f"# {res['title']} ({res['code']})")
                    print(f"Project: {res['project']} | Status: {res['status']}")
                    print(f"File: {res['file_path']}")
                    if not args.no_content and res.get("content"):
                        print("\n" + res["content"])
                return 0
            if lc == "distill":
                from spec_hub.workbench.distiller import LessonDistiller

                spec = service.specs.get_by_ref(args.slug)
                if not spec:
                    raise KeyError(f"Spec '{args.slug}' not found")
                linked = service.specs.list_spec_claude_sessions(spec["id"])
                if args.claude_session_id:
                    targets = [
                        r for r in linked if r["claude_session_id"] == args.claude_session_id.strip()
                    ]
                    if not targets:
                        raise KeyError(
                            f"Claude session '{args.claude_session_id}' not linked to '{spec['slug']}'"
                        )
                else:
                    targets = linked

                distiller = LessonDistiller(service, auto_start=False)
                results = [
                    distiller.distill_session(
                        spec["id"], t["claude_session_id"], force=bool(args.force)
                    )
                    for t in targets
                ]
                if as_json:
                    _print_json({"spec_slug": spec["slug"], "results": results})
                else:
                    if not results:
                        print(f"No linked Claude sessions found for '{spec['slug']}'.")
                    for r in results:
                        extra = r.get("lesson_code") or r.get("reason") or r.get("error") or ""
                        print(f"[{r['status']:7}] {r['claude_session_id']} {extra}".strip())
                return 0

        elif cmd == "sessions":
            res = service.list_spec_sessions(args.slug)
            if as_json:
                _print_json(res)
            else:
                if not res:
                    print(f"No linked Claude sessions for '{args.slug}'.")
                for r in res:
                    dstat = r.get("distill_status") or "pending"
                    lcode = f" -> {r['lesson_code']}" if r.get("lesson_code") else ""
                    print(
                        f"[{r['mode'] or 'main':9}] {r['claude_session_id']} "
                        f"[{dstat}]{lcode} ({r['first_seen_at']})"
                    )
            return 0

        elif cmd == "phases":
            res = service.get_phases(args.slug)
            if as_json:
                _print_json(res)
            else:
                print(f"{res['slug']} ({res['done']}/{res['total']} TODOs)")
                for ph in res["phases"]:
                    print(f"  {ph['id']} ({ph['done']}/{ph['total']}) {ph['title']}")
                    for t in ph["todos"]:
                        mark = "x" if t["checked"] else " "
                        print(f"    [{mark}] {t['index']}. {t['text']}")
            return 0

        elif cmd == "todo":
            res = service.set_todo(
                args.slug,
                args.phase,
                args.index,
                checked=(args.todo_cmd == "check"),
                no_hooks=args.no_hooks,
            )
            if as_json:
                _print_json(res)
            else:
                t = res["todo"]
                mark = "x" if t["checked"] else " "
                print(f"[{mark}] {res['slug']} {t['phase_id']} #{t['index']}: {t['text']}")
            return 0

        elif cmd == "new":
            res = service.new_spec(
                args.slug,
                project_name=args.project,
                title=args.title,
                no_hooks=args.no_hooks,
            )
            if as_json:
                _print_json(res)
            else:
                print(f"Created spec '{res['slug']}' -> {res['file_path']}")
            return 0

        elif cmd == "register":
            res = service.register_spec(
                args.file,
                project_name=args.project,
                slug=args.slug,
                status=args.status,
                no_hooks=args.no_hooks,
            )
            if as_json:
                _print_json(res)
            else:
                print(f"Registered spec '{res['slug']}' [{res['status']}] -> {res['file_path']}")
            return 0

        elif cmd == "status":
            res = service.set_status(args.slug, args.new_status, no_hooks=args.no_hooks)
            if as_json:
                _print_json(res)
            else:
                print(f"Updated '{res['slug']}' status -> {res['status']}")
            return 0

        elif cmd == "move":
            res = service.move_spec(
                args.slug,
                project_name=args.project,
                no_hooks=args.no_hooks,
            )
            if as_json:
                _print_json(res)
            else:
                print(f"Moved spec '{res['slug']}' -> {res['project']} ({res['file_path']})")
            return 0

        elif cmd == "archive":
            res = service.archive_spec(args.slug, no_hooks=args.no_hooks)
            if as_json:
                _print_json(res)
            else:
                print(f"Archived '{res['slug']}' -> {res['file_path']}")
            return 0

        elif cmd == "open-dir":
            res = service.open_dir(args.slug)
            if as_json:
                _print_json(res)
            else:
                print(f"Opened directory: {res['opened']}")
            return 0

        elif cmd == "open-doc":
            res = service.open_doc(args.slug)
            if as_json:
                _print_json(res)
            else:
                print(f"Opened document: {res['opened']}")
            return 0

        elif cmd in ("agent", "claude", "codex"):
            settings = load_settings(service.store)
            profile = settings.resolve("main")
            if cmd != "agent" and profile.agent != cmd:
                profile = settings.presets.get(cmd, Profile(agent=cmd))
            profile = Profile(agent=profile.agent, model=args.model or profile.model,
                              effort=args.effort or (None if args.model else profile.effort))
            spec = service.show_spec(args.slug, include_content=False)
            prompt = render_implement_phase_prompt(spec=spec, phase_id=args.phase)
            if args.print_prompt or as_json:
                payload = {
                    "slug": spec["slug"],
                    "cwd": spec["project_root_path"],
                    "phase": args.phase,
                    "profile": profile.model_dump(),
                    "prompt": prompt,
                }
                _print_json(payload) if as_json else print(prompt)
                return 0
            return _launch_agent_cli(
                spec["project_root_path"], prompt, profile=profile, extra_env=paths.agent_env,
            )

        elif cmd == "create-session":
            proj = service.projects.require(args.project)
            prompt = render_create_spec_prompt(
                project_name=proj["name"],
                project_root=proj["root_path"],
                idea=args.query,
            )
            if args.print_prompt or as_json:
                payload = {
                    "project": proj["name"],
                    "cwd": proj["root_path"],
                    "query": args.query,
                    "prompt": prompt,
                }
                _print_json(payload) if as_json else print(prompt)
                return 0
            return _launch_agent_cli(
                proj["root_path"], prompt, profile=load_settings(service.store).resolve("main"),
                extra_env=paths.agent_env,
            )

        elif cmd == "ui":
            import webbrowser
            import uvicorn
            from spec_hub.workbench import create_app

            app = create_app(paths)
            url = f"http://127.0.0.1:{args.port}"
            if not args.no_browser:
                webbrowser.open(url)
            uvicorn.run(
                app,
                host="127.0.0.1",
                port=args.port,
                log_level="info",
                ws_ping_interval=None,
                ws_ping_timeout=None,
            )
            return 0

        elif cmd == "desktop":
            from spec_hub.workbench.desktop import launch_desktop

            return launch_desktop(paths, port=args.port)

        elif cmd == "install-shortcut":
            from spec_hub.workbench.desktop import install_desktop_shortcut

            res = install_desktop_shortcut(paths)
            if as_json:
                _print_json(res)
            else:
                print(f"Created desktop shortcut: {res['shortcut']}")
            return 0

        elif cmd == "verify":
            scanner = VerifyScanner(service.projects)
            vc = args.verify_cmd
            if vc == "list":
                project_filter = parse_csv_names(args.project)
                res = scanner.list_verifies(project_filter or None)
                if as_json:
                    _print_json(res)
                else:
                    if not res:
                        print("No verify cases found.")
                    for item in res:
                        print(
                            f"[{item['project']}] {item['name']} — {item['title']} "
                            f"({item['file_path']})"
                        )
                return 0
            if vc == "run":
                spec = service.show_spec(args.slug, include_content=False)
                v_proj_name, v_case_name = parse_verify_ref(args.verify_ref)
                verify_proj = service.projects.require(v_proj_name)
                verify_case = scanner.get_verify(v_proj_name, v_case_name)

                changed_names = parse_csv_names(args.changed_projects)
                if changed_names:
                    changed_projects = [
                        {"name": p["name"], "root_path": p["root_path"]}
                        for p in (service.projects.require(n) for n in changed_names)
                    ]
                else:
                    changed_projects = [
                        {"name": spec["project"], "root_path": spec["project_root_path"]}
                    ]

                dry_run = bool(args.print_prompt or as_json)
                output_dir = prepare_verify_output_dir(
                    verify_proj["root_path"],
                    verify_case["name"],
                    create=not dry_run,
                )
                prompt = render_verify_case_prompt(
                    spec=spec,
                    verify_case=verify_case,
                    verify_project_root=verify_proj["root_path"],
                    changed_projects=changed_projects,
                    note=args.note,
                    output_dir=output_dir,
                )
                if dry_run:
                    payload = {
                        "slug": spec["slug"],
                        "verify": verify_case,
                        "cwd": verify_proj["root_path"],
                        "output_dir": str(output_dir),
                        "report_path": str(output_dir / "report.md"),
                        "changed_projects": changed_projects,
                        "note": args.note,
                        "prompt": prompt,
                    }
                    _print_json(payload) if as_json else print(prompt)
                    return 0
                return _launch_agent_cli(
                    verify_proj["root_path"],
                    prompt,
                    profile=load_settings(service.store).resolve("verify"),
                    extra_env={**paths.agent_env, VERIFY_OUTPUT_DIR_ENV: str(output_dir)},
                )

        elif cmd == "plugin":
            reg = PluginRegistry(paths)
            pc = args.plugin_cmd
            if pc == "install":
                projects = (
                    [p.strip() for p in args.projects.split(",") if p.strip()]
                    if args.projects
                    else None
                )
                try:
                    res = reg.install(args.source, ref=args.ref, projects=projects)
                except PermissionError as exc:
                    raise RuntimeError("插件目录或注册表被占用或无写入权限") from exc
                if as_json:
                    _print_json(res)
                else:
                    p = res["plugin"]
                    print(f"Installed plugin '{p['name']}' v{p['version']} ({p['source_type']}) -> {p['path']}")
                    if res["missing_env"]:
                        print(f"  Warning: missing required_env: {', '.join(res['missing_env'])}")
                return 0
            if pc == "uninstall":
                res = reg.uninstall(args.name)
                if as_json:
                    _print_json(res)
                else:
                    print(f"Uninstalled plugin '{res['name']}' (removed_dir={res['removed_dir']})")
                return 0
            if pc == "enable":
                res = reg.set_enabled(args.name, True)
                _print_json(res) if as_json else print(f"Enabled plugin '{res['name']}'")
                return 0
            if pc == "disable":
                res = reg.set_enabled(args.name, False)
                _print_json(res) if as_json else print(f"Disabled plugin '{res['name']}'")
                return 0
            if pc == "scope":
                projects = (
                    [p.strip() for p in args.projects.split(",") if p.strip()]
                    if args.projects
                    else []
                )
                res = reg.set_scope(
                    args.name, projects=projects, all_projects=bool(args.all_projects)
                )
                if as_json:
                    _print_json(res)
                else:
                    scope_str = ", ".join(res["projects"]) if res["projects"] else "ALL"
                    print(f"Plugin '{res['name']}' scope -> {scope_str}")
                return 0
            if pc == "list":
                res = reg.list_all()
                if as_json:
                    _print_json(res)
                else:
                    if not res:
                        print("No plugins installed.")
                    for p in res:
                        state = "enabled" if p["enabled"] else "disabled"
                        scope = ",".join(p["projects"]) if p["projects"] else "*"
                        print(f"- {p['name']} v{p['version']} [{state}] scope={scope} ({p['source_type']})")
                return 0
            if pc == "test":
                spec = service.show_spec(args.slug, include_content=False)
                proj = service.projects.require(spec["project"])
                dispatcher = HookDispatcher(paths, reg)
                res = dispatcher.test_plugin(
                    name=args.name,
                    event=args.event,
                    spec=spec,
                    project=proj,
                    specs_repo=service.specs,
                )
                if as_json:
                    _print_json(res)
                else:
                    print(
                        f"Tested plugin '{res['plugin']}' on event '{res['event']}' "
                        f"({res['matched_hooks']} hooks)"
                    )
                    for r in res["results"]:
                        print(f"  [{'OK' if r['ok'] else 'FAIL'}] {r['message']}")
                return 0

        elif cmd == "pref":
            pc = args.pref_cmd
            if pc == "list":
                prefs = load_preferences(
                    paths.preferences_dir,
                    project=args.project,
                    scope=args.scope,
                )
                if as_json:
                    _print_json([p.to_dict() for p in prefs])
                else:
                    if not prefs:
                        print("No preferences found.")
                    for p in prefs:
                        scopes = ",".join(p.scopes)
                        print(f"[{p.origin}] {p.id} ({scopes}) — {p.title} ({p.source_path})")
                return 0

        elif cmd == "review":
            rc = args.review_cmd
            if rc == "record":
                from spec_hub.reviews.incremental import coding_round

                doc = service.show_spec(args.slug, include_content=False)
                result = coding_round(
                    service.store, doc, args.phase, args.round, args.series,
                    report={"issues": args.issues, "evidence": args.evidence},
                )
                if as_json:
                    _print_json(result)
                else:
                    print(f"已记录 {result['phase']} 第 {result['round']} 轮审查")
                return 0
            if rc == "prompt":
                domain = args.domain
                scope = None
                if domain != "coding" and (args.round is not None or args.series):
                    raise ValueError("--round 和 --series 仅用于 coding 审查")
                if domain == "lesson":
                    doc = service.show_lesson(args.slug, include_content=False)
                    prefs = load_preferences(
                        paths.preferences_dir,
                        project=doc["project"],
                        scope="lesson",
                    )
                    prompt = render_review_lesson_prompt(lesson=doc, preferences=prefs)
                elif domain == "spec":
                    doc = service.show_spec(args.slug, include_content=False)
                    prefs = load_preferences(
                        paths.preferences_dir,
                        project=doc["project"],
                        scope="spec",
                    )
                    prompt = render_review_spec_prompt(spec=doc, preferences=prefs)
                else:
                    doc = service.show_spec(args.slug, include_content=False)
                    prefs = load_preferences(
                        paths.preferences_dir,
                        project=doc["project"],
                        scope="coding",
                    )
                    from spec_hub.reviews.incremental import coding_round, describe_scope

                    scope = coding_round(service.store, doc, args.phase, args.round, args.series)
                    if scope:
                        args.phase = scope["phase"]
                    prompt = render_review_coding_prompt(
                        spec=doc,
                        preferences=prefs,
                        phase_id=args.phase,
                        **({"review_scope": describe_scope(doc["slug"], scope)} if scope else {}),
                    )

                if as_json:
                    _print_json(
                        {
                            "domain": domain,
                            "slug": doc["slug"],
                            "code": doc.get("code") or "",
                            "project": doc["project"],
                            "phase": args.phase,
                            **({"scope": scope} if scope else {}),
                            "preferences": [p.to_dict() for p in prefs],
                            "prompt": prompt,
                        }
                    )
                else:
                    print(prompt)
                return 0

        elif cmd == "intake":
            ic = args.intake_cmd
            repo = IntakeRepository(service.store)
            if ic == "list":
                orders = repo.list_orders(status=args.status, project=args.project)
                if as_json:
                    _print_json(orders)
                else:
                    if not orders:
                        print("No intake orders found.")
                    for o in orders:
                        spec_hint = f" -> {o['spec_slug']}" if o.get("spec_slug") else ""
                        reason_hint = f" ({o['reason']})" if o.get("reason") else ""
                        print(
                            f"#{o['id']} [{o['status']}][{o['project_name'] or '?'}] "
                            f"{o['plugin_name']}:{o['external_id']} — {o['title']}{spec_hint}{reason_hint}"
                        )
                return 0
            if ic == "pull":
                reg = PluginRegistry(paths)
                dispatcher = HookDispatcher(paths, reg)
                registered = [p["name"] for p in service.list_projects()]
                res = pull_intake_plugins(
                    repo=repo,
                    dispatcher=dispatcher,
                    registered_projects=registered,
                    plugin_name=args.plugin,
                )
                if as_json:
                    _print_json(res)
                else:
                    if not res["plugins"]:
                        print("No enabled intake_pull plugins installed.")
                    for pr in res["plugins"]:
                        tag = "OK" if pr["ok"] else "FAIL"
                        detail = (
                            f"inserted={pr['inserted']} updated={pr['updated']} "
                            f"skipped={pr['skipped']} errors={pr['errors']}"
                            if pr["ok"]
                            else pr.get("message") or "failed"
                        )
                        print(f"[{tag}] {pr['plugin']}: {detail}")
                return 0

    except HookBlockedError as exc:
        return _print_error(
            str(exc),
            as_json=as_json,
            code=2,
            extra={
                "blocked_by": exc.plugin_name,
                "event": exc.event,
                "hook_results": exc.results,
            },
        )
    except (KeyError, ValueError, FileNotFoundError, FileExistsError, RuntimeError) as exc:
        return _print_error(str(exc), as_json=as_json, code=1)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
