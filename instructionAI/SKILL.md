---
name: ciel-2.0
description: >
  Modular personal AI assistant with a two-model Brain/Router and Worker pipeline,
  deterministic tool safeguards, bounded conversational context, hybrid memory,
  proactive scheduling, and CLI, API/WebSocket, and Telegram interfaces.
---

# Ciel 2.0 — Project Memory Entry Point

## Cold start

A new AI session reads this file before source code, then opens only the topic files
relevant to the current task. `../improve.md` is the living roadmap; `../note.md` is the
dated operational journal. Stable architecture and rules belong in this directory.

Current baseline:

- Level A and Level B pass.
- P0, P1.1, P1.4, and P1.5 pass.
- The bounded Active Subject handoff passes.
- The monthly/weekly planner passes unit, startup, Docker, and live Telegram delivery
  verification. One-time reminders have deterministic storage/delivery unit coverage
  and were delivered live on the VPS.
- P1.2 (proactive, real-day observation on the VPS) and P1.3 (user-model suite) pass.
  Level C, P2, and P3 remain roadmap work unless `improve.md` says otherwise.
- Daily Command Center Phases 1 through 4 provide an on-demand Daily Brief over weekly
  tasks, todos, upcoming reminders, and interrupted/waiting run metadata, plus bounded
  same-day `D1...Dn` action references and opt-in catch-up delivery through the shared
  proactive Telegram path. Optional Gmail metadata, current weather, and Calendar event
  metadata fail independently; Calendar mutations retain ordinary confirmation rules.
- Ciel Native Calendar Phase 2 provides provider-independent one-off timed/all-day event
  storage in `planner.db`, bounded reads, confirmed create/update/cancel mutations, and
  privacy-bounded Daily Brief/D-reference integration, and history-based defaults
  (`suggest_native_calendar_defaults`, AUTO read of bounded aggregates). Alerts, recurrence, and provider
  synchronization remain later phases.
- Telegram image uploads are analyzed on headless deployments through independent
  `image_file_ops`; live VPS acceptance passed with three real uploads on 2026-11-02.
- Chat recall and archiving use the KnowledgeIndex by default. The legacy
  raw-conversation RAG collection is retired: it stays on disk untouched and returns
  only through the two-variable rollback.
- No graphical client is currently shipped. Remote clients use the API WebSocket
  protocol and must fail closed on confirmation requests.

The standard verification command is:

```bash
python -m backtest.run_all --unit-only
```

Item-specific suites run in addition to that command. A roadmap checkbox changes only
when its stated pass criteria are met.

## What Ciel is

Ciel is a personal multi-tool agent, not an IDE coding-agent clone. The maintained
runtime has two model identities:

- Brain/Router plans, routes, and evaluates.
- Worker converses, generates, synthesizes, and formats.

Router Assistant and Middleware remain optional code paths, disabled by default. When
enabled intentionally, they reuse Brain or Worker model identities rather than silently
creating a third provider role.

Deterministic Python owns safety, plan validation, context budgets, cancellation,
continuation bounds, notification cooldowns, and delivery deduplication. Models plan
or compose within those boundaries.

Entry points:

- `main.py` — CLI and optional voice.
- `main_api.py` — FastAPI, WebSocket, and TTS backend for the remote clients.
- `main_telegram.py` — allow-listed Telegram long polling.

All three use `core.agent_loop.AgentLoop` and `core.llm_connector.CielCore`.

## File index

| File | Stable responsibility |
|---|---|
| `SKILL.md` | Entry point, project identity, file index, critical rules |
| `architecture.md` | Module map, dependency graph, runtime and deployment flows |
| `runtime_harness.md` | Three execution lanes, run persistence, limits, compatibility and staged tests |
| `conventions.md` | Code, tool, data, logging, testing, and maintenance conventions |
| `data_pipeline.md` | Context, memory, planner, scheduler, audit, and persistence flows |
| `safety_and_risk.md` | Permission model, unattended ceiling, outbound and sandbox controls |
| `voice_and_interface.md` | Voice engines, CLI/API/Telegram/UI contracts, WebSocket protocol |
| `references/portable_instruction_generator_prompt.md` | Reusable prompt for bootstrapping this documentation convention elsewhere |
| `references/Reamdepromp.md` | Personal README-writing reference; not project ground truth |

