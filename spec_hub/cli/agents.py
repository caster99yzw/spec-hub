import argparse
import os
import shutil
import subprocess

from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService
from spec_hub.core.spec_prompts import render_create_spec_prompt
from spec_hub.core.workflow_prompts import render_implement_phase_prompt
from spec_hub.runtime.codex import executable as codex_executable
from spec_hub.runtime.settings import Profile, load_settings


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


def register_sessions(sub) -> None:
    p_sess = sub.add_parser(
        "sessions",
        help="List all Claude sessions linked to a spec (append-only, survives /clear)",
    )
    p_sess.add_argument("slug", help="Spec slug or code")
    p_sess.add_argument("--json", action="store_true", dest="as_json")
    p_sess.set_defaults(handler=run_sessions)


def run_sessions(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def register_launch(sub) -> None:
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
    p_claude.set_defaults(handler=run_agent)
    p_cs.set_defaults(handler=run_create_session)


def run_agent(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    settings = load_settings(service.store)
    profile = settings.resolve("main")
    if args.command != "agent" and profile.agent != args.command:
        profile = settings.presets.get(args.command, Profile(agent=args.command))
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
        spec["project_root_path"], prompt, profile=profile, extra_env=service.paths.agent_env,
    )


def run_create_session(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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
        extra_env=service.paths.agent_env,
    )
