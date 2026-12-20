#!/usr/bin/env python3
"""Offline benchmark harness (issue #43 item 6).

Measures what can be measured without a live Windows desktop and records
raw runs as JSON.  It deliberately separates three kinds of number:

- ``measured``: pure-logic hot paths timed on this machine (snapshot
  node conversion + top-layer ordering + rendering, label
  normalization, call-ledger bookkeeping/rendering);
- ``simulated``: decision logic driven by a fake clock/signature
  sequence (reaction wait) and the default call-ledger phase-split
  fixture.  Simulated elapsed times are scenario inputs, not evidence
  about a real app;
- ``supplied``: a call-ledger phase split aggregated from records the
  operator saved from a real server (``--ledger-json``), using the #42
  ``gate_wait_seconds`` vs ``handler_seconds`` split.  That is the
  server-side timing source for live runs; this harness never invents
  live numbers when no records are supplied.

Usage:
    python scripts/bench_offline.py \
        --output benchmarks/raw/2026-12-20-offline.json \
        --render benchmarks/BENCHMARKS.md
    python scripts/bench_offline.py --quick            # small CI-sized run
    python scripts/bench_offline.py --ledger-json control-status.json \
        --output benchmarks/raw/live-ledger.json --render benchmarks/BENCHMARKS.md
    python scripts/bench_offline.py --render-only benchmarks/raw/x.json \
        --render benchmarks/BENCHMARKS.md

Raw format: schema_version 1 JSON with ``environment``, ``results``
(each: name, kind, median_ms, p95_ms, min_ms, repeats, details),
``phase_split`` (record count + gate/handler aggregates in seconds),
and ``constants_audit`` (executor constants cross-checked against
freefall's measured values, with keep/change decisions).  Timings are
comparable only on the same machine/Python; the environment block is
part of the record for that reason.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_pure_module(name: str, relative: str):
    """Load one pure-logic module by path.

    Importing through the package would execute
    ``infrastructure/__init__.py`` (starlette/auth/config) for the
    call ledger; the harness must run offline with only the standard
    library, so the four modules it measures are loaded directly and
    registered under their real names for their cross-imports.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_text = _load_pure_module(
    "agentic_windows_mcp.tree.text", "src/agentic_windows_mcp/tree/text.py")
_views = _load_pure_module(
    "agentic_windows_mcp.tree.views", "src/agentic_windows_mcp/tree/views.py")
_frame = _load_pure_module(
    "agentic_windows_mcp.desktop.frame_tracking",
    "src/agentic_windows_mcp/desktop/frame_tracking.py")
_load_pure_module(
    "agentic_windows_mcp.infrastructure.redact",
    "src/agentic_windows_mcp/infrastructure/redact.py")
_ledger = _load_pure_module(
    "agentic_windows_mcp.infrastructure.call_ledger",
    "src/agentic_windows_mcp/infrastructure/call_ledger.py")

clean_label_text = _text.clean_label_text
BoundingBox = _views.BoundingBox
Center = _views.Center
TreeElementNode = _views.TreeElementNode
TreeState = _views.TreeState
order_top_layer_first = _views.order_top_layer_first
wait_for_reaction = _frame.wait_for_reaction
CallLedger = _ledger.CallLedger

SCHEMA_VERSION = 1
RESULT_KINDS = {"measured", "simulated", "supplied"}


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[index]


def _timed(name: str, kind: str, fn, repeats: int) -> dict:
    samples = []
    details = {}
    for _ in range(repeats):
        start = time.perf_counter()
        details = fn() or {}
        samples.append((time.perf_counter() - start) * 1000.0)
    return {
        "name": name,
        "kind": kind,
        "median_ms": round(statistics.median(samples), 4),
        "p95_ms": round(_percentile(samples, 95), 4),
        "min_ms": round(min(samples), 4),
        "repeats": repeats,
        "details": details,
    }


# ---------------------------------------------------------------------------
# Pure-logic hot paths (measured)
# ---------------------------------------------------------------------------

_ROLES = ["button", "edit", "check box", "list item", "tab item", "hyperlink",
          "combo box", "radio button", "slider", "text"]


