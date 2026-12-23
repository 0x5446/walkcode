# WalkCode V3 Architecture

WalkCode V3 is a clean-slate channel-native runtime. The architecture is not a
compatibility wrapper around the legacy Feishu/tmux/hook server.

## Runtime Identity

A running instance has one identity line:

```text
WALKCODE_ENV_FILE
  -> WALKCODE_PROFILE (work | personal)
  -> WALKCODE_CHANNEL
  -> bot/app credentials
  -> WALKCODE_AGENT
  -> WALKCODE_STATE_PATH (derived from profile+agent unless explicit)
```

That means:

```text
1 runtime = 1 Profile = 1 Channel = 1 bot/app identity = 1 Coding Agent
```

Claude Code and Codex are separate runtimes. They must not share a bot token,
Lark app identity, state file, or long-running process.

The standard local deployment is four Lark/Feishu instances
({work, personal} x {claude, codex}, ADR 0043). Each profile pins its own agent
configuration at the process-environment level: `WALKCODE_CLAUDE_CONFIG_DIR`
flows into the Claude SDK subprocess as `CLAUDE_CONFIG_DIR`, and
`WALKCODE_CODEX_HOME` flows into codex subprocess/daemon spawns as
`CODEX_HOME` — giving each profile its own credentials, settings, and (for
codex) its own managed app-server daemon and control socket.

## Core Boundaries

```text
IM ChannelAdapter
  -> InboundEvent
  -> Orchestrator
  -> AgentTransport
  -> AgentEvent
  -> DurableOutbox
  -> ChannelAdapter.send_view
```

- `ChannelAdapter` owns IM-specific parsing, callbacks, attachments, and message
  rendering.
- `Orchestrator` owns session routing, authorization, single-writer fencing,
  interaction state, idempotency, takeover state, and outbox enqueueing.
- `AgentTransport` owns product-specific headless execution and resume.
- `JsonFileStateStore` persists sessions, interaction tokens, auth state,
  inbound ledger, and durable outbox atomically.

The old tmux pane, Feishu thread id, and hook callback shapes are not core V3
identities.

Code map: `walkcode.channel_native` is a package whose `__init__.py` only
re-exports. `models` (contracts), `config`, `stores` (everything
`JsonFileStateStore` persists), `views`, `process_control`, `lark_adapter`,
`claude_headless`, `codex_transport`, `codex_app_server` (codex JSON-RPC
clients), `antigravity_transport` (Antigravity CLI `agy acp --stdio` client
and transport), `orchestrator` and `fakes` hold the code; imports only point to
modules earlier in that list. The Claude gate (`claude_gate`,
`claude_gate_transport`) and Lark live/card modules (`lark_live`,
`lark_cards`) sit beside them.
`tui_hooks` holds the runtime's module-level Claude/Codex TUI hook helpers
(hook/transcript/rollout parsing, resume/terminate refs, process-tree
capture, hook spool); it imports only the core submodules, never the runtime.
`walkcode.channel_native_runtime` wires it all into the serving process.
Tests patch a module-level name in the submodule that uses it, not on the
package. Optional third-party SDKs (claude_agent_sdk,
lark_oapi) stay imported lazily inside their loaders on purpose: a missing
package must surface as "agent/channel unavailable", not as an import error of
the whole runtime.

## Channels

Lark/Feishu is the only channel (ADR 0044; Telegram was removed in ADR 0069
and `WALKCODE_CHANNEL=telegram` is a config error). One
`LarkChannelAdapter` serves both tenants; `LARK_OPENAPI_DOMAIN` selects
open.feishu.cn (work) or open.larksuite.com (personal). Ingress is the
lark-oapi WebSocket client bridged from its callback thread into the asyncio
serve loop; card callbacks are acknowledged inline within Feishu's ~3s window
and button-state changes go through the durable outbox's `im.v1.message.patch`
edits. View models are rendered to Feishu interactive cards / post markdown by
`channel_native/lark_cards.py`, which ports the V2-proven card layouts
(permission three-button card, AskUserQuestion three modes, health card).
Session placement is one session per reply chain. Both placement paths *try* to
root the chain on a bot-sent **health card** that doubles as the session's
status card (`root_message_id == health_message_id`):

- channel-initiated: the user's non-reply message triggers a root card, and the
  user's own text is forwarded into the thread as the first reply;
- TUI-observed: the hook that first sees a terminal session sends the root card
  (a rootless binding is healed onto one by the maintenance tick).

