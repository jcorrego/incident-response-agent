# Architecture decisions

## ADR-001: preparation is separate from execution

The orchestrator can prepare an incident report and mitigation proposal but has no state-changing tool. This reduces the blast radius of incorrect reasoning, incomplete context and prompt injection. A real rollback would occur through a separate, authenticated human approval flow.

## ADR-002: specialist subagents have narrow responsibilities

Evidence collection, change analysis and runbook matching are distinct components. This keeps each step inspectable and makes it easier to evaluate failures separately rather than hiding everything inside one large prompt.

## ADR-003: retrieved operational text is untrusted

Release notes, tickets and logs can contain accidental or malicious instructions. The change analyst handles their content as evidence only; it does not execute directives contained in the text. The included fixture demonstrates this with an injection-style release note.

## ADR-004: source citations are required in operational claims

The report uses stable source IDs rather than presenting hypotheses as facts. The small synthetic setup makes citations simple, but the same pattern maps to alert IDs, trace IDs, commits, dashboards and runbook revisions in production.

## ADR-005: tool surfaces stay read-only for the reference workflow

The project intentionally demonstrates a safe integration boundary, not a realistic privileged deployment. Mutating tools should be added only alongside verified identity, policy enforcement, idempotency, audit retention, approval workflows and environment-specific safeguards.

## ADR-006: local stage checkpoints, not a distributed queue

The four stages are evidence, analysis, runbook and decision. SQLite stores the
next stage, synthetic evidence, trace, attempt count and terminal reason in one
row keyed by incident ID. Each stage runs inside `BEGIN IMMEDIATE`; a successful
checkpoint and a failed attempt both commit atomically. An unexpected exception
rolls back to the last checkpoint. Reopening the database resumes from that stage.
The read-only tool contract makes it safe to repeat a stage interrupted before
commit. A future mutating adapter would need upstream idempotency and a separate
approval protocol before it could use this recovery path.

An evidence pair must share the incident ID and have distinct alert/change kinds.
A mismatch, missing alert/change, or unusable change content escalates before a
hypothesis is checkpointed. If the runbook is missing, analysis has already
checkpointed a hypothesis; escalation preserves it in local state but produces no
report or mitigation proposal. Retryable failures get two attempts per stage; a late
synchronous result is discarded after a per-attempt elapsed budget. This is not
preemptive timeout or distributed execution. Holding a
SQLite write transaction during a tool read deliberately trades throughput for a
small, understandable local recovery boundary. No real service data belongs here.

## ADR-007: evidence crosses a real MCP boundary under a client-side contract

`--tools mcp` replaces the in-process adapter with three separate stdio MCP
servers (synthetic observability, source control and runbooks), each exposing
one read-only tool. The orchestrator stays synchronous and checkpointed; an
adapter owns the async MCP sessions on a background thread.

The server is not trusted to describe itself honestly. The client therefore:

- calls only one allowlisted tool name per service and refuses to start if a
  service advertises any other tool, paginates its tool list, or omits
  `readOnlyHint=true` / `destructiveHint=false`;
- validates every response against the `Evidence` schema, the expected evidence
  kind, a source-ID pattern and size limits, so a server cannot relabel a
  release note as a runbook or smuggle extra fields;
- leaves incident binding to the orchestrator, so contract-valid evidence for a
  different incident still escalates as a conflict;
- enforces a per-call MCP request timeout and maps timeouts and transport
  failures to retryable errors, while `not_found`, tool errors and contract
  violations stop immediately;
- launches servers with an allowlisted environment instead of the caller's;
- on shutdown, including a startup that times out, keeps the event loop running
  until the session task has unwound every `stdio_client`, whose exit path
  closes stdin and escalates to SIGTERM/SIGKILL. A bounded wait reports
  incomplete cleanup instead of hanging the caller;
- treats any text payload the JSON decoder rejects (malformed, too deeply
  nested, oversized integer) as a contract violation, not an unexpected crash.

Tool annotations are advisory metadata. The enforceable control is the client
allowlist plus response validation. This ADR does not add identity: the
services are unauthenticated local child processes. Propagating a verified
principal and scopes through `mcp-policy-gateway` is the next step on the
0.3 roadmap and is not claimed here.

## ADR-008: SDK output validation is not a transport outage

