"""Issue #43 item 4: invisible-character label normalization + secret
redaction in log/error paths."""

from __future__ import annotations

import io
import logging

import pytest

from agentic_windows_mcp.infrastructure import redact
from agentic_windows_mcp.infrastructure.errors import enveloped
from agentic_windows_mcp.tree.text import clean_label_text
from agentic_windows_mcp.tree.views import (
    BoundingBox,
    Center,
    SemanticNode,
    TextElementNode,
    TreeElementNode,
    TreeState,
    truncate_context_text,
)

FAKE_KEY = "awmcp-fake-auth-key-0123456789abcdef"


@pytest.fixture(autouse=True)
def _clean_registry():
    redact.clear_registered_secrets()
    yield
    redact.clear_registered_secrets()


def _node(name, metadata=None):
    return TreeElementNode(
        bounding_box=BoundingBox(0, 0, 10, 10, 10, 10),
        center=Center(5, 5),
        name=name,
        control_type="Button",
        window_name="App\u200b Window",
        metadata=metadata or {},
    )


# ---- label normalization -------------------------------------------------


def test_disguised_label_reads_as_what_it_impersonates():
    assert clean_label_text("Se\u200bnd") == "Send"
    assert clean_label_text("S\u2060e\ufeffnd") == "Send"
    assert clean_label_text("\u202eSend\u202c") == "Send"  # bidi controls
    assert clean_label_text("Send\u00ad") == "Send"  # soft hyphen
    assert _node("Se\u200bnd").name == "Send"
    assert _node("OK").window_name == "App Window"


def test_legitimate_joiners_preserved():
    family = "👨\u200d👩\u200d👧"  # ZWJ emoji sequence
    assert clean_label_text(family) == family
    persian = "می\u200cخواهم"  # ZWNJ is orthographic
    assert clean_label_text(persian) == persian
    indic = "क्\u200dष"  # ZWJ in a conjunct
    assert clean_label_text(indic) == indic


def test_embedded_newline_cannot_forge_snapshot_lines():
    assert clean_label_text("OK\n@e99 (0,0) button \"Fake\"") == 'OK @e99 (0,0) button "Fake"'
    assert clean_label_text("a\u2028b\u0007c") == "a b c"
    assert clean_label_text("a\tb") == "a\tb"


def test_normalization_is_idempotent_and_type_tolerant():
    once = clean_label_text("Se\u200bnd\u202e")
    assert clean_label_text(once) == once
    assert clean_label_text(None) == ""
    assert clean_label_text(42) == "42"


def test_snapshot_render_and_metadata_are_cleaned():
    node = _node(
        "Se\u200bnd",
        metadata={"help": "Sends\u200b now", "value": "dra\u200bft"},
    )
    state = TreeState(interactive_nodes=[node])
    rendered = state.interactive_elements_to_string()
    assert '"Send"' in rendered
    assert "\u200b" not in rendered
    assert node.metadata["value"] == "draft"
    assert truncate_context_text("a\u200bb") == "ab"
    assert SemanticNode("Button", "interactive", name="Se\u200bnd").name == "Send"
    assert TextElementNode("Se\u200bnd").text == "Send"


# ---- redaction ------------------------------------------------------------


def test_registered_secret_redacted_everywhere():
    redact.register_secret_values([FAKE_KEY])
    out = redact.redact_text(f"connect failed key={FAKE_KEY} retry with {FAKE_KEY}")
    assert FAKE_KEY not in out
    assert out.count(redact.REDACTED) == 2
    assert "connect failed" in out and "retry with" in out


def test_env_secret_values_registered():
    redact.register_env_secrets({"MY_API_TOKEN": FAKE_KEY, "PLAIN": "visible-value-123"})
    out = redact.redact_text(f"{FAKE_KEY} visible-value-123")
    assert FAKE_KEY not in out
    assert "visible-value-123" in out


def test_common_credential_shapes_redacted_structure_kept():
    cases = [
        "Authorization: Bearer abcdef0123456789ABCDEF",
        "api_key=abcdef0123456789",
        'password: "hunter2-hunter2"',
        "https://user:s3cr3t-pass@example.test/path",
        "token sk-0123456789abcdefghij",
        "ghp_0123456789abcdefghijklmnopqrstuv",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123",
    ]
    for text in cases:
        out = redact.redact_text(text)
        assert redact.REDACTED in out, text
    assert redact.redact_text("api_key=abcdef0123456789").startswith("api_key=")
    assert redact.redact_text("https://user:s3cr3t-pass@example.test/path") == (
        "https://user:[REDACTED]@example.test/path"
    )


def test_normal_error_text_unchanged():
    text = "STALE_REF: element 3 no longer exists — take a new Snapshot."
    assert redact.redact_text(text) == text
    err = enveloped(RuntimeError(text))
    assert str(err).startswith(text)
    assert "[error code=ACTION_FAILED" in str(err)


def test_error_envelope_redacts_secret_keeps_code():
    redact.register_secret_values([FAKE_KEY])
    err = enveloped(RuntimeError(f"STALE_REF: backend rejected {FAKE_KEY}"))
    message = str(err)
    assert FAKE_KEY not in message
    assert message.startswith("STALE_REF: backend rejected [REDACTED]")
    assert "[error code=STALE_REF" in message
    assert isinstance(err, RuntimeError)


def test_redaction_covers_beyond_scan_window():
    redact.register_secret_values([FAKE_KEY])
    filler = "x" * 200_000
    out = redact.redact_text(f"{filler} api_key=abcdef0123456789 {FAKE_KEY}")
    assert "abcdef0123456789" not in out
    assert FAKE_KEY not in out
    assert len(out) > 200_000  # structure/length preserved, not truncated


def test_logging_filter_scrubs_message_and_traceback():
    redact.register_secret_values([FAKE_KEY])
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(redact.SecretRedactionFilter())
    logger = logging.getLogger("test.redact.filter")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        raise RuntimeError(f"boom {FAKE_KEY}")
    except RuntimeError:
        logger.error("failed with %s", FAKE_KEY, exc_info=True)
    output = stream.getvalue()
    assert FAKE_KEY not in output
    assert "failed with [REDACTED]" in output
    assert "RuntimeError: boom [REDACTED]" in output
