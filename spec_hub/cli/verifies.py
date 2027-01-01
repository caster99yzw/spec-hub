import argparse

from spec_hub.cli.agents import _launch_agent_cli
from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService
from spec_hub.core.verify import parse_verify_ref, plan_verifications, run_direct
from spec_hub.core.verify_scan import VerifyScanner, parse_csv_names


def register(sub) -> None:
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

    p_ver_run = p_ver_sub.add_parser("run", help="Run a case with the configured Verify agent or preview the plan")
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
    p_ver_run.add_argument("--print-prompt", action="store_true", help="Preview the prompt without launching the agent")
    p_ver_run.add_argument("--json", action="store_true", dest="as_json", help="Preview the plan as JSON without launching the agent")
    p_ver.set_defaults(handler=run_verify)


def run_verify(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    vc = args.verify_cmd
    if vc == "list":
        project_filter = parse_csv_names(args.project)
        res = VerifyScanner(service.projects).list_verifies(project_filter or None)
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
        plan, = plan_verifications(
            service.projects, spec, [parse_verify_ref(args.verify_ref)], args.changed_projects, args.note,
        )
        if args.print_prompt or as_json:
            preview = plan.preview()
            _print_json(preview) if as_json else print(preview["prompt"])
            return 0
        return run_direct(service, plan, _launch_agent_cli)