Living files outside this directory:

| File | Responsibility |
|---|---|
| `../README.md` | Public overview, setup, operation, and concise project map |
| `../improve.md` | Roadmap, pass criteria, and upgrade journal |
| `../note.md` | Dated provider, deployment, and operational observations (optional; not in every checkout — when absent, dated entries go to the `improve.md` upgrade journal) |
| `../backtest/run_all.py` | Unified maintained regression runner |

## Critical rules

### Runtime and model roles

1. `.env` is the credential and provider source. Brain uses `BRAIN_MODEL`; Worker uses
   `CODER_MODEL`. An environment variable named `WORKER_MODEL` is ignored.

2. The normal topology is two model identities. `ROUTER_ASSISTANT_ENABLED=false` and
   `MIDDLEWARE_ENABLED=false`. Vision defaults to the Brain model. Provider changes do
   not require orchestration changes.

3. The Router classifies `chat`, `tool`, `code`, or `multi_tool`. The optional runtime
   harness assigns `fast_chat`, `single_step` or `harness_run` in Python after routing
   and existing plan safeguards. See `runtime_harness.md`. For chat, its `task`
   and reasoning are non-binding hints. The Worker always receives the real user input;
   the Router cannot pre-write the final response.

4. Generic framework assumptions never override documented project behavior. A
   deliberate exception is flagged before being “fixed.”

### Plans, tools, and recovery

5. Every multi-tool and continuation plan passes through `core/plan_validation.py`
   before any step runs. Only loaded tools, schema-valid object arguments, and backward
   `{prev}` or `{step_N}` references are valid. Unsafe duplicate removal stops the plan
   instead of renumbering dependencies.

6. Tool packs auto-register from `skills/**/*_ops.py`. Each exposes one `get_*_tools()`
   function returning `tools`, `prompt`, and optional `parallel_safe`. New or unknown
   tools remain sequential unless explicitly marked safe. Gmail reads remain sequential
   because their toolkit closures share one non-thread-safe Google API resource.

7. A tool may be called repeatedly by healing, correction, continuation, or retries.
   Mutations are idempotent or use preview/confirm boundaries. Tools return the standard
   `skills._result.make_result()` envelope and report partial or empty outcomes honestly.
   Argument healing skips deterministic auth, network, allowlist, missing-command, and
   unavailable-tool failures; a failed or empty referenced step blocks its dependent step.

8. Real external data is gathered before composing claims, emails, or reports. Undated
   search results remain undated. “Sent” is stated only after a real provider success.
   Every multi-tool plan keeps step outputs as raw evidence
   (`execute_tool(_skip_format=True)`) and invokes Worker once at the final synthesis
   boundary. This avoids branch-level opinions, contradictions, and premature delivery
   claims. After a Gmail
   send, `_email_delivery_note` fetches the message back by its Message Id and the reply
   opens with ✅ (re-checked), ⚠️ (accepted but not found), or ❌ (declined/failed).

9. `_self_correct()` replaces a working result only when the corrective attempt is not
   deterministically failed. Guards constrain bad outcomes without disabling recovery
   paths that could select another loaded tool.

10. Cancellation is cooperative at step boundaries. It never interrupts a tool during
    a write, send, or other atomic action.

### Safety and outbound actions

11. `SAFETY_OPEN` controls Brain content filtering. `DISABLE_SAFETY_GATE` controls
    destructive-tool confirmation. They are independent and never re-coupled.

12. High-risk tools and destructive write/code content pass through permissions and the
    confirmation callback. CLI, API, and Telegram each provide that callback; API and
    Telegram absence/timeouts fail closed. Raw `CielCore` with no callback also fails
    closed: risky calls are denied and a plan needing approval is cancelled before any
    step runs. The API callback runs on an executor thread and must use the event loop
    captured at startup; a confirm request that cannot be delivered is a denial.