Rooting on a card rather than on text is a hard requirement, not a preference:
Feishu caps text-message edits (sender-only, 20 edits, admin-set time window —
error codes 230071/230072/230075) while card patches are uncapped, and the
collapsed thread list shows the root, so the root is the surface a session
title has to live on for the life of the session.

**The equality is a best case, not an invariant.** If the root card cannot be
sent, the channel-initiated path falls back to rooting on the user's own
message (and does not later heal), and the TUI-observed path may start rootless
(the maintenance tick does heal that one). Code must therefore test
`health_message_id == root_message_id` rather than assume it. Two behaviours
hang off that test:

- when the status card IS the root, a failed edit does not fall back to sending
  a replacement card — Feishu cannot replace a thread root, so the replacement
  would land as a child and strand the root on its old title. The pointer is
  kept and the next refresh retries. That retry is bounded
  (`ROOT_CARD_EDIT_RETRY_BUDGET`, and a `PermanentDeliveryError` skips the
  budget entirely): a deleted or edit-window-expired root would otherwise fail
  identically forever, so the session gives up on the root and demotes to a
  child status card — a stale headline beats no live status at all;
- the status-card dedup cache is keyed by `(message_id, fingerprint)`, so
  moving the card (heal, demotion, send-fallback) invalidates the old entry by
  itself.

### Reading messages back

The Lark adapter is mostly write-only (send / edit / react / ack) plus
attachment bytes. Two inbound shapes need an actual read, and both use the
same capability:

- **merge_forward**: a forwarded chat log's content is only
  `{"title", "message_id_list"}`, so the text parser falls through to the
  title and the agent would receive "群聊的聊天记录" with none of the
  conversation. `GET /im/v1/messages/:id` on a forward returns the forward
  *plus every child message* in one call, so unpacking needs no per-child
  fetch;
- **being @-ed into an existing topic**: the mention is the only message the
  event carries; the replies above it — the reason the bot was called — are
  invisible. `GET /im/v1/messages?container_id_type=thread` reads them
  (`chat` would return only the root, and thread containers reject
  start_time/end_time, so the read is bounded by page size instead). The
  container must be the topic's `omt_` thread id — an `om_` message id fails
  with 230001 — and the listing omits the root itself, which is usually the
  message being replied to. So the root is read first (`GET
  /im/v1/messages/:id`): it yields the thread id and leads the history, and a
  merge_forward root brings its children along. An unreadable root raises, so
  the caller logs `thread_context_fetch_failed` instead of seeding nothing
  silently.

Both render through `LarkChannelAdapter.render_message_log`, which drops
deleted messages and merge_forward containers (their children render
instead), clips per message, caps the total,
and states the truncation inline. Thread history is seeded **once**, at the
moment the session for that thread is created; later replies resolve to the
session and are already in its transcript.

Both reads require the bot to hold `im:message` or `im:message:readonly`
(group history also needs `im:message.group_msg`) and to be a member of the
chat. Without them the fetch raises and the inbound degrades to exactly what
shipped before — the placeholder title, or the bare mention — so a missing
scope costs context, never the turn.

## Session titles

`Session.cached_title` is what the root card shows. Automatic updates flow
through one entry point (`Orchestrator._maybe_refresh_session_title`), fed by:
TUI hooks (`Stop` / `UserPromptSubmit`), structured turn completions
(`TURN_COMPLETED`), native agent title updates (`AgentEventType.SESSION_TITLE`
from Antigravity ACP `session_info_update`, Antigravity TUI local RPC
`GetAllCascadeTrajectories` `summary`, and Codex `thread/name/updated`), and an
optional non-blocking background LLM summarizer (`WALKCODE_TITLE_SUMMARY` /
`WALKCODE_TITLE_LLM_*`: OpenAI-compatible HTTP endpoint when configured, or
under `WALKCODE_AGENT=antigravity` an automatic one-shot
`agy -p --model gemini-helium-low` followed immediately by
`agy conversations clean --yes <id>` so history stays clean; explicit opt-in
`claude -p --model haiku --no-session-persistence` for Claude). On the codex JSON-RPC shape the completion
notification carries no assistant text, so the drain loop accumulates
`item/agentMessage/delta` text as fallback material.

Which title wins is decided by source rank, not by arrival order
(`SESSION_TITLE_SOURCE_RANKS`): `tui_hook` (session-id placeholder) <
`turn_digest` (last assistant message) < `initial_user_input` (the user's first
prompt) < `agent_summary` (native agent auto-title) < `llm_summary` (optional
concise LLM summary) < `user_custom` (manual rename via the root status card's
inline `✏️ 改标题` form or silent `/title <new title>`). A rank upgrade applies
immediately; a same-rank overwrite is throttled and only allowed for rolling
sources (`turn_digest`, `agent_summary`, `llm_summary`) — `initial_user_input`
and `user_custom` are one-shot, so later prompts or automatic summaries never
repaint a manually customized title.

