"""Single-source-of-truth Workflow automation package.

Contains:
- `reducer`: pure state machine (`WorkflowState`, `WorkflowEvent`, `WorkflowEffect`, `reduce_workflow`, L2 gate).
- `store`: SQLite event log & flat current snapshot (`WorkflowStore`).
- `transcript`: `.jsonl` transcript locator & tail/interrupt/mutation/verdict parser.
- `prompts`: unified single-line kickstart prompt builders across all 3 domains.
- `engine`: `WorkflowEngine` bridging session hooks & UI actions to `WorkflowStore`.
"""

from spec_hub.workflow.engine import WorkflowEngine
from spec_hub.workflow.prompts import (
    DEFAULT_MAX_ROUNDS,
    LESSON_WF_ID,
    SPEC_WF_ID,
    build_lesson_distill_kickstart_line,
    build_phase_dispatch_line,
    build_review_kickstart_line,
    build_spec_draft_kickstart_line,
)
from spec_hub.workflow.reducer import (
    REARMABLE_TERMINAL_TASKS,
    TERMINAL_TASKS,
    WorkflowEffect,
    WorkflowEvent,
    WorkflowState,
    initial_workflow_state,
    reduce_workflow,
    replay_workflow,
    validate_next_command,
)
from spec_hub.workflow.store import WorkflowStore
from spec_hub.workflow.transcript import (
    NEXT_CMD_PREFIX,
    TASK_ESCALATED_MARKER,
    TASK_PASSED_MARKER,
    TASK_REVIEW_MARKER,
    USER_INTERRUPT_MARKER,
    TranscriptTail,
    inspect_transcript_tail,
    locate_claude_transcript,
    parse_terminal_task_outcome,
    parse_terminal_task_verdict,
)

__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "LESSON_WF_ID",
    "NEXT_CMD_PREFIX",
    "REARMABLE_TERMINAL_TASKS",
    "SPEC_WF_ID",
    "TASK_ESCALATED_MARKER",
    "TASK_PASSED_MARKER",
    "TASK_REVIEW_MARKER",
    "TERMINAL_TASKS",
    "USER_INTERRUPT_MARKER",
    "TranscriptTail",
    "WorkflowEffect",
    "WorkflowEngine",
    "WorkflowEvent",
    "WorkflowState",
    "WorkflowStore",
    "build_lesson_distill_kickstart_line",
    "build_phase_dispatch_line",
    "build_review_kickstart_line",
    "build_spec_draft_kickstart_line",
    "initial_workflow_state",
    "inspect_transcript_tail",
    "locate_claude_transcript",
    "parse_terminal_task_outcome",
    "parse_terminal_task_verdict",
    "reduce_workflow",
    "replay_workflow",
    "validate_next_command",
]
