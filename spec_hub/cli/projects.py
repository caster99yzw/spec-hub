import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService


def register(sub) -> None:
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
    p_proj.set_defaults(handler=run_project)


def run_project(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    pc = args.project_cmd
    if pc == "add":
        res = service.projects.register(args.name, args.root_path)
        if as_json:
            _print_json(res)
        else:
            print(f"Registered project '{res['name']}' -> {res['root_path']}")
        return 0
    if pc == "list":
        res = service.projects.list_all()
        if as_json:
            _print_json(res)
        else:
            if not res:
                print("No projects registered.")
            for p in res:
                print(f"- {p['name']} ({p['spec_count']} specs) -> {p['root_path']}")
        return 0
    if pc == "remove":
        res = service.projects.remove(args.name)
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
