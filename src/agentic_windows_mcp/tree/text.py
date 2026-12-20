"""Snapshot label text normalization (issue #43 item 4).

UIA names are attacker-controlled text from the application's point of
view: a button can call itself ``Se\\u200bnd`` so a human (and a safety
check reading the snapshot) sees "Send" while string comparisons see a
different label.  The snapshot therefore renders a *cleaned* form of
every element label, and ref re-acquisition compares cleaned live names
against the cleaned snapshot name, so disguise characters can neither
hide a control from a name check nor make a live element look stale.

Exact rule (documented because legitimate text uses some of these):

- Unicode category ``Cf`` (format characters: zero-width space U+200B,
  word joiner U+2060, bidi controls U+202A-202E / U+2066-2069, BOM
  U+FEFF, soft hyphen U+00AD, tag characters, ...) is removed,
  **except** U+200C ZERO WIDTH NON-JOINER and U+200D ZERO WIDTH JOINER.
  Those two are orthographic in Persian/Arabic/Indic scripts and join
  emoji sequences; removing them would corrupt real labels, and a
  label relying on them to disguise itself still renders with the
  joiner visible to the same checks that read the cleaned form.
- Category ``Cc`` (C0/C1 controls) and ``Zl``/``Zp`` (line/paragraph
  separators) become a single space: a label is one snapshot line, and
  an embedded newline must not be able to forge extra snapshot lines.
  Tab is kept (it is ordinary label whitespace; renderers collapse it).
- Everything else — including variation selectors (category ``Mn``,
  needed for emoji presentation) and combining marks — is preserved.

The function is idempotent and never raises on odd input types.
"""

from __future__ import annotations

import unicodedata
from typing import Any

_PRESERVED_FORMAT = frozenset({"\u200c", "\u200d"})  # ZWNJ, ZWJ


def clean_label_text(value: Any) -> str:
    """Return the snapshot-safe form of an element label/context string."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    out: list[str] = []
    for char in text:
        if char in _PRESERVED_FORMAT:
            out.append(char)
            continue
        category = unicodedata.category(char)
        if category == "Cf":
            continue
        if category in ("Zl", "Zp") or (category == "Cc" and char != "\t"):
            out.append(" ")
            continue
        out.append(char)
    return "".join(out)
