import argparse

from spec_hub.cli.output import _print_json
from spec_hub.core.spec import SpecService


def register_open(sub) -> None:
    p_odir = sub.add_parser("open-dir", help="Open project directory in file explorer")
    p_odir.add_argument("slug")
    p_odir.add_argument("--json", action="store_true", dest="as_json")

    p_odoc = sub.add_parser("open-doc", help="Open spec file in default editor")
    p_odoc.add_argument("slug")
    p_odoc.add_argument("--json", action="store_true", dest="as_json")
    p_odir.set_defaults(handler=run_open_dir)
    p_odoc.set_defaults(handler=run_open_doc)


def run_open_dir(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    res = service.open_dir(args.slug)
    if as_json:
        _print_json(res)
    else:
        print(f"Opened directory: {res['opened']}")
    return 0


def run_open_doc(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    res = service.open_doc(args.slug)
    if as_json:
        _print_json(res)
    else:
        print(f"Opened document: {res['opened']}")
    return 0


def register_ui(sub) -> None:
    p_ui = sub.add_parser("ui", help="Start the local 127.0.0.1 Spec Hub Web workbench")
    p_ui.add_argument("--port", type=int, default=8770)
    p_ui.add_argument("--no-browser", action="store_true")

    p_desk = sub.add_parser("desktop", help="Launch Spec Hub as a native desktop window (pywebview)")
    p_desk.add_argument("--port", type=int, default=8770)

    p_sc = sub.add_parser("install-shortcut", help="Create a Spec Hub desktop shortcut icon (Windows)")
    p_sc.add_argument("--json", action="store_true", dest="as_json")
    p_ui.set_defaults(handler=run_ui)
    p_desk.set_defaults(handler=run_desktop)
    p_sc.set_defaults(handler=run_install_shortcut)


def run_ui(args: argparse.Namespace, service: SpecService) -> int:
    import webbrowser
    import uvicorn
    from spec_hub.app import create_app

    app = create_app(service.paths)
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


def run_desktop(args: argparse.Namespace, service: SpecService) -> int:
    from spec_hub.runtime.desktop import launch_desktop

    return launch_desktop(service.paths, port=args.port)


def run_install_shortcut(args: argparse.Namespace, service: SpecService) -> int:
    as_json = args.as_json
    from spec_hub.runtime.desktop import install_desktop_shortcut

    res = install_desktop_shortcut(service.paths)
    if as_json:
        _print_json(res)
    else:
        print(f"Created desktop shortcut: {res['shortcut']}")
    return 0
