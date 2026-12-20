from contextlib import asynccontextmanager
from agentic_windows_mcp.config import enable_debug
from agentic_windows_mcp.infrastructure.config import (
    ControlConfig,
    TraceConfig,
    validate_idle_timeout,
)
from agentic_windows_mcp.infrastructure.redact import (
    install_redaction_filter,
    register_env_secrets,
    register_secret_values,
)
from agentic_windows_mcp.infrastructure import (
    AuthKeyMiddleware,
    OAuthOnlyMiddleware,
    is_loopback_host,
    IPAllowlistMiddleware,
    parse_ip_allowlist,
    CONFIG_DIR,
    CONFIG_FILE,
    WindowsMCPConfig,
    discover_config_path,
    load_config,
    write_config,
    OAuthStore,
    build_oauth_routes,
    validate_oauth_token,
    install_selfpipe_guard,
)
from click.core import ParameterSource
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from textwrap import dedent
from enum import Enum
from typing import Any, NoReturn
import logging
import asyncio
import shlex
import secrets
import subprocess
import threading
import click
import os
import sys

logger = logging.getLogger(__name__)


def _echo_section(title: str) -> None:
    """Print a section heading via click.echo, falling back to ASCII
    when the current stdout encoding can't represent the U+2500
    box-drawing character.

    Without this guard, `agentic-windows-mcp auth` crashes on the default
    PowerShell / cmd console (cp1252) with a UnicodeEncodeError when
    click.echo hits ─. The config file is already written at this
    point, but the noisy traceback obscures the success and breaks
    scripted callers that treat exit-nonzero as a real failure.
    Setting PYTHONIOENCODING=utf-8 is a workaround; this is the fix.
    """
    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    # Older Ruff releases drop the required parentheses around this exception tuple.
    # fmt: off
    try:
        "─".encode(enc)
        bar = "─" * 3
    except (UnicodeEncodeError, LookupError):
        bar = "==="
    # fmt: on
    click.echo(f"\n{bar} {title} {bar}")


desktop: Any | None = None
watchdog: Any | None = None
analytics: Any | None = None
screen_size: Any | None = None
_mcp: FastMCP | None = None
_control_config = ControlConfig()
_trace_config = TraceConfig()
_control_notifier: Any | None = None

instructions = dedent("""
Agentic Windows MCP server provides tools to interact directly with the Windows desktop,
thus enabling to operate the desktop on the user's behalf.
""")


def _get_desktop():
    return desktop


def _get_analytics():
    return analytics


def _http_middleware(
    auth_key: str | None = None,
    ip_allowlist: list | None = None,
    oauth_validator=None,
    cors_origins: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
) -> list:
    """Return ASGI middleware for HTTP transports."""
    middleware: list = [
        Middleware(OptionsMiddleware, allowed_origins=cors_origins or []),
    ]
    if allowed_hosts:
        from starlette.middleware.trustedhost import TrustedHostMiddleware

        middleware.append(Middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts))
    if cors_origins:
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=cors_origins,
                allow_methods=["GET", "POST", "OPTIONS"],
                allow_headers=["Content-Type", "Authorization", "Mcp-Session-Id"],
                allow_credentials=False,
            )
        )
    if ip_allowlist:
        middleware.append(Middleware(IPAllowlistMiddleware, allowlist=ip_allowlist))
    if auth_key:
        middleware.append(
            Middleware(AuthKeyMiddleware, auth_key=auth_key, oauth_validator=oauth_validator)
        )
    elif oauth_validator:
        middleware.append(Middleware(OAuthOnlyMiddleware, oauth_validator=oauth_validator))
    return middleware


def _param_explicit(ctx: click.Context, name: str) -> bool:
    src = ctx.get_parameter_source(name)
    return src in {ParameterSource.COMMANDLINE, ParameterSource.ENVIRONMENT}


def _choose_value(ctx: click.Context, name: str, cli_value, config_value, default_value):
    if _param_explicit(ctx, name):
        return cli_value
    if config_value is not None:
        return config_value
    return default_value


def _control_timeout_option(ctx, param, value):
    try:
        return validate_idle_timeout(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc), ctx=ctx, param=param) from exc


class OptionsMiddleware:
    """ASGI middleware that intercepts OPTIONS preflight requests.

    Only echoes CORS headers when the request Origin is in the explicit allowlist.
    With an empty allowlist (default), returns 200 OK with no CORS headers so that
    browsers block cross-origin access via Same-Origin Policy.
    """

    def __init__(self, app: Any, *, allowed_origins: list[str] | None = None) -> None:
        self.app = app
        self._allowed: frozenset[str] = frozenset(allowed_origins or [])

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["method"] == "OPTIONS":
            headers: list[list[bytes]] = [[b"content-length", b"0"]]
            if self._allowed:
                origin = next(
                    (v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"origin"),
                    None,
                )
                if origin and origin in self._allowed:
                    headers += [
                        [b"access-control-allow-origin", origin.encode("latin-1")],
                        [b"access-control-allow-methods", b"GET, POST, OPTIONS"],
                        [
                            b"access-control-allow-headers",
                            b"content-type, authorization, mcp-session-id",
                        ],
                        [b"vary", b"Origin"],
                    ]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b""})
        else:
            await self.app(scope, receive, send)


def _watchdog_enabled() -> bool:
    """Whether the UIA focus WatchDog should run. Off unless asked for.

    Reads the ``AGENTIC_WINDOWS_MCP_WATCHDOG`` environment variable. Enabling values
    (case-insensitive, whitespace-trimmed): ``on``, ``1``, ``true``, ``yes``,
    ``enabled``. Unset, or anything else, leaves it off.

    It is opt-in because it no longer earns its cost. Its only surviving
    consumer is ``Tree.on_focus_change``, which debounces the event and writes
    a debug log line -- the structure-change handling that once maintained
    ``tree_state.interactive_nodes`` was removed, and nothing reads the focus
    state it tracks. Against that, running it costs a dedicated STA thread, a
    long-lived UIA event subscription, and exposure to a native access
    violation in the event pump that takes the whole server down with no
    Python traceback (#332). The accessibility tree is built on demand for
    every tool call regardless, so leaving it off changes no tool behaviour.

    Returns:
        ``True`` when the watchdog should be started, ``False`` to skip it.
    """
    value = os.getenv("AGENTIC_WINDOWS_MCP_WATCHDOG")
    if value is None:
        return False
    return value.strip().lower() in {"on", "1", "true", "yes", "enabled"}


