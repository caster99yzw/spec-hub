import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService


def register_queries(sub) -> None:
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
    p_search.set_defaults(handler=run_search)
    p_list.set_defaults(handler=run_list)
    p_show.set_defaults(handler=run_show)
    p_cat.set_defaults(handler=run_catalog)


def run_search(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_list(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_show(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_catalog(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def register_lifecycle(sub) -> None:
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
    p_phases.set_defaults(handler=run_phases)
    p_todo.set_defaults(handler=run_todo)
    p_new.set_defaults(handler=run_new)
    p_reg.set_defaults(handler=run_register)
    p_status.set_defaults(handler=run_status)
    p_move.set_defaults(handler=run_move)
    p_archive.set_defaults(handler=run_archive)


def run_phases(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_todo(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_new(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_register(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_status(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    res = service.set_status(args.slug, args.new_status, no_hooks=args.no_hooks)
    if as_json:
        _print_json(res)
    else:
        print(f"Updated '{res['slug']}' status -> {res['status']}")
    return 0


def run_move(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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


def run_archive(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    res = service.archive_spec(args.slug, no_hooks=args.no_hooks)
    if as_json:
        _print_json(res)
    else:
        print(f"Archived '{res['slug']}' -> {res['file_path']}")
    return 0
