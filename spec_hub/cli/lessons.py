import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService


def register(sub) -> None:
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
    p_les.set_defaults(handler=run_lesson)


def run_lesson(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    lc = args.lesson_cmd
    if lc == "list":
        res = service.lessons.list_all(project=args.project, status=args.status)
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
        res = service.lessons.show(args.ref, include_content=not args.no_content)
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
        from spec_hub.core.distill import LessonDistiller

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
