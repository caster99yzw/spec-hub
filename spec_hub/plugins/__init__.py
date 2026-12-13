"""Plugins domain: declarative lifecycle plugin manifest, registry, and hook dispatcher."""

from spec_hub.plugins.dispatcher import HookBlockedError, HookDispatcher
from spec_hub.plugins.manifest import VALID_EVENTS, VALID_ON_ERROR, expand_command, load_manifest
from spec_hub.plugins.registry import PluginRegistry

__all__ = [
    "HookBlockedError",
    "HookDispatcher",
    "PluginRegistry",
    "VALID_EVENTS",
    "VALID_ON_ERROR",
    "expand_command",
    "load_manifest",
]