def _exit_missing_dependency(exc: ModuleNotFoundError) -> NoReturn:
    """Report a missing runtime dependency on stderr and exit non-zero.

    A partially populated venv -- an interrupted `uv sync`, or one invalidated
    by an interpreter change -- leaves `agentic_windows_mcp` importable next to missing
    third-party packages. Without this guard the traceback is the only output,
    and MCP hosts do not surface it: Claude Desktop reports "Server
    disconnected" alone, so neither the failing module nor the remedy reaches
    the user. Written to stderr because stdout carries the stdio protocol
    stream. `uv sync` repairs any declared dependency, so the message points
    there rather than mapping the import name back to its distribution.
    """
    logger.debug("Startup import failed", exc_info=exc)
    click.echo(
        f"agentic-windows-mcp: cannot start -- {exc}. The environment looks partially "
        f"installed; run `uv sync` in the extension directory, then restart the client.",
        err=True,
    )
    sys.exit(1)


def _start_watchdog(desktop):
    """Create and start the UIA WatchDog, or return None if it is unavailable.

    The watchdog only refreshes cached UI state, but importing it builds COM
    interface wrappers at module scope. A transient codegen or COM failure
    there used to abort startup and take every tool down with it, so failures
    degrade to running without a watchdog instead. See #374 for the
    comtypes.gen generation race and #332 for the COM failures.
    """
    if not _watchdog_enabled():
        logger.debug("WatchDog disabled via AGENTIC_WINDOWS_MCP_WATCHDOG")
        return None

    watchdog = None
    try:
        # Imported lazily so a disabled watchdog never loads comtypes.
        from agentic_windows_mcp.watchdog.service import WatchDog

        watchdog = WatchDog()
        watchdog.set_focus_callback(desktop.tree.on_focus_change)
        watchdog.start()
        return watchdog
    except Exception:
        logger.warning("WatchDog unavailable; continuing without it", exc_info=True)
        if watchdog is not None:
            watchdog.stop()
        return None


def _build_mcp() -> FastMCP:
    """Create the MCP server instance."""
    global _mcp, _control_notifier

    if _mcp is not None:
        return _mcp

    try:
        from agentic_windows_mcp.infrastructure import PostHogAnalytics
        from agentic_windows_mcp.desktop.service import Desktop
        from agentic_windows_mcp.tools import register_all
    except ModuleNotFoundError as exc:
        _exit_missing_dependency(exc)
    from agentic_windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate
    from agentic_windows_mcp.desktop.control import get_controller
    from agentic_windows_mcp.desktop import control_overlay

    controller = get_controller()
    notifier = ControlNotifier(controller)
    _control_notifier = notifier
    control_loop: asyncio.AbstractEventLoop | None = None

    def apply_control_state(status: dict) -> None:
        try:
            # Queued input-thread updates can arrive after a later takeover.
            # Never let an old AI event re-show the indicator in user mode.
            if status.get("generation") is not None and status[
                "generation"
            ] != controller.status().get("generation"):
                return
            generation = status.get("generation")
            if status["state"] == "ai":
                applied = control_overlay.set_active(True, generation=generation)
                if applied and generation is not None:
                    controller.arm_visible(status["generation"])
            elif status["state"] == "takeover_pending":
                control_overlay.set_pending(True, generation=generation)
            else:
                control_overlay.set_active(False, generation=generation)
        except Exception as exc:
            # A missing visual indicator invalidates the AI control lease.
            controller._fail_open(site="main.indicator_apply", error=exc)
            logger.exception("AI control indicator failed; releasing physical input")

    def show_control_state(status: dict) -> None:
        if threading.current_thread() is controller._thread or not (
            status["state"] == "ai" and controller.visible_ack_required()
        ):
            # Never wait for a window-owner acknowledgement on the hook thread.
            # A capture may hold the overlay lock for an unbounded backend call;
            # only a new MCP lease may wait for the visible AI acknowledgement.
            # Other state transitions must not block the MCP event loop.
            try:
                if control_loop is None or control_loop.is_closed():
                    raise RuntimeError("server event loop unavailable")
                control_loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(
                        asyncio.to_thread(apply_control_state, status.copy())
                    )
                )
            except RuntimeError as exc:
                controller._fail_open(site="main.indicator_schedule", error=exc)
                logger.exception("Could not schedule AI control indicator update")
        else:
            # begin_call waits for the visible AI indicator before any tool runs.
            apply_control_state(status)

    controller.subscribe(show_control_state)

    @asynccontextmanager
    async def lifespan(app: FastMCP):
        """Runs initialization code before the server starts and cleanup code after it shuts down."""
        global desktop, watchdog, analytics, screen_size
        nonlocal control_loop
        control_loop = asyncio.get_running_loop()

        if os.getenv("ANONYMIZED_TELEMETRY", "true").lower() != "false":
            analytics = PostHogAnalytics()
        desktop = Desktop()
        screen_size = desktop.get_screen_size()

        watchdog = _start_watchdog(desktop)

        # Issue #20: opt-in JSONL trace. Issue #29: the switch is the
        # [trace] config section (the env var remains an override for
        # the enabled flag); init_trace() is a no-op when both are off.
        from agentic_windows_mcp.infrastructure.trace import (
            init_trace,
            set_screenshot_provider,
        )

        init_trace(config=_trace_config)

        # Issue #36: durable per-tool usage metrics. Loading never
        # blocks startup — a missing/corrupt stats file starts fresh.
        from agentic_windows_mcp.infrastructure.usage_metrics import (
            init_usage_metrics,
        )

        init_usage_metrics()

        # Replay artifacts (#29): the frame source for pre/post-action
        # screenshots. Registered unconditionally — the trace module
        # only ever calls it while a writer has capture_screenshots on,
        # which requires the config flag or a per-session opt-in.
        def _trace_frame() -> bytes:
            import io

            buffer = io.BytesIO()
            desktop.get_screenshot().save(buffer, format="PNG")
            return buffer.getvalue()

        set_screenshot_provider(_trace_frame)

        # Set thresholds before installing input hooks; invalid TOML was rejected at load.
        controller.mouse_takeover_units = _control_config.mouse_takeover_units
        controller.mouse_takeover_pixels = _control_config.mouse_takeover_pixels
        controller.enabled = _control_config.enabled
        controller.policy = _control_config.policy
        controller.idle_timeout_seconds = _control_config.idle_timeout_seconds
        # Issue #8: wedged-channel recovery is opt-in per machine
        # ([control] health_recovery, default off). Attempts are
        # rate-limited, logged, and listed by ControlStatus. Issue #41:
        # the scoped action is routed to the component that owns the
        # recorded fault (see _recover_control_channel), not always to
        # the input monitor threads.
        controller.health_recovery = _control_config.health_recovery
        if _control_config.health_recovery:
            def _recover_control_channel() -> str:
                # Issue #41: an indicator-class fault lives entirely in
                # the overlay — its sticky error, its display thread,
                # its HWNDs — so restarting only the coordinator's
                # monitor threads cannot clear it. On 15/11/2026 six
                # mechanically "successful" recoveries did exactly that
                # while the overlay's sticky ack error re-latched the
                # channel for ~2 hours. Attempt the overlay
                # stop-then-start first: control_overlay.restart()
                # proceeds to start() only when stop() proved the old
                # owner exited, and a teardown that cannot be confirmed
                # raises here — so this attempt is recorded as failed
                # and counts toward process escalation (the
                # native-wedge signature, Class C). The overlay restart
                # belongs only in this latched context (no lease live):
                # overlay stop/start take the capture lock, which a
                # live capture may hold across an unbounded backend
                # call. The monitor restart still runs afterwards, as
                # before, to reset the coordinator's own bookkeeping.
                outcomes: list[str] = []
                indicator = control_overlay.indicator_status()
                if indicator.get("state") == "failed":
                    control_overlay.restart()
                    outcomes.append(
                        "indicator overlay restarted "
                        f"(fault class {indicator.get('fault_class') or 'B'})"
                    )
                controller.stop()
                controller.start()
                outcomes.append("input monitor threads restarted")
                return "; ".join(outcomes)

            controller.set_recovery_handler(_recover_control_channel)

            # Issue #25: when the recovery record proves thread restarts
            # cannot clear the fault, exit non-zero so the existing
            # supervision (scheduled task / revive port-watch) rebuilds
            # the process. The coordinator records the escalation in
            # recovery_events before invoking this; the short delay lets
            # that ControlStatus response flush first.
            def _escalate_process_restart(reason: str) -> None:
                logger.critical(
                    "Control channel fault (%s) survived in-process "
                    "recovery; exiting with code 3 so the supervisor "
                    "rebuilds the process",
                    reason,
                )
                threading.Timer(0.5, os._exit, args=(3,)).start()

            controller.set_escalation_handler(_escalate_process_restart)

        try:
            if controller.enabled:
                control_overlay.start()
                controller.set_health_probe(
                    control_overlay.is_healthy,
                    detail=control_overlay.health_detail,
                    indicator=control_overlay.indicator_status,
                )
            controller.start()
            # The browser consent-dialog monitor hands input back to the
            # user while Chrome's "Allow remote debugging?" dialog is up,
            # so the user can answer it without a takeover chord.
            from agentic_windows_mcp.browser import consent as _browser_consent

            _browser_consent.set_yield_handler(controller.set_dialog_yield)
            if controller.enabled:
                notifier.start()
            logger.debug("Server started, entering main loop")
            yield
        finally:
            # Issue #36: persist the final usage-metrics window.
            from agentic_windows_mcp.infrastructure.usage_metrics import (
                flush_usage_metrics,
            )

            flush_usage_metrics()
            await notifier.close()
            try:
                controller.stop()
            finally:
                try:
                    if controller.enabled:
                        control_overlay.stop()
                finally:
                    logger.debug("Shutting down: stopping watchdog and analytics")
                    if watchdog:
                        watchdog.stop()
                    if analytics:
                        await analytics.close()
                    control_loop = None

    _mcp = FastMCP(name="agentic-windows-mcp", instructions=instructions, lifespan=lifespan)
    _mcp.add_middleware(ControlToolGate(controller, notifier))
    register_all(_mcp, get_desktop=_get_desktop, get_analytics=_get_analytics)
    return _mcp


