import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.hooks import HookDispatcher
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService


def register(sub) -> None:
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
    p_plg.set_defaults(handler=run_plugin)


def run_plugin(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    reg = PluginRegistry(service.paths)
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
        dispatcher = HookDispatcher(service.paths, reg)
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
