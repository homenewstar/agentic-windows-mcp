"""Issue #43 item 6: offline benchmark harness emits schema-valid raw
JSON, aggregates the #42 call-ledger phase split, and renders a report
table from raw data. Pure logic; runs on any platform."""

import importlib.util
import json
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent / "scripts" / "bench_offline.py"


def _load():
    spec = importlib.util.spec_from_file_location("bench_offline", BENCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_harness_emits_schema_valid_raw_json():
    bench = _load()
    payload = bench.run_benchmarks(quick=True, commit="test")
    bench.validate_raw(payload)
    # Round-trips as JSON exactly as committed raw runs do.
    assert json.loads(json.dumps(payload)) == payload
    names = {result["name"] for result in payload["results"]}
    assert any(name.startswith("snapshot_convert_order_render_") for name in names)
    assert "label_normalization" in names
    assert "call_ledger_bookkeeping" in names
    assert {"reaction_wait_fast_reaction", "reaction_wait_quiescent",
            "reaction_wait_never_stable"} <= names
    kinds = {result["name"]: result["kind"] for result in payload["results"]}
    assert kinds["label_normalization"] == "measured"
    assert kinds["reaction_wait_fast_reaction"] == "simulated"
    # Simulated decision logic: fast/quiescent return at the floor,
    # never-stable is bounded by the 0.5 s ceiling.
    details = {r["name"]: r["details"] for r in payload["results"]}
    assert details["reaction_wait_fast_reaction"]["simulated_elapsed_seconds"] <= 0.2
    assert details["reaction_wait_quiescent"]["changed"] is False
    assert details["reaction_wait_never_stable"]["simulated_elapsed_seconds"] == 0.5
    # Default phase split is the labelled simulated fixture.
    assert payload["phase_split"]["source"] == "simulated-fixture"
    assert payload["phase_split"]["records"] == 40


def test_phase_split_aggregates_supplied_ledger_records():
    bench = _load()
    records = [
        {"tool": "Click", "gate_wait_seconds": 0.01, "handler_seconds": 0.5},
        {"tool": "Snapshot", "gate_wait_seconds": 0.03, "handler_seconds": 1.5},
        {"tool": "Type", "gate_wait_seconds": None, "handler_seconds": 0.25},
    ]
    # ControlStatus shape: {"calls": {"recent": [...]}}
    extracted = bench.extract_ledger_records({"calls": {"recent": records}})
    assert extracted == records
    payload = bench.run_benchmarks(quick=True, ledger_records=extracted)
    split = payload["phase_split"]
    assert split["source"] == "supplied-ledger-records"
    assert split["records"] == 3
    assert split["gate_wait_seconds"]["count"] == 2
    assert split["gate_wait_seconds"]["median_seconds"] == 0.02
    assert split["handler_seconds"]["median_seconds"] == 0.5
    assert split["handler_seconds"]["max_seconds"] == 1.5


def test_renderer_produces_tables_from_raw():
    bench = _load()
    payload = bench.run_benchmarks(quick=True)
    markdown = bench.render_markdown(payload)
    assert "| Benchmark | Kind | Median ms |" in markdown
    assert "| label_normalization | measured |" in markdown
    assert "| reaction_wait_never_stable | simulated |" in markdown
    assert "| gate_wait_seconds |" in markdown
    assert "| handler_seconds |" in markdown
    assert "simulated-fixture" in markdown
    # Constants audit: freefall's 15 ms/char is cross-checked, decision
    # recorded, and no constant is changed on offline evidence.
    assert "15 ms/char" in markdown
    assert "| type_per_char |" in markdown
    assert all(item["decision"] == "keep" for item in payload["constants_audit"])
    assert all(item["open_measurement"] for item in payload["constants_audit"])


def test_validate_raw_rejects_bad_schema():
    bench = _load()
    payload = bench.run_benchmarks(quick=True)
    payload["results"][0]["kind"] = "live-ish"
    try:
        bench.validate_raw(payload)
    except ValueError as exc:
        assert "unknown result kind" in str(exc)
    else:
        raise AssertionError("validate_raw accepted an unknown kind")
