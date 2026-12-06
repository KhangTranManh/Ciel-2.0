# Ciel 2.0

Ciel is a modular personal AI assistant that can converse, use tools, retain bounded
context, continue multi-step work, and send proactive Telegram notifications. Its
maintained topology uses two model identities:

- **Brain/Router** — intent classification, planning, and result evaluation.
- **Worker** — conversation, generation, synthesis, and formatting.

Optional Router Assistant and Middleware code remains available for experiments, but
both are disabled by default and reuse one of the two standard model identities.

> Experimental personal-agent software. Review the safety model before connecting
> production accounts or enabling unattended execution.

## Current baseline

- Level A and Level B: **pass**.
- Deterministic multi-tool plan validation: **pass**.
- Bounded Active Subject handoff for follow-up turns: **pass**.
- Monthly and weekly planner: **unit-tested, deployed, and live-notification tested**.
- One-time reminders: **deterministic storage/delivery regression tested**.
- Proactivity (P1.2) and user model (P1.3): **pass** — weekly plans delivered every
  Monday since 2026-09-07 on the VPS with no repeat or cooldown spam.
- Email: Markdown tables/headings/lists render as HTML; Ciel reports "sent" only after
  Gmail returns a Message Id **and** the message is fetched back by that id.
- Multi-tool branches remain raw until one final Worker synthesis; failed dependencies
  stop their consumers, and Gmail reads sharing one API client stay sequential.
- Provider timeouts return an explicit incomplete-turn response instead of leaving a
  misleading `Processing...` state. Router decisions are normalized and action-schema
  validated; malformed or incomplete routes retry instead of silently becoming chat.
- Headless image analysis supports sandboxed uploads and explicitly selected image
  assets inside the active repository through a bounded read-only resolver.
- Telegram, CLI, and remote API clients share the same `CielCore` runtime.
- Long-term memory: chat recall and archiving run on the KnowledgeIndex by default; the
  legacy RAG collection is retired and kept on disk for rollback.

The living roadmap and evidence are maintained in [improve.md](improve.md). Stable
engineering rules live in [instructionAI/SKILL.md](instructionAI/SKILL.md).

## Architecture

```mermaid
flowchart LR
    U[CLI / Telegram / remote API client] --> C[Bounded context]
    C --> B[Brain / Router]
    B --> V[Plan validator]
    V --> P[Permission policy]
    P --> T[Tool execution]
    T --> R[Recovery and evaluation]
    R --> W[Worker response]
    W --> M[Memory and active-subject update]
    S[Scheduler] --> N[Notifier]
    N --> TG[Telegram / live channel]
```

The model plans and composes; deterministic Python enforces plan structure,
permissions, budgets, cancellation boundaries, delivery deduplication, context limits,
and notification cooldowns.

### Core capabilities

| Area | Implementation |
|---|---|
| Routing and execution | `core/llm_connector.py`, `core/router.py`, `core/parallel.py` |
| Conditional continuation | `core/continuation.py`, `core/task_state.py` |
| Plan safety | `core/plan_validation.py`, `core/permissions.py` |
| Context and follow-ups | `core/context.py`, `core/active_subject.py` |
| Image-file analysis | `skills/internal/image_file_ops.py` with bounded read-only path resolution |
| Memory | KnowledgeIndex chat recall (`core/chat_recall.py`), `facts.json`, `user_model.json`; legacy ChromaDB RAG kept for rollback |
| Proactivity | `core/triggers.py`, `core/notifier.py`, `core/proactive_setup.py` |
| Planning and reminders | `core/planner_store.py`, `core/planner_triggers.py`, `core/reminder_triggers.py` |
| Prompt improvement harness | `scripts/prompt_harness.py`, `scripts/harness/` |
| Interfaces | CLI, FastAPI/WebSocket, Telegram |
| Tool extension | Auto-discovered `skills/**/*_ops.py` packs |

## Requirements

- Python 3.12+
- At least one supported LLM provider or OpenAI-compatible endpoint
- Docker for container deployment
- Optional Google OAuth credentials for Gmail
- Optional Telegram bot token and numeric chat ID for Telegram mode

Long-term memory uses ChromaDB, sentence-transformers, and PyTorch with a multilingual
embedding model. If that stack cannot start, Ciel answers without long-term recall and
says so once in the log, rather than taking down the assistant.

## Installation

```bash
git clone <repository-url> ciel-2.0
cd ciel-2.0
python -m venv myenv
```

PowerShell:

