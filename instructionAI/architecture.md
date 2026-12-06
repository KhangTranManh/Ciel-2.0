# Architecture — Ciel 2.0

## Design boundary

Ciel uses models for planning and language, while Python owns execution constraints.
The maintained topology has two model identities: Brain/Router and Worker. Optional
Router Assistant and Middleware paths do not change the core execution contract.

Three front ends call the same runtime:

```text
main.py ───────────┐
main_api.py ───────┼─> core.agent_loop.AgentLoop ─> core.llm_connector.CielCore
main_telegram.py ──┘
```

## Project map

```text
agent_system/
  config.py                    Environment-backed configuration
  models/brain.py              Routing, planning, and evaluation client
  models/worker.py             Conversation, generation, and synthesis client
  models/middleware.py         Optional outbound semantic verifier
  tools/buffer_writer.py       Legacy/generated-code support tool
  utils/logger.py              Structured thought logging
  utils/usage.py               Provider usage accounting

core/
  agent_loop.py                Turn entry for every front end: one turn at a time,
                               per-turn confirm callback
  llm_connector.py             Model/context/domain services and compatibility entry points
  harness/                     Modular turn, plan, tool, recovery and finalization services;
                               optional three-lane manager and durable run database
  router.py                    Route parsing, action-schema validation, intent normalization
  plan_validation.py           Pure pre-execution multi-tool validation
  continuation.py              Deterministic observe/re-plan policy and budgets
  parallel.py                  Dependency-aware, opt-in parallel execution
  permissions.py               AUTO/ASK/DENY/DEFER decisions and grants
  task_state.py                Legacy task history and compatibility mirror
  context.py                   Bounded named-block context assembly
  active_subject.py            Compact RAM-only subject passed to Brain
  recovery_manager.py          Compatibility import for harness/repair.py
  notifier.py                  Delivery routing, budgets, cooldowns, dedupe
  outbound.py                  Delivery keys, recipient normalization, Markdown→HTML email
  redact.py                    Masks tokens/keys in text leaving the process
  triggers.py                  Deterministic condition checks and trigger engine
  capability_triggers.py       Opt-in startup capability-loss notifications
  proactive_setup.py           Shared CLI/API/Telegram trigger wiring
  planner_store.py             SQLite boundary for plans, reminders, native events
  daily_brief.py               Daily aggregation, priority, and bounded D-reference identity
  daily_brief_context.py       Fail-open bounded Gmail/weather/Calendar enrichment
  gmail_client.py              Current/legacy Gmail service-builder boundary
  daily_brief_triggers.py      Catch-up Daily Brief notification generation
  planner_triggers.py          Monthly/weekly notification generation
  reminder_triggers.py         Due-reminder notification and delivery closure
  user_model.py                Bounded, secret-rejecting learned profile
  knowledge_index.py           Dated docs/action/chat retrieval; optional stack fails soft
  chat_recall.py               Archived-chat recall and archiving over the KnowledgeIndex
  rag_manager.py               Legacy raw-conversation RAG; opt-in only (LEGACY_RAG_ENABLED=true)
  telegram_interface.py        Allow-list, uploads, confirmation, cancellation
  scheduler.py                 Background poll loop and legacy clock tasks

api/
  confirm.py                   WebSocket approval for the connection that started a turn

skills/
  _result.py                   Standard tool result envelope
  internal/*_ops.py            Files, image analysis, reports, memory, todos, planner/calendar tools
  internal/native_calendar_ops.py  Bounded native event reads, mutations, and history defaults
  external/*_ops.py            Gmail, Telegram, web, trading, GitHub tools
  external/calendar_ops.py     Separate Calendar reads and confirmed mutations

ciel_data/                     Private persistent state, logs, memory index, planner DB
ciel_workspace/                Sandboxed working files and immediate todos
agent_output/                  Generated deliverables
backtest/                      Maintained regression and integration suites
scripts/
  prompt_harness.py            Audit/propose/apply CLI for prompt values
  harness_cli.cmd              Windows CMD wrapper for audit/review/propose/apply
  harness/                     Attribution, contract, sanitize, policy, model adapters, AST apply/rollback
                               and bounded full-project report generation
  harness_policy.json          Exact editable file::symbol allow-list
docker/                        Runtime image, one Ciel service and optional cloudflared;
                               host checkout mounted read-only at /repo (image has no .git)
instructionAI/                 Stable project knowledge
```

## Dependency graph

