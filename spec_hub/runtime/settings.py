from __future__ import annotations

import shutil
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ROLES = ("main", "lesson", "verify", "archive", "chat", "reviewer", "enhance")
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh"),
}


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    agent: Literal["claude", "codex"]
    model: str | None = Field(default=None, max_length=160, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_./:@+-]*$")
    effort: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")

    @model_validator(mode="after")
    def check_effort(self):
        if self.agent == "claude" and self.effort is not None and self.effort not in EFFORTS[self.agent]:
            raise ValueError(f"{self.agent} does not support effort {self.effort}")
        return self

    def cli_args(self):
        args = ["--model", self.model] if self.model else []
        if self.effort:
            if self.agent == "claude":
                args.extend(["--effort", self.effort])
            else:
                args.extend(["-c", f'model_reasoning_effort="{self.effort}"'])
        return args


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default: Profile
    overrides: dict[str, dict[str, str | None]] = Field(default_factory=dict)
    presets: dict[str, Profile] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_roles(self):
        for name, profile in self.presets.items():
            if name != profile.agent:
                raise ValueError("Invalid agent preset")
        for role in self.overrides:
            if role not in ROLES:
                raise ValueError(f"Unknown session role: {role}")
            self.resolve(role)
        return self

    def resolve(self, role: str) -> Profile:
        override = self.overrides.get(role, {})
        agent = override.get("agent", self.default.agent)
        base = self.default if agent == self.default.agent else self.presets.get(agent)
        values = base.model_dump() if base else {"agent": agent}
        return Profile.model_validate({**values, **override})


def load_settings(store) -> Settings:
    with store.connect() as conn:
        row = conn.execute("SELECT settings FROM agent_settings WHERE id=1").fetchone()
        if row:
            return Settings.model_validate_json(row[0])
        legacy = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM sessions WHERE claude_session_id IS NOT NULL) "
            "OR EXISTS(SELECT 1 FROM specs WHERE claude_session_id IS NOT NULL)"
        ).fetchone()[0]
    agent = "claude" if legacy or shutil.which("claude") or not shutil.which("codex") else "codex"
    return Settings(default=Profile(agent=agent))


def save_settings(store, settings: Settings):
    with store.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO agent_settings VALUES(1, ?)", (settings.model_dump_json(),))
