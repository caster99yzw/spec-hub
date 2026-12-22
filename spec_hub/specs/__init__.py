"""Specs domain: Spec Markdown documents, repository/search, and lifecycle service."""

from spec_hub.specs.document import (
    PhaseInfo,
    TodoItem,
    default_lesson_template,
    default_spec_template,
    extract_semantic_facets,
    normalize_archived_spec_header,
    parse_spec_file,
    parse_spec_text,
    update_status_in_file,
    update_todo_in_file,
)
from spec_hub.specs.repository import (
    VALID_KINDS,
    VALID_STATUSES,
    SpecRepository,
    normalize_slug,
)
from spec_hub.specs.service import SpecService

__all__ = [
    "PhaseInfo",
    "TodoItem",
    "VALID_KINDS",
    "VALID_STATUSES",
    "SpecRepository",
    "SpecService",
    "default_lesson_template",
    "default_spec_template",
    "extract_semantic_facets",
    "normalize_archived_spec_header",
    "normalize_slug",
    "parse_spec_file",
    "parse_spec_text",
    "update_status_in_file",
    "update_todo_in_file",
]