```mermaid
flowchart TD
    INPUT[CLI / API / Telegram] --> LOOP[AgentLoop]
    LOOP --> CORE[CielCore]
    CORE --> CTX[ContextAssembler]
    CORE --> SUBJECT[ActiveSubject]
    CORE --> BRAIN[Brain / Router]
    BRAIN --> ROUTE[Route schema validator]
    ROUTE --> VALIDATE[PlanValidator]
    VALIDATE --> PERM[PermissionPolicy]
    PERM --> EXEC[ToolManager + Parallel executor]
    EXEC --> RECOVERY[RecoveryManager]
    EXEC --> WORKER[Worker]
    WORKER --> OUTPUT[Final response]
    OUTPUT --> SUBJECT
    OUTPUT --> MEMORY[Chat history / KnowledgeIndex / user model]

    SCHED[Scheduler] --> TRIG[TriggerEngine]
    TRIG --> NOTIFY[Notifier]
    PLANNER[PlannerStore] --> PTRIG[Planner triggers]
    PTRIG --> TRIG
    PLANNER --> RTRIG[Reminder triggers]
    RTRIG --> TRIG
    NOTIFY --> CHANNEL[CLI / Telegram / remote API client]
```

## Turn lifecycle

`CielCore.process()` delegates to `core/harness/turn.py`. With
`CIEL_RUN_HARNESS_ENABLED=true`, deterministic classification dispatches fast chat,
single-step reads and harness runs without an additional classification model call.
The run manager persists execution state/evidence, propagates identity to parallel
workers and enforces shared limits. See [runtime_harness.md](runtime_harness.md)
for ownership, rollout, compatibility and recovery details. The steps below describe
the shared conversation/tool behavior in both modes.

1. The entry point receives one user message and marks the user as present.
2. `CielCore.process()` clears per-turn cancellation and outbound-delivery state.
3. Long-term memory recall (the KnowledgeIndex by default; the legacy collection only
   when opted in), user-model traits, working-directory facts, and language hints
   enter `ContextAssembler` as separate prioritized blocks.
4. `ActiveSubject.begin_turn()` contributes one compact topic snapshot to the Brain.
   Recent raw turns are deliberately excluded from routing.
5. Brain returns `chat`, `tool`, `code`, or `multi_tool` JSON. Recoverable fenced/prose
   wrappers are normalized, then Python validates the action and its required fields
   before lane selection. Missing/unknown actions and malformed action fields emit
   `route_invalid`, raise `ValueError`, and use the bounded Brain retry policy; they
   never default to chat. Valid contract drift is counted separately as
   `route_non_strict` before the canonical route event is logged.
6. Deterministic route guards resolve explicit lookup follow-ups and block unsupported
   chat promises such as “I am searching now” without a tool execution handle.
7. Multi-tool plans are normalized and validated before permission review.
8. Permission policy resolves every call. An attended risky plan is confirmed before
   execution; an unattended risky call is deferred.
9. Independent, explicitly safe reads may run concurrently. Mutations, dependencies,
   unknown tools, outbound deliveries, and Gmail reads over the shared Google client
   remain sequential.
10. Tool results are checked for deterministic failure signals. Recovery may retry or
    select another loaded tool within bounded attempts. Auth, network, allowlist,
    permission, missing-command, and unavailable-tool failures skip argument healing.
    Empty or failed referenced outputs stop their dependent step instead of becoming an
    argument.
11. Worker composes the final response from the real request and grounded results.
    Recent turns are available here, on the response side only. In every multi-tool
    execution, data steps skip per-step formatting and one synthesis reads their raw
    results; a send runs after synthesis, and its status line is
    built from the provider result plus a Gmail re-check, not from model prose.
12. The final response updates chat memory, optional user-model learning, and the
    Active Subject snapshot once.

## Model roles

### Brain/Router

Brain receives the user request, bounded non-conversational context, the compact active
subject, and loaded tool descriptions. It plans and evaluates but does not speak to the
user directly.

Its JSON is an untrusted proposal until `core/router.py` validates the selected action
and action-specific fields. Invalid objects are retried by the existing provider retry
boundary and are not passed to the lane classifier or dispatcher.

The chat route's `task` and hidden reasoning are hints for Worker. They cannot replace
the original user message. This keeps language matching, persona, and recent-turn
resolution in the response component that actually sees those inputs.

### Worker

Worker produces chat responses, code, tool-result explanations, and synthesized report
bodies. It receives recent conversation turns within a separate budget. It does not
decide whether a risky tool may execute.