Root-card inline editing (`edit_title` / `save_title` / `cancel_edit_title`)
patches the root card strictly in place (never demoting to a child card or
posting new thread messages), pauses ordinary status refreshes while expanded
(5-minute TTL) so in-progress typing is not clobbered, invalidates the
status-card fingerprint on entry, and uses deferred per-action `ack_callback`
toasts. The throttle watermark (`Session.title_refreshed_at`) is persisted on
the session rather than the transport, because one codex thread hops between
TUI and app-server across takeover/handback.

The core stays channel-neutral (ADR 0070): the runtime picks the adapter,
config parser (`_CHANNEL_CONFIG_PARSERS`) and live ingress bridge
(`_ingress_bridge_factory`) by `WALKCODE_CHANNEL`; `serve_channel` /
`process_channel_event` and the inbox spool are shared. Channel differences
live on the adapter (`display_name`, `locale`, `account_id`, `ack_reactions`,
`expand_inbound`, `ChannelCapabilities.topic_sessions`), never as a
`channel_kind == ...` test in shared code. `ChannelAdapter` is still the seam, and
`channel_kind` is still part of every binding key, so a future channel is a new
adapter rather than a core change. Persisted bindings of a removed channel
(old `channel_kind: "telegram"` sessions) load normally; the runtime simply
has no adapter to deliver to them.

The durable channel binding key is:

```text
channel_kind + account_id + chat_id + thread_id + root_message_id
```

## Agents

`WALKCODE_AGENT` is required and product-level:

- `claude` maps internally to the Claude headless transport.
- `codex` maps internally to the Codex app-server transport. In `auto` mode it
  prefers the managed Codex daemon control socket when the standalone daemon
  install exists, and falls back to `codex app-server --stdio` only when the
  shared daemon path is unavailable.
- `antigravity` (alias `agy`) maps internally to the Antigravity ACP transport
  (`antigravity_acp`), which drives the official `agy acp --stdio` JSON-RPC
  server with native session resume, live model/effort switching, tool progress,
  system prompt append (`_meta.antigravity.systemPrompt.append`), and
  interactive permission callbacks.

Users do not configure low-level transport names. Removed V3 env keys are
rejected:

```text
WALKCODE_CHANNELS
WALKCODE_PRIMARY_CHANNEL
WALKCODE_TRANSPORTS
WALKCODE_DEFAULT_TRANSPORT
WALKCODE_DEFAULT_AGENT
```

The keys of the retired Claude daemon mode (ADR 0068) —
`WALKCODE_CLAUDE_DAEMON_MODE`, `WALKCODE_CLAUDE_SPAWN_MODE`,
`WALKCODE_CLAUDE_LIST_ADOPT`, `WALKCODE_CLAUDE_GATE_STYLE` — are different:
deployed env files still carry them, so they are ignored with a one-line
stderr notice instead of failing startup.

## IM-Started Sessions

For IM-started sessions, WalkCode launches the configured agent through the
headless transport and writes directly to that transport. Shell wrappers and
tmux are not part of this path.

Plain text in the bot starts or continues the bound agent session. `/claude` and
`/codex` are rejected because one bot cannot multiplex several coding agents.

New sessions run in `WALKCODE_CWD` by default. With
`WALKCODE_WORKSPACE_ROOTS` configured, `/repo <dir> <task>` starts the session
in an allowlisted repository instead; resolution is realpath-contained so
`..` and symlinks cannot escape a root (ADR 0045).

## TUI-Started Sessions

TUI sessions are observed through `walkcode native hook`. The hook can create or
claim a V3 session when it receives durable resume ids:

- Claude: `agent_session_id`, `claude_session_id`, or `session_id`;
- Codex: `thread_id` or `codex_thread_id`.

IM input to a TUI-owned session is read-only at first. If the user chooses
takeover from IM, WalkCode can terminate only an authorized local process with
`allow_terminate=true`, resume the headless transport, and submit the blocked
input. It never injects IM text into a live TUI.

