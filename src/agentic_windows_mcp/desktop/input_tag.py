"""Agent input tag (issue #43 item 5).

Every mouse/keyboard event this server injects carries
``AGENT_INPUT_TAG`` in ``dwExtraInfo``.  The low-level hooks use it to
tell the agent's own input from everything else: injected input
*without* the tag comes from another program and counts as the user
(the safe side), instead of bypassing suppression and the takeover
chord the way any injected event used to.

The value fits a signed 32-bit int ("AWMC") because the legacy
``mouse_event``/``keybd_event`` wrappers pass it through ctypes
without argtypes, where a wider Python int would overflow.  It is a
marker, not a secret: another program could forge it, which is why
the strict gate, per-action approval and the visible indicator remain
the actual safety boundaries.
"""

AGENT_INPUT_TAG = 0x41574D43  # "AWMC"