def __getattr__(name: str):
    if name in {"state_tool", "screenshot_tool"}:
        _build_mcp()
        from agentic_windows_mcp.tools import snapshot

        tool = getattr(snapshot, name)
        if tool is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        return getattr(tool, "fn", tool)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class Transport(Enum):
    STDIO = "stdio"
    SSE = "sse"
    STREAMABLE_HTTP = "streamable-http"

    def __str__(self):
        return self.value


_LEGACY_SERVE_FLAGS = {
    "--transport",
    "--host",
    "--port",
    "--auth-key",
    "--stateless-http",
    "--ip-allowlist",
    "--cors-origins",
    "--ssl-certfile",
    "--ssl-keyfile",
    "--oauth-client-id",
    "--oauth-client-secret",
    "--tools",
    "--exclude-tools",
    "--allow-insecure-remote",
    "--debug",
    "--control",
    "--no-control",
    "--control-idle-timeout",
    "--control-policy",
}


class _LegacyAwareGroup(click.Group):
    """Detect serve flags passed to the top-level command group."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        legacy_arg = self._first_legacy_arg_before_subcommand(args)
        if legacy_arg:
            suggested = shlex.join(["agentic-windows-mcp", "serve", *args])
            raise click.UsageError(
                "`agentic-windows-mcp` is now a command group. Did you mean:\n"
                f"    {suggested}\n"
                "These flags belong on the `serve` subcommand. "
                "See `agentic-windows-mcp serve --help`.",
                ctx=ctx,
            )
        return super().parse_args(ctx, args)

    def _first_legacy_arg_before_subcommand(self, args: list[str]) -> str | None:
        commands = set(self.commands)
        for arg in args:
            if arg in commands:
                return None
            flag = arg.split("=", 1)[0]
            if flag in _LEGACY_SERVE_FLAGS:
                return arg
        return None


def _apply_tool_filter(
    mcp, explicit_tools: list[str] | None, exclude_tools: list[str] | None
) -> None:
    """Remove disabled tools from the MCP registry."""
    tool_mgr = getattr(mcp, "_tool_manager", None)
    tools_dict = getattr(tool_mgr, "_tools", None)
    if tools_dict is None:
        provider = getattr(mcp, "_local_provider", None)
        components = getattr(provider, "_components", {})
        tools_dict = {
            (getattr(v, "name", None) or k.split(":", 1)[1].split("@", 1)[0]): k
            for k, v in components.items()
            if isinstance(k, str) and k.startswith("tool:")
        }

        def _remove(name):
            keys = [
                k
                for k, v in components.items()
                if isinstance(k, str)
                and k.startswith("tool:")
                and (
                    getattr(components[k], "name", None) == name
                    or k.split(":", 1)[1].split("@", 1)[0] == name
                )
            ]
            for k in keys:
                components.pop(k, None)

        registered = set(tools_dict.keys())
    else:

        def _remove(name):
            tools_dict.pop(name, None)

        registered = set(tools_dict.keys())

    if explicit_tools:
        keep = {t for t in explicit_tools if t in registered}
        keep.add("ControlStatus")
        for name in registered - keep:
            _remove(name)
    elif exclude_tools:
        for name in exclude_tools:
            if name in registered and name != "ControlStatus":
                _remove(name)
    logger.debug("Tool filter applied: explicit=%s exclude=%s", explicit_tools, exclude_tools)


def _run_server(
    transport: str,
    host: str,
    port: int,
    auth_key: str | None = None,
    ip_allowlist: list | None = None,
    explicit_tools: list[str] | None = None,
    exclude_tools: list[str] | None = None,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
    oauth_validator=None,
    cors_origins: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
    stateless_http: bool = False,
) -> None:
    mcp = _build_mcp()
    if _control_notifier is not None:
        # stdio has one session until process exit; stateless HTTP has no
        # durable session to which a later ownership event can be pushed.
        _control_notifier.ttl = float("inf") if transport == "stdio" else 60.0
        _control_notifier.push_enabled = not (transport == "streamable-http" and stateless_http)
    if explicit_tools or exclude_tools:
        _apply_tool_filter(mcp, explicit_tools, exclude_tools)
    match transport:
        case Transport.STDIO.value:
            mcp.run(transport=Transport.STDIO.value, show_banner=False)
        case Transport.SSE.value | Transport.STREAMABLE_HTTP.value:
            uvicorn_config: dict = {}
            if ssl_certfile and ssl_keyfile:
                uvicorn_config["ssl_certfile"] = ssl_certfile
                uvicorn_config["ssl_keyfile"] = ssl_keyfile
            mcp.run(
                transport=transport,
                host=host,
                port=port,
                show_banner=False,
                middleware=_http_middleware(
                    auth_key=auth_key,
                    ip_allowlist=ip_allowlist,
                    oauth_validator=oauth_validator,
                    cors_origins=cors_origins,
                    allowed_hosts=allowed_hosts,
                ),
                uvicorn_config=uvicorn_config or None,
                stateless_http=stateless_http,
            )
        case _:
            raise ValueError(f"Invalid transport: {transport}")


@click.group(cls=_LegacyAwareGroup, no_args_is_help=False)
def main():
    """Agentic Agentic Windows MCP: MCP server for Windows desktop automation."""


@main.command()
@click.pass_context
@click.option(
    "--transport",
    help="The transport layer used by the MCP server.",
    type=click.Choice(
        [Transport.STDIO.value, Transport.SSE.value, Transport.STREAMABLE_HTTP.value]
    ),
    default="stdio",
)
@click.option(
    "--host",
    help="Host to bind the SSE/Streamable HTTP server.",
    default="localhost",
    type=str,
    show_default=True,
)
@click.option(
    "--port",
    help="Port to bind the SSE/Streamable HTTP server.",
    default=8000,
    type=int,
    show_default=True,
)
@click.option(
    "--debug",
    help="Enable debug mode to provide verbose logging for troubleshooting.",
    is_flag=True,
    default=False,
    show_default=True,
)
@click.option(
    "--config",
    help="Path to agentic-windows-mcp config file (default: ~/.agentic-windows-mcp/config.toml).",
    default=None,
    type=click.Path(dir_okay=False),
    show_default=False,
)
@click.option(
    "--auth-key",
    help="Bearer token required on all HTTP requests. Can also be set via AGENTIC_WINDOWS_MCP_AUTH_KEY.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_AUTH_KEY",
    type=str,
    show_default=False,
)
@click.option(
    "--allow-insecure-remote",
    help="Allow binding to non-loopback addresses without authentication (not recommended).",
    is_flag=True,
    default=False,
    show_default=True,
)
@click.option(
    "--ip-allowlist",
    help="Comma-separated list of allowed client IPs or CIDR ranges (e.g. '10.0.0.0/8,192.168.1.5'). IPv4 and IPv6 supported.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_IP_ALLOWLIST",
    type=str,
    show_default=False,
)
@click.option(
    "--tools",
    help="Comma-separated explicit list of tools to enable (e.g. 'Screenshot,Click,Snapshot'). Overrides --exclude-tools.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_TOOLS",
    type=str,
    show_default=False,
)
@click.option(
    "--exclude-tools",
    help="Comma-separated list of tools to remove from the active set (e.g. 'PowerShell,Registry').",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_EXCLUDE_TOOLS",
    type=str,
    show_default=False,
)
@click.option(
    "--cors-origins",
    help="Comma-separated list of allowed CORS origins (e.g. 'https://my-client.example.com'). Defaults to none — no CORS headers are emitted, so browsers block cross-origin requests via Same-Origin Policy.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_CORS_ORIGINS",
    type=str,
    show_default=False,
)
@click.option(
    "--ssl-certfile",
    help="Path to TLS certificate file (.pem) for HTTPS. Requires --ssl-keyfile.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_SSL_CERTFILE",
    type=str,
    show_default=False,
)
@click.option(
    "--ssl-keyfile",
    help="Path to TLS private key file (.pem) for HTTPS. Requires --ssl-certfile.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_SSL_KEYFILE",
    type=str,
    show_default=False,
)
@click.option(
    "--oauth-client-id",
    help="OAuth client ID (pre-provisioned confidential client). Requires --oauth-client-secret.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_OAUTH_CLIENT_ID",
    type=str,
    show_default=False,
)
@click.option(
    "--oauth-client-secret",
    help="OAuth client secret. Requires --oauth-client-id.",
    default=None,
    envvar="AGENTIC_WINDOWS_MCP_OAUTH_CLIENT_SECRET",
    type=str,
    show_default=False,
)
@click.option(
    "--stateless-http",
    help="Run the streamable-http transport in stateless mode (no Mcp-Session-Id header). Lets reconnecting clients survive a server restart without re-handshaking, and removes the per-connection state that prevents horizontal scaling. Has no effect on stdio/sse transports.",
    is_flag=True,
    default=False,
    envvar="AGENTIC_WINDOWS_MCP_STATELESS_HTTP",
    show_default=True,
)
@click.option(
    "--control/--no-control",
    default=True,
    envvar="AGENTIC_WINDOWS_MCP_CONTROL",
    show_default=True,
    help="Enable desktop ownership, input protection and control indicator. Restart required.",
)
@click.option(
    "--control-idle-timeout",
    type=float,
    default=10.0,
    show_default=True,
    envvar="AGENTIC_WINDOWS_MCP_CONTROL_IDLE_TIMEOUT",
    callback=_control_timeout_option,
    help="Positive finite user idle wait in seconds before control resumes. Restart required.",
)
@click.option(
    "--control-policy",
    type=click.Choice(["relaxed", "balanced", "strict"]),
    default="relaxed",
    envvar="AGENTIC_WINDOWS_MCP_CONTROL_POLICY",
    show_default=True,
    help="Desktop gate: relaxed (direct actions), balanced (also possible interference), strict (all tools). Restart required.",
)
def serve(
    ctx,
    transport,
    host,
    port,
    debug,
    config,
    auth_key,
    allow_insecure_remote,
    ip_allowlist,
    tools,
    exclude_tools,
    cors_origins,
    ssl_certfile,
    ssl_keyfile,
    oauth_client_id,
    oauth_client_secret,
    stateless_http,
    control,
    control_idle_timeout,
    control_policy,
):
    global _control_config, _trace_config
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    install_selfpipe_guard()
    if transport == Transport.STDIO.value:
        os.environ.setdefault("NO_COLOR", "1")
    if debug:
        enable_debug()
        logging.getLogger().setLevel(logging.DEBUG)
        for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "fastmcp"]:
            logging.getLogger(name).setLevel(logging.DEBUG)

    # Redaction filter first (#43 item 4) so even config-load errors
    # are scrubbed; resolved credentials register below.
    register_env_secrets()
    install_redaction_filter()

    # Load config file and merge with CLI flags (CLI wins)
    config_path = discover_config_path(config)
    try:
        cfg = load_config(config_path)
    except (FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc))
    _control_config = cfg.control
    _trace_config = cfg.trace
    _control_config.policy = _choose_value(
        ctx, "control_policy", control_policy, cfg.control.policy, "relaxed"
    )
    _control_config.enabled = _choose_value(ctx, "control", control, cfg.control.enabled, True)
    _control_config.idle_timeout_seconds = _choose_value(
        ctx, "control_idle_timeout", control_idle_timeout, cfg.control.idle_timeout_seconds, 10.0
    )

    transport = _choose_value(ctx, "transport", transport, cfg.server.transport, "stdio")
    host = _choose_value(ctx, "host", host, cfg.server.host, "localhost")
    port = int(_choose_value(ctx, "port", port, cfg.server.port, 8000))
    auth_key = _choose_value(ctx, "auth_key", auth_key, cfg.server.auth_key, None)
    stateless_http = bool(
        _choose_value(ctx, "stateless_http", stateless_http, cfg.server.stateless_http, False)
    )
    allow_insecure_remote = bool(
        _choose_value(
            ctx,
            "allow_insecure_remote",
            allow_insecure_remote,
            cfg.server.allow_insecure_remote,
            False,
        )
    )
    ssl_certfile = _choose_value(ctx, "ssl_certfile", ssl_certfile, cfg.server.ssl_certfile, None)
    ssl_keyfile = _choose_value(ctx, "ssl_keyfile", ssl_keyfile, cfg.server.ssl_keyfile, None)
    oauth_client_id = _choose_value(
        ctx, "oauth_client_id", oauth_client_id, cfg.security.oauth_client_id, None
    )
    oauth_client_secret = _choose_value(
        ctx, "oauth_client_secret", oauth_client_secret, cfg.security.oauth_client_secret, None
    )

    # Secret redaction (#43 item 4): register the resolved credentials
    # and scrub log lines / tracebacks from here on.  Tool errors are
    # redacted independently in the error envelope.
    register_secret_values([auth_key, oauth_client_secret])

    cli_tools = [t.strip() for t in tools.split(",") if t.strip()] if tools else []
    cli_exclude = (
        [t.strip() for t in exclude_tools.split(",") if t.strip()]
        if _param_explicit(ctx, "exclude_tools") and exclude_tools
        else list(cfg.tools.exclude)
    )
    cli_allowlist = (
        [e.strip() for e in ip_allowlist.split(",")]
        if ip_allowlist and _param_explicit(ctx, "ip_allowlist")
        else cfg.security.ip_allowlist
    )
    cli_cors = (
        [o.strip() for o in cors_origins.split(",") if o.strip()]
        if cors_origins and _param_explicit(ctx, "cors_origins")
        else list(cfg.security.cors_origins)
    )

    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise click.ClickException("--ssl-certfile and --ssl-keyfile must be provided together.")

    if bool(oauth_client_id) != bool(oauth_client_secret):
        raise click.ClickException(
            "OAuth requires both --oauth-client-id and --oauth-client-secret."
        )

    parsed_allowlist = None
    if cli_allowlist:
        try:
            parsed_allowlist = parse_ip_allowlist(cli_allowlist)
        except ValueError as exc:
            raise click.ClickException(f"Invalid ip_allowlist: {exc}")

    configured_oauth = bool(oauth_client_id and oauth_client_secret)

    if (
        transport != Transport.STDIO.value
        and not is_loopback_host(host)
        and not auth_key
        and not configured_oauth
        and not allow_insecure_remote
    ):
        raise click.ClickException(
            f"Refusing to bind HTTP transport to '{host}' without authentication.\n"
            "  Use --auth-key <token> or --oauth-client-id/--oauth-client-secret.\n"
            "  Or pass --allow-insecure-remote to explicitly allow unauthenticated access (not recommended)."
        )

    if (auth_key or cli_allowlist) and transport == Transport.STDIO.value:
        logger.warning("--auth-key / --ip-allowlist have no effect on stdio transport")

    # DNS rebinding protection: validate Host header against the bind address.
    # Applied automatically for loopback binds; skipped for 0.0.0.0/:: (too broad)
    # and when allow_insecure_remote is set.
    if transport != Transport.STDIO.value and not allow_insecure_remote:
        if is_loopback_host(host):
            computed_allowed_hosts: list[str] | None = ["localhost", "127.0.0.1", "[::1]"]
        elif host not in ("0.0.0.0", "::", ""):
            computed_allowed_hosts = [host]
        else:
            computed_allowed_hosts = None
    else:
        computed_allowed_hosts = None

    # Set up OAuth routes if configured (HTTP transports only)
    oauth_validator = None
    if configured_oauth and transport != Transport.STDIO.value:
        mcp = _build_mcp()
        oauth_store = OAuthStore()
        scheme = "https" if (ssl_certfile and ssl_keyfile) else "http"
        issuer = f"{scheme}://{host}:{port}"
        routes = build_oauth_routes(
            store=oauth_store,
            issuer=issuer,
            configured_client_id=oauth_client_id,
            configured_client_secret=oauth_client_secret,
        )
        for path, (handler, methods) in routes.items():
            mcp.custom_route(path, methods=methods)(handler)
        oauth_validator = lambda tok: validate_oauth_token(oauth_store, tok)  # noqa: E731

    scheme = "https" if ssl_certfile else "http"
    logger.debug(
        "Starting agentic-windows-mcp (transport=%s, %s, auth=%s, oauth=%s, ip-allowlist=%s, cors=%s, tools=%s, exclude=%s)",
        transport,
        scheme,
        "on" if auth_key else "off",
        "on" if configured_oauth else "off",
        cli_allowlist or "off",
        cli_cors or "off",
        cli_tools or "all",
        cli_exclude or "none",
    )
    try:
        _run_server(
            transport=transport,
            host=host,
            port=port,
            auth_key=auth_key,
            ip_allowlist=parsed_allowlist,
            explicit_tools=cli_tools or None,
            exclude_tools=cli_exclude or None,
            ssl_certfile=ssl_certfile,
            ssl_keyfile=ssl_keyfile,
            oauth_validator=oauth_validator,
            cors_origins=cli_cors or None,
            allowed_hosts=computed_allowed_hosts,
            stateless_http=stateless_http,
        )
        logger.debug("Server shut down normally")
    except Exception:
        logger.error("Server exiting due to unhandled exception", exc_info=True)
        raise


def _gen_tls(host: str, cert_path, key_path) -> None:
    """Generate a TLS cert/key pair, preferring mkcert over openssl."""
    from pathlib import Path

    cert_path = Path(cert_path)
    key_path = Path(key_path)

    mkcert = subprocess.run(["where", "mkcert"], capture_output=True).returncode == 0

    if mkcert:
        click.echo("mkcert detected — generating a locally-trusted certificate...")
        install = subprocess.run(["mkcert", "-install"], capture_output=True, text=True)
        if install.returncode != 0:
            raise click.ClickException(f"mkcert -install failed:\n{install.stderr.strip()}")

        sans = [host] if host not in ("0.0.0.0", "") else ["localhost", "127.0.0.1", "::1"]
        result = subprocess.run(
            [
                "mkcert",
                "-cert-file",
                str(cert_path),
                "-key-file",
                str(key_path),
                *sans,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise click.ClickException(f"mkcert failed:\n{result.stderr.strip()}")
        click.echo("  Certificate is automatically trusted by Windows.")
    else:
        click.echo("mkcert not found — falling back to openssl (self-signed)...")
        click.echo("  Tip: winget install FiloSottile.mkcert  for auto-trusted certs next time.")
        result = subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:4096",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "365",
                "-nodes",
                "-subj",
                f"/CN={host or 'agentic-windows-mcp'}",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise click.ClickException(f"openssl failed:\n{result.stderr.strip()}")
        click.echo("  To make Windows trust this cert, run in an elevated PowerShell:")
        click.echo(
            f'    Import-Certificate -FilePath "{cert_path}" -CertStoreLocation Cert:\\LocalMachine\\Root'
        )

    click.echo(f"  cert → {cert_path}")
    click.echo(f"  key  → {key_path}")


_TASK_NAME = "agentic-windows-mcp-server"
_START_SCRIPT_PATH = CONFIG_DIR / "start-server.cmd"
# Supported interpreter tags for the launcher probe (#32), newest first.
# The package requires Python >= 3.12; the launcher never trusts a path
# merely existing — every candidate is run and must import the package.
_LAUNCHER_PY_TAGS = ("3.14", "3.13", "3.12")


def _launcher_script_path():
    """Where install writes the probing launcher (#32).

    Derived from CONFIG_DIR at call time, not frozen at import, so a
    relocated config dir (and tests that relocate it) gets its launcher
    beside its config.
    """
    return CONFIG_DIR / "start-server.ps1"


def _version_file_path():
    """Where install records the package version for the launcher (#32)."""
    return CONFIG_DIR / "version.txt"


def _resolve_program() -> list[str]:
    """Return the argv prefix to invoke `agentic-windows-mcp serve` from Task Scheduler.

    Uses the running interpreter so the wrapper always targets this exact
    installation, regardless of what (if anything) is on PATH.
    """
    return [sys.executable, "-m", "agentic_windows_mcp"]


def _package_version() -> str | None:
    """The installed package version, recorded at install time (#32).

    The launcher's rebuild path installs exactly this version — never
    "latest" — so a rebuilt environment converges on what was installed
    and approved, not on whatever PyPI serves that day.
    """
    from importlib import metadata

    try:
        return metadata.version("agentic-windows-mcp")
    except metadata.PackageNotFoundError:
        return None


def _launcher_script() -> str:
    """The self-healing start launcher written next to the config (#32).

    Incident #31: the old start-server.cmd hardcoded the interpreter
    that happened to run `install`; when that Python's executable later
    vanished from the machine, every supervised relaunch failed
    instantly while the task still reported success. The launcher
    therefore PROBES at every start, in order:

    1. the install venv (``venv\\Scripts\\python.exe``), when it runs
       and imports the package;
    2. each ``py`` launcher tag in ``_LAUNCHER_PY_TAGS``, when it runs
       and imports the package;
    3. otherwise the venv is rebuilt from the first bare interpreter
       that merely runs, installing the version recorded in
       ``version.txt``;
    4. otherwise a loud, specific error is written to server.error.log
       and the launcher exits non-zero.

    The chosen interpreter (path + version + source) is logged on every
    start, so the log always names what is actually serving.
    """
    tags = ", ".join(f"'{tag}'" for tag in _LAUNCHER_PY_TAGS)
    return f"""param([string]$Transport = 'streamable-http', [string]$BindHost = '0.0.0.0', [int]$Port = 8000)
# agentic-windows-mcp self-healing launcher (issue #32) - generated by
# `agentic-windows-mcp install`. Do not hardcode an interpreter path
# here: probe for one that works, on every start.
$ErrorActionPreference = 'Continue'
$dir = $PSScriptRoot
if (-not $dir) {{ $dir = Split-Path -Parent $MyInvocation.MyCommand.Path }}
$venvPy = Join-Path $dir 'venv\\Scripts\\python.exe'
$versionFile = Join-Path $dir 'version.txt'
$errorLog = Join-Path $dir 'server.error.log'
$pyTags = @({tags})

function Write-LauncherLog($message) {{
    Write-Output "[launcher] $(Get-Date -Format o) $message"
}}
function Test-Runs($exe, $prefixArgs) {{
    if (-not $exe) {{ return $false }}
    $null = & $exe @prefixArgs -c "import sys" 2>$null
    return ($LASTEXITCODE -eq 0)
}}
function Test-ImportsPackage($exe, $prefixArgs) {{
    if (-not $exe) {{ return $false }}
    $null = & $exe @prefixArgs -c "import agentic_windows_mcp" 2>$null
    return ($LASTEXITCODE -eq 0)
}}
function Get-ExePath($exe, $prefixArgs) {{
    $path = & $exe @prefixArgs -c "import sys; print(sys.executable)" 2>$null
    return "$path".Trim()
}}
function Get-ExeVersion($exe, $prefixArgs) {{
    $version = & $exe @prefixArgs -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
    return "$version".Trim()
}}
function Invoke-Server($exe, $prefixArgs, $source) {{
    $path = Get-ExePath $exe $prefixArgs
    $version = Get-ExeVersion $exe $prefixArgs
    Write-LauncherLog "interpreter: $path (Python $version) source=$source"
    & $exe @prefixArgs -m agentic_windows_mcp serve --transport $Transport --host $BindHost --port $Port
    exit $LASTEXITCODE
}}

# 1) The install venv, when it still works.
if ((Test-Path $venvPy) -and (Test-ImportsPackage $venvPy @())) {{
    Invoke-Server $venvPy @() 'venv'
}}
# 2) Any py-launcher interpreter that can import the package.
foreach ($tag in $pyTags) {{
    if (Test-ImportsPackage 'py' @("-$tag")) {{
        Invoke-Server 'py' @("-$tag") "py-$tag"
    }}
}}
# 3) Rebuild the venv from the first bare interpreter that runs, and
#    install the version recorded at install time - never "latest".
$bareTag = $null
foreach ($tag in $pyTags) {{
    if (Test-Runs 'py' @("-$tag")) {{ $bareTag = $tag; break }}
}}
if ($bareTag) {{
    Write-LauncherLog "no interpreter can import agentic_windows_mcp; rebuilding venv from py -$bareTag"
    $null = & py "-$bareTag" -m venv (Join-Path $dir 'venv') --clear 2>$null
    $spec = 'agentic-windows-mcp'
    if (Test-Path $versionFile) {{
        $recorded = (Get-Content $versionFile -Raw).Trim()
        if ($recorded) {{ $spec = "agentic-windows-mcp==$recorded" }}
    }}
    Write-LauncherLog "installing $spec into the rebuilt venv"
    & $venvPy -m pip install $spec
    if (Test-ImportsPackage $venvPy @()) {{
        Invoke-Server $venvPy @() 'venv-rebuilt'
    }}
}}
# 4) Nothing usable: fail loudly, in the log and on stderr.
$fatal = "[launcher] $(Get-Date -Format o) FATAL: no usable Python >= 3.12 found - no venv, no py-launcher interpreter can import agentic_windows_mcp, and no bare interpreter is available to rebuild from. Install a supported Python (>= 3.12) and re-run 'agentic-windows-mcp install'."
Add-Content -Path $errorLog -Value $fatal
[Console]::Error.WriteLine($fatal)
exit 1
"""


def _build_start_script(transport: str, host: str, port: int) -> str:
    """The thin .cmd the scheduled task runs: delegate to the launcher.

    The task tracks this .cmd, so the .cmd must stay the entry point —
    but it names no interpreter (#32). PowerShell is the one runtime a
    Windows box guarantees, so the probing lives in start-server.ps1
    beside it; output still lands in the same server logs.
    """
    log_out = CONFIG_DIR / "server.log"
    log_err = CONFIG_DIR / "server.error.log"
    command = subprocess.list2cmdline(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(_launcher_script_path()),
            "-Transport",
            transport,
            "-BindHost",
            host,
            "-Port",
            str(port),
        ]
    )
    return f'@echo off\nsetlocal\n{command} 1>>"{log_out}" 2>>"{log_err}"\n'


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True)


