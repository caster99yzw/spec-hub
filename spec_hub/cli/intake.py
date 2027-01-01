import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.hooks import HookDispatcher
from spec_hub.core.intake import IntakeRepository, VALID_ORDER_STATUSES, pull_intake_plugins
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService


def register(sub) -> None:
    p_intake = sub.add_parser("intake", help="Inspect and pull from local intake source plugins")
    p_intake_sub = p_intake.add_subparsers(dest="intake_cmd", required=True)

    p_in_list = p_intake_sub.add_parser("list", help="List orders in the intake pool")
    p_in_list.add_argument("--status", choices=list(VALID_ORDER_STATUSES), default=None)
    p_in_list.add_argument("--project", default=None)
    p_in_list.add_argument("--json", action="store_true", dest="as_json")

    p_in_pull = p_intake_sub.add_parser("pull", help="Pull new orders from enabled intake_pull plugins")
    p_in_pull.add_argument("--plugin", default=None, help="Only pull from the named plugin")
    p_in_pull.add_argument("--json", action="store_true", dest="as_json")
    p_intake.set_defaults(handler=run_intake)


def run_intake(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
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
        reg = PluginRegistry(service.paths)
        dispatcher = HookDispatcher(service.paths, reg)
        registered = [p["name"] for p in service.projects.list_all()]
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