Claude TUI permission prompts and AskUserQuestion reach the channel through
the blocking PreToolUse gate (`walkcode native hook PreToolUse --gate`, ADR
0046 v2 / ADR 0068). The hook process writes
`<state>.tui-hooks.d/gate/pending/<rid>.json` and blocks; the serve loop's gate
drain turns it into a card; the card callback goes through
`Orchestrator._interaction_transport`, which routes TUI sessions to the
`claude_gate` transport (`ClaudeGateTransport`), and that writes the
write-once `decisions/<rid>.json` the hook returns to Claude Code. No decision
within the wait budget, or no serve loop heartbeat, and the hook abstains so
the native terminal prompt takes over; a card left behind is edited to say so.

## Reliability

V3 keeps the mature product capabilities but re-implements them inside the new
boundaries:

- atomic JSON state persistence (private temporary file, flush/fsync, replace,
  cleanup on failure); persistence errors are logged and propagated, and the
  outbox cannot send a batch whose claim was not saved;
- durable bindings;
- inbound dedupe;
- durable outbox and retry/dead-letter state;
- permission and AskUserQuestion interaction state;
- hook dedupe for observed TUI sessions;
- session health/watchdog views;
- takeover confirmation with single-writer protection.

Channel ingress persists each normalized event in `<state>.<kind>-inbox.d`
(`lark-inbox.d` for Lark) before acknowledging it to the platform SDK. A `.json` file is pending; the runtime renames it to
`.processing` before any side effects and deletes it after processing and state
save succeed. Pending files resume at startup. Exceptions and interrupted
`.processing` files produce a durable channel notice and remain as `.failed`
files for operator inspection. They are never automatically resubmitted to an
agent: a failed response does not prove the agent rejected the request. If the
notice cannot be saved, the `.processing` file remains for startup recovery.
Recovery failures stop the consumer so its service supervisor can restart it
and recover retained files. Notice delivery uses the existing five-second
outbox flush; saved notices can retry later without holding ingress indefinitely.
Malformed payloads that cannot identify a recipient
are logged and archived as `.failed` without a channel notice.
Failed inbox payloads are retained until explicitly inspected and removed.
This is not an exactly-once delivery guarantee; the outbox may redeliver when
the process dies after a channel send but before saving its result.

Ephemeral tool/narration cards count as visible turn output only after a
successful send or edit. A turn whose progress cards all fail still emits the
existing empty-turn notice through the durable outbox.

At startup and every five minutes the runtime invokes the existing outbox,
interaction, and HITL retention policies and saves the compacted snapshot.
Pending deliveries and unexpired prompts survive. The same pass prunes
stopped sessions (`compact_sessions`): a session goes once it has been idle
(no progress, user input, title refresh or blocked input) for its retention
window and nothing references it — no undelivered outbox item for one of its
bindings, no undecided interaction, no pending HITL request. Sessions a topic
message can still continue (ADR 0054 revival candidates, and TUI-observed
sessions with a durable resume ref, which continue through takeover) keep
90 days; archived, topicless and unresumable ones keep 7. Pruning drops the
session's binding index entries, takeovers, grants and blocked inputs; a later
reply in a pruned topic is handled like any unbound topic message. At startup
the maintenance task also removes `.<state>.*.tmp` files older than 60 s left
by a writer killed mid-save.
`native hook --defer` loads configuration and writes a private queue file
directly; it does not load state or construct agent transports. Hook ordering,
capture stamps, and `<state>.tui-hooks.d` filenames keep their existing contract.

Legacy implementation details no longer define the architecture:

- no tmux key injection for IM-started sessions;
- no Feishu-only runtime config;
- no `walkcode serve/start` daemon as the V3 product path;
- no shared bot that switches between Claude and Codex.

## Migration Checks

Before a V3 runtime consumes IM updates:

```bash
uv run --with claude-agent-sdk python scripts/channel_native_debug.py --env-file ~/.walkcode/work-claude.env runtime
uv run --with claude-agent-sdk python scripts/channel_native_debug.py --env-file ~/.walkcode/work-claude.env state
uv run --with claude-agent-sdk python scripts/channel_native_debug.py --env-file ~/.walkcode/work-claude.env lark
```

The runtime gate reports old LaunchAgents, old `walkcode hook` configs, shell
wrappers, and `FEISHU_*` env files as blocking cleanup items. Competing
consumers must be stopped before running `walkcode native serve`.

Detailed design history lives under [docs/adr](docs/adr) and
[docs/design/channel-native-v3-implementation.md](docs/design/channel-native-v3-implementation.md).
The latest progress/TODO export is
[docs/reports/2026-07-02-channel-native-v3-progress-todo.md](docs/reports/2026-07-02-channel-native-v3-progress-todo.md).
