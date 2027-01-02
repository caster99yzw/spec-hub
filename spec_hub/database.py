"""SQLite schema, migrations and connections."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from spec_hub.config import HubPaths, resolve_paths

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    root_path TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'spec' CHECK(kind IN ('spec', 'lesson')),
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK(status IN ('draft', 'saved', 'in_progress', 'done', 'archived')),
    storage_mode TEXT NOT NULL CHECK(storage_mode IN ('central', 'linked')),
    file_path TEXT NOT NULL,
    phases_json TEXT NOT NULL DEFAULT '[]',
    facets_json TEXT NOT NULL DEFAULT '{}',
    ext_data_json TEXT NOT NULL DEFAULT '{}',
    claude_session_id TEXT,
    source_spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
    source_session_id TEXT,
    doc_date TEXT NOT NULL DEFAULT '',
    file_mtime_ns INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_specs_project_id ON specs(project_id);
CREATE INDEX IF NOT EXISTS idx_specs_status ON specs(status);
CREATE INDEX IF NOT EXISTS idx_specs_file_path ON specs(file_path);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK(mode IN ('create', 'implement', 'verify', 'chat')),
    label TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL,
    output_dir TEXT,
    status TEXT NOT NULL CHECK(status IN ('running', 'waiting', 'idle', 'exited')),
    claude_session_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    closed_by_user INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_spec_id ON sessions(spec_id);

CREATE TABLE IF NOT EXISTS archive_jobs (
    spec_id INTEGER PRIMARY KEY REFERENCES specs(id) ON DELETE CASCADE,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS archive_active_project ON archive_jobs(project_id)
    WHERE state IN ('reviewing', 'publishing');

CREATE TABLE IF NOT EXISTS agent_settings (
    id INTEGER PRIMARY KEY CHECK(id=1),
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_bindings (
    session_id TEXT PRIMARY KEY,
    slug TEXT,
    cwd TEXT NOT NULL,
    role TEXT NOT NULL,
    profile TEXT NOT NULL,
    thread_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_bindings ON agent_bindings(slug, cwd, role);

CREATE TABLE IF NOT EXISTS spec_claude_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id INTEGER NOT NULL REFERENCES specs(id) ON DELETE CASCADE,
    claude_session_id TEXT NOT NULL,
    transcript_path TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    distill_status TEXT,
    distill_error TEXT,
    lesson_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
    UNIQUE(spec_id, claude_session_id)
);

CREATE INDEX IF NOT EXISTS idx_spec_claude_sessions_spec_id ON spec_claude_sessions(spec_id);

CREATE TABLE IF NOT EXISTS preference_suggestions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    source TEXT NOT NULL,
    topic TEXT NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('spec','coding','lesson')),
    evidence TEXT NOT NULL,
    previous TEXT NOT NULL,
    rule TEXT NOT NULL,
    exception TEXT NOT NULL,
    conflict TEXT NOT NULL,
    local INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'pending',
    history TEXT NOT NULL DEFAULT '[]',
    UNIQUE(project_id, topic, scope, evidence)
);
CREATE INDEX IF NOT EXISTS idx_suggestion_state ON preference_suggestions(state, scope);

CREATE TABLE IF NOT EXISTS coding_review_rounds (
    slug TEXT NOT NULL,
    phase TEXT NOT NULL,
    cycle TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    baseline TEXT NOT NULL,
    report TEXT,
    PRIMARY KEY (slug, phase, cycle, round_no)
);

CREATE TABLE IF NOT EXISTS workflow_states (
    slug TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'spec',
    lifecycle TEXT NOT NULL DEFAULT 'draft',
    active_unit TEXT,
    state_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(slug, seq)
);

CREATE INDEX IF NOT EXISTS idx_workflow_events_slug ON workflow_events(slug, seq);

CREATE TABLE IF NOT EXISTS intake_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_name TEXT NOT NULL,
    external_id TEXT NOT NULL,
    project_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('queued', 'claimed', 'done', 'dismissed', 'error')),
    spec_slug TEXT,
    ext_links_json TEXT NOT NULL DEFAULT '[]',
    ext_data_json TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(plugin_name, external_id)
);

CREATE INDEX IF NOT EXISTS idx_intake_orders_status ON intake_orders(status, priority DESC, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_intake_orders_project ON intake_orders(project_name, status);
CREATE INDEX IF NOT EXISTS idx_intake_orders_spec_slug ON intake_orders(spec_slug);

CREATE TABLE IF NOT EXISTS intake_cursors (
    plugin_name TEXT PRIMARY KEY,
    cursor TEXT NOT NULL DEFAULT '',
    last_pulled_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS intake_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    poll_interval_seconds INTEGER NOT NULL DEFAULT 60,
    max_concurrent INTEGER NOT NULL DEFAULT 2,
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS specs_fts USING fts5(
    spec_id UNINDEXED,
    slug,
    title,
    project_name,
    content,
    tokenize='trigram'
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class SQLiteStore:
    def __init__(self, paths: HubPaths | None = None) -> None:
        self.paths = paths or resolve_paths()
        self.db_path = self.paths.db_path
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        spec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(specs)").fetchall()}
        if "code" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN code TEXT NOT NULL DEFAULT ''")
        if "kind" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN kind TEXT NOT NULL DEFAULT 'spec'")
        if "facets_json" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN facets_json TEXT NOT NULL DEFAULT '{}'")
        if "claude_session_id" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN claude_session_id TEXT")
        if "source_spec_id" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN source_spec_id INTEGER")
        if "source_session_id" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN source_session_id TEXT")
        if "doc_date" not in spec_cols:
            conn.execute("ALTER TABLE specs ADD COLUMN doc_date TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_specs_kind ON specs(kind)")

        sess_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if "claude_session_id" not in sess_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN claude_session_id TEXT")
        if "label" not in sess_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        if "output_dir" not in sess_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN output_dir TEXT")
        if "closed_by_user" not in sess_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN closed_by_user INTEGER NOT NULL DEFAULT 0")
            # Legacy exited verify rows predate `closed_by_user` tracking — do not resurrect historical tabs on upgrade.
            conn.execute(
                "UPDATE sessions SET closed_by_user = 1 WHERE mode = 'verify' AND status = 'exited'"
            )

        # Upgrade old CHECK constraint on sessions.mode to include 'verify' and 'chat'
        sess_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone()
        if sess_row and sess_row["sql"] and (
            "'verify'" not in sess_row["sql"] or "'chat'" not in sess_row["sql"]
        ):
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE sessions_new (
                    id TEXT PRIMARY KEY,
                    spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL CHECK(mode IN ('create', 'implement', 'verify', 'chat')),
                    label TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL,
                    output_dir TEXT,
                    status TEXT NOT NULL CHECK(status IN ('running', 'waiting', 'idle', 'exited')),
                    claude_session_id TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    closed_by_user INTEGER NOT NULL DEFAULT 0
                );
                INSERT INTO sessions_new(
                    id, spec_id, project_id, mode, label, cwd, output_dir, status,
                    claude_session_id, started_at, ended_at, closed_by_user
                )
                SELECT
                    id, spec_id, project_id, mode, label, cwd, output_dir, status,
                    claude_session_id, started_at, ended_at, closed_by_user
                FROM sessions;
                DROP TABLE sessions;
                ALTER TABLE sessions_new RENAME TO sessions;
                CREATE INDEX IF NOT EXISTS idx_sessions_spec_id ON sessions(spec_id);
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")

        # Upgrade old CHECK constraint on specs.status to include 'saved'
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='specs'"
        ).fetchone()
        if row and row["sql"] and "'saved'" not in row["sql"]:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.executescript(
                """
                CREATE TABLE specs_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'spec' CHECK(kind IN ('spec', 'lesson')),
                    slug TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    status TEXT NOT NULL CHECK(status IN ('draft', 'saved', 'in_progress', 'done', 'archived')),
                    storage_mode TEXT NOT NULL CHECK(storage_mode IN ('central', 'linked')),
                    file_path TEXT NOT NULL,
                    phases_json TEXT NOT NULL DEFAULT '[]',
                    facets_json TEXT NOT NULL DEFAULT '{}',
                    ext_data_json TEXT NOT NULL DEFAULT '{}',
                    claude_session_id TEXT,
                    source_spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
                    source_session_id TEXT,
                    doc_date TEXT NOT NULL DEFAULT '',
                    file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT
                );
                INSERT INTO specs_new(
                    id, code, kind, slug, title, project_id, status, storage_mode, file_path,
                    phases_json, facets_json, ext_data_json, claude_session_id,
                    source_spec_id, source_session_id, doc_date,
                    file_mtime_ns, created_at, updated_at, archived_at
                )
                SELECT
                    id, code, kind, slug, title, project_id, status, storage_mode, file_path,
                    phases_json, facets_json, ext_data_json, claude_session_id,
                    source_spec_id, source_session_id, doc_date,
                    file_mtime_ns, created_at, updated_at, archived_at
                FROM specs;
                DROP TABLE specs;
                ALTER TABLE specs_new RENAME TO specs;
                CREATE INDEX IF NOT EXISTS idx_specs_project_id ON specs(project_id);
                CREATE INDEX IF NOT EXISTS idx_specs_status ON specs(status);
                CREATE INDEX IF NOT EXISTS idx_specs_file_path ON specs(file_path);
                CREATE INDEX IF NOT EXISTS idx_specs_kind ON specs(kind);
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")

        # Backfill missing SPEC-NNN codes deterministically by id order
        missing = conn.execute(
            "SELECT id FROM specs WHERE code IS NULL OR code = '' ORDER BY id ASC"
        ).fetchall()
        if missing:
            existing_codes = {
                r["code"]
                for r in conn.execute("SELECT code FROM specs WHERE code != ''").fetchall()
            }
            next_num = 1
            for r in missing:
                while f"SPEC-{next_num:03d}" in existing_codes:
                    next_num += 1
                code = f"SPEC-{next_num:03d}"
                existing_codes.add(code)
                conn.execute("UPDATE specs SET code = ? WHERE id = ?", (code, r["id"]))
                next_num += 1
