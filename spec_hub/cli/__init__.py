"""Global CLI entrypoint (`spechub`) — thin command router over business domains."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.cli import agents, desktop, intake, lessons, plugins, projects, reviews, specs, verifies
from spec_hub.cli.output import _print_error, _print_json
from spec_hub.config import resolve_paths
from spec_hub.core.hooks import HookBlockedError
from spec_hub.core.spec import SpecService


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

    projects.register(sub)
    specs.register_queries(sub)
    lessons.register(sub)
    agents.register_sessions(sub)
    specs.register_lifecycle(sub)
    desktop.register_open(sub)
    agents.register_launch(sub)
    desktop.register_ui(sub)
    verifies.register(sub)
    plugins.register(sub)
    reviews.register(sub)
    intake.register(sub)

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
        return args.handler(args, service)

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
