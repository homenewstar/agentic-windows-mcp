"""Secret redaction for log lines and tool error messages (#43 item 4).

Error text in this server routinely echoes things the caller supplied
or the OS reported — a PowerShell failure can carry the command line,
a config error can carry the offending value.  If any of that contains
the server's own auth key or a recognizable credential shape, it must
not land in ``server.log`` / ``server.error.log`` or travel back in a
tool error.  This module is the single scrubber for those paths:

- **Registered secret values** (the configured auth key, the OAuth
  client secret, and values of secret-looking environment variables)
  are replaced wherever they appear verbatim.
- **Common credential shapes** are replaced even when the exact value
  was never registered: ``Authorization: Bearer/Basic ...``,
  ``api_key=`` / ``token:`` / ``password=`` style assignments, URL
  userinfo passwords, and well-known token prefixes (``sk-``,
  ``ghp_``/``github_pat_``, ``xox*-``, ``AKIA...``, JWTs).

Redaction replaces only the secret *value* with ``[REDACTED]`` and
keeps the surrounding structure — error codes, prefixes and prose stay
intact so diagnosis is not harmed.  Regex scanning is windowed
(64 KiB scan windows) so a pathological multi-megabyte error string
cannot make a log call expensive; registered values are replaced over
the whole string first (``str.replace`` is linear and exact).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import traceback
from typing import Iterable, Optional

REDACTED = "[REDACTED]"
_MAX_SCAN_WINDOW = 65_536
# Matches longer than this cannot be a credential we recognize; the
# window overlap only needs to cover the longest bounded pattern.
_WINDOW_OVERLAP = 4_096
_MIN_SECRET_LEN = 8

_lock = threading.Lock()
_registered: set[str] = set()

_ENV_NAME_HINTS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "AUTH_KEY",
    "CREDENTIAL",
    "PRIVATE_KEY",
)

# Each pattern captures the secret value in group "value"; everything
# around it is preserved.  All quantifiers are bounded so a scan
# window is cheap and matches cannot span the overlap.
_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Authorization: Bearer <token> / Basic <base64>
    re.compile(
        r"(?i)\bAuthorization\s*:\s*(?:Bearer|Basic)\s+(?P<value>[A-Za-z0-9._~+/=-]{8,512})"
    ),
    # key=value / key: value assignments for secret-looking keys.
    re.compile(
        r"(?i)\b(?:api[_-]?key|auth[_-]?key|access[_-]?token|refresh[_-]?token|"
        r"client[_-]?secret|password|passwd|secret|token)\b\s*[:=]\s*"
        r"(?:\"(?P<qvalue>[^\"\r\n]{4,512})\"|'(?P<svalue>[^'\r\n]{4,512})'|"
        r"(?P<value>[^\s,;\"']{4,512}))"
    ),
    # URL userinfo: scheme://user:password@host
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,31}://[^\s/@:]{1,128}:(?P<value>[^\s/@]{1,256})@"),
    # Well-known token prefixes.
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,256}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,256}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,256}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,256}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # JWT (header.payload.signature, base64url).
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{8,1024}\.[A-Za-z0-9_-]{8,512}\b"),
)


def register_secret_values(values: Iterable[Optional[str]]) -> None:
    """Register exact secret values to scrub wherever they appear.

    Values shorter than 8 characters are ignored: redacting a short
    common substring would mangle ordinary error prose, and a real
    credential that short is not one this server issues.
    """
    with _lock:
        for value in values:
            if isinstance(value, str) and len(value) >= _MIN_SECRET_LEN:
                _registered.add(value)


def register_env_secrets(env: Optional[dict] = None) -> None:
    """Register values of secret-looking environment variables."""
    source = os.environ if env is None else env
    register_secret_values(
        value
        for name, value in source.items()
        if any(hint in name.upper() for hint in _ENV_NAME_HINTS)
    )


def clear_registered_secrets() -> None:
    """Drop all registered values (test isolation)."""
    with _lock:
        _registered.clear()


def _sub_windowed(pattern: re.Pattern[str], text: str) -> str:
    """Apply one pattern with bounded scan windows over the whole text.

    Windows advance by ``_MAX_SCAN_WINDOW`` and each scan extends
    ``_WINDOW_OVERLAP`` past its core; only matches starting inside
    the core are accepted, so every position is covered exactly once
    and no single regex scan sees more than ~68 KiB.
    """
    if len(text) <= _MAX_SCAN_WINDOW:
        return pattern.sub(_replacement, text)
    out: list[str] = []
    pos = 0
    while pos < len(text):
        core_end = min(len(text), pos + _MAX_SCAN_WINDOW)
        window = text[pos : min(len(text), core_end + _WINDOW_OVERLAP)]
        cursor = 0  # offset within window already emitted
        for match in pattern.finditer(window):
            if match.start() >= core_end - pos:
                break
            out.append(window[cursor : match.start()])
            out.append(_replacement(match))
            cursor = match.end()
        # Emit the rest of the core that no accepted match consumed.
        core_len = core_end - pos
        if cursor < core_len:
            out.append(window[cursor:core_len])
            pos = core_end
        else:
            # A match ran past the core into the overlap; resume
            # after it so its tail is not emitted twice.
            pos += cursor
    return "".join(out)


def _replacement(match: re.Match[str]) -> str:
    groups = match.groupdict()
    for name in ("value", "qvalue", "svalue"):
        value = groups.get(name)
        if value:
            start, end = match.span(name)
            whole = match.group(0)
            return whole[: start - match.start()] + REDACTED + whole[end - match.start() :]
    return REDACTED


def redact_text(text: str) -> str:
    """Scrub registered secrets and credential shapes from ``text``."""
    if not text:
        return text
    with _lock:
        registered = sorted(_registered, key=len, reverse=True)
    for secret in registered:
        if secret in text:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = _sub_windowed(pattern, text)
    return text


class SecretRedactionFilter(logging.Filter):
    """Logging filter scrubbing the message and any traceback text."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        redacted = redact_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        if record.exc_info and record.exc_info[0] is not None:
            formatted = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = redact_text(formatted)
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


_FILTER = SecretRedactionFilter()


def install_redaction_filter() -> None:
    """Attach the redaction filter to the root logger and all handlers
    that exist now (including per-module handlers such as analytics).

    Idempotent.  Handlers created later (uvicorn's) are covered for
    records that propagate through the root logger's handlers; the
    error-envelope path redacts tool errors independently of logging.
    """
    loggers = [logging.getLogger()]
    for candidate in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(candidate, logging.Logger):
            loggers.append(candidate)
    for logger in loggers:
        if _FILTER not in logger.filters:
            logger.addFilter(_FILTER)
        for handler in logger.handlers:
            if _FILTER not in handler.filters:
                handler.addFilter(_FILTER)
