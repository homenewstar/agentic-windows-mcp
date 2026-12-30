<div align="center">

<img src="assets/logo.png" alt="Agentic Windows MCP" width="120">

# Agentic Windows MCP

### Your AI agent's hands on your Windows PC — from anywhere on Earth

**Full remote desktop control · Deep browser DevTools · Real coding on your own machine, driven by any AI agent**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE.md)
[![PyPI](https://img.shields.io/pypi/v/agentic-windows-mcp.svg)](https://pypi.org/project/agentic-windows-mcp/)
![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%7C%2011-blue)
![Python](https://img.shields.io/badge/Python-3.12%2B-yellow)
![Protocol](https://img.shields.io/badge/Protocol-MCP-purple)
![Tools](https://img.shields.io/badge/Tools-52-orange)
[![Trendshift](https://img.shields.io/badge/Trendshift-Track%20the%20trend-ff6b35)](https://trendshift.io)

**English** · [Tiếng Việt](README.vi.md) · [한국어](README.ko.md) · [中文](README.zh.md)

</div>

---

## 🎬 See it in action

The left half is **muse.ai** (Meta's hosted agent). The right half is a **self-hosted clone of it, built from scratch** — and the hands driving both screens belong to AI agents connected through Agentic Windows MCP. Every click, keystroke, file edit and browser inspection in this video was performed by an agent, on a real PC, through this server.

<div align="center">

<video src="https://github.com/homenewstar/agentic-windows-mcp/raw/refs/heads/main/assets/demo-clone.mp4" controls width="100%"></video>

<a href="assets/demo-clone.mp4"><img src="assets/demo-poster.jpg" alt="Watch: muse.ai original (left) vs the self-hosted clone built by agents through Agentic Windows MCP (right)" width="100%"></a>

▶ **[Watch the demo — 34 seconds](assets/demo-clone.mp4)**: original vs. clone, side by side, both operated live by AI agents.

</div>

---

## 🤖 A product built 100% automatically — no human hands

This project is itself the proof of concept. It was produced **entirely by an automated trio**, replacing the human developer end-to-end:

| The trio | Role in the pipeline |
|---|---|
| **ChatGPT Web** | The brain: planning, coding, reviewing, deciding — through a browser, like a human would |
| **GitHub** | The backbone: source of truth, version history, releases, CI |
| **A personal computer** | The workplace: where code actually ran, apps actually opened, tests actually executed |

ChatGPT Web connected to GitHub and to the personal computer, and the loop — *write code → run it on the real machine → look at the real screen → fix → commit* — ran **fully automatically, in place of a human**.

The flagship result of that loop is the demo above: a from-scratch clone of muse.ai, built and verified screen-by-screen against the original:

- 🎯 **Frontend fidelity: 99%** — layout, spacing, typography and interactions matched pixel-by-pixel against the reference
- ⚙️ **Backend coverage: > 60%** — agent loop, tools, memory, scheduling, approvals and security model re-implemented
- ⏱️ **Total time: just over 1 day** — from an empty repository to a working, self-hosted product

Agentic Windows MCP is the component that made the "personal computer" leg of that trio real. **Install it, and any agent you use gets the same power over your machine.**

---

## 💡 The core idea — three pillars

Alone, an AI agent can only *talk*. Alone, your PC just *sits there*. **Agentic Windows MCP** is the bridge that turns the two of them — plus GitHub — into a complete working machine:

| Pillar | Role | Lives where? |
|---|---|---|
| **1. GitHub** | The source hub: sync, version history, the meeting point of every change | GitHub's cloud |
| **2. The AI Agent** | The "brain": Muse, ChatGPT, Claude, Gemini, DeepSeek… analyzes, decides, writes code, issues commands | Web, phone app, another machine — anywhere |
| **3. Your computer / server** | The "hands + the real workplace": projects live here, code runs here, real apps open here — Agentic Windows MCP is installed here to execute | Home PC, office machine, Windows VPS… |

The three pillars are **completely independent geographically**, joined by only two pipes: the **MCP protocol** (Agent ⇄ your machine) and **Git** (your machine ⇄ GitHub). So:

- You're at a café, you open ChatGPT on your phone → give an order → the agent drives the PC at home: opens the project, edits code, runs tests, commits and pushes to GitHub. You arrive home: everything is done.
- Or collapse all three into **a single machine**: the agent app runs on the same PC, the code lives on the same PC — Agentic Windows MCP lets the agent operate it like a programmer sitting in front of it.

---

## ✨ Key features

### 🖥️ Total desktop control
- **Mouse & keyboard like a human**: click, double/right-click, multi-point drag paths, press-and-hold, swipe, Unicode text typing, hotkey chords, scrolling — down to pixel precision.
- **Reads the screen via the UI Automation tree**: a "Snapshot" of the UI Automation tree — the whole desktop, or scoped to a single window — with numbered screenshot annotations — the agent understands UIs **without a vision model**.
- **Window & app management**: launch apps, switch/close/resize windows, multi-monitor, virtual desktops, region screenshots.
- **Clipboard, notifications, displays**: read/write clipboard, send system notifications, manage screens.

### ⚙️ System automation
- **Unrestricted PowerShell**: run commands, install software, administer the system — including **background jobs** (`background: true`, then `JobStatus` / `JobOutput` / `JobStop`) for long-running commands that must not block the agent.
- **FileSystem**: read/write/list/move files & folders — read and edit source code directly.
- **Registry & Process**: inspect/edit the registry, list & terminate processes.
- **Scrape**: download and extract web page content.

### 🌐 Browser inspection like real DevTools (F12)
The Browser toolset connects to your already-open Chrome/Edge/Brave via **CDP (Chrome DevTools Protocol)**:
- Navigate, manage tabs, DOM snapshots, element queries, visual highlighting, arbitrary JavaScript execution.
- Deep CSS: computed styles, **matched rules** (which rule wins, from which stylesheet), `::before`/`::after`, animations — plus the **Accessibility tree**.
- **Deep Network**: response bodies, request payloads, per-phase timing (DNS/TCP/TLS/TTFB), transfer sizes, redirect chains, failed requests, WebSocket frames, TLS certificate details.
- **Application storage**: cookies (including **HttpOnly**), local/session storage, IndexedDB, Cache Storage, Service Workers.
- **Sources**: list & read the full source of every script/stylesheet.
- **Attach, don't launch**: the toolset attaches to a browser you already run with remote debugging. Discovery reads each profile's `DevToolsActivePort` and probes the endpoint before trusting it (a stale file falls through to the next candidate); when nothing debuggable answers, the failure is a typed `BROWSER_NOT_DEBUGGABLE` carrying the per-candidate discovery report — never a raw connection error — and a failed discovery is cached for 45 s instead of being re-paid on every call. If the Playwright driver dies mid-session it is reset once automatically; a second death surfaces as the typed `DRIVER_DEAD`. The server never relaunches your browser behind your back — attaching may instead ask for your consent click (see the Guide's `browser` topic).

### 👨‍💻 Remote coding on your own machine
Combine the toolsets and an agent can run the full life-cycle of a coding task right on your PC: open the IDE/project folder → read code → edit files → build & test via PowerShell → open the browser and verify with DevTools → fix → `git commit` & `git push` to GitHub. You just give orders and supervise — from your phone if you like.

### 🎯 Precision & reliability for agents
- **Strict element refs**: every Snapshot labels interactive elements (`@e…`; scrollable ones `@s…`) and stores each element's full identity evidence — role, `AutomationId`, stable name/description, plus the window handle corroborated by its process's creation-time token. `Invoke` / `SetValue` / `Toggle` re-resolve the ref against the live window by counting matches: exactly one → act; none → `STALE_REF`; several → `AMBIGUOUS_TARGET`. Never a guess — and control values and bounds never count as identity. Scoped captures keep the same evidence: the region filter behind window-scoped and cropped snapshots carries `runtime_id` and `window_handle` through the rebuild, so a ref minted from a partial capture re-resolves exactly like a full-desktop one.
- **Query tools**: `Find` locates elements in the current snapshot by role, name or AutomationId; `Get` reads one property of a ref; `Is` evaluates a predicate — simple questions no longer need a full re-capture.
- **Actionability auto-wait**: before a ref action dispatches, a live battery (visible / enabled / bounding-rect stable) is polled inside a bounded budget, so a button that only enables a second later simply works; terminal failures (unsupported pattern, stale ref) still fail fast. The same battery backs `Click` by element label: the click waits for the labelled element to become ready and lands on its live position — a stale or ambiguous label fails typed instead of blind-clicking its old coordinates.
- **Batch**: run a whole sequence in one `Batch` call — a single control-gate acquisition, per-step results, and a stop at the first failure with the remaining steps honestly reported as not run.
- **Typed errors, safe retries**: every action result ends with a delivery disposition and every failure with a typed error code, so an agent retries only when `retry=safe` — no double-submits, no toggle-undoes-itself (see *Action results* below). The taxonomy covers every layer, never a raw platform error: a UIA element that dies mid-capture surfaces as `UIA_CAPTURE_FAILED` instead of a raw COM error (see *Scoped snapshots, drill-down, and honest partial captures* below), and the browser tools report `BROWSER_NOT_DEBUGGABLE` / `DRIVER_DEAD` in the same envelope (see *Browser inspection* above).
- **Channel health with evidence**: the `health` block in `ControlStatus` doesn't just flag that something failed — `last_fault` names the fail-open site plus the measured detail behind it (the indicator probe's own stored exception, or which thread currently holds the coordinator lock), and every recovery attempt is listed under `recovery_events`, so a wedged channel is diagnosed from evidence after the fact, not guessed at.
- **Guide, sessions, trace**: the `Guide` tool serves the bundled agent playbook stamped with the version actually running; `Session` namespaces snapshot refs per task; an opt-in JSONL trace records every call for incident analysis (details below).
- **Usage metrics built in**: `ControlStatus` also carries a `usage` block — per-tool call and success counts, errors grouped by typed code, and p50/p90 latency — persisted across restarts in `usage-stats.json` in the config dir. Only names, outcomes and durations are ever recorded, never arguments or result content. Only the running server ever writes the file — the store behind any other in-process use (a test run, a script importing the analytics wrapper) is memory-only and cannot create or overwrite it, and the test suite runs against an isolated config dir (`AGENTIC_WINDOWS_MCP_CONFIG_DIR`), so a test run on the same machine can't clobber the operating history. Reset the window with `agentic-windows-mcp usage-reset` (server stopped).

### 🛡️ Safety & control stay yours
- **Always-on visual indicator**: while the AI is in control, your screen shows a **glowing border** + a notice panel at the top edge + an aura around the cursor — it never controls your PC "in secret".
- **Take-back key**: press **`Ctrl + Alt + Shift + Space`** to seize control back instantly; the agent only resumes after you've been idle long enough.
- **Three control policies** (`relaxed` / `balanced` / `strict`): at strict, *every* action passes through the control gate with the indicator shown.
- **Agent-priority mode** (optional): the agent is not interrupted by ordinary mouse/keyboard input — only the chord above can take over.
- **Mandatory authentication**: API key via `Authorization: Bearer <token>` header or OAuth; expose the endpoint only over a private network (Tailscale/WireGuard) or HTTPS.
- **No telemetry by default**: the source ships with no tracking key; usage analytics activates only if you set the `POSTHOG_API_KEY` environment variable yourself.
- **UIPI fail-closed**: before physical input or a UIA pattern write, the server compares token integrity levels; a higher-integrity target (e.g. an app running as administrator) gets a typed `PERM_DENIED` and nothing is sent — `SendInput` reporting success is never treated as proof of delivery (see *Integrity levels (UIPI)* below).
- **Password fields stay secret**: elements marked `IsPassword` never expose their value in snapshots, results or logs, and `SetValue` never echoes what was typed into them.
- **Protected processes**: the kill path refuses session-critical images (`explorer.exe`, `csrss.exe`, `smss.exe`, `winlogon.exe`, `wininit.exe`, `dwm.exe`) by exact name match — a lookalike like `explorer-notes.exe` stays closable (see *Protected processes* below).
- **A channel that heals itself**: `ControlStatus` exposes a health block (watchdog liveness, recovery events, and `last_fault` for the most recent fail-open — its measured detail is covered under *Precision & reliability* above). When the control channel wedges, opt-in `health_recovery` restarts its input-monitor threads in-process; if thread restarts stop clearing the latch, it escalates to a controlled process restart so the scheduler/watchdog bring up a fresh server instead of leaving a zombie holding the port.

---

## 🏗️ Workflow & architecture

<div align="center">

<img src="assets/workflow.png" alt="Workflow: one tool call, end to end" width="100%">

*One tool call, end to end — request → plan → connect → authenticate → control gate → execution → result. [Interactive version](assets/workflow.html).*

<img src="assets/architecture.png" alt="Runtime architecture" width="100%">

*Runtime architecture — transport + auth, the FastMCP server, the control plane, and the desktop / system / browser layers over Windows. [Interactive version](assets/architecture.html).*

</div>

```
                    ┌─────────────────────────────┐
                    │           GITHUB            │
                    │   source · sync · releases  │
                    └──────────────┬──────────────┘
                          git push/pull
                    ┌──────────────▼──────────────┐
  ┌─────────────┐   │   YOUR COMPUTER             │      ┌──────────────────┐
  │  AI AGENT   │   │  ┌───────────────────────┐  │      │      USER        │
  │ Muse ·      ├───┼─►│  AGENTIC WINDOWS MCP  │◄─┼──────┤ supervises ·     │
  │ ChatGPT ·   │MCP│  │  52 control tools     │  │ sees │ glowing border   │
  │ Claude ·    │◄──┼──┤  mouse · keys · apps  │  │      │ · notice panel   │
  │ Gemini ·    │   │  │  PowerShell · files   │  │      │ · Space chord*   │
  │ DeepSeek... │   │  │  Browser DevTools     │  │      └──────────────────┘
  └─────────────┘   │  └───────────────────────┘  │
  (web / app /      │   Windows 10 / 11           │
    another PC)     └─────────────────────────────┘
                     *take-back chord: Ctrl + Alt + Shift + Space
```

```
Agent (MCP client)
   │  JSON-RPC: stdio / Streamable HTTP (+ Bearer token / OAuth)
   ▼
Agentic Windows MCP (FastMCP, Python)
   ├── Desktop layer .... Win32 API + UI Automation (element tree, screenshots)
   ├── Control plane .... the gate: glowing border, notice panel, policies
   │                      relaxed/balanced/strict, take-back chord, lease queue
   ├── System layer ..... PowerShell, FileSystem, Registry, Process
   └── Browser layer .... Playwright + raw CDP (Network/CSS/DOM/
                          Accessibility/Debugger/Storage domains)
   ▼
Windows 10 / 11
```

The main source lives in `src/agentic_windows_mcp/` (`desktop/`, `browser/`, `tools/`, `infrastructure/`, `filesystem/`, `powershell/`, `registry/`, `uia/`…).

---

## 🚀 Installation (on the Windows machine to be controlled)

**Requirements**: Windows 10/11 · Python 3.12+ · [uv](https://docs.astral.sh/uv/) · Git.

### Option 1 — from PyPI (quickest)

```powershell
pip install agentic-windows-mcp
# or, isolated, with uv:
uv tool install agentic-windows-mcp
```

### Option 2 — from source

```powershell
git clone https://github.com/homenewstar/agentic-windows-mcp.git
cd agentic-windows-mcp
uv sync
```

> The Browser/DevTools tools talk to your existing Chrome/Edge over CDP. If you also want the server to launch its own Chromium, run `playwright install chromium` once.

### Run the server

**HTTP mode (for remote agents / over the network)** — with an auth key:

```powershell
# Create / rotate the auth key (stored in ~/.agentic-windows-mcp/)
agentic-windows-mcp auth

# Start the MCP server over HTTP
agentic-windows-mcp serve --transport streamable-http --host 0.0.0.0 --port 8000
# Endpoint: http://<your-PC-IP>:8000/mcp
```

(When installed from source, prefix the commands with `uv run`.)

**stdio mode (agent on the same machine**, e.g. Claude Desktop, Cursor, VS Code): see the connection configs below — the client launches the server itself via `uvx`.

### Start with Windows

```powershell
agentic-windows-mcp install     # create the "agentic-windows-mcp-server" Scheduled Task
agentic-windows-mcp uninstall   # remove the task and stop the server
```

For a full new-PC setup, the repo ships `scripts/setup-new-pc.ps1` (v4): it **detects an already-installed Python ≥ 3.12 before downloading anything**, installs the package into a venv under `~/.agentic-windows-mcp/`, and registers the task. The task's launcher (`start-server.ps1`, generated by `install`) probes for a working interpreter at **every** start — venv first, then system Pythons — and rebuilds the venv from the first one that runs and imports the package, so a Python that later breaks or vanishes no longer takes the server down with it.

### Expose the endpoint safely

Never open the port directly to the Internet. Use one of:

- **Tailscale** (recommended): install Tailscale on both the PC and your device, then `tailscale serve --bg --https=443 http://127.0.0.1:8000` — the endpoint appears only inside your private tailnet.
- **WireGuard / a self-hosted VPN**, or an HTTPS reverse proxy (Caddy/Nginx) with authentication.

### Configuration

The config file lives at `~/.agentic-windows-mcp/config.toml`:

```toml
[server]
# default host / port / transport...

[control]
enabled = true
policy = "strict"        # relaxed | balanced | strict
idle_timeout_seconds = 10
```

The whole config directory can be relocated with the `AGENTIC_WINDOWS_MCP_CONFIG_DIR` environment variable. The usage metrics file (`usage-stats.json`) lives in the same directory — see *Usage metrics built in* above.

**One control owner per desktop.** Running two server instances that both arm the control plane on the same desktop (for example a standalone server plus a copy bundled inside another app) is tolerated but not fully supported: each instance installs its own input hooks and overlay, and they can interfere. One control owner at a time is the recommended configuration. When it happens, `ControlStatus` reports `health.dual_instance: true` (with `dual_instance_age_seconds`) and the server logs a warning — detection only; neither instance is refused or degraded.

---

## 🔌 Connect your AI agent

The general rule: **any application that speaks MCP (Model Context Protocol) can connect**, over stdio (same machine) or Streamable HTTP (over the network, with an `Authorization: Bearer <API_KEY>` header).

### Muse (muse.ai) & web/app agents
Web-based agents don't install software on your machine — they connect to Agentic Windows MCP's HTTP endpoint:

1. Run the server in HTTP mode as above and expose it via Tailscale/HTTPS.
2. In the agent, add a **custom connector / MCP server** with the URL `https://<your-machine>/mcp` and your auth key.
3. The agent sees all 52 tools and can drive your PC — including opening projects, editing code and pushing to GitHub.

### ChatGPT
ChatGPT supports MCP through **Developer mode / Connectors**:

1. Settings → Connectors → enable Developer mode → *Create* a new connector.
2. Enter the MCP URL (`https://<your-machine>/mcp`) and the API key.
3. In a conversation, enable the connector and give an order, e.g.: *"Open project X on my PC, run the tests and fix whatever fails."*

### Claude (Claude Desktop & Claude Code)
Same machine — stdio, Claude launches the server itself:

```json
{
  "mcpServers": {
    "agentic-windows-mcp": {
      "command": "uvx",
      "args": ["agentic-windows-mcp"]
    }
  }
}
```

Different machine — point it at the HTTP endpoint:

```json
{
  "mcpServers": {
    "agentic-windows-mcp": {
      "url": "http://<your-PC-IP>:8000/mcp",
      "headers": { "Authorization": "Bearer <API_KEY>" }
    }
  }
}
```

Claude Code: `claude mcp add --transport http agentic-windows-mcp http://<your-PC-IP>:8000/mcp --header "Authorization: Bearer <API_KEY>"`.

### Gemini
- **Gemini CLI**: add the same `mcpServers` block as Claude's above to `~/.gemini/settings.json` (stdio, or `httpUrl` + `headers`).
- **Google AI Studio / Gemini API**: use the MCP client built into your app and point it at the same HTTP endpoint.

### DeepSeek & every other agent
DeepSeek (and other models) connect in two ways:

- **Through an existing MCP host**: Cursor, VS Code (Copilot agent mode), Cline, Continue, Windsurf… — just add the `mcpServers` block above; the model behind it doesn't matter, DeepSeek included.
- **Directly over HTTP**: any agent framework (LangChain, LlamaIndex, your own code…) that can POST JSON-RPC to `/mcp` with the auth header works.

### Quick reference

| Agent / Client | Connection | Notes |
|---|---|---|
| Muse (web/app) | HTTP connector | Remote agent, drives the PC over Tailscale/HTTPS |
| ChatGPT | HTTP connector (Developer mode) | Developer mode must be enabled |
| Claude Desktop / Code | stdio or HTTP | stdio when on the same machine |
| Gemini CLI | stdio or HTTP | `mcpServers` config |
| DeepSeek | Via an MCP host (Cursor/Cline/VS Code…) | The model is interchangeable |
| Cursor / VS Code / Windsurf | stdio or HTTP | Add the `mcpServers` block |

---

## 🧰 The toolset (52 tools)

| Group | Tools |
|---|---|
| **Desktop control** | `Click`, `Type`, `Move`, `Scroll`, `Shortcut`, `MultiSelect`, `MultiEdit`, `Snapshot`, `Screenshot`, `Wait`, `WaitFor` |
| **Element refs & queries** | `Invoke`, `SetValue`, `Toggle`, `Find`, `Get`, `Is`, `Batch` |
| **Apps & system** | `App`, `PowerShell`, `JobStatus`, `JobOutput`, `JobStop`, `FileSystem`, `Registry`, `Process`, `Clipboard`, `Notification`, `DisplayInventory`, `Scrape` |
| **Control gate** | `ControlStatus` (who currently holds control, which policy applies, channel health, and the `usage` metrics block), `Guide` (the bundled, version-matched agent playbook: `core` / `windows` / `operations` / `browser`), `Session` (named ref namespaces) |
| **Browser (CDP)** | `Browser_Connect`, `Browser_Navigate`, `Browser_ManageTabs`, `Browser_GetPageSnapshot`, `Browser_QueryElements`, `Browser_Interact`, `Browser_TakeScreenshot`, `Browser_Highlight`, `Browser_EvaluateScript` |
| **Deep DevTools** | `Browser_GetCssStyles`, `Browser_GetComputedStyle`, `Browser_GetMatchedStyles`, `Browser_GetAccessibilityTree`, `Browser_ListConsoleMessages`, `Browser_ListNetworkRequests`, `Browser_GetNetworkDetails`, `Browser_GetStorage`, `Browser_ListPageSources`, `Browser_GetSourceText` |

### Scoped snapshots, drill-down, and honest partial captures

`Snapshot` can narrow what it captures instead of always walking the whole desktop:

- **Window scope** — `window=<handle>` or `window="<title or process name>"` captures only that window's tree and refs. A name that matches several windows returns the candidate handles rather than guessing; the refs from a scoped capture work with `Invoke`/`SetValue`/`Toggle` like any other snapshot's.
- **Drill-down** — `root_ref='@e12'` re-observes only that element's subtree. The subtree's refs *extend* the current snapshot: elements already labelled keep their labels, new elements append, and the Snapshot ID is unchanged, so parent and drill-down refs stay valid together. If the element dies mid-capture (a virtualized row being recycled), the failure is a typed `UIA_CAPTURE_FAILED`, not a raw COM error.
- **Completeness** — every capture reports `Capture Completeness`. When the element budget cuts the walk, the capture is `PARTIAL` and each cut node in the tree is marked `[truncated — N children, not all shown]`, so "children not shown" is never mistaken for "no children" (a cut container is kept in the tree precisely so the marker survives).

Chromium/Electron wrapper containers were evaluated for explicit skipping: anonymous no-name containers already never become semantic-tree nodes and never consume the element budget (the budget counts only elements actually emitted), while the walk still descends through them to reach actionable descendants — so output size is already wrapper-free without hiding any native container, and no additional Chromium-gated skipping is applied.

---

## 💬 Example orders to give your agent

- *"Open the project `D:\code\shop-web` on my PC, run the tests, fix every failing one, then commit and push to GitHub."*
- *"My homepage loads slowly — open it in Chrome, inspect the Network tab and tell me which requests are slow and why."*
- *"Read the sales report spreadsheet in Downloads, summarize revenue by month and save it as a new file."*
- *"Install Node.js and VS Code on this machine, and configure git with my name and email."*
- *"Open the notes app, paste today's meeting content from the clipboard and save it."*

---

## 📈 Trend tracking

Follow this project on **[Trendshift](https://trendshift.io)** — the platform that records the trending history of GitHub repositories:

<div align="center">

[![Trendshift](https://img.shields.io/badge/Trendshift-Explore%20trending%20repositories-ff6b35?style=for-the-badge)](https://trendshift.io)

</div>

> Once the repository appears on GitHub Trending, its live Trendshift badge (rank & history) will be embedded right here.

---

## 🤝 Contributing

Contributions are welcome — please read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short: work happens on the `main` branch, and the test suite must pass (`uv run pytest`) before a change lands. Before changing a role/pattern mapping or an input/encoding assumption, check the measured-behaviour ledger in [`probes/windows/FINDINGS.md`](probes/windows/FINDINGS.md).

## ⚖️ Integrity levels (UIPI)

Windows blocks input from a lower-integrity process to a higher-integrity window (e.g. an app running as administrator) — and `SendInput` reports success anyway, so the injection count is never proof of delivery (findings ledger W-002 in `probes/windows/FINDINGS.md`). Before sending physical input or a UIA pattern write, the server compares token integrity levels and fails closed with a `PERM_DENIED` error when the target process outranks it, sending nothing. To drive an elevated app, run the server itself elevated to the same level. Observation (Snapshot, screenshots) of elevated windows is unaffected.

## 🛡️ Protected processes

Terminating the wrong process breaks the user's desktop session, so the process-kill path refuses a protected list of session-critical images outright, before any termination attempt: `explorer.exe`, `csrss.exe`, `smss.exe`, `winlogon.exe`, `wininit.exe`, `dwm.exe`. The refusal is a typed `PROTECTED_PROCESS` error and is enforced in the shared kill path, so every consumer (the Process tool today, any future one) behaves identically. Matching is the **exact image name**, case-insensitive — never a substring — so a lookalike app such as `explorer-notes.exe` remains closable.

## 🧲 Release guards for multi-event sequences

Sequences that hold physical state — a drag's mouse button, MultiSelect's Ctrl, a SendKeys chord, even a single click's down/up pair — arm a release guard before their first event, so an abort (exception, gate preemption, takeover) cannot leave a button or modifier logically held:

- **Ledger-tracked holds** (drag, Ctrl-multi-select): the input ledger records the hold *before* injecting the down, and the sequence releases it in a `finally`. The release never masks the outcome: if the sequence failed, its error propagates; if it completed but the release could not be delivered, the result is a typed `RELEASE_UNCONFIRMED` error (disposition `delivered_unverified`, retry unsafe) instead of a clean-looking success.
- **Self-guarded primitives**: `SendKeys` records every key before injecting it and sweeps key-ups for anything still pressed when interrupted; the click primitives attempt one corrective up after a failed up, then report `RELEASE_UNCONFIRMED` if even that cannot be delivered.
- **Backstop**: on gate loss the coordinator releases every ledger hold, and stale-input recovery sweeps holds whose physical state no longer matches. The two layers cannot double-release: a sequence's own release pops its ledger entry, and the ledger re-checks the physical state before injecting an up, so a user's own physical press is never stolen.

## 🗂️ Sessions and the JSONL trace

**Sessions** namespace the snapshot refs. `Session` with `mode='start'` and a session id activates that namespace: Snapshots register into it, and refs from any other session stop resolving (a cross-session attempt fails with a `STALE_REF` that names the owning session, so the recovery is obvious). `mode='end'` returns to the default session; an ended session's refs are kept and resume when it is started again. Each session has a manifest under `~/.agentic-windows-mcp/sessions/<id>/` recording when it was created and ended.

**Trace** (opt-in): enable it in `config.toml` — `[trace] enabled = true`, with optional `directory = "D:/traces"` — and the server appends a JSONL trace under `~/.agentic-windows-mcp/traces/` (or the configured directory): one segment per process, first line a meta record (schema version, server version, pid, start time). The `AGENTIC_WINDOWS_MCP_TRACE` environment variable still works and overrides the config's `enabled` in either direction. Events cover tool calls (name, outcome, duration — **never arguments**, so no password value or credential can land in the trace), snapshot registrations, session lifecycle, and gate recovery/escalation actions. The schema evolves additively only. Merge all segments into one deterministic timeline for incident analysis with:

```
agentic-windows-mcp trace-export [--dir <path>]
```

Truncated or corrupt tail lines (what a killed process leaves behind) are skipped with a warning count instead of failing the export. A single session can request tracing for itself with `Session mode='start', trace=True` even when the server-wide switch is off. **Replay screenshots** — a frame from just before and just after each action call, stored beside the segment — are a separate, stronger opt-in: `[trace] capture_screenshots = true`, or `artifacts=True` on a session start. They are **unredacted screen content** (anything visible on the desktop lands in them); treat the files as sensitive, and note no environment variable can enable them.

## 🎯 Action results: delivery & retry dispositions

Every action tool (Click, Type, Scroll, Move, Shortcut, MultiSelect, MultiEdit, Invoke, SetValue, Toggle, PowerShell) ends its result with a machine-readable disposition, and every failure from those tools ends with a typed error envelope:

```
[disposition delivery=delivered_unverified retry=unsafe]
[error code=STALE_REF delivery=not_delivered retry=safe recovery=refresh_snapshot_then_retry_original]
```

`delivery` says whether the input reached the application (`not_delivered`, `delivery_uncertain`, `delivered_unverified`, `delivered_verified`, `unknown`); `retry` is derived from it — **only `not_delivered` is safe to retry**. When a failure reports `retry=unsafe` or `unknown`, do not repeat the action blindly: observe first (Snapshot, ControlStatus), because a repeated click can submit twice and a repeated toggle undoes itself. The human-readable message — including the existing `STALE_REF:` / `PERM_DENIED:` prefixes — stays in front of the envelope; branch on the `code=` token, never on the prose. Read-only tools send no input, so their failures are inherently `not_delivered` / retry-safe.

## 🔒 Security

This server can perform real, irreversible actions on the machine it runs on. Read [SECURITY.md](SECURITY.md) before deploying, and report vulnerabilities privately via [GitHub Security Advisories](https://github.com/homenewstar/agentic-windows-mcp/security/advisories/new) — never as a public issue.

## 📄 License

Released under the **Apache License 2.0** — © 2026 **Vu Manh Ruy**. See [LICENSE.md](LICENSE.md) and [NOTICE](NOTICE) for details.