### Optional roles

- Router Assistant can triage simple chat versus Brain-required work.
- Middleware can semantically review outbound email/report bodies after deterministic
  sanitization.

Both are disabled by default. Middleware is bounded and fail-open.

## Capability tiers

### Tier 1 — continuation

`ContinuationPolicy` converts deterministic evidence into another plan round. Scope
vetoes such as “only this” run before continuation signals. `LoopBudget` bounds rounds,
planner calls, and wall-clock time before every step.

### Tier 2 — durable task state

`TaskStore` persists job status and completed steps. Records left `active` across a
restart become `interrupted`; they are reported, not silently resumed. Task records do
not feed Brain routing.

### Tier 3 — permissions

`PermissionPolicy` resolves exact `(tool, arguments)` calls to `AUTO`, `ASK`, `DENY`, or
`DEFER`. A plan approval covers only the calls shown. Session grants cannot authorize a
different argument set or an unattended task.

### Tier 4 — context discipline

`ContextAssembler` accepts named blocks with priority and token estimates. Whole blocks
drop when the budget is exceeded. Memory recall is separately capped at its source.

Two narrow follow-up channels exist:

- `ActiveSubject` carries topic, grounded entities, and the last read action for a few
  turns.
- Active lookup state carries a query and at most three public URLs for an immediate
  explicit read/deepen request.

Neither is durable memory or permission state.

### Tier 5 — cancellation

`request_cancel()` sets a thread-safe event. The runtime checks it between steps and
closes the durable task as cancelled. A tool already running finishes atomically.

### Tier 6 — proactivity

`Scheduler` polls `TriggerEngine`; trigger checks are deterministic and use no model
unless a specific trigger explicitly composes a digest. `Notifier` enforces action
presence, daily budget, cooldown, repeat muting, and live-channel routing.

`core/proactive_setup.py` creates the same trigger stack for CLI, API, and Telegram.
The scheduler marks its execution thread unattended before trigger work.

One-time reminders use a deterministic path: `add_reminder` persists an absolute UTC
deadline, `reminder_due` emits `reminder:<id>`, and the row closes only after a delivery
success or persisted notifier cooldown proves that an earlier send succeeded.

### Tier 7 — user model

`UserModel` holds bounded preferences with provenance and decay. Stated traits outrank
inferred traits. Secret-like content is rejected before storage. Learning runs only
after a deterministic durable-preference gate and is daily-budgeted.

## Plan validation and parallel execution

Validation precedes permission review and execution:

```text
Brain plan
  -> loaded-tool check
  -> argument-object and schema check
  -> backward-reference check
  -> dependency-safe duplicate-delivery check
  -> permission review
  -> dependency levels
  -> parallel safe reads / sequential mutations
```

`{prev}` and `{step_N}` can reference earlier results only. A plan with an unknown tool,
forward dependency, malformed arguments, or unsafe duplicate renumbering stops as a
whole. At runtime, an empty or failed referenced result emits `SKIPPED_DEPENDENCY` and
the consumer is not called. Continuation plans use the same path.

## Planner architecture

Planning data is intentionally separate from memory:

```text
Monthly goal ─┐
              ├─> ciel_data/planner.db ─> PlannerStore ─> monthly/weekly tools
Weekly task ──┤                                  │
Reminder ─────┤                                  ├─> planner triggers ─> Notifier
Native event ─┘                                  ├─> native calendar read tools
                                                └─> reminder trigger ─> Notifier
Immediate todo ─> ciel_workspace/todos.json ────────────────┘
```

`monthly_goals` stores high-level outcomes. `weekly_tasks` stores concrete actions and
may reference a monthly goal. `reminders` stores one-time timed notifications separately
from the unscheduled todo checklist. `calendar_events` stores provider-independent
one-off timed/all-day intervals, with `calendar_event_alerts` delivered by the opt-in
`calendar_event_due` trigger (`core/calendar_triggers.py`). Phase 1 exposes bounded list/detail reads only. Adds use unique
identities for retry idempotence; completion, delivery, or cancellation retains history.

Monthly and weekly triggers are catch-up checks: once the configured local time has
passed, they may still announce later in that period. Stable period keys prevent a
successful message from repeating after a restart.