13. An unattended run cannot inherit consent from silence, session grants, plan
    approvals, or `DISABLE_SAFETY_GATE`. Risky work becomes `DEFER`, is recorded, and is
    never auto-replayed.

14. One recipient/channel receives at most one successful outbound delivery per turn.
    Deduplication keys on the recipient, records only successful sends, and covers Gmail
    and Telegram text/document paths.

15. Outbound email passes the deterministic sanitizer before optional Middleware review.
    Middleware is email-scoped, bounded, and fail-open; it cannot discard grounded tool
    values because they look unfamiliar.

16. File operations stay inside `ciel_workspace/` and `agent_output/`. The read-only
    `describe_image_file` tool may additionally inspect an explicitly named image inside
    the active repository; it accepts only supported image extensions, resolves paths
    against the repository, blocks traversal/symlink escape, enforces a size bound, and
    grants no write access. Windows paths received by Linux containers are remapped only
    when they contain a recognized sandbox zone. Telegram uploads are immutable
    transport inputs unless overwrite is explicitly requested.

### Context and memory

17. Context is assembled through `core/context.py` as named, prioritized blocks. Blocks
    drop whole under budget pressure. Data-sized sources are bounded before assembly.

18. Recent raw turns reach only response-side Worker prompts. They never route the next
    request. The Brain instead receives one compact `core/active_subject.py` snapshot:
    grounded topic, bounded entities, and last completed read action.

19. Active Subject is RAM-only and expires after configured time, unrelated turns, or
    restart. It never stores recipients, credentials, URLs, filesystem paths, commands,
    confirmations, or destructive arguments. Explicit current wording always wins.

20. A successful lookup can retain at most three public URLs for a bounded immediate
    read/deepen follow-up. This lookup channel is not general chat memory.

21. `ciel_data/facts.json` is pull-only and may contain sensitive facts; it is never
    injected. `ciel_data/user_model.json` is bounded push context and rejects secret-like
    keys or values. These stores never merge.

21a. Long-term memory has two paths and one default. `KNOWLEDGE_INDEX_ENABLED=true` and
    `LEGACY_RAG_ENABLED=false` are the source defaults: a turn recalls from and archives
    to `core/chat_recall.py` over the KnowledgeIndex, and the legacy collection that
    `core/rag_manager.py` reads is neither recalled from nor archived to. Each flag
    keeps its environment override. The rollback is both variables together
    (`KNOWLEDGE_INDEX_ENABLED=false`, `LEGACY_RAG_ENABLED=true`); setting only one turns
    both paths on, or both off. The legacy collection is never a fallback: when the
    index's optional stack cannot start, recall is empty, archiving is skipped, one
    warning is printed, and the turn continues. A restart tries again.
    `scripts/backfill_knowledge_index.py` is the one-off migration of the legacy archive
    into the index: dry run unless `--apply` is given, counts only, safe to rerun.

22. Durable tasks, conversational memory, plans, reminders, native calendar events,
    and todos are distinct. Monthly goals, weekly tasks, one-time reminders, and native
    one-off calendar events live in
    `ciel_data/planner.db`; immediate unscheduled todos remain in
    `ciel_workspace/todos.json`. `core/daily_brief.py` derives a bounded view across
    those stores and `runs.db`; its identity-only `ciel_data/state/daily_brief.json`
    snapshot resolves same-day D-numbers but never becomes another task source of truth
    or reads run step arguments/artifacts. Expired or ambiguous references stop before
    routing, and a run reissue never inherits old consent.

### Proactivity and persistence

23. Proactivity is opt-in through `PROACTIVE_ENABLED` and named
    `PROACTIVE_TRIGGERS`. Every notification has an action, stable identity key, daily
    budget, cooldown, and liveness-aware delivery path.

24. Monthly and weekly planner messages use `monthly_plan:<YYYY-MM>` and
    `weekly_plan:<ISO-Monday>` keys. Successful sends persist in
    `ciel_data/state/notify.json`; restarts do not repeat them, while failed sends remain
    retryable.