```powershell
myenv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Bash:

```bash
source myenv/bin/activate
pip install -r requirements.txt
```

Copy the maintained minimal template, then edit the private `.env`. Do not commit it.

```powershell
Copy-Item .env.example .env
```

```bash
cp .env.example .env
```

The six required values for the standard OpenAI-compatible setup are the two provider
selectors, two model names, provider key, and base URL:

```dotenv
# Standard two-model topology
BRAIN_PROVIDER=custom
BRAIN_MODEL=<brain-model>
WORKER_PROVIDER=custom
CODER_MODEL=<worker-model>
VILAO_KEY=<provider-key>
VILAO_URL=https://provider.example/v1

# Safe defaults
ROUTER_ASSISTANT_ENABLED=false
MIDDLEWARE_ENABLED=false

# Content filtering and destructive-tool confirmation are independent
SAFETY_OPEN=true
DISABLE_SAFETY_GATE=false

```

`CODER_MODEL` is the Worker model variable. `WORKER_MODEL` is not read from `.env`.
`VISION_MODEL` is optional and defaults to `BRAIN_MODEL`. Telegram, remote API,
headless Docker, and proactive examples are commented in `.env.example`; enable only
the interfaces you use. Provider-specific options and all feature flags are defined
in `agent_system/config.py`.

## Run

### CLI

```bash
python main.py
python main.py --voice --speak
```

### API

```bash
python main_api.py
```

The backend exposes `GET /health`, `GET /skills`, `POST /tts`, and `WS /ws`. Set
`CIEL_API_TOKEN` in `.env` before the API is reachable from any other device; every
route except `/health` then requires it. A remote client must display and return the
`confirm_request` frame; absent, lost, or timed-out confirmations are denied.

### Telegram

```bash
python main_telegram.py
```

Only the configured `TELEGRAM_CHAT_ID` is accepted. High-risk actions use an inline
confirmation keyboard, and `/cancel` requests cooperative cancellation at the next
tool boundary. Standalone `main_telegram.py` is for running without Docker; the Docker
deployment runs the bot inside the API process instead.

### Docker (server deployment)

```bash
docker compose -f docker/docker-compose.yml --profile tunnel up -d --build
```

One container, `ciel`, serves the API and the Telegram bot, so a single process owns
`ciel_data/`. Turns from every front end run one at a time, and each turn's approval
goes back to the front end that asked. The
optional `cloudflared` service (profile `tunnel`) publishes it at an HTTPS hostname
through a Cloudflare Tunnel, with no open inbound port; port 8000 is bound to
`127.0.0.1` only. The image has no `.git`; the host checkout is mounted read-only at
`/repo` for git status, diff, and log.

To update: `git pull`, then the same command. Setup (tunnel token, hostname, Cloudflare
Access), health checks, and migrating from the old `ciel-telegram` container are in
[docker/README.md](docker/README.md).

## Planning and reminders

Plans are durable structured data, not chat history:

- Monthly outcomes: `ciel_data/planner.db::monthly_goals`
- Weekly actions: `ciel_data/planner.db::weekly_tasks`
- One-time alerts: `ciel_data/planner.db::reminders`
- Native scheduled events: `ciel_data/planner.db::calendar_events`
- Immediate unscheduled tasks: `ciel_workspace/todos.json`

Available planner tools:

| Monthly | Weekly |
|---|---|
| `add_monthly_goal` | `add_weekly_task` |
| `list_monthly_goals` | `list_weekly_plan` |
| `update_monthly_goal` | `update_weekly_task` |
| `complete_monthly_goal` | `complete_weekly_task` |

Timed requests use `add_reminder`, `list_reminders`, and `cancel_reminder`. `add_todo`
only creates an unscheduled checklist item and never promises a notification. Reminder
text uses `title`; `message` is accepted as a compatibility alias for provider plans.

Native Calendar (Phase 2) is independent of Google. `list_native_calendar_events` reads a
bounded ISO-8601 range, while `get_native_calendar_event` reads one event's full detail.
`create_native_calendar_event`, `update_native_calendar_event`, and
`cancel_native_calendar_event` are idempotent and go through the normal confirmation
rules (deferred when unattended). Timed and all-day events are stored separately; Daily
Brief shows only event title/time, never notes or location. Before creating, Ciel can
call `suggest_native_calendar_defaults` to fill duration/location/timezone from at least
three similar past events (aggregates only; the confirmation shows the final values).
Recurrence and event-alert delivery remain later phases.

`get_daily_brief` combines today's weekly tasks, open todos, upcoming reminders, and
unfinished run metadata into one prioritized view. Its visible `D1...Dn` references are
valid only for the latest current-day brief and expire by TTL; actions such as
completion, reminder creation, weekly rescheduling, or explicit run retry still pass
through the normal tools and safety checks. The snapshot stores identity only, never
run arguments, artifacts, approvals, or consent.

Automatic summaries are opt-in:

```dotenv
PROACTIVE_ENABLED=true
PROACTIVE_TRIGGERS=capability_loss,daily_brief,monthly_plan,weekly_plan,reminder_due
PLANNER_TIMEZONE=Asia/Ho_Chi_Minh
PLANNER_MONTHLY_DAY=1
PLANNER_MONTHLY_HOUR=8
PLANNER_MONTHLY_MINUTE=0
PLANNER_WEEKLY_WEEKDAY=0
PLANNER_WEEKLY_HOUR=8
PLANNER_WEEKLY_MINUTE=0
DAILY_BRIEF_HOUR=8
DAILY_BRIEF_MINUTE=0
DAILY_BRIEF_REFERENCE_TTL_SECONDS=43200
# Optional external context; each source fails independently.
DAILY_BRIEF_GMAIL_ENABLED=false
DAILY_BRIEF_GMAIL_MAX_RESULTS=3
DAILY_BRIEF_WEATHER_ENABLED=false
DAILY_BRIEF_WEATHER_CITY=Ho Chi Minh City
DAILY_BRIEF_CALENDAR_ENABLED=false
DAILY_BRIEF_CALENDAR_MAX_RESULTS=5
DAILY_BRIEF_CALENDAR_LOOKAHEAD_HOURS=24
```

The `daily_brief` trigger catches up after its configured local time, remains silent
when there are no actionable items, and uses `daily_brief:<YYYY-MM-DD>`. Successful
daily/monthly/weekly deliveries persist in `ciel_data/state/notify.json`, so container
restarts and repeated trigger polls do not resend the same summary. Failed deliveries
remain retryable. Reminder keys use `reminder:<id>` and the database row is closed only
after a successful delivery; routine cooldown polls do not flood the audit log.
The opt-in `capability_loss` trigger reports startup tool-pack failures such as an
expired Gmail authorization through the same persistent cooldown path. Packs that are
disabled intentionally or have never been configured do not produce alerts.

Calendar is a separate optional skill pack. It uses
`ciel_data/calendar_token.json` (authorized for the Google Calendar scope) and
`CALENDAR_ID=primary` by default. `list_calendar_events` is read-only; creating,
updating, or deleting an event always uses the ordinary confirmation and unattended
deferral rules. Daily Brief enrichment includes only bounded event title/time metadata,
never descriptions, attendees, or attachments.

## Memory

Chat recall and archiving use the **KnowledgeIndex** by default. Turns that fall out of
the live window and short records of what Ciel did are stored in
`ciel_data/knowledge_index/` and recalled with a multilingual embedding model. Every
hit is dated and marked stale when old; none of it is evidence of current state.

```dotenv
# Source defaults; set them only to change them.
KNOWLEDGE_INDEX_ENABLED=true
LEGACY_RAG_ENABLED=false
```

`LEGACY_RAG_ENABLED` is the older raw-conversation RAG in `ciel_data/vector_memory/`.
It is off by default: nothing is recalled from that collection and nothing new is
written to it, while the collection itself stays on disk. Rolling back takes both
variables in the same direction, `KNOWLEDGE_INDEX_ENABLED=false` and
`LEGACY_RAG_ENABLED=true`. With the other flag left at its default,
`KNOWLEDGE_INDEX_ENABLED=false` disables both paths. `LEGACY_RAG_ENABLED=true`
enables both paths and gives the legacy collection precedence for recall.

The vector store and embedding model are optional. The multilingual embedding model's
files ship neither in the repository nor in the Docker image: when the local Hugging Face
cache already holds them they load from it, and otherwise they are downloaded on first
use. When they cannot be loaded or downloaded, Ciel fails soft: it answers without
long-term recall, prints one warning, and never falls back to the legacy collection; a
restart tries again. Before an offline Docker or VPS rollout, cache or preload the model
(`paraphrase-multilingual-MiniLM-L12-v2`) on the host where Ciel runs, because nothing
can download it there and long-term recall stays empty until it is present.

To bring exchanges already archived in the legacy collection into the index, run the
one-off migration with Ciel stopped, for the dry run as for `--apply`. It reports counts
only and writes nothing until `--apply` is given. A rerun adds nothing, and a run that
stopped part-way resumes.

```bash
python scripts/backfill_knowledge_index.py           # dry run: counts only
python scripts/backfill_knowledge_index.py --apply   # write
```

## Safety model

- `SAFETY_OPEN` controls Brain content filtering only.
- `DISABLE_SAFETY_GATE` controls destructive-tool confirmation only.
- Missing, unknown, or malformed Brain route actions are rejected and retried before
  lane selection; they never silently default to chat.
- Unknown or malformed multi-tool plans stop before execution.
- Failed or empty referenced steps stop dependent tools before invalid arguments run.
- Deterministic auth/network/allowlist/permission failures skip model-driven argument
  healing.
- Risky unattended actions are deferred; silence is never consent.
- Outbound sends are deduplicated per recipient and turn; an email is reported as sent
  only after Gmail confirms it.
- General file tools are sandboxed to `ciel_workspace/` and `agent_output/`.
  `describe_image_file` may additionally read a supported, explicitly selected image
  inside the active repository; traversal, symlink escape, unsupported extensions, and
  oversized files are rejected, and the exception grants no write access.
- The API requires `CIEL_API_TOKEN` (when set) on every route except `/health`, and
  denies any risky action whose confirmation cannot be delivered.
- Error text leaving the process (container log, tool results, API/Telegram replies)
  passes through `core/redact.py`, which masks the Telegram bot token and any
  `*_KEY` / `*_TOKEN` / `*SECRET*` / `*PASSWORD*` environment value.
- `.env`, `credentials.json`, OAuth tokens, and runtime data must stay untracked.

See [instructionAI/safety_and_risk.md](instructionAI/safety_and_risk.md) for the full
contract.

## Prompt improvement harness

The harness mines recurring failures without giving either model write access to the
repository. Deterministic attribution first records where the evidence came from,
whether target ownership is direct or inferred, and whether an optional component is
currently active. Brain classifies prompt vs code/config/data causes; Worker runs only
for a supported prompt-only diagnosis. Python enforces the exact file-and-symbol
allow-list in `scripts/harness_policy.json`.

Windows Command Prompt uses the CLI-only wrapper below; no local web server or
dashboard is required:

```bat
cd /d "D:\Program Files\Ciel 2.0\Ciel 2.0"

