# Offline benchmarks

Rendered by `scripts/bench_offline.py` from committed raw JSON (`benchmarks/raw/`). Do not edit numbers by hand — rerun the harness and re-render.

- Generated: 2026-12-20T15:25:34Z
- Environment: Linux-7.0.0-58-generic-x86_64-with-glibc2.39 · Python 3.14.7 · x86_64 · commit `a026890404a33dfb0de1f1ddb50eacb81cab436d`
- Kinds: **measured** = pure logic timed on that machine; **simulated** = fake-clock/fixture scenario (decision logic only, not live evidence); **supplied** = aggregated from operator-saved call-ledger records.

## Results

| Benchmark | Kind | Median ms | p95 ms | Min ms | Repeats | Details |
|---|---|---:|---:|---:|---:|---|
| snapshot_convert_order_render_500 | measured | 7.1358 | 7.8187 | 6.5465 | 15 | nodes=500, rendered_chars=31677, rendered_lines=501 |
| snapshot_convert_order_render_2000 | measured | 28.2168 | 32.6524 | 27.6378 | 15 | nodes=2000, rendered_chars=130331, rendered_lines=2001 |
| label_normalization | measured | 41.931 | 51.1141 | 41.0749 | 15 | labels=10000, changed=4000, zwj_preserved=2000 |
| call_ledger_bookkeeping | measured | 0.4742 | 0.8515 | 0.4305 | 15 | records=64, recent_rendered=64 |
| reaction_wait_fast_reaction | simulated | 0.0046 | 0.008 | 0.0043 | 200 | simulated_elapsed_seconds=0.15, polls=4, changed=True, stable=True |
| reaction_wait_quiescent | simulated | 0.004 | 0.0048 | 0.0038 | 200 | simulated_elapsed_seconds=0.1, polls=3, changed=False, stable=True |
| reaction_wait_never_stable | simulated | 0.0092 | 0.0178 | 0.0088 | 200 | simulated_elapsed_seconds=0.5, polls=12, changed=True, stable=False |

## Call-ledger phase split (#42)

Source: `simulated-fixture` · records: 40. `gate_wait_seconds` is gate entry → handler start; `handler_seconds` is handler start → terminal state. These are fixture numbers, not a live server.

| Phase | Count | Median s | p95 s | Max s |
|---|---:|---:|---:|---:|
| gate_wait_seconds | 40 | 0.004 | 0.006 | 0.006 |
| handler_seconds | 40 | 0.19 | 0.37 | 0.37 |

## Executor constants audit

Cross-checked against freefall's measured values (issue #43). A constant changes only with measurement evidence; anything unproven offline stays an open live-measurement item.

| Constant | Current | Freefall reference | Decision | Reason | Open measurement |
|---|---|---|---|---|---|
| type_per_char | Desktop.type: SendKeys(interval=0.04, waitTime=0.05) per character, plus 0.01 hotkey gap in SendKeys; nominal ~0.10 s/char for short/control-char text; plain text >=20 chars pastes via clipboard instead | 15 ms/char typing gap measured on Windows 11 Notepad | **keep** | Local evidence, not vibes: the interval was already raised 0.02 -> 0.04 after observed key loss, and the scan-code queue drops characters on slower targets (#10). Freefall's 15 ms is one app (Notepad) on one machine; our short-text path must survive browsers/consoles/IDEs. Long plain text already bypasses per-key typing via paste. | Live A/B on a real PC: 0.015/0.02/0.04 interval x Notepad/browser/IDE with Type verify, counting dropped/duplicated chars before any reduction. |
| shortcut_settle | Desktop.shortcut: SendKeys(interval=0.01) with the default OPERATION_WAIT_TIME waitTime=0.5 s | no directly comparable shortcut settle | **keep** | No offline evidence separates the 0.5 s settle from app reaction time; shortening it blind risks acting on a half-open menu/dialog. | Live: reaction-wait signature after shortcuts vs the fixed 0.5 s, per app class. |
| operation_wait_time | OPERATION_WAIT_TIME = 0.5 s default waitTime for Click/Move/SendKey/wheel; click down/up gap 0.05 s | reaction-based waits instead of fixed settles | **keep** | Item 2 already converted the three input-chain settles to a 0.5 s-ceiling reaction wait; the remaining defaults are per-operation app-reaction allowances with no offline measurement behind a smaller value. | Live: ledger handler_seconds split by tool plus reaction signatures to find which operations actually need the full 0.5 s. |
| reaction_wait | timeout 0.5 s, poll 0.05 s, min wait 0.1 s, stable-for 0.1 s (frame_tracking.wait_for_reaction) | wait-for-screen-reaction with a ceiling | **keep** | Ceiling equals the fixed sleep it replaced, so the worst case cannot regress; the simulated scenarios in this harness pin the decision logic (fast/quiescent return at the 0.1 s floor, never-stable bounded at 0.5 s). | Live: signature sampling cost and real reaction latencies per app; only then tune poll/min/stable. |
| type_chunk_pause | 48-char chunks, 0.08 s pause between chunks on the SendKeys path | none | **keep** | Added for observed input-queue overflow on multi-hundred-character control-char text (#10); no contrary measurement exists. | Covered by the type_per_char live A/B. |

## Reproduce

```
python scripts/bench_offline.py --output benchmarks/raw/<date>-offline.json \
    --render benchmarks/BENCHMARKS.md
python scripts/bench_offline.py --quick   # CI-sized run, JSON to stdout
```

Live phase-split runs: save a ControlStatus body (or its `calls` block) and pass `--ledger-json <file>`; the same renderer then aggregates real `gate_wait_seconds`/`handler_seconds` instead of the simulated fixture.