The SDK validates a server's advertised output schema inside `call_tool()`, before
our evidence parser runs. Missing structured content, a schema-invalid result and
an invalid advertised schema raise `RuntimeError`. Retrying that error used to let
an untrusted server return an invalid first response followed by valid evidence,
bypassing the intended first-violation stop rule.

Treat `RuntimeError` from the SDK call as non-retryable. Do not match exception
message prefixes, which are not a typed API and may change between SDK versions.
This deliberately makes other SDK runtime errors terminal too. It can escalate
an otherwise recoverable failure; that is preferable to accepting evidence after
a contract violation. Typed `McpError`, request timeouts and other transport
exceptions keep their existing bounded-retry behavior. Unexpected local errors
outside the SDK call still propagate and roll back the current stage.

Only the tool name and a fixed failure description reach the checkpoint trace.
SDK schema errors can include the offending instance or schema, so their text is
not copied into the saved reason. This is not general log redaction or encryption.
The exception remains chained for local debugging, and checkpointed evidence is
still synthetic-only.

Tests use a low-level stdio server returning raw `CallToolResult` objects. A normal
FastMCP server would validate its own output and could hide this client-side path.
For invalid and missing structured replies, the second call would be valid; the
test asserts the server actually received just one call. Invalid schema and a
valid control exercise the same server. The terminal state is reopened and must
still refuse to create a report. CI runs these tests on both the resolved SDK and
the declared 1.22.0 floor. This change does not add remote identity, mutation
permissions, trace correlation or a release claim.

## ADR-009: one durable deadline per investigation

Per-attempt budgets do not bound an investigation across pauses and process
restarts. Assign a finite epoch deadline at initial run creation, under SQLite's
write lock. Commit this initial identity/deadline transaction before any tool
read. Otherwise killing the process in its first read would roll back the start
time and silently grant a fresh budget on restart. A separate write transaction
then owns each stage as before. Even an unexpected first-stage exception now
leaves the initial evidence-stage checkpoint and its deadline intact.

The default budget is 60 seconds. `run_timeout` and CLI `--run-timeout` apply
only to new identities. Existing runs keep their original deadline even if a
caller requests a larger or smaller value. The state file and host clock are
trusted local inputs, not model arguments. A wall clock survives restarts and
machine reboots, unlike a persisted monotonic timestamp; a backward adjustment
can extend the effective duration. This is not a security timer against a hostile
host or someone who can edit SQLite.

Read the current clock after obtaining the stage write lock, not before waiting
for it. At `now >= deadline_at`, persist one terminal escalation without invoking
the stage. Recheck after both a successful stage return and `ToolUnavailable`.
If the deadline has passed, retain only the previous checkpoint and an escalation
event, never the late update, report or retry. A pre-stage expiry does not consume
an attempt; an executed late attempt does. Unexpected exceptions still propagate,
with stage changes rolled back; the next advance enforces the saved deadline.
Completed and escalated rows remain idempotent historical records after expiry.
Replaying a completed report is not a new approval or a fresh investigation.

The deadline bounds stage admission and acceptance, not wall-clock process exit.
It cannot interrupt a hung synchronous read or prevent a second tool read inside
an already admitted stage. MCP calls retain their independent request timeout.
MCP startup and the first identity-lock wait occur before a new deadline exists;
later pauses and lock waits consume it. SQLite's lock timeout remains independent.
There is no background expiry job; an idle run is marked expired only when a
worker next advances it. This increment adds no mutation permission or LLM call.

Upgrade with all old workers stopped. Under a serialized additive migration, add
a nullable `deadline_at` column. Never fabricate a start time for unfinished old
rows: their next advance escalates with a missing-deadline reason and no tool
read. Terminal legacy rows preserve their data, reason, trace and attempt count.
An operator can review the old file and start a new synthetic run in another file.
Mixed old/new workers are unsupported because old code lacks the deadline gate
and uses positional inserts. Keep state synthetic-only and back up files before
upgrading; migration is not a general schema-versioning or rollback framework.

Tests cover exact expiry before every pending stage, acceptance just before expiry,
unchanged budgets on retry/resume, late success/failure and final decisions,
real CLI process restart, a real process killed during its first read, an unexpected
first-read exception, a real competing SQLite lock, invalid budget input and
legacy active/terminal migration. The existing CI runs them on the resolved MCP
SDK and its declared floor; no external service or paid secret is required.
