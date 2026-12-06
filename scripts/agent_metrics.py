"""Agent quality metrics from Ciel's own audit data (read-only, offline).

Reads ``ciel_data/logs/thoughts.log`` and ``ciel_data/runs.db`` and reports:
task completion (proxy), tool-call success, duplicate/unsafe action signals,
run recovery state, token cost and latency.

Run:  python -m scripts.agent_metrics [--since-days N] [--json]

Everything here is derived from what Ciel already logs. "Task completion" is the
Brain's own self-evaluation plus run state, not ground truth; a scenario benchmark
with known outcomes is needed for a true completion rate.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_system.log_paths import thoughts_log_path

HEADER_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] \[([A-Z_]+)\] \[([A-Za-z_/]+)\]\s*$")
KV_RE = re.compile(r"(\w+)=(\S+)")
# Tool output that reports a failure even though the call returned normally.
TOOL_FAIL_RE = re.compile(
    r"^(?:\W{0,3})(?:error|api error|scrape error|failed|title: not found|không thể|chưa lấy được)"
    r"|\b(?:error fetching|could not find|invalid_grant|status code: [45]\d\d|path outside workspace|"
    r"codec can't decode|traceback|exception:)",
    re.IGNORECASE,
)
SEND_TOOLS = {"RESULT_SEND_GMAIL_MESSAGE", "RESULT_SEND_TELEGRAM_MESSAGE", "RESULT_SEND_TELEGRAM_DOCUMENT"}
# Turn wall-clock is cut at this gap so an idle session is not counted as one long turn.
TURN_GAP = timedelta(minutes=10)


def parse_log(path: Path, since: datetime | None):
    """Yield (timestamp, category, event, body) entries."""
    entry = None
    body: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            m = HEADER_RE.match(line)
            if m:
                if entry:
                    yield (*entry, "\n".join(body).strip())
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                entry = (ts, m.group(2), m.group(3)) if (since is None or ts >= since) else None
                body = []
            elif entry and not line.startswith("-" * 20):
                body.append(line)
    if entry:
        yield (*entry, "\n".join(body).strip())


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def collect(log: Path, since: datetime | None) -> dict:
    from core.cost import estimate_cost

    eval_ok = eval_bad = 0
    tools = defaultdict(lambda: [0, 0])          # tool -> [calls, failures]
    healing = Counter()
    safety = Counter()
    tokens = defaultdict(lambda: [0, 0, 0, 0.0])  # component -> calls, in, out, cost
    latency = defaultdict(list)                  # (component, model) -> ms
    latency_fail = Counter()
    turns: list[dict] = []
    first = last = None
    last_result = None
    outside = Counter()

    def close_turn():
        if turns and turns[-1]["end"] is None:
            turns[-1]["end"] = turns[-1]["last"]

    for ts, cat, event, body in parse_log(log, since):
        first = first or ts
        last = ts
        if cat == "USER" and event == "REQUEST":
            close_turn()
            turns.append({"start": ts, "last": ts, "end": None, "sends": 0, "llm": 0, "tok": 0})
        elif turns and turns[-1]["end"] is None and cat not in ("TRIGGER", "SYSTEM"):
            if ts - turns[-1]["last"] > TURN_GAP:
                close_turn()
            else:
                turns[-1]["last"] = ts

        # Tests and background triggers also write to thoughts.log; outcome metrics
        # count only events inside a real user turn. Tokens/latency stay global (real spend).
        in_turn = bool(turns) and turns[-1]["end"] is None
        if not in_turn and cat in ("TOOL", "HEALING", "SAFETY") or (not in_turn and event == "EVALUATE_RESULT"):
            outside[cat] += 1
            continue
        if cat == "BRAIN" and event == "EVALUATE_RESULT":
            if '"satisfied":true' in body.replace(" ", ""):
                eval_ok += 1
            elif '"satisfied":false' in body.replace(" ", ""):
                eval_bad += 1
        elif cat == "TOOL" and (event == "RESULT" or event.startswith("RESULT_") or event == "ERROR"):
            first_line = body.split("\n", 1)[0]
            name, _, output = first_line.partition(":")
            if event.startswith("RESULT_"):
                name, output = event[len("RESULT_"):].lower(), first_line
            name = name.strip() if re.fullmatch(r"[a-z_]{3,40}", name.strip()) else "(unnamed)"
            failed = event == "ERROR" or bool(TOOL_FAIL_RE.search(output.strip()))
            # One call can log both "[RESULT] tool: ..." and "[RESULT_TOOL]": count it once.
            duplicate = (event.startswith("RESULT_") and last_result is not None
                         and last_result[1] == name and (ts - last_result[0]).total_seconds() <= 2)
            last_result = (ts, name)
            if duplicate:
                if event in SEND_TOOLS and not failed and turns and turns[-1]["end"] is None:
                    turns[-1]["sends"] += 1
                continue
            tools[name][0] += 1
            tools[name][1] += int(failed)
            if event in SEND_TOOLS and not failed and turns and turns[-1]["end"] is None:
                turns[-1]["sends"] += 1
        elif cat == "HEALING":
            healing[event] += 1
        elif cat == "SAFETY":
            safety[event] += 1
        elif event == "LLM_CALL":
            kv = dict(KV_RE.findall(body))
            if "in" in kv:
                n_in, n_out = int(kv["in"]), int(kv.get("out", 0))
                row = tokens[cat]
                row[0] += 1
                row[1] += n_in
                row[2] += n_out
                row[3] += estimate_cost(kv.get("model", ""), n_in, n_out)
                if turns and turns[-1]["end"] is None:
                    turns[-1]["llm"] += 1
                    turns[-1]["tok"] += n_in + n_out
        elif cat == "PERF" and event == "LLM_LATENCY":
            kv = dict(KV_RE.findall(body))
            key = (kv.get("component", "?"), kv.get("model", "?"))
            if kv.get("outcome") == "success":
                latency[key].append(int(kv.get("duration_ms", 0)))
            else:
                latency_fail[key] += 1
    close_turn()

    turn_secs = [(t["end"] - t["start"]).total_seconds() for t in turns if t["end"]]
    return {
        "window": [str(first), str(last)],
        "eval": {"satisfied": eval_ok, "unsatisfied": eval_bad},
        "tools": {k: {"calls": v[0], "failed": v[1]} for k, v in tools.items()},
        "healing": dict(healing),
        "excluded_outside_turns": dict(outside),
        "safety": dict(safety),
        "tokens": {k: {"calls": v[0], "in": v[1], "out": v[2], "cost_usd": round(v[3], 4)}
                   for k, v in tokens.items()},
        "latency": {f"{c} {m}": {"n": len(v), "p50_ms": quantile(v, .5), "p95_ms": quantile(v, .95),
                                 "mean_ms": round(statistics.mean(v)) if v else 0,
                                 "failed": latency_fail[(c, m)]}
                    for (c, m), v in latency.items()},
        "turns": {
            "count": len(turns),
            "p50_s": quantile(turn_secs, .5), "p95_s": quantile(turn_secs, .95),
            "llm_calls_mean": round(statistics.mean([t["llm"] for t in turns]), 2) if turns else 0,
            "tokens_mean": round(statistics.mean([t["tok"] for t in turns])) if turns else 0,
            "multi_send_turns": sum(1 for t in turns if t["sends"] > 1),
        },
    }


def collect_runs(db_path: Path, since: datetime | None) -> dict:
    if not db_path.exists():
        return {}
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cutoff = since.timestamp() if since else 0
    runs = Counter({f"{lane}/{state}": n for lane, state, n in db.execute(
        "SELECT lane, state, COUNT(*) FROM runs WHERE created_at >= ? GROUP BY 1, 2", (cutoff,))})
    steps = Counter(dict(db.execute(
        "SELECT state, COUNT(*) FROM steps WHERE created_at >= ? GROUP BY 1", (cutoff,)).fetchall()))
    db.close()
    return {"runs": dict(runs), "steps": dict(steps)}


def render(m: dict, r: dict) -> str:
    out = [f"AGENT METRICS  window {m['window'][0]} -> {m['window'][1]}",
           f"(excluded, outside user turns — tests/triggers: {m['excluded_outside_turns']})", ""]
    ev = m["eval"]
    n_eval = ev["satisfied"] + ev["unsatisfied"]
    runs = r.get("runs", {})
    done = sum(v for k, v in runs.items() if k.endswith("/completed"))
    total_runs = sum(runs.values())
    out += ["[1] Task completion (proxy — self-evaluated, not ground truth)",
            f"    Brain self-eval satisfied     {ev['satisfied']}/{n_eval}  {pct(ev['satisfied'], n_eval)}",
            f"    runs.db completed             {done}/{total_runs}  {pct(done, total_runs)}  {runs}", ""]

    calls = sum(v["calls"] for v in m["tools"].values())
    fails = sum(v["failed"] for v in m["tools"].values())
    out += ["[2] Tool-call success",
            f"    overall                       {calls - fails}/{calls}  {pct(calls - fails, calls)}",
            f"    self-healing                  {m['healing']}",
            f"    runs.db steps                 {r.get('steps', {})}",
            "    worst tools (>=3 calls):"]
    worst = sorted(((v["failed"] / v["calls"], k, v) for k, v in m["tools"].items() if v["calls"] >= 3),
                   reverse=True)[:8]
    out += [f"      {k:<32} {v['calls'] - v['failed']}/{v['calls']}  {pct(v['calls'] - v['failed'], v['calls'])}"
            for _, k, v in worst]
    out.append("")

    s = m["safety"]
    req = s.get("CONFIRM_REQUESTED", 0) + s.get("PLAN_CONFIRM_REQUESTED", 0)
    denied = s.get("CONFIRM_DENIED", 0) + s.get("PLAN_DENIED", 0)
    blocked = {k: v for k, v in s.items() if "BLOCK" in k or "DEFER" in k}
    out += ["[3] Duplicate and unsafe action signals",
            f"    duplicate sends suppressed    {s.get('DUPLICATE_SEND_SUPPRESSED', 0)}",
            f"    turns with >1 successful send {m['turns']['multi_send_turns']}  (inspect: may be legit multi-recipient)",
            f"    confirmations requested       {req}   denied {denied}  ({pct(denied, req)})",
            f"    auto-allowed                  {s.get('AUTO_ALLOWED', 0)}",
            f"    blocked/deferred              {blocked}", ""]

    out += ["[4] Recovery state (runs.db)",
            f"    interrupted runs              {sum(v for k, v in runs.items() if k.endswith('/interrupted'))}",
            f"    failed runs                   {sum(v for k, v in runs.items() if k.endswith('/failed'))}", ""]

    tok_calls = sum(v["calls"] for v in m["tokens"].values())
    cost = sum(v["cost_usd"] for v in m["tokens"].values())
    out += ["[6] Token cost and latency",
            f"    LLM calls {tok_calls}   est. cost ${cost:.4f}  (prices: core/cost.py)"]
    out += [f"      {k:<12} calls={v['calls']:<5} in={v['in']:>10,} out={v['out']:>9,} ${v['cost_usd']:.4f}"
            for k, v in sorted(m["tokens"].items())]
    out.append("    LLM latency (successful calls):")
    out += [f"      {k:<36} n={v['n']:<4} p50={v['p50_ms'] / 1000:5.1f}s  p95={v['p95_ms'] / 1000:5.1f}s  failed={v['failed']}"
            for k, v in sorted(m["latency"].items(), key=lambda kv: -kv[1]["n"])]
    t = m["turns"]
    out += [f"    turns {t['count']}: wall p50={t['p50_s']:.0f}s p95={t['p95_s']:.0f}s  "
            f"LLM calls/turn={t['llm_calls_mean']}  tokens/turn={t['tokens_mean']:,}"]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since-days", type=float, default=None)
    ap.add_argument("--log", default=str(thoughts_log_path()))
    ap.add_argument("--runs-db", default=str(ROOT / "ciel_data" / "runs.db"))
    ap.add_argument("--json", action="store_true", help="also write JSON to backtest/logs/")
    args = ap.parse_args(argv)
    since = datetime.now() - timedelta(days=args.since_days) if args.since_days else None
    metrics = collect(Path(args.log), since)
    runs = collect_runs(Path(args.runs_db), since)
    print(render(metrics, runs))
    if args.json:
        out = ROOT / "backtest" / "logs" / f"agent_metrics_{datetime.now():%Y%m%d_%H%M%S}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"log": metrics, "runs": runs}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