25. Timed requests use `add_reminder`, never `add_todo`. Reminders store an absolute
    UTC deadline plus display timezone and use `reminder:<id>` notification keys. They
    become delivered only after provider success or persisted cooldown proves a prior
    send. `reminder_due` must be named in `PROACTIVE_TRIGGERS`; otherwise creation fails
    honestly instead of storing an undeliverable alert.

25b. `calendar_event_due` (opt-in) alerts native calendar events at `start - offset` for each
    `alert_offsets` entry, key `calendar_event:<id>:<schedule_version>:<offset>`, within
    `PROACTIVE_CALENDAR_CATCHUP_MINUTES` (default 30, max 1440). Marked delivered only after
    send or persisted cooldown. Time/alert edits bump `schedule_version`; cosmetic edits do
    not. Creating/updating with alerts while the trigger is off fails atomically.

25a. The optional Daily Brief trigger uses `daily_brief:<YYYY-MM-DD>`, the planner
    timezone, and its configured local hour/minute. It is silent for an empty brief,
    catches up later that day, retries failed provider sends, and persists dedupe only
    after successful delivery. Its D-reference snapshot remains identity-only.

25b. Daily Brief external context is separately opt-in and bounded. Gmail contributes
    only From/Subject/Date metadata, weather contributes parsed current conditions, and
    Calendar contributes only event title/time. One provider failure never suppresses
    local data or another provider. Calendar owns a separate tool pack/token;
    list-calendar is read-only, while create/update/delete remain high-risk and defer
    unattended.

26. `thoughts.log` is an immutable-format chronological audit contract. `[LLM_CALL]`
    keeps `model=` first and space-delimited. Readers normalize CRLF; writers do not
    redesign the format for a UI. Successful `route_decision` entries contain normalized
    JSON; recovered fenced/prose responses emit a separate `route_non_strict` event.
    Provider-attempt duration uses a separate secret-free `PERF/LLM_LATENCY` event, so
    the `LLM_CALL` usage contract remains unchanged and retries are measurable.
    Trigger actions describe outcomes: delivery and digest
    are logged, while routine cooldown suppression is not emitted on every poll.

27. `core/planner_store.py` is the only planner/reminder/native-calendar SQL boundary.
    SQLite writes are atomic, adds are idempotent, and completion/cancellation retains
    history. Native timed events store UTC instants plus an IANA display timezone;
    all-day events store local date bounds without fake midnight instants. Native reads
    are AUTO; create/update/cancel require confirmation and defer unattended. Daily Brief
    exposes only bounded title/time/identity and binds native event actions to verified IDs.
    Create defaults (duration/location/timezone) come only from aggregates over past active
    same-title timed events (>=3 samples), are filled explicitly into the create call so
    confirmation shows them, and never include notes or the start time.

### Deployment, testing, and documentation

28. One Ciel process writes shared `ciel_data/`, `ciel_workspace/`, and `agent_output/`.
    Production runs `main_api.py` and (with `CIEL_API_TELEGRAM=true`) the Telegram bot in-process as
    systemd service `ciel.service`, user `ciel`, from `/srv/ciel`. It binds only `127.0.0.1:8000`.
    `AgentLoop.run_step()` holds a turn lock, so turns from all front ends run one at a
    time, and each turn passes its own front end's `confirm_callback`; a front end never
    replaces the core's default callback. Do not add a second container or process that
    writes this state.

29. Deploy on the VPS from `/srv/ciel` as root with `bash scripts/deploy_vps.sh`. It records the
    preceding commit, fast-forwards source as user `ciel`, installs `requirements-core.txt` only
    when it changes, restarts `ciel.service`, then requires `/health` ready, loopback-only port
    8000, a fresh Telegram-online journal line, and no fresh traceback. A failed check restores
    the preceding commit automatically. `scripts/deploy_vps.sh --rollback` restores the recorded
    previous release. Use `bash scripts/deploy_vps.sh --rollback` for a deliberate rollback.
    `.env`, credentials, and persistent data are never replaced by deployment.