def _snapshot_fixture(size: int) -> list[dict]:
    rows = []
    for i in range(size):
        metadata = {}
        if i % 97 == 0:
            metadata = {
                "layer": "top",
                "dialog": "Confirm\u200b dialog",
                "ancestor": "Settings panel",
                "help": "Applies the change immediately",
            }
        elif i % 7 == 0:
            metadata = {"value": f"value {i}", "ancestor": "Main panel"}
        rows.append({
            "name": f"Item\u200b {i}" if i % 11 == 0 else f"Item {i}",
            "control_type": _ROLES[i % len(_ROLES)],
            "window_name": "Bench window",
            "metadata": metadata,
            "x": 10 + (i % 80) * 12,
            "y": 10 + (i // 80) * 18,
        })
    return rows


def bench_snapshot_render(size: int, repeats: int) -> dict:
    rows = _snapshot_fixture(size)

    def run() -> dict:
        nodes = [
            TreeElementNode(
                bounding_box=BoundingBox(r["x"], r["y"], r["x"] + 80, r["y"] + 16, 80, 16),
                center=Center(r["x"] + 40, r["y"] + 8),
                name=r["name"],
                control_type=r["control_type"],
                window_name=r["window_name"],
                metadata=dict(r["metadata"]),
                runtime_id=(7, 8, size),
                window_handle=4242,
            )
            for r in rows
        ]
        state = TreeState(interactive_nodes=order_top_layer_first(nodes))
        text = state.interactive_elements_to_string()
        return {"nodes": size, "rendered_chars": len(text),
                "rendered_lines": text.count("\n") + 1}

    return _timed(f"snapshot_convert_order_render_{size}", "measured", run, repeats)


def bench_label_normalization(count: int, repeats: int) -> dict:
    labels = []
    for i in range(count):
        if i % 5 == 0:
            labels.append(f"Se\u200bnd {i}")
        elif i % 5 == 1:
            labels.append("Family \U0001f468\u200d\U0001f469\u200d\U0001f467 " + str(i))
        elif i % 5 == 2:
            labels.append(f"\u202eDelete {i}\u202c")
        else:
            labels.append(f"Ordinary label {i}")

    def run() -> dict:
        cleaned = [clean_label_text(label) for label in labels]
        return {
            "labels": count,
            "changed": sum(1 for a, b in zip(labels, cleaned) if a != b),
            "zwj_preserved": sum(1 for text in cleaned if "\u200d" in text),
        }

    return _timed("label_normalization", "measured", run, repeats)


def bench_call_ledger_bookkeeping(records: int, repeats: int) -> dict:
    def run() -> dict:
        ledger = CallLedger(max_records=records)
        for i in range(records):
            record = ledger.start(f"Tool{i % 9}")
            ledger.mark_running(record)
            ledger.finish(record, ok=i % 13 != 0,
                          error="boom" if i % 13 == 0 else None)
        summary = ledger.summary(limit=records)
        return {"records": records, "recent_rendered": len(summary["recent"])}

    return _timed("call_ledger_bookkeeping", "measured", run, repeats)


# ---------------------------------------------------------------------------
# Reaction-wait decision logic (simulated clock)
# ---------------------------------------------------------------------------

def bench_reaction_wait(repeats: int) -> list[dict]:
    scenarios = {
        # Signature changes on the second poll, then holds: returns at
        # the stability/min-wait floor, not the 0.5 s ceiling.
        "fast_reaction": ["base", "reacted", "reacted", "reacted", "reacted"],
        # Already in the target state: quiescent return at the floor.
        "quiescent": ["base"] * 8,
        # Keeps changing: the 0.5 s ceiling bounds the wait.
        "never_stable": [f"sig{i}" for i in range(40)],
    }
    results = []
    for name, sequence in scenarios.items():
        outcome = {}

        def run(sequence=sequence, outcome=outcome) -> dict:
            clock = [0.0]
            index = [0]

            def sample():
                value = sequence[min(index[0], len(sequence) - 1)]
                index[0] += 1
                return value

            result = wait_for_reaction(
                "base", sample,
                clock=lambda: clock[0],
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            )
            outcome.update({
                "simulated_elapsed_seconds": round(result.elapsed_seconds, 3),
                "polls": result.polls,
                "changed": result.changed,
                "stable": result.stable,
            })
            return dict(outcome)

        results.append(_timed(f"reaction_wait_{name}", "simulated", run, repeats))
    return results


# ---------------------------------------------------------------------------
# Call-ledger phase split (#42): supplied records or a labelled fixture
# ---------------------------------------------------------------------------

def extract_ledger_records(payload) -> list[dict]:
    """Accept a record list, a ledger summary, or a ControlStatus body."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        calls = payload.get("calls")
        if isinstance(calls, dict) and isinstance(calls.get("recent"), list):
            return extract_ledger_records(calls["recent"])
        if isinstance(calls, list):
            return extract_ledger_records(calls)
        if isinstance(payload.get("recent"), list):
            return extract_ledger_records(payload["recent"])
    return []


def _phase_aggregate(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "median_seconds": None, "p95_seconds": None,
                "max_seconds": None}
    return {
        "count": len(values),
        "median_seconds": round(statistics.median(values), 4),
        "p95_seconds": round(_percentile(values, 95), 4),
        "max_seconds": round(max(values), 4),
    }


def phase_split(records: list[dict], source: str) -> dict:
    gate = [float(r["gate_wait_seconds"]) for r in records
            if isinstance(r.get("gate_wait_seconds"), (int, float))]
    handler = [float(r["handler_seconds"]) for r in records
               if isinstance(r.get("handler_seconds"), (int, float))]
    return {
        "source": source,
        "records": len(records),
        "gate_wait_seconds": _phase_aggregate(gate),
        "handler_seconds": _phase_aggregate(handler),
    }


def simulated_ledger_records() -> list[dict]:
    """Deterministic fixture: gate wait small, handler dominates.

    Labelled simulated wherever it surfaces — these numbers describe
    the fixture, never a real server.
    """
    records = []
    for i in range(40):
        records.append({
            "tool": ["Click", "Snapshot", "Type", "PowerShell"][i % 4],
            "state": "completed",
            "gate_wait_seconds": round(0.002 + (i % 5) * 0.001, 3),
            "handler_seconds": round(0.05 + (i % 9) * 0.04, 3),
        })
    return records


# ---------------------------------------------------------------------------
# Executor constants cross-check (freefall measured values vs ours)
# ---------------------------------------------------------------------------

def constants_audit() -> list[dict]:
    return [
        {
            "name": "type_per_char",
            "current": "Desktop.type: SendKeys(interval=0.04, waitTime=0.05) per "
                       "character, plus 0.01 hotkey gap in SendKeys; nominal "
                       "~0.10 s/char for short/control-char text; plain text "
                       ">=20 chars pastes via clipboard instead",
            "freefall_reference": "15 ms/char typing gap measured on Windows 11 Notepad",
            "decision": "keep",
            "reason": "Local evidence, not vibes: the interval was already "
                      "raised 0.02 -> 0.04 after observed key loss, and the "
                      "scan-code queue drops characters on slower targets "
                      "(#10). Freefall's 15 ms is one app (Notepad) on one "
                      "machine; our short-text path must survive browsers/"
                      "consoles/IDEs. Long plain text already bypasses "
                      "per-key typing via paste.",
            "open_measurement": "Live A/B on a real PC: 0.015/0.02/0.04 "
                                "interval x Notepad/browser/IDE with Type "
                                "verify, counting dropped/duplicated chars "
                                "before any reduction.",
        },
        {
            "name": "shortcut_settle",
            "current": "Desktop.shortcut: SendKeys(interval=0.01) with the "
                       "default OPERATION_WAIT_TIME waitTime=0.5 s",
            "freefall_reference": "no directly comparable shortcut settle",
            "decision": "keep",
            "reason": "No offline evidence separates the 0.5 s settle from "
                      "app reaction time; shortening it blind risks acting "
                      "on a half-open menu/dialog.",
            "open_measurement": "Live: reaction-wait signature after "
                                "shortcuts vs the fixed 0.5 s, per app class.",
        },
        {
            "name": "operation_wait_time",
            "current": "OPERATION_WAIT_TIME = 0.5 s default waitTime for "
                       "Click/Move/SendKey/wheel; click down/up gap 0.05 s",
            "freefall_reference": "reaction-based waits instead of fixed settles",
            "decision": "keep",
            "reason": "Item 2 already converted the three input-chain "
                      "settles to a 0.5 s-ceiling reaction wait; the "
                      "remaining defaults are per-operation app-reaction "
                      "allowances with no offline measurement behind a "
                      "smaller value.",
            "open_measurement": "Live: ledger handler_seconds split by tool "
                                "plus reaction signatures to find which "
                                "operations actually need the full 0.5 s.",
        },
        {
            "name": "reaction_wait",
            "current": "timeout 0.5 s, poll 0.05 s, min wait 0.1 s, "
                       "stable-for 0.1 s (frame_tracking.wait_for_reaction)",
            "freefall_reference": "wait-for-screen-reaction with a ceiling",
            "decision": "keep",
            "reason": "Ceiling equals the fixed sleep it replaced, so the "
                      "worst case cannot regress; the simulated scenarios "
                      "in this harness pin the decision logic (fast/"
                      "quiescent return at the 0.1 s floor, never-stable "
                      "bounded at 0.5 s).",
            "open_measurement": "Live: signature sampling cost and real "
                                "reaction latencies per app; only then tune "
                                "poll/min/stable.",
        },
        {
            "name": "type_chunk_pause",
            "current": "48-char chunks, 0.08 s pause between chunks on the "
                       "SendKeys path",
            "freefall_reference": "none",
            "decision": "keep",
            "reason": "Added for observed input-queue overflow on "
                      "multi-hundred-character control-char text (#10); "
                      "no contrary measurement exists.",
            "open_measurement": "Covered by the type_per_char live A/B.",
        },
    ]


# ---------------------------------------------------------------------------
# Assembly, validation, rendering
# ---------------------------------------------------------------------------

def run_benchmarks(*, quick: bool = False, ledger_records=None,
                   commit: str | None = None) -> dict:
    sizes = (200, 800) if quick else (500, 2000)
    repeats = 3 if quick else 15
    results = [bench_snapshot_render(size, repeats) for size in sizes]
    results.append(bench_label_normalization(2000 if quick else 10000, repeats))
    results.append(bench_call_ledger_bookkeeping(64, repeats))
    results.extend(bench_reaction_wait(20 if quick else 200))
    if ledger_records is None:
        split = phase_split(simulated_ledger_records(), "simulated-fixture")
    else:
        split = phase_split(ledger_records, "supplied-ledger-records")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "offline",
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "machine": platform.machine(),
            "commit": commit,
        },
        "results": results,
        "phase_split": split,
        "constants_audit": constants_audit(),
    }
    validate_raw(payload)
    return payload


def validate_raw(payload: dict) -> None:
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported benchmark schema_version")
    if not isinstance(payload.get("environment"), dict):
        raise ValueError("raw benchmark missing environment")
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise ValueError("raw benchmark missing results")
    for result in results:
        if result.get("kind") not in RESULT_KINDS:
            raise ValueError(f"unknown result kind: {result.get('kind')!r}")
        for key in ("name", "median_ms", "p95_ms", "min_ms", "repeats", "details"):
            if key not in result:
                raise ValueError(f"result missing {key}: {result.get('name')}")
    split = payload.get("phase_split") or {}
    for key in ("source", "records", "gate_wait_seconds", "handler_seconds"):
        if key not in split:
            raise ValueError(f"phase_split missing {key}")
    if not isinstance(payload.get("constants_audit"), list):
        raise ValueError("raw benchmark missing constants_audit")


def render_markdown(payload: dict) -> str:
    validate_raw(payload)
    env = payload["environment"]
    lines = [
        "# Offline benchmarks",
        "",
        "Rendered by `scripts/bench_offline.py` from committed raw JSON "
        "(`benchmarks/raw/`). Do not edit numbers by hand — rerun the "
        "harness and re-render.",
        "",
        f"- Generated: {payload['generated_at']}",
        f"- Environment: {env.get('platform')} · Python {env.get('python')} · "
        f"{env.get('machine')}" + (f" · commit `{env['commit']}`" if env.get("commit") else ""),
        "- Kinds: **measured** = pure logic timed on that machine; "
        "**simulated** = fake-clock/fixture scenario (decision logic only, "
        "not live evidence); **supplied** = aggregated from operator-saved "
        "call-ledger records.",
        "",
        "## Results",
        "",
        "| Benchmark | Kind | Median ms | p95 ms | Min ms | Repeats | Details |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for result in payload["results"]:
        details = ", ".join(f"{k}={v}" for k, v in result["details"].items())
        lines.append(
            f"| {result['name']} | {result['kind']} | {result['median_ms']} | "
            f"{result['p95_ms']} | {result['min_ms']} | {result['repeats']} | {details} |"
        )
    split = payload["phase_split"]
    lines += [
        "",
        "## Call-ledger phase split (#42)",
        "",
        f"Source: `{split['source']}` · records: {split['records']}. "
        "`gate_wait_seconds` is gate entry → handler start; "
        "`handler_seconds` is handler start → terminal state. "
        + ("These are fixture numbers, not a live server."
           if split["source"] == "simulated-fixture"
           else "Aggregated from supplied live records."),
        "",
        "| Phase | Count | Median s | p95 s | Max s |",
        "|---|---:|---:|---:|---:|",
    ]
    for phase in ("gate_wait_seconds", "handler_seconds"):
        agg = split[phase]
        lines.append(
            f"| {phase} | {agg['count']} | {agg['median_seconds']} | "
            f"{agg['p95_seconds']} | {agg['max_seconds']} |"
        )
    lines += [
        "",
        "## Executor constants audit",
        "",
        "Cross-checked against freefall's measured values (issue #43). "
        "A constant changes only with measurement evidence; anything "
        "unproven offline stays an open live-measurement item.",
        "",
        "| Constant | Current | Freefall reference | Decision | Reason | Open measurement |",
        "|---|---|---|---|---|---|",
    ]
    for item in payload["constants_audit"]:
        lines.append(
            f"| {item['name']} | {item['current']} | {item['freefall_reference']} | "
            f"**{item['decision']}** | {item['reason']} | {item['open_measurement']} |"
        )
    lines += [
        "",
        "## Reproduce",
        "",
        "```",
        "python scripts/bench_offline.py --output benchmarks/raw/<date>-offline.json \\",
        "    --render benchmarks/BENCHMARKS.md",
        "python scripts/bench_offline.py --quick   # CI-sized run, JSON to stdout",
        "```",
        "",
        "Live phase-split runs: save a ControlStatus body (or its `calls` "
        "block) and pass `--ledger-json <file>`; the same renderer then "
        "aggregates real `gate_wait_seconds`/`handler_seconds` instead of "
        "the simulated fixture.",
        "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true",
                        help="small sizes/repeats (CI smoke run)")
    parser.add_argument("--output", help="write raw JSON here (default: stdout)")
    parser.add_argument("--render", help="write rendered BENCHMARKS.md here")
    parser.add_argument("--render-only", metavar="RAW_JSON",
                        help="render an existing raw JSON file instead of running")
    parser.add_argument("--ledger-json",
                        help="ControlStatus/ledger JSON with real phase-split records")
    parser.add_argument("--commit", help="commit the measured code corresponds to")
    args = parser.parse_args(argv)

    if args.render_only:
        payload = json.loads(Path(args.render_only).read_text(encoding="utf-8"))
        markdown = render_markdown(payload)
        if args.render:
            Path(args.render).write_text(markdown, encoding="utf-8")
        else:
            print(markdown)
        return 0

    ledger_records = None
    if args.ledger_json:
        ledger_records = extract_ledger_records(
            json.loads(Path(args.ledger_json).read_text(encoding="utf-8"))
        )
        if not ledger_records:
            parser.error(f"no ledger records found in {args.ledger_json}")
    payload = run_benchmarks(quick=args.quick, ledger_records=ledger_records,
                             commit=args.commit)
    raw = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(raw, encoding="utf-8")
    else:
        print(raw, end="")
    if args.render:
        Path(args.render).write_text(render_markdown(payload), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