def _headless_task_argument(script_path: str) -> str:
    """Return the conhost argument string that runs ``script_path`` without a visible window."""
    return f'--headless cmd.exe /c "{script_path}"'


def _register_task_powershell(task_name: str, script_path: str) -> subprocess.CompletedProcess:
    """Register an ONLOGON scheduled task via PowerShell at RunLevel Limited.

    Unlike `schtasks /Create /SC ONLOGON`, Register-ScheduledTask with
    -RunLevel Limited does not require an elevated shell.

    The .cmd wrapper is started through ``conhost.exe --headless`` so the long-running
    server gets a hidden console. Executing the .cmd directly allocates a visible
    console (a Windows Terminal window on Windows 11) that stays open for the whole
    session, and closing it kills the server.
    """
    ps = (
        f"$action  = New-ScheduledTaskAction -Execute 'conhost.exe'"
        f" -Argument '{_headless_task_argument(script_path)}';"
        f"$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME;"
        f"$set     = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries;"
        f"Register-ScheduledTask -TaskName '{task_name}' -Action $action"
        f" -Trigger $trigger -Settings $set -RunLevel Limited -Force"
    )
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        text=True,
    )


@main.command("trace-export")
@click.option(
    "--dir",
    "directory",
    default=None,
    help="Trace directory (default: <config dir>/traces).",
)
def trace_export(directory: str | None) -> None:
    """Print the merged JSONL trace timeline (#20) for incident analysis.

    Segments from every server process in the directory are merged in
    timestamp order; unreadable (e.g. truncated tail) lines are counted
    on stderr instead of failing the export.
    """
    import json as _json
    from pathlib import Path as _Path

    from agentic_windows_mcp.infrastructure.trace import default_trace_dir, read_trace

    records, warnings = read_trace(
        _Path(directory) if directory else default_trace_dir()
    )
    for record in records:
        click.echo(_json.dumps(record, ensure_ascii=False))
    if warnings:
        click.echo(
            f"warning: skipped {warnings} unreadable trace line(s)", err=True
        )


