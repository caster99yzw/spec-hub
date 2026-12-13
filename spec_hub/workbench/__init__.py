"""Workbench domain: embedded multi-Claude sessions, prompt builders, and 127.0.0.1 Web UI."""

from spec_hub.workbench.app import create_app
from spec_hub.workbench.prompts import render_create_spec_prompt, render_implement_phase_prompt
from spec_hub.workbench.sessions import ClaudeSession, SessionManager

__all__ = [
    "ClaudeSession",
    "SessionManager",
    "create_app",
    "render_create_spec_prompt",
    "render_implement_phase_prompt",
]