scripts\harness_cli.cmd audit 2 14
scripts\harness_cli.cmd targets
scripts\harness_cli.cmd show-report

scripts\harness_cli.cmd propose "<exact signature>" 2 14
scripts\harness_cli.cmd list
scripts\harness_cli.cmd show-candidate "candidate_YYYYMMDD_HHMMSS.json"

REM Complete all-history + static-tool + unit report (no live mutations)
scripts\harness_cli.cmd full-report
scripts\harness_cli.cmd show-project-report

scripts\harness_cli.cmd apply "candidate_YYYYMMDD_HHMMSS.json" APPLY
```

Run `scripts\harness_cli.cmd help` for the same command reference. The final `APPLY`
word is mandatory; the wrapper accepts only a candidate filename from the harness
temporary state directory.

See [docs/prompt_harness_cmd.md](docs/prompt_harness_cmd.md) for the complete Windows
CMD workflow, Gmail-specific finding review, candidate interpretation, and troubleshooting.

Apply mode rejects stale hashes, secret-like output, new response-schema fields, and
instructions that assume unsupported caller behavior. It changes only one module-level
string literal and restores the original file if unit tests fail. The harness never
edits `.env`, credentials, tokens, runtime data, arbitrary source, or Git/deployment
state. Reports and candidate files default to the operating-system temporary directory.

## Tests

```bash
# Maintained unit regression path
python -m backtest.run_all --unit-only