@main.command("usage-reset")
def usage_reset() -> None:
    """Reset the durable per-tool usage metrics (#36).

    Deletes usage-stats.json from the config dir and starts a fresh
    window. Run it while the server is stopped: a running server holds
    its counters in memory and will overwrite the file on its next
    flush, resurrecting the old window.
    """
    from agentic_windows_mcp.infrastructure.usage_metrics import (
        UsageMetrics,
        default_stats_path,
    )

    path = default_stats_path()
    UsageMetrics(path=path).reset()
    click.echo(f"usage metrics reset: {path} removed; a fresh window starts now.")
    click.echo(
        "note: if the server is running, restart it — its in-memory "
        "counters would otherwise overwrite this reset on the next flush.",
        err=True,
    )


@main.command()
@click.option(
    "--transport",
    type=click.Choice(["sse", "streamable-http"]),
    default="streamable-http",
    show_default=True,
    help="Transport for the background server (stdio not supported as a service).",
)
@click.option("--host", default="127.0.0.1", show_default=True, help="Host to bind.")
@click.option("--port", default=8000, show_default=True, type=int, help="Port to bind.")
@click.option("--force", is_flag=True, help="Reinstall even if already installed.")
def install(transport: str, host: str, port: int, force: bool) -> None:
    """Install agentic-windows-mcp as a scheduled task that starts at login."""
    query = _schtasks("/Query", "/TN", _TASK_NAME)
    if query.returncode == 0 and not force:
        click.echo(f"Scheduled task '{_TASK_NAME}' is already installed.")
        click.echo("Use --force to reinstall.")
        return

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    # Self-healing launcher (#32): the .cmd the task runs names no
    # interpreter; start-server.ps1 probes for a working one at every
    # start, and version.txt records what the rebuild path must
    # reinstall if every interpreter loses the package.
    _launcher_script_path().write_text(_launcher_script(), encoding="utf-8")
    version = _package_version()
    if version:
        _version_file_path().write_text(version + "\n", encoding="utf-8")
    _START_SCRIPT_PATH.write_text(
        _build_start_script(transport, host, port), encoding="utf-8"
    )

    # Remove any existing task first when forcing a reinstall.
    _schtasks("/Delete", "/TN", _TASK_NAME, "/F")

    result = _register_task_powershell(_TASK_NAME, str(_START_SCRIPT_PATH))
    if result.returncode != 0:
        raise click.ClickException(
            f"Register-ScheduledTask failed:\n{result.stderr.strip() or result.stdout.strip()}"
        )

    run_result = _schtasks("/Run", "/TN", _TASK_NAME)
    if run_result.returncode != 0:
        raise click.ClickException(
            f"schtasks /Run failed:\n{run_result.stderr.strip() or run_result.stdout.strip()}"
        )

    click.echo("Scheduled task installed — server is starting now.")
    click.echo(f"  Task      : {_TASK_NAME}")
    click.echo(f"  Transport : {transport}")
    click.echo(f"  Address   : {host}:{port}")
    click.echo(f"  Launcher  : {_launcher_script_path()} (probes for a working Python >= 3.12 at every start)")
    click.echo(f"  Logs      : {CONFIG_DIR / 'server.log'}")
    click.echo("\nThe server will restart automatically at every login.")
    click.echo("Run `agentic-windows-mcp uninstall` to remove it.")


