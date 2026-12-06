"""A run deadline survives retries, process restarts and SQLite lock waits."""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

import pytest

from incident_agent.orchestrator import IncidentOrchestrator, WorkflowStopped
from incident_agent.state import CheckpointStore
from incident_agent.tools import ScopedTools, ToolUnavailable


@dataclass
class Clock:
    now: float = 100.0

    def __call__(self):
        return self.now


def make_agent(tmp_path, clock, tools=None, budget=10.0):
    return IncidentOrchestrator(
        tools,
        state_path=tmp_path / "runs.sqlite",
        run_timeout=budget,
        clock=clock,
    )


@pytest.mark.parametrize("steps", [1, 2, 3])
def test_exact_deadline_stops_every_pending_stage_without_more_reads(tmp_path, steps):
    clock = Clock()
    agent = make_agent(tmp_path, clock)
    for _ in range(steps):
        agent.advance("inc-042", "checkout-api")
    before = agent.get_state("inc-042")
    assert before.deadline_at == 110.0
    clock.now = 110.0
    tools = ScopedTools()
    resumed = make_agent(tmp_path, clock, tools, budget=9999.0)
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        resumed.investigate("inc-042", "checkout-api")
    state = resumed.get_state("inc-042")
    assert state.deadline_at == 110.0
    assert state.data == before.data and "report" not in state.data
    assert state.attempts == before.attempts
    assert state.trace[-1] == {
        "step": before.stage,
        "status": "escalated",
        "reason": "run deadline exceeded",
    }
    assert tools.calls == []
    clock.now = 105.0  # Even a clock rollback cannot reopen terminal state.
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        make_agent(tmp_path, clock, tools).investigate("inc-042", "checkout-api")
    assert tools.calls == []


def test_retry_and_larger_resume_budget_do_not_extend_deadline(tmp_path):
    clock = Clock()

    class RetryTools(ScopedTools):
        def get_alert(self, incident_id):
            clock.now = 109.0
            raise ToolUnavailable("temporary outage", retryable=True)

    agent = make_agent(tmp_path, clock, RetryTools())
    state = agent.advance("inc-042", "checkout-api")
    assert state.attempts == 1 and state.stage == "evidence"
    assert state.deadline_at == 110.0
    clock.now = 110.0
    resumed_tools = ScopedTools()
    resumed = make_agent(tmp_path, clock, resumed_tools, budget=9999)
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        resumed.investigate("inc-042", "checkout-api")
    assert resumed_tools.calls == []
    assert resumed.get_state("inc-042").attempts == 1


@pytest.mark.parametrize("fails", [False, True])
def test_attempt_crossing_deadline_discards_result_or_retry(tmp_path, fails):
    clock = Clock()

    class LateTools(ScopedTools):
        def get_recent_change(self, incident_id):
            clock.now = 110.0
            if fails:
                raise ToolUnavailable("temporary outage", retryable=True)
            return super().get_recent_change(incident_id)

    agent = make_agent(tmp_path, clock, LateTools())
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        agent.investigate("inc-042", "checkout-api")
    state = agent.get_state("inc-042")
    assert state.stage == "escalated" and state.data == {}
    assert state.attempts == 1
    assert len(state.trace) == 1 and state.trace[0]["status"] == "escalated"


def test_decision_that_crosses_deadline_cannot_publish_report(tmp_path):
    clock = Clock()
    agent = make_agent(tmp_path, clock)
    for _ in range(3):
        agent.advance("inc-042", "checkout-api")
    before = agent.get_state("inc-042")

    def late_decision(state):
        result = agent._step(state)
        clock.now = 110.0
        return result

    state = agent.store.advance("inc-042", "checkout-api", late_decision, 2)
    assert state.stage == "escalated" and state.data == before.data
    assert "report" not in state.data
    assert not any(event["status"] == "approval_required" for event in state.trace)


def test_completed_report_remains_idempotent_after_deadline(tmp_path):
    clock = Clock()
    agent = make_agent(tmp_path, clock)
    expected = agent.investigate("inc-042", "checkout-api").to_dict()
    clock.now = 9999.0
    tools = ScopedTools()
    resumed = make_agent(tmp_path, clock, tools)
    assert resumed.investigate("inc-042", "checkout-api").to_dict() == expected
    assert tools.calls == []
    assert resumed.get_state("inc-042").deadline_at == 110.0