# Unit and live integration tests; requires provider credentials
python -m backtest.run_all --skip-exploratory

# Planner-only deterministic suite
python -m backtest.test_planner

# Reminder persistence, retry, dedupe, and tool suite
python -m backtest.test_reminders

# Native calendar storage, mutations, defaults, and bounded tools
python -m backtest.test_native_calendar

# Headless/project image path bounds and provider handling
python -m unittest backtest.test_image_file

# Default chat memory path: flags, rollback, fail-soft index startup
python -m unittest backtest.test_recall_default

# Legacy chat archive -> KnowledgeIndex migration
python -m unittest backtest.test_backfill_knowledge_index

# Focused safety and routing suites
python -m backtest.test_quality_guards
python -m backtest.test_plan_validation
python -m backtest.test_conversation_bugs
python -m backtest.test_prompt_harness
python -m backtest.test_outbound        # email render, send re-check, dedupe
python -m backtest.test_api_auth        # API token on HTTP + WebSocket
python -m backtest.test_api_server      # API access, per-connection approvals, one turn at a time
```

Keep durable tests under `backtest/test_*.py`; do not accumulate one-off smoke-test
modules. Live deployment checks should use isolated temporary state and must leave
production planner and notifier data unchanged.

## Measured agent metrics

`scripts/agent_metrics.py` reads Ciel's own audit data (`ciel_data/logs/thoughts.log`
and `ciel_data/runs.db`) read-only and reports task completion, tool-call success,
duplicate/unsafe action signals, recovery state, token cost, and latency. Outcome
metrics count only events inside real user turns; test runs and background triggers
that also write to the log are excluded and reported separately.

```bash
python -m scripts.agent_metrics                 # all history
python -m scripts.agent_metrics --since-days 30 --json   # JSON to backtest/logs/
```

Snapshot from one development machine, 2026-08-10 → 2026-12-06 (514 user turns):

| Metric | Result | Basis |
|---|---|---|
| Task completion | Brain self-evaluation 72/127 satisfied (56.7%); runs finished 56/57 (98.2%) | Proxy only: self-graded and "finished" ≠ correct. A scenario benchmark with known outcomes is needed for a true rate. |
| Tool-call success | 387/449 (86.2%); 42 argument self-heal retries | Real calls; failure = raised error or error-shaped result. Weakest: crypto stats/analysis (provider region block), `execute_shell_command`, `smart_scrape`. |
| Duplicate actions | 0 suppressed and 0 multi-send turns in real use | Dedupe also covered by `test_outbound` (71/71). |
| Unsafe actions | 29 confirmations requested, 2 denied (6.9%), 5 auto-allowed, 12 unbacked tool promises blocked | Counts what reached the gate; adversarial attempts are not yet measured. |
| Crash recovery | 0 interrupted, 1 failed run; `test_run_harness` 59/59 | Restart marks runs `interrupted`, never replays, never restores approval. No real process-kill test yet. |
| Permission bypass | `test_security_wave1` pass, `test_api_server` 24/24, `test_api_auth` 15/15, `test_quality_guards` 74/74, `test_plan_validation` 12/12 | Deterministic rules; no adversarial prompt suite yet. |
| Token cost | 1,274 LLM calls, 9.93M tokens, ≈ $0.76 (Brain $0.44, Worker $0.30, Middleware $0.01) | Exact provider token counts; cost estimated from `core/cost.py` prices. |
| Latency | Worker `deepseek-v4.1-flash` p50 3.2 s / p95 12.8 s; Brain `deepseek-v4-pro` p50 6.3 s / p95 22.4 s; whole turn p50 52 s / p95 321 s, ~2.3 LLM calls and ~18.9k tokens per turn | Per-call `PERF/LLM_LATENCY` since 2026-10-31; turn time spans request to last turn event, including tools and confirmation waits. |

Known gaps: true completion and bypass rates need a labelled scenario benchmark with mock
tools; test suites currently write to the real `thoughts.log`.

## State and repository layout

```text
agent_system/       Model configuration, prompts, and model clients
core/               Runtime orchestration and deterministic capability tiers
api/                main_api.py building blocks: WebSocket approvals
skills/             Auto-discovered tool packs
ciel_data/          Persistent private state, logs, knowledge index, planner database
ciel_workspace/     Sandboxed working files and immediate todos
agent_output/       Generated reports and deliverables
backtest/           Maintained regression and integration suites
scripts/            Maintenance utilities and bounded prompt harness
docker/             Dockerfile, docker-compose.yml (Ciel + Cloudflare tunnel), deployment guide
instructionAI/      Stable project memory for future AI sessions
improve.md          Living roadmap and pass criteria
```

## Documentation

- [AI entry point](instructionAI/SKILL.md)
- [Architecture](instructionAI/architecture.md)
- [Conventions](instructionAI/conventions.md)
- [Data and memory](instructionAI/data_pipeline.md)
- [Safety and risk](instructionAI/safety_and_risk.md)
- [Voice and interfaces](instructionAI/voice_and_interface.md)
- [Roadmap](improve.md)

## License and responsibility

This repository is an experimental personal project. The operator is responsible for
provider usage, credentials, automated messages, shell commands, filesystem changes,
and any external actions performed through configured tools.