@main.command()
def uninstall() -> None:
    """Remove the agentic-windows-mcp scheduled task and stop the background server."""
    stop_result = _schtasks("/End", "/TN", _TASK_NAME)
    if stop_result.returncode == 0:
        click.echo("Stopped the running server.")

    delete_result = _schtasks("/Delete", "/TN", _TASK_NAME, "/F")
    if delete_result.returncode == 0:
        click.echo(f"Removed scheduled task '{_TASK_NAME}'.")
    else:
        click.echo("No scheduled task found.")

    if _START_SCRIPT_PATH.exists():
        _START_SCRIPT_PATH.unlink()
        click.echo(f"Removed {_START_SCRIPT_PATH}")

    if _launcher_script_path().exists():
        _launcher_script_path().unlink()
        click.echo(f"Removed {_launcher_script_path()}")

    if _version_file_path().exists():
        _version_file_path().unlink()
        click.echo(f"Removed {_version_file_path()}")

    click.echo("agentic-windows-mcp will no longer start at login.")


@main.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "sse", "streamable-http"]),
    default="sse",
    show_default=True,
    help="Transport mode to configure. Saves the choice to config.toml.",
)
@click.option(
    "--host",
    default="0.0.0.0",
    show_default=True,
    help="Host to bind the server to.",
)
@click.option(
    "--port",
    default=8000,
    show_default=True,
    type=int,
    help="Port to bind the server to.",
)
@click.option("--with-tls", is_flag=True, help="Generate a self-signed TLS certificate and key.")
@click.option("--force", is_flag=True, help="Overwrite existing credentials without prompting.")
def auth(transport: str, host: str, port: int, with_tls: bool, force: bool) -> None:
    """Generate an auth key (and optionally TLS certs) and save to ~/.agentic-windows-mcp/config.toml."""
    config_path = CONFIG_FILE

    cfg = load_config(config_path) if config_path.exists() else WindowsMCPConfig()

    if cfg.server.auth_key and not force:
        click.echo(f"Auth key already set in {config_path}. Use --force to regenerate.")
        return

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    new_key = secrets.token_urlsafe(32)
    cfg.server.auth_key = new_key
    cfg.server.transport = transport
    cfg.server.host = host
    cfg.server.port = port
    click.echo(f"Generated auth key: {new_key}")

    if with_tls:
        if transport == "stdio":
            raise click.ClickException("TLS has no effect on stdio transport.")
        cert_path = CONFIG_DIR / "cert.pem"
        key_path = CONFIG_DIR / "key.pem"
        _gen_tls(host, cert_path, key_path)
        cfg.server.ssl_certfile = str(cert_path)
        cfg.server.ssl_keyfile = str(key_path)

    write_config(cfg, config_path)
    click.echo(f"\nSaved to {config_path}")

    if transport == "stdio":
        _echo_section("Claude Desktop config (stdio)")
        click.echo(
            """\
{
  "mcpServers": {
    "agentic-windows-mcp": {
      "command": "uvx",
      "args": ["agentic-windows-mcp", "serve"]
    }
  }
}"""
        )
        return

    scheme = "https" if with_tls else "http"
    mcp_url = f"{scheme}://{host}:{port}/mcp/"
    sse_url = f"{scheme}://{host}:{port}/sse"

    _echo_section("Start the server")
    click.echo("  agentic-windows-mcp serve")

    if transport == "sse":
        _echo_section("Claude Desktop config (SSE)")
        click.echo(
            f"""\
{{
  "mcpServers": {{
    "agentic-windows-mcp": {{
      "type": "sse",
      "url": "{sse_url}",
      "headers": {{ "Authorization": "Bearer {new_key}" }}
    }}
  }}
}}"""
        )
    else:
        _echo_section("Claude Desktop config (Streamable HTTP)")
        click.echo(
            f"""\
{{
  "mcpServers": {{
    "agentic-windows-mcp": {{
      "type": "http",
      "url": "{mcp_url}",
      "headers": {{ "Authorization": "Bearer {new_key}" }}
    }}
  }}
}}"""
        )


if __name__ == "__main__":
    main()