`DailyBriefCollector` is a derived read-only view over the current week's actions,
open todos, pending reminders, monthly-goal labels, and only the goal/state/timestamps
of interrupted or waiting runs. Python ranks and bounds the items; the
`get_daily_brief` tool gives that structure to Worker for one grounded presentation.
Phase 2 atomically persists only the visible D-reference, source type/ID, and title for
the current local day. A later D-number is verified for date, TTL, uniqueness, and
source identity before the Router sees its bounded mapping. Python then replaces any
model-guessed ID/title in supported action tools before ordinary validation, permission,
and execution. Explicit run reissue starts a fresh run from the public goal and links
IDs without reading old arguments/artifacts or inheriting approval. The snapshot is not
a second task store.

When `daily_brief` is explicitly enabled, `daily_brief_triggers.py` collects and renders
the same bounded local view after the configured time. It catches up after downtime,
stays silent for an empty item list, and uses `daily_brief:<YYYY-MM-DD>`. Delivery goes
through the shared Notifier/Telegram path, so provider failures retry and only a
successful send persists dedupe across restart. No model runs in this background path.

Phase 4 optionally adds independent external context after local collection. Gmail is
metadata-only (From/Subject/Date), weather is one parsed current-condition record, and
Calendar is bounded event title/time metadata. Failures are recorded per source and do
not remove local actions or another external source. `calendar_ops.py` owns Calendar
tools and its separate OAuth token. Reads may enrich the brief; create/update/delete
remain high-risk tools and therefore require attended confirmation or DEFER in the
background.

The due-reminder trigger polls once per minute and remains retryable after a failed
channel send. Routine cooldown suppression is not written as a repeated trigger event.

## Memory architecture

- Recent chat history supports Worker responses.
- ChromaDB recalls older semantic context.
- `facts.json` is explicit pull-only data and is never prompt-injected.
- `user_model.json` is bounded push context and cannot store secret-like values.
- `active_subject.py` is RAM-only session routing context.
- `tasks.json` tracks job execution, not conversation.
- `planner.db` tracks plans, not conversation.

See `data_pipeline.md` for data ownership and lifecycle.

## Entry points

### CLI

`main.py` provides interactive confirmation, Ctrl+C cancellation, optional STT/TTS,
and a live CLI presence channel for proactive messages.

### API and remote clients

`main_api.py` exposes REST and WebSocket endpoints for remote clients.
Confirmation uses a bounded request/response exchange and fails closed when no client is
attached, the request cannot be delivered, or the response times out. `CIEL_API_TOKEN`
guards every route except `/health`. A client supplies its server and token at runtime. See `voice_and_interface.md`.

### Telegram

`main_telegram.py` (standalone) or `main_api.py` with `CIEL_API_TELEGRAM=true` (Docker)
starts `core/telegram_interface.py`. The chat ID allow-list is checked
before a request reaches Ciel. Files enter `ciel_workspace/telegram_uploads/`; risky
tools use inline confirmation; `/cancel` requests step-boundary cancellation.

## Docker deployment

`docker/Dockerfile` builds one Python runtime image. `docker/docker-compose.yml` runs
one `ciel` container (API, in-process Telegram, and scheduler) and, under the `tunnel`
profile, `cloudflared`, which carries a Cloudflare hostname to `http://ciel:8000` over
an outbound-only connection.

`api/confirm.py` delivers an approval to the WebSocket connection whose message started
the turn and denies on timeout, disconnect, delivery failure, or any answer other than
JSON `true`.

Important constraints:

- `COPY . .` places source in the image, so source updates require `--build`.
- `.env`, `ciel_data/credentials.json`, `ciel_data/`, `ciel_workspace/`, and `agent_output/` stay
  outside source deployment and survive recreation.
- Health is `GET /health` (the image HEALTHCHECK); the Telegram part is confirmed by the
  `[Telegram] Bot online` log line.
- Only the one `ciel` container writes the mounted state; `main_telegram.py` is for
  running without Docker, never alongside the container.
- Port 8000 is published on `127.0.0.1` only; public access is the tunnel.
- Headless containers disable `vision_ops` unless a real display stack is supplied.
- The image has no `.git`; the host checkout is mounted read-only at `/repo` with
  `CIEL_REPO_PATH=/repo`, and the image installs `git` for it. This same root bounds
  read-only inspection of explicitly selected project image assets; general file tools
  remain confined to `ciel_workspace/` and `agent_output/`. Editing the Dockerfile's
  `apt-get` layer invalidates every later layer, so that rebuild reinstalls PyTorch and
  takes several minutes; code-only rebuilds reuse the cached layers.
- The container shell is Linux, so `os_ops` offers the POSIX allowlist there.