30. Headless deployments disable display-dependent `vision_ops` at load time through
    `DISABLED_SKILL_MODULES`; `image_file_ops` remains available for sandboxed uploads,
    and runtime denial lists remain a separate control.

31. Regression lives in `backtest/run_all.py` and maintained `backtest/test_*.py`
    modules. Run `python backtest/run_all.py --tier unit` before deploy; it is offline and
    fail-closed for nonzero exits or missing test-result evidence. `--tier smoke` runs live,
    non-exploratory suites. Live smokes use isolated temporary state and clean up after themselves.

32. Windows PowerShell is placed in UTF-8 mode before piping Vietnamese source or
    subjects to Python. If `?` reaches the tool log, corruption occurred before Ciel.

33. Stable facts update the appropriate topic file in place. Dated results, benchmark
    numbers, provider incidents, and deployment events go to `note.md`; roadmap status
    goes to `improve.md`. `SKILL.md` remains the only complete file index.

34. `scripts/prompt_harness.py` is deny-by-default. Brain sees only sanitized bounded
    evidence after deterministic attribution records the source event, target relation,
    and current feature state. Inactive/non-prompt targets stop before model calls;
    Brain must classify a supported prompt-only cause before Worker may propose one
    replacement value. Candidates cannot invent JSON fields or caller behavior. Apply
    requires `--yes`, matching source/value hashes, and a passing unit suite. It never
    edits private state, arbitrary code, Git, deployment, or more than one prompt
    literal; failed validation restores the original source.

35. The prompt-harness operator surface is CLI-only through
    `scripts/harness_cli.cmd` or `python -m scripts.prompt_harness`. It exposes no local
    HTTP server or dashboard. The CMD apply path accepts only a temporary-state
    candidate filename and the explicit confirmation word `APPLY`. Its `full-report`
    command combines all-history mining, prompt integrity, static tool inventory, and
    maintained unit regression under `agent_output/`; live external or mutating tools
    are listed as excluded coverage and never executed by that command.

### Remote clients, secrets, and the container shell

36. When `CIEL_API_TOKEN` is set, every API route except `/health` requires it
    (`Authorization: Bearer`, or `?token=` on `/ws`); a bad WebSocket token gets an
    `unauthorized` error frame and close code 4401, which clients treat as final. An API
    reachable from another device must have the token and, beyond the LAN, HTTPS.
    Raw `thought` frames are sent only with `CIEL_API_STREAM_THOUGHTS=true`.

37. Text that leaves the process — container log lines, tool results, API `error`
    frames, Telegram replies — passes through `core/redact.redact_secrets`. Exceptions
    from `requests` embed the request URL, and the Telegram Bot API puts the bot token
    in that URL.

38. Outbound Gmail bodies are rendered from Markdown to inline-styled HTML by
    `core/outbound.plaintext_to_html` (tables, headings, lists, rules, bold). Bodies that
    already contain HTML pass through unchanged.

39. Docker images contain no `.git`. Compose mounts the host checkout read-only at
    `/repo` and sets `CIEL_REPO_PATH`, which becomes the `[WORKING DIRECTORY]` note for
    git tools. `git_list_repos` skips `/proc`, `/sys`, `/dev`, does not follow symlinks,
    and stops after 20 s. The shell allowlist follows the host OS (`os_ops.SAFE_COMMANDS`);
    package installs are never allowlisted and belong in the Dockerfile.

40. Per-skill `*_PROMPT` strings returned by tool packs are collected but not sent to any
    model (`ToolManager.get_dynamic_prompt` is unused). Behaviour the model must know
    belongs in the tool name/description (first 80 characters reach the Brain), in
    `_TOOL_HINTS`, in deterministic tool errors, or in the router prompt.

41. Brain route objects are schema-validated before lane selection. Missing/unknown
    actions or action-specific fields raise `ValueError` and use the bounded provider
    retry policy; they never silently default to chat. Deterministic permission denials
    skip model-driven argument healing.

## Safe next-work rule

The next upgrade starts from the first unchecked item in `../improve.md`. Finished P0
or Level B work is reopened only when a regression demonstrates that its pass criteria
no longer hold.
