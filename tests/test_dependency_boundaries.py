"""Keep domain packages independent of assembly, UI and execution adapters."""

import ast
import importlib
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1] / "spec_hub"
ENTRY_POINTS = {"api", "cli", "app", "runtime.desktop"}
WORKFLOW = {"core.workflow", "core.workflow_store", "core.workflow_prompts", "core.task_protocol"}
UI = {"spec_hub_web", "fastapi", "uvicorn", "webview"}


def annotations(node):
    if isinstance(node, ast.arg):
        yield node.annotation
    elif isinstance(node, ast.AnnAssign):
        yield node.annotation
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        yield node.returns


def references(tree, package):
    # Walk nested functions and TYPE_CHECKING branches as well as package exports.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{module}.{alias.name}"
        elif isinstance(node, ast.Call) and node.args:
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            arg = node.args[0]
            if name in {"import_module", "__import__"} and isinstance(arg, ast.Constant):
                if isinstance(arg.value, str):
                    yield node.lineno, resolve_name(arg.value, package)
        for annotation in annotations(node):
            if annotation is None:
                continue
            for part in ast.walk(annotation):
                if isinstance(part, ast.Attribute):
                    yield part.lineno, ast.unparse(part)
                elif isinstance(part, ast.Constant) and isinstance(part.value, str):
                    try:
                        expr = ast.parse(part.value, mode="eval")
                    except SyntaxError:
                        continue
                    for ref in ast.walk(expr):
                        if isinstance(ref, ast.Attribute):
                            yield part.lineno, ast.unparse(ref)


def forbidden(domain, name):
    if name == "spec_hub":  # Python imports the parent package first.
        return False
    root, _, target = name.partition(".")
    if root in UI:
        return True
    if root == "spec_hub":
        if any(target == entry or target.startswith(entry + ".") for entry in ENTRY_POINTS):
            return True
        if domain == "runtime.terminal":
            return target not in {"runtime", "runtime.terminal"} and not target.startswith("runtime.terminal.")
        if domain.split(".")[0] == "runtime" and target.split(".")[0] == "core":
            return True
    if domain in WORKFLOW:
        if root == "spec_hub":
            allowed = WORKFLOW | {"database", "config"}
            return target != "core" and not any(target == m or target.startswith(m + ".") for m in allowed)
        return root in {"winpty", "subprocess", "pty", "codex", "claude"}
    return False


def modules():
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT)
        parts = relative.with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        domain = ".".join(parts)
        if domain in ENTRY_POINTS or parts[:1] in {("api",), ("cli",)}:
            continue
        yield relative, domain


class DependencyBoundaries(unittest.TestCase):
    def test_domain_imports_and_type_references(self):
        violations = []
        for relative, domain in modules():
            path = ROOT / relative
            package = ".".join(("spec_hub", *relative.parent.parts))
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
            for line, name in references(tree, package):
                if forbidden(domain, name):
                    violations.append(f"{relative}:{line} -> {name}")
        self.assertEqual(violations, [])

    def test_isolated_runtime_imports(self):
        for _, domain in modules():
            with self.subTest(domain=domain), patch.dict(sys.modules):
                for name in list(sys.modules):
                    if name == "spec_hub" or name.startswith("spec_hub."):
                        del sys.modules[name]
                before = set(sys.modules)
                module = importlib.import_module("spec_hub." + domain if domain else "spec_hub")
                for symbol in getattr(module, "__all__", ()):
                    self.assertTrue(hasattr(module, symbol), symbol)
                loaded = set(sys.modules) - before
                self.assertEqual(sorted(n for n in loaded if forbidden(domain, n)), [])