def test_smaller_resume_budget_also_keeps_original_deadline(tmp_path):
    clock = Clock()
    make_agent(tmp_path, clock).advance("inc-042", "checkout-api")
    clock.now = 109.0
    resumed = make_agent(tmp_path, clock, budget=0.01)
    assert resumed.investigate("inc-042", "checkout-api").proposal.approval.value == "required"
    assert resumed.get_state("inc-042").deadline_at == 110.0


def test_clock_is_read_after_waiting_for_real_sqlite_write_lock(tmp_path):
    clock = Clock()
    db = tmp_path / "runs.sqlite"
    make_agent(tmp_path, clock).advance("inc-042", "checkout-api")
    lock_held = threading.Event()
    ready = threading.Event()
    release = threading.Event()
    attempting_lock = threading.Event()
    result = []
    errors = []

    def holder():
        with sqlite3.connect(db) as connection:
            connection.execute("BEGIN IMMEDIATE")
            lock_held.set()
            assert release.wait(5)

    def worker():
        try:
            store = CheckpointStore(db, clock=clock)
            # Constructor migration takes a write lock too. Signal only after it.
            ready.set()
            assert lock_held.wait(5)
            store.connection.set_trace_callback(
                lambda sql: attempting_lock.set() if sql == "BEGIN IMMEDIATE" else None
            )
            result.append(store.advance("inc-042", "checkout-api", forbidden_step, 2))
        except BaseException as error:
            errors.append(error)

    def forbidden_step(_):
        pytest.fail("expired run must not execute a stage after waiting for the lock")

    # Create the worker store before taking the competing lock.

    worker_thread = threading.Thread(target=worker)
    holder_thread = threading.Thread(target=holder)
    worker_thread.start()
    assert ready.wait(5)
    holder_thread.start()
    assert attempting_lock.wait(5)
    clock.now = 110.0
    release.set()
    worker_thread.join(5)
    holder_thread.join(5)
    assert not worker_thread.is_alive() and not holder_thread.is_alive()
    assert errors == []
    assert result[-1].stage == "escalated"
    assert result[-1].reason == "run deadline exceeded"


def test_legacy_active_run_escalates_without_granting_a_fresh_budget(tmp_path):
    db = tmp_path / "runs.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE runs (incident_id TEXT PRIMARY KEY, service TEXT NOT NULL, "
            "stage TEXT NOT NULL, data TEXT NOT NULL, trace TEXT NOT NULL, "
            "attempts INTEGER NOT NULL, reason TEXT)"
        )
        conn.execute(
            "INSERT INTO runs VALUES ('inc-042', 'checkout-api', 'evidence', '{}', '[]', 1, NULL)"
        )
    tools = ScopedTools()
    agent = make_agent(tmp_path, Clock(), tools)
    # Reopening an already migrated database must be harmless.
    make_agent(tmp_path, Clock())
    with pytest.raises(WorkflowStopped, match="missing persisted run deadline"):
        agent.investigate("inc-042", "checkout-api")
    state = agent.get_state("inc-042")
    assert state.deadline_at is None and state.attempts == 1 and state.data == {}
    assert tools.calls == []
    # A new run can still be created in the migrated table with explicit columns.
    state = agent.advance("new-incident", "checkout-api")
    assert state.deadline_at == 110.0


@pytest.mark.parametrize("stage", ["completed", "escalated"])
def test_legacy_terminal_state_is_preserved_by_migration(tmp_path, stage):
    db = tmp_path / "runs.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE runs (incident_id TEXT PRIMARY KEY, service TEXT NOT NULL, "
            "stage TEXT NOT NULL, data TEXT NOT NULL, trace TEXT NOT NULL, "
            "attempts INTEGER NOT NULL, reason TEXT)"
        )
        conn.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("inc-042", "checkout-api", stage, '{"historical": true}', "[]", 2, "saved"),
        )
    store = CheckpointStore(db, clock=Clock())
    before = store.get("inc-042")
    assert before.deadline_at is None and before.stage == stage

    def forbidden_step(_):
        pytest.fail("terminal legacy run must not execute a stage")

    assert store.advance("inc-042", "checkout-api", forbidden_step, 2) == before
    assert CheckpointStore(db).get("inc-042") == before


