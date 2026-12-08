"""SQLite checkpoints for the read-only synthetic investigation.

One transaction owns a stage, including its tool reads. A crash before commit repeats
only the current stage; completed stages are never recomputed. This is safe because
all tool calls in this reference workflow are read-only.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .tools import ToolUnavailable


class Stage(StrEnum):
    EVIDENCE = "evidence"
    ANALYSIS = "analysis"
    RUNBOOK = "runbook"
    DECISION = "decision"
    COMPLETED = "completed"
    ESCALATED = "escalated"


NEXT_STAGE = {
    Stage.EVIDENCE: Stage.ANALYSIS,
    Stage.ANALYSIS: Stage.RUNBOOK,
    Stage.RUNBOOK: Stage.DECISION,
    Stage.DECISION: Stage.COMPLETED,
}


@dataclass(frozen=True)
class RunState:
    incident_id: str
    service: str
    stage: Stage
    data: dict[str, Any]
    trace: list[dict[str, Any]]
    attempts: int
    reason: str | None
    deadline_at: float | None = None


class CheckpointStore:
    def __init__(
        self,
        path: Path | str = ":memory:",
        *,
        run_timeout: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not math.isfinite(run_timeout) or run_timeout <= 0:
            raise ValueError("run_timeout must be finite positive seconds")
        self.run_timeout = run_timeout
        self.clock = clock or time.time
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=10)
        # Serialize additive migration too. Stop old workers before upgrading:
        # they do not enforce deadlines and use positional INSERT statements.
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS runs (
                    incident_id TEXT PRIMARY KEY, service TEXT NOT NULL,
                    stage TEXT NOT NULL, data TEXT NOT NULL, trace TEXT NOT NULL,
                    attempts INTEGER NOT NULL, reason TEXT, deadline_at REAL
                )"""
            )
            columns = {row[1] for row in self.connection.execute("PRAGMA table_info(runs)")}
            if "deadline_at" not in columns:
                self.connection.execute("ALTER TABLE runs ADD COLUMN deadline_at REAL")

    def get(self, incident_id: str) -> RunState | None:
        row = self.connection.execute(
            "SELECT incident_id, service, stage, data, trace, attempts, reason, deadline_at "
            "FROM runs WHERE incident_id = ?",
            (incident_id,),
        ).fetchone()
        if row is None:
            return None
        return RunState(
            row[0],
            row[1],
            Stage(row[2]),
            json.loads(row[3]),
            json.loads(row[4]),
            row[5],
            row[6],
            row[7],
        )

    def advance(
        self,
        incident_id: str,
        service: str,
        step: Callable[[RunState], tuple[str, dict[str, Any], dict[str, Any]]],
        max_attempts: int,
    ) -> RunState:
        # Commit identity/deadline BEFORE invoking any tools, including the first
        # evidence read. A kill or unexpected exception in that read must not roll
        # back the deadline and grant a fresh budget on restart.
        self._ensure_run(incident_id, service)
        # Read the clock only after owning the write lock. A lock wait must not
        # let an expired run start a stage using an earlier timestamp.
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            state = self.get(incident_id)
            assert state is not None
            if state.service != service:
                raise ValueError("incident already has a different service")
            # Terminal results are historical, not a new investigation or approval.
            if state.stage in (Stage.COMPLETED, Stage.ESCALATED):
                return state
            reason = self._deadline_reason(state)
            if reason:
                return self._stop_for_deadline(state, reason, state.attempts)
            try:
                next_stage, update, event = step(state)
            except ToolUnavailable as error:
                attempts = state.attempts + 1
                reason = self._deadline_reason(state)
                if reason:
                    return self._stop_for_deadline(state, reason, attempts)
                stage = state.stage if error.retryable and attempts < max_attempts else "escalated"
                trace = [
                    *state.trace,
                    {
                        "step": state.stage,
                        "status": "retry" if stage != "escalated" else "escalated",
                        "reason": str(error),
                    },
                ]
                self._save(incident_id, stage, state.data, trace, attempts, str(error))
            else:
                if Stage(next_stage) != NEXT_STAGE[state.stage]:
                    raise ValueError(f"invalid transition: {state.stage} -> {next_stage}")
                reason = self._deadline_reason(state)
                if reason:
                    return self._stop_for_deadline(state, reason, state.attempts + 1)
                data = {**state.data, **update}
                trace = [*state.trace, event]
                self._save(incident_id, next_stage, data, trace, 0, None)
            result = self.get(incident_id)
            assert result is not None
            return result

    def _ensure_run(self, incident_id: str, service: str) -> None:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            if self.get(incident_id) is not None:
                return
            now = self._now()
            deadline = now + self.run_timeout
            if not math.isfinite(deadline) or deadline <= now:
                raise ValueError("run_timeout cannot form a finite future deadline")
            self.connection.execute(
                "INSERT INTO runs "
                "(incident_id, service, stage, data, trace, attempts, reason, deadline_at) "
                "VALUES (?, ?, 'evidence', '{}', '[]', 0, NULL, ?)",
                (incident_id, service, deadline),
            )

    def _now(self) -> float:
        now = self.clock()
        if not math.isfinite(now):
            raise ValueError("clock must return a finite epoch timestamp")
        return now

    def _deadline_reason(self, state: RunState) -> str | None:
        # Legacy active rows have no trustworthy start time. Never grant them a
        # new budget on resume. Terminal legacy rows remain readable/idempotent.
        if state.deadline_at is None:
            return "missing persisted run deadline; human review required"
        if not math.isfinite(state.deadline_at):
            return "invalid persisted run deadline; human review required"
        if self._now() >= state.deadline_at:
            return "run deadline exceeded"
        return None

    def _stop_for_deadline(self, state: RunState, reason: str, attempts: int) -> RunState:
        event = {"step": state.stage, "status": "escalated", "reason": reason}
        self._save(
            state.incident_id,
            Stage.ESCALATED,
            state.data,
            [*state.trace, event],
            attempts,
            reason,
        )
        result = self.get(state.incident_id)
        assert result is not None
        return result

    def _save(
        self,
        incident_id: str,
        stage: str,
        data: dict[str, Any],
        trace: list[dict[str, Any]],
        attempts: int,
        reason: str | None,
    ) -> None:
        self.connection.execute(
            "UPDATE runs SET stage = ?, data = ?, trace = ?, attempts = ?, reason = ? "
            "WHERE incident_id = ?",
            (stage, json.dumps(data), json.dumps(trace), attempts, reason, incident_id),
        )
