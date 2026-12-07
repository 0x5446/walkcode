<div align="center">

# WalkCode

**Walk away from your desk without leaving your coding agents behind.**

A channel-native Feishu / Lark runtime for **Claude Code**, **OpenAI Codex**, and **Antigravity CLI (`agy`)** — observe live terminal sessions, handle approvals and questions via interactive cards, and hand off control seamlessly between terminal and IM.

[![Release](https://img.shields.io/github/v/release/0x5446/walkcode?style=flat-square)](https://github.com/0x5446/walkcode/releases/latest)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-macOS-000000?style=flat-square&logo=apple&logoColor=white)](docs/lark-profile-deploy.md)
[![License](https://img.shields.io/github/license/0x5446/walkcode?style=flat-square)](LICENSE)

**English** | [简体中文](README_ZH.md)

</div>

---

## Why WalkCode

Most remote coding-agent wrappers scrape a terminal buffer over `tmux` and inject synthetic keystrokes. They break on interactive prompts, fight with your local terminal, and lose state on restarts.

WalkCode takes a **channel-native** approach:

- **Zero tmux hacks, zero keystroke injection** — Talks directly to each agent's official headless protocol (`claude-agent-sdk`, `codex app-server` JSON-RPC, `agy acp --stdio`) and public hook interfaces.
- **Single-Master UI Ping-Pong** — Start a session in your terminal and watch it live in a Feishu/Lark thread. Step away? Tap **Takeover** to continue from your phone. Back at your desk? Resume in the terminal and WalkCode yields control cleanly. One thread, full lineage.
- **No public webhook or ngrok** — Connects outbound over Feishu/Lark WebSocket (`open.feishu.cn` and `open.larksuite.com`) directly from your Mac.
- **Production-grade durability & isolation** — Persist-before-ack durable inbox, retryable outbox, fail-safe hook abstention when the daemon is offline, strict `1 Runtime = 1 Profile = 1 Bot = 1 Agent` credential isolation, and 1,200+ automated tests.

---

## Supported Agents

| Capability | Claude Code | OpenAI Codex | Antigravity CLI (`agy`) |
| --- | --- | --- | --- |
| **Headless Transport** | `claude-agent-sdk` | Managed `codex app-server` (JSON-RPC) | `agy acp --stdio` (JSON-RPC) |
| **Live TUI Observation** | Hooks + transcript narration | Hooks + rollout mirroring | Hooks + transcript narration |
| **Takeover & Terminal Reclaim** | `claude --resume <id>` | `codex resume <id>` | `agy --resume <id>` |
| **TUI Approval Modes** | `tui_first` / blocking `--gate` / `ask_only` | Native + mirror | `tui_first` / blocking `--gate` / `ask_only` |
| **Settings-Aware Filtering** | Reads `settings.json` allow rules | Reads `config.toml` & sandbox | Reads `settings.json` (`toolPermission`, `permissions.allow`) |
| **Interactive Cards** | Status, tool progress, permissions, `AskUserQuestion` | Status, tool progress, approvals | Status, tool progress, permissions, `ask_question` |
| **Native Slash Commands** | `/compact`, `/review`, `/effort`, `/mcp`, `/usage`, … | `/compact`, `/review`, `/init`, `/effort`, `/mcp`, `/clear` | `/goal`, `/plan`, `/boost`, `/grill-me`, `/teamwork`, `/browser`, `/schedule`, … |

---

## How It Works

### 1. Single-Master UI Ping-Pong

At any moment, exactly one surface owns writes while the other observes read-only — eliminating split-brain edits and racing prompts.

```mermaid
flowchart LR
    TUI["Terminal TUI<br/>(Master)"] -- "Hooks & Transcript<br/>(Read-only mirror)" --> IM["Feishu / Lark Topic<br/>(Health Card + Live Feed)"]
    IM -- "Tap Takeover<br/>(Stop TUI → Resume Headless)" --> HEADLESS["Headless Agent<br/>(IM Exclusive)"]
    HEADLESS -- "Streaming Cards &<br/>Interactive Approvals" --> IM
    HEADLESS -- "claude/codex/agy --resume<br/>(Release Headless)" --> TUI
```

- **Thread-per-session**: Every session anchors to a bot-sent **Health / Status Card** as the topic root (auto-titled from the task so your chat list stays readable).
- **Clean handoff continuation**: If a takeover happens while the TUI had an unanswered question, WalkCode marks the old card expired and automatically re-asks it on IM (`WALKCODE_HANDOFF_CONTINUE=auto`).
- **Lineage tracking**: Every takeover or terminal resume forks cleanly while staying inside the same Feishu/Lark thread.

### 2. Channel-Native Architecture

```mermaid
flowchart LR
    WS["Feishu / Lark<br/>WebSocket"] --> IN["Durable Inbox<br/>(Persist-before-ack)"]
    IN --> ORCH["Orchestrator<br/>(Auth, Fencing, HITL, Lineage)"]
    ORCH --> TR["Agent Transport<br/>(Claude / Codex / Antigravity)"]
    TR --> OUT["Durable Outbox<br/>(Retry & Card Patching)"]
    OUT --> CARDS["Interactive Cards<br/>& Replies"]
```

Every local instance follows one strict identity line:

```text
1 Runtime = 1 Profile (work | personal) = 1 Channel (lark) = 1 Bot Identity = 1 Coding Agent
```

Each profile isolates its own credentials, config (`WALKCODE_CLAUDE_CONFIG_DIR`, `WALKCODE_CODEX_HOME`, `WALKCODE_ANTIGRAVITY_GEMINI_DIR`), state file, and `launchd` service. See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design and [docs/adr/](docs/adr/) for architecture decision records.

---

## Human-in-the-Loop Approvals for Terminal Sessions

WalkCode supports two ergonomics for TUI permission prompts and questions (configured via `WALKCODE_CLAUDE_GATE_MODE` / `WALKCODE_ANTIGRAVITY_GATE_MODE`):

| Mode | Behavior | Best For |
| --- | --- | --- |
| **`tui_first`** *(recommended)* | Hook returns in `0ms` so the terminal prompts natively with zero latency. If a tool waits past `WALKCODE_TUI_PROMPT_NOTIFY_DELAY` (default `2.5s`) and isn't already auto-allowed in `settings.json`, Feishu posts a **Waiting + One-Tap Takeover** card. Handled in terminal? The card flips to `✅ Handled in terminal`. | Developers actively working at their Mac who occasionally walk away |
| **`auto`** *(blocking `--gate`)* | `PreToolUse` hook blocks and sends **Allow / Always Allow / Deny** (or interactive question forms) directly to Feishu/Lark first. On timeout (default `1800s`) or if WalkCode is offline (stale heartbeat), the hook **abstains** and falls back to the native terminal prompt. | Mobile-first approval workflows without taking over the TUI process |
| **`ask_only`** | Only routes `AskUserQuestion` / `ask_question` prompts; leaves tool permissions to the terminal. | Users running in `auto` / `always-proceed` permission mode |

<details>
<summary><strong>Hook configuration snippets (Claude Code & Antigravity CLI)</strong></summary>

**Claude Code** (`<CLAUDE_CONFIG_DIR>/settings.json`):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "WALKCODE_ENV_FILE=$HOME/.walkcode/work-claude.env walkcode native hook PreToolUse --agent claude --gate",
            "timeout": 1830
          }
        ]
      }
    ]
  }
}
```

**Antigravity CLI** (`~/.gemini/config/hooks.json`):

```json
{
  "walkcode": {
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "WALKCODE_ENV_FILE=$HOME/.walkcode/personal-antigravity.env walkcode native hook PreToolUse --agent antigravity --gate",
            "timeout": 1830
          }
        ]
      }
    ]
  }
}
```

> In blocking mode (`auto`), keep the hook `timeout` slightly larger than `WALKCODE_*_GATE_TIMEOUT` (e.g. `1830` vs `1800`) so the CLI doesn't kill the hook early. Full hook wiring for `SessionStart`, `PostToolUse`, `PreInvocation`, and `Stop` is in [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md).

</details>

---

## Quick Start

### 1. Install

Requires **macOS** and **Python 3.13+** (the installer installs `uv` if needed):

```bash
curl -fsSL https://raw.githubusercontent.com/0x5446/walkcode/main/install.sh | bash
```

### 2. Configure an Instance

Create an env file per `(profile, agent)` pair — for example `~/.walkcode/work-claude.env`:

```bash
WALKCODE_PROFILE=work
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=claude                  # claude | codex | antigravity (alias: agy)

LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn   # or https://open.larksuite.com
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx

WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
WALKCODE_CLAUDE_CONFIG_DIR=/Users/you/.claude-profiles/work
WALKCODE_CLAUDE_GATE_MODE=tui_first
```

<details>
<summary><strong>Examples for Codex & Antigravity CLI</strong></summary>

**Codex (`~/.walkcode/work-codex.env`)**:

```bash
WALKCODE_PROFILE=work
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=codex
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx
WALKCODE_CODEX_HOME=/Users/you/.codex-profiles/work
WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
```

**Antigravity CLI (`~/.walkcode/personal-antigravity.env`)**:

```bash
WALKCODE_PROFILE=personal
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=antigravity
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx
WALKCODE_ANTIGRAVITY_CLI_PATH=/Users/you/.local/bin/agy
WALKCODE_ANTIGRAVITY_GATE_MODE=tui_first
WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
```

See [.env.example](.env.example) for all options and [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md) for running a full multi-profile `launchd` matrix.

</details>

### 3. Verify & Run

```bash
# Validate config, credentials, and agent binary
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native doctor
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native debug lark

# Start the runtime (use launchd for always-on background service)
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native serve
```

Upgrade or uninstall anytime:

```bash
./upgrade.sh      # Install latest GitHub Release, restart V3 LaunchAgents, run doctor
./uninstall.sh    # Remove LaunchAgents, CLI tool, and WalkCode hook entries (keeps ~/.walkcode data)
```

---

## Slash Commands in Feishu / Lark

| Command | Description |
| --- | --- |
| `/repo <dir> <task>` | Start a new session in an allowlisted directory under `WALKCODE_WORKSPACE_ROOTS` |
| `/status` | Show live session health, model, context usage, and native resume ID |
| `/sessions` | List active sessions in the current chat |
| `/takeover` | Take over a read-only terminal session from IM |
| `/model` | Inspect or switch the active model (filtered to models actually served by your provider) |
| `/diff` | Inspect uncommitted `git diff` in the session's working directory |
| `/reload` | Restart the agent backend to pick up new MCPs/config while preserving conversation context |
| `/commands` | Print the full WalkCode + agent-native command menu for this bot |

<details>
<summary><strong>Agent-native slash commands supported in chat</strong></summary>

- **Claude Code**: `/clear`, `/compact`, `/context`, `/usage`, `/effort`, `/init`, `/mcp`, `/config`, `/rename`, `/review`, `/security_review`
- **OpenAI Codex**: `/clear`, `/new`, `/compact`, `/review`, `/init`, `/effort`, `/mcp`
- **Antigravity CLI**: `/clear`, `/new`, `/compact`, `/effort`, `/plan`, `/goal`, `/grill-me`, `/boost`, `/teamwork`, `/browser`, `/schedule` *(starter commands like `/goal`, `/plan`, and `/boost` can launch a brand-new topic directly)*

</details>

---

## Optional: Local Traffic Inspection (`claude-tap`)

Inspect exact upstream system prompts, tool calls, and token usage across Claude profiles with [claude-tap](https://github.com/liaohch3/claude-tap) without exposing keys on CLI args:

```bash
uv tool install claude-tap
./scripts/claude-tap-setup.sh init    # Generate ~/.walkcode/claude-tap/taps.conf
./scripts/claude-tap-setup.sh apply   # Start launchd proxies & wire WALKCODE_CLAUDE_ANTHROPIC_BASE_URL
./scripts/claude-tap-setup.sh remove  # Teardown and restore direct connections
```

Full setup and upstream modes (OAuth, Vertex gateway, native Vertex) are documented in [docs/claude-tap-deploy.md](docs/claude-tap-deploy.md).

---

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — Runtime boundaries, durable delivery, outbox, single-writer fencing, and code map
- [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md) — Multi-profile Feishu/Lark deployment, bot permissions, hook wiring, and `launchd` templates
- [docs/channel-native-local-deploy.md](docs/channel-native-local-deploy.md) — Runtime operations reference, `/reload`, module-level debug gates, and troubleshooting
- [docs/claude-tap-deploy.md](docs/claude-tap-deploy.md) — Local `claude-tap` reverse proxy dashboard setup
- [docs/adr/](docs/adr/) — Architecture Decision Records
- [.env.example](.env.example) — Annotated reference of all environment variables

---

## Development

```bash
# Run the full test suite (1,200+ tests)
uv run python -m unittest discover -s tests -p "test_*.py"

# Run module-level diagnostics against a local profile
uv run --with claude-agent-sdk --with lark-oapi \
  python scripts/channel_native_debug.py --env-file ~/.walkcode/work-claude.env lark
```

## License

[MIT](LICENSE)