@pytest.mark.parametrize("budget", [0, -1, float("nan"), float("inf"), -float("inf")])
def test_invalid_budget_is_rejected_before_creating_state(tmp_path, budget):
    with pytest.raises(ValueError, match="run_timeout"):
        make_agent(tmp_path, Clock(), budget=budget)
    assert not (tmp_path / "runs.sqlite").exists()


def test_cli_expiry_survives_real_process_restart(tmp_path):
    db = tmp_path / "runs.sqlite"
    output = tmp_path / "report.json"
    command = [
        sys.executable,
        "-m",
        "incident_agent.cli",
        "--state",
        str(db),
        "--output",
        str(output),
        "--run-timeout",
        "2",
    ]
    first = subprocess.run([*command, "--step"], capture_output=True, text=True, timeout=15)
    assert first.returncode == 0, first.stderr
    state = json.loads(first.stdout)
    assert state["stage"] == "analysis"
    deadline = state["deadline_at"]
    time.sleep(max(0, deadline - time.time()) + 0.02)
    resumed = subprocess.run(
        [*command, "--run-timeout", "9999"], capture_output=True, text=True, timeout=15
    )
    assert resumed.returncode == 2 and "run deadline exceeded" in resumed.stderr
    assert not output.exists()
    with sqlite3.connect(db) as conn:
        stage, saved_deadline, data = conn.execute(
            "SELECT stage, deadline_at, data FROM runs WHERE incident_id = 'inc-042'"
        ).fetchone()
    assert stage == "escalated" and saved_deadline == deadline
    assert "report" not in json.loads(data)


def test_kill_during_first_read_cannot_reset_durable_deadline(tmp_path):
    db = tmp_path / "runs.sqlite"
    marker = tmp_path / "reading"
    script = """
import sys, time
from pathlib import Path
from incident_agent.orchestrator import IncidentOrchestrator
from incident_agent.tools import ScopedTools
class HangingTools(ScopedTools):
    def get_alert(self, incident_id):
        Path(sys.argv[2]).write_text('first read started')
        time.sleep(60)
IncidentOrchestrator(HangingTools(), state_path=sys.argv[1], run_timeout=10).advance(
    'inc-042', 'checkout-api'
)
"""
    child = subprocess.Popen([sys.executable, "-c", script, str(db), str(marker)])
    try:
        until = time.monotonic() + 10
        while not marker.exists() and child.poll() is None and time.monotonic() < until:
            time.sleep(0.01)
        assert marker.exists(), "child never reached the first read"
        # A separate reader sees the initial deadline while the first stage is
        # still uncommitted. Killing it must leave exactly this row intact.
        with sqlite3.connect(db) as conn:
            before = conn.execute("SELECT * FROM runs").fetchone()
        assert before is not None
    finally:
        child.kill()
        child.wait(timeout=5)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM runs").fetchone() == before
    tools = ScopedTools()
    agent = make_agent(tmp_path, Clock(before[-1]), tools, budget=9999)
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        agent.investigate("inc-042", "checkout-api")
    assert tools.calls == [] and agent.get_state("inc-042").deadline_at == before[-1]


def test_unexpected_first_read_exception_does_not_reset_deadline(tmp_path):
    clock = Clock()

    class BrokenTools(ScopedTools):
        def get_alert(self, incident_id):
            raise RuntimeError("synthetic bug")

    agent = make_agent(tmp_path, clock, BrokenTools())
    with pytest.raises(RuntimeError, match="synthetic bug"):
        agent.advance("inc-042", "checkout-api")
    assert agent.get_state("inc-042").deadline_at == 110.0
    clock.now = 110.0
    with pytest.raises(WorkflowStopped, match="run deadline exceeded"):
        make_agent(tmp_path, clock, budget=9999).investigate("inc-042", "checkout-api")


@pytest.mark.parametrize("budget", ["0", "-1", "nan", "inf"])
def test_cli_rejects_bad_budget_before_opening_state_or_mcp(tmp_path, budget):
    db = tmp_path / "runs.sqlite"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "incident_agent.cli",
            "--state",
            str(db),
            "--tools",
            "mcp",
            f"--run-timeout={budget}",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2 and "finite positive" in result.stderr
    assert not db.exists()
