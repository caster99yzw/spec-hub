"""Projects domain: register workspaces and import existing .claude/spec/ files."""

from spec_hub.projects.importer import import_existing_specs
from spec_hub.projects.registry import ProjectRegistry

__all__ = ["ProjectRegistry", "import_existing_specs"]
