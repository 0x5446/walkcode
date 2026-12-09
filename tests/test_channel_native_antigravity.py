"""Tests for Antigravity CLI (agy) ACP transport, config, and runtime wiring."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from walkcode.channel_native import (
    _command_is_antigravity_acp_process,
    _command_is_antigravity_print_process,
    _command_is_antigravity_tui_process,
    _command_is_external_tui_process,
    _terminate_ref_session_id,
    ActorRef,
    AgentEventType,
    AntigravityAcpClient,
    AntigravityAcpTransport,
    AuthorizationStore,
    CapabilityUnsupported,
    ChannelBinding,
    ChannelCapabilities,
    ChannelConfigError,
    ChannelNativeConfig,
    ChannelNativeE2EGates,
    DurableOutbox,
    FakeChannelAdapter,
    FakeExternalTuiController,
    InboundEvent,
    InteractionStore,
    LaunchSpec,
    Orchestrator,
    ResumeSpec,
    SessionRegistry,
    TransportHandle,
    TransportUnavailable,
    TurnInput,
    UNSAFE_ANTIGRAVITY_PERMISSIONS_MESSAGE,
    agent_session_id,
    claude_gate,
)
from walkcode.channel_native.claude_gate_transport import CLAUDE_GATE_TRANSPORT_KEY, ClaudeGateTransport
from walkcode.channel_native.tui_hooks import (
    _antigravity_last_assistant_message,
    _read_transcript_narration,
    _transcript_meta_from_payload,
    _tui_hook_is_walkcode_headless_transport,
)
from walkcode.channel_native.antigravity_transport import (
    _AcpStreamFailure,
    _antigravity_tool_is_high_risk,
    _build_acp_command,
    _clean_antigravity_text,
    resolve_antigravity_cli_path,
)
from walkcode.channel_native.models import _durable_resume_ref
from walkcode.channel_native_runtime import (
    ChannelNativeRuntime,
    _agent_command_text,
    _agent_selector_command,
    _build_transports,
    _command_menu,
    _is_agent_session_starter_command,
    _launchd_service_label,
    _parse_bot_command,
)


class _FakeAcpClient:
    """In-memory stand-in for AntigravityAcpClient for deterministic unit tests."""

    def __init__(self) -> None:
        self.alive = True
        self.requests: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.responses: list[tuple[object, dict | None, dict | None]] = []
        self.queues: dict[str, asyncio.Queue] = {}
        self.next_req_id = 1
        self.session_counter = 0
        self.restarted = 0
        self.models_payload = {
            "currentModelId": "gemini-4-neon-high",
            "availableModels": [
                {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
            ],
        }
        self.modes_payload = {"currentModeId": "default"}
        self.config_options_payload = [
            {
                "id": "thought_level",
                "name": "Thinking Level",
                "currentValue": "high",
                "options": [
                    {"value": "low", "name": "Low"},
                    {"value": "medium", "name": "Medium"},
                    {"value": "high", "name": "High"},
                    {"value": "xhigh", "name": "Extra"},
                ],
            }
        ]
        self.prompt_handler = None
        self.fail_methods: dict[str, str] = {}
        self._session_message_callback = None

    def set_session_message_callback(self, callback) -> None:
        self._session_message_callback = callback

    def push_session_message(self, session_id: str, message: dict) -> None:
        self.queue_for(session_id).put_nowait(message)
        if self._session_message_callback is not None:
            self._session_message_callback(session_id, message)

    def is_alive(self) -> bool:
        return self.alive

    def queue_for(self, session_id: str) -> asyncio.Queue:
        q = self.queues.get(session_id)
        if q is None:
            q = asyncio.Queue()
            self.queues[session_id] = q
        return q

    def drop_session_queue(self, session_id: str) -> None:
        self.queues.pop(session_id, None)

    @staticmethod
    def _unwrap_response(response: dict, *, method: str) -> dict:
        if "error" in response and response["error"] is not None:
            err = response["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise TransportUnavailable(msg)
        return response.get("result", {})

    async def request(self, method: str, params: dict, *, timeout: float | None = None) -> dict:
        self.requests.append((method, dict(params)))
        if method in self.fail_methods:
            raise TransportUnavailable(self.fail_methods[method])
        if method == "session/new":
            self.session_counter += 1
            sid = f"conv-{self.session_counter}"
            return {
                "sessionId": sid,
                "models": self.models_payload,
                "modes": self.modes_payload,
                "configOptions": self.config_options_payload,
            }
        if method == "session/resume":
            return {
                "sessionId": params["sessionId"],
                "models": self.models_payload,
                "modes": self.modes_payload,
                "configOptions": self.config_options_payload,
            }
        if method == "session/set_config_option":
            return {"configOptions": self.config_options_payload}
        return {}

    async def start_request(self, method: str, params: dict) -> tuple[int, asyncio.Future]:
        self.requests.append((method, dict(params)))
        req_id = self.next_req_id
        self.next_req_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        if self.prompt_handler is not None:
            self.prompt_handler(req_id, params, fut, self)
        return req_id, fut

    async def notify(self, method: str, params: dict) -> None:
        self.notifications.append((method, dict(params)))

    async def respond(self, request_id, *, result=None, error=None) -> None:
        self.responses.append((request_id, result, error))

    async def restart(self) -> None:
        self.restarted += 1


class AntigravityConfigTests(unittest.TestCase):
    def _base_env(self, **overrides) -> dict[str, str]:
        env = {
            "WALKCODE_PROFILE": "personal",
            "WALKCODE_CHANNEL": "lark",
            "WALKCODE_AGENT": "antigravity",
            "LARK_APP_ID": "cli_test",
            "LARK_APP_SECRET": "sec_test",
            "LARK_ALLOWED_CHAT_IDS": "oc_123",
        }
        env.update(overrides)
        return env

    def test_config_accepts_antigravity_and_agy_aliases(self) -> None:
        for raw in ("antigravity", "agy", "AGY", "antigravity-acp", "antigravity_cli"):
            cfg = ChannelNativeConfig.from_env(self._base_env(WALKCODE_AGENT=raw))
            self.assertEqual(cfg.agent, "antigravity")
            self.assertEqual(cfg.agent_transport_kind, "antigravity_acp")
            self.assertTrue(cfg.state_path.endswith("personal-antigravity-state.json"))
            self.assertEqual(
                _launchd_service_label("lark", cfg.agent, cfg.profile),
                "com.walkcode.personal-antigravity",
            )

    def test_config_parses_antigravity_options_and_validates_mode(self) -> None:
        cfg = ChannelNativeConfig.from_env(
            self._base_env(
                WALKCODE_ANTIGRAVITY_CLI_PATH="/usr/local/bin/agy",
                WALKCODE_ANTIGRAVITY_MODE="auto",
                WALKCODE_ANTIGRAVITY_MODEL="gemini-4-neon-high",
                WALKCODE_ANTIGRAVITY_SANDBOX="1",
                WALKCODE_ANTIGRAVITY_DANGEROUSLY_SKIP_PERMISSIONS="true",
                WALKCODE_ANTIGRAVITY_APP_DATA_DIR="custom-agy",
                WALKCODE_ANTIGRAVITY_GEMINI_DIR="/tmp/gem",
                WALKCODE_ANTIGRAVITY_AGENT="coder",
            )
        )
        opts = cfg.agent_options["antigravity"]
        self.assertEqual(opts["cli_path"], "/usr/local/bin/agy")
        self.assertEqual(opts["mode"], "auto")
        self.assertEqual(opts["model"], "gemini-4-neon-high")
        self.assertTrue(opts["sandbox"])
        self.assertTrue(opts["dangerously_skip_permissions"])
        self.assertEqual(opts["app_data_dir"], "custom-agy")
        self.assertEqual(opts["gemini_dir"], "/tmp/gem")
        self.assertEqual(opts["agent"], "coder")

        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env(self._base_env(WALKCODE_ANTIGRAVITY_MODE="bogus"))

    def test_agy_cli_path_alias_is_honored(self) -> None:
        cfg = ChannelNativeConfig.from_env(
            self._base_env(WALKCODE_AGY_CLI_PATH="/opt/bin/agy")
        )
        self.assertEqual(cfg.agent_options["antigravity"]["cli_path"], "/opt/bin/agy")

    def test_e2e_gate_antigravity_acp(self) -> None:
        gates = ChannelNativeE2EGates.from_env({})
        self.assertFalse(gates.evaluate("antigravity_acp").enabled)
        gates_ok = ChannelNativeE2EGates.from_env(
            {"WALKCODE_E2E_ANTIGRAVITY_ACP": "1", "WALKCODE_E2E_CWD": "/tmp"}
        )
        self.assertTrue(gates_ok.evaluate("antigravity_acp").enabled)

    def test_dangerously_skip_permissions_without_allowlist_is_rejected(self) -> None:
        env = self._base_env(WALKCODE_ANTIGRAVITY_DANGEROUSLY_SKIP_PERMISSIONS="1")
        env.pop("LARK_ALLOWED_CHAT_IDS")
        cfg = ChannelNativeConfig.from_env(env)
        with mock.patch(
            "walkcode.channel_native_runtime.resolve_antigravity_cli_path",
            return_value="/usr/local/bin/agy",
        ):
            with self.assertRaises(ChannelConfigError) as ctx:
                _build_transports(cfg)
        self.assertEqual(str(ctx.exception), UNSAFE_ANTIGRAVITY_PERMISSIONS_MESSAGE)

        # Opting in explicitly allows startup.
        env["WALKCODE_ANTIGRAVITY_ALLOW_UNRESTRICTED_WITHOUT_ALLOWLIST"] = "1"
        cfg_opt = ChannelNativeConfig.from_env(env)
        with mock.patch(
            "walkcode.channel_native_runtime.resolve_antigravity_cli_path",
            return_value="/usr/local/bin/agy",
        ):
            transports = _build_transports(cfg_opt)
        self.assertIsInstance(transports["antigravity_acp"], AntigravityAcpTransport)

    def test_build_acp_command_flags(self) -> None:
        cmd = _build_acp_command(
            "/Users/alpha/.local/bin/agy",
            sandbox=True,
            dangerously_skip_permissions=True,
            app_data_dir="alt-agy",
            gemini_dir="/tmp/.gemini",
            agent="custom",
        )
        self.assertEqual(
            cmd,
            (
                "/Users/alpha/.local/bin/agy",
                "acp",
                "--stdio",
                "--sandbox",
                "--dangerously-skip-permissions",
                "--app-data-dir",
                "alt-agy",
                "--gemini-dir",
                "/tmp/.gemini",
                "--agent",
                "custom",
            ),
        )

    def test_agent_session_id_and_durable_resume_ref(self) -> None:
        self.assertEqual(
            agent_session_id("antigravity_acp", {"session_id": "sess-" + "a" * 32, "conversation_id": "conv-99"}),
            "conv-99",
        )
        self.assertEqual(
            agent_session_id("antigravity_acp", {"session_id": "sess-" + "a" * 32}),
            "",
        )

    def test_runtime_command_helpers_for_antigravity(self) -> None:
        class _Inbound:
            def __init__(self, text: str):
                self.text = text

        self.assertEqual(_agent_selector_command(_Inbound("/antigravity hi")), ("antigravity", "hi"))
        self.assertEqual(_agent_selector_command(_Inbound("/agy hi")), ("antigravity", "hi"))
        self.assertEqual(_parse_bot_command(_Inbound("/effort medium"), "antigravity"), ("effort", "medium"))
        self.assertEqual(_parse_bot_command(_Inbound("/clear"), "antigravity"), ("new-thread", ""))
        self.assertEqual(_parse_bot_command(_Inbound("/new"), "antigravity"), ("new-thread", ""))
        menu_names = {item["command"] for item in _command_menu("antigravity")}
        self.assertTrue({"status", "model", "effort", "clear", "new", "compact", "reload", "goal", "plan", "boost", "grill-me"} <= menu_names)
        self.assertTrue(_is_agent_session_starter_command("/goal ship it", "antigravity"))
        self.assertTrue(_is_agent_session_starter_command("/GOAL@bot\nmultiline", "antigravity"))
        self.assertTrue(_is_agent_session_starter_command("/grill_me align design", "antigravity"))
        self.assertFalse(_is_agent_session_starter_command("/compact", "antigravity"))
        self.assertFalse(_is_agent_session_starter_command("/goal ship it", "claude"))
        self.assertFalse(_is_agent_session_starter_command("/goal ship it", "codex"))
        self.assertEqual(_agent_command_text("antigravity", "/GOAL@mybot fix tests"), "/goal fix tests")
        self.assertEqual(_agent_command_text("antigravity", "  /GOAL@mybot fix tests"), "/goal fix tests")
        self.assertEqual(_agent_command_text("antigravity", "/grill_me@mybot\nline 2"), "/grill-me\nline 2")
        # Filesystem paths starting with `/` must never be lowercased or truncated at `@`.
        self.assertEqual(
            _agent_command_text("antigravity", "/Users/alpha/node_modules/@scope/pkg/index.ts explain"),
            "/Users/alpha/node_modules/@scope/pkg/index.ts explain",
        )
        self.assertEqual(
            _agent_command_text("antigravity", "/tmp/screenshot@2x.png check"),
            "/tmp/screenshot@2x.png check",
        )
        self.assertEqual(_clean_antigravity_text("GOAL_OK\n<!-- GOAL_COMPLETE -->").strip(), "GOAL_OK")
        self.assertEqual(_clean_antigravity_text("Need task.\n\n<!-- GOAL_CANCELLED -->").strip(), "Need task.")
        self.assertEqual(_clean_antigravity_text("plain text"), "plain text")

    def test_tool_risk_classification(self) -> None:
        self.assertFalse(_antigravity_tool_is_high_risk("read_file"))
        self.assertFalse(_antigravity_tool_is_high_risk("grep_search"))
        self.assertTrue(_antigravity_tool_is_high_risk("run_command"))
        self.assertTrue(_antigravity_tool_is_high_risk("write_file"))
        self.assertTrue(_antigravity_tool_is_high_risk("unknown_mcp_tool"))


class AntigravityTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_launch_resume_model_effort_and_turn_streaming(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(
            client=client,
            mode="auto",
            default_model="gemini-4-neon-low",
            environment_context="<environment_context>remote</environment_context>",
        )
        caps = transport.capabilities()
        self.assertTrue(caps.structured_input)
        self.assertTrue(caps.structured_output)
        self.assertTrue(caps.permission_callback)
        self.assertFalse(caps.ask_user_question)
        self.assertTrue(caps.set_model)
        self.assertTrue(caps.resume_after_complete)
        self.assertTrue(caps.external_tui_takeover)

        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-1"))
        self.assertEqual(handle.transport_kind, "antigravity_acp")
        self.assertEqual(handle.ref["conversation_id"], "conv-1")
        self.assertEqual(handle.model, "gemini-4-neon-low")
        self.assertTrue(transport.handle_is_live(handle.handle_id))
        self.assertTrue(transport.handle_supports_reuse(handle.handle_id))

        # session/new carried systemPrompt append and additionalDirectories; followed by set_model & set_mode
        methods = [m for m, _ in client.requests]
        self.assertEqual(methods[:3], ["session/new", "session/set_model", "session/set_mode"])
        new_params = client.requests[0][1]
        self.assertEqual(
            new_params["_meta"]["antigravity"]["systemPrompt"]["append"],
            "<environment_context>remote</environment_context>",
        )
        self.assertTrue(new_params["additionalDirectories"])

        # Live models list populated from session/new
        models = await transport.list_models()
        self.assertEqual([m["slug"] for m in models], ["gemini-4-neon-high", "gemini-4-neon-low"])
        self.assertIn("high", models[0]["efforts"])

        # Stream a turn with thought, pre-tool narration, tool lifecycle, usage, and multi-chunk final text
        def _script_turn(_req_id, params, fut, cli):
            sid = params["sessionId"]
            q = cli.queue_for(sid)
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking..."}}},
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Let me check that."}}},
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "name": "run_command",
                        "status": "in_progress",
                        "title": "echo hi",
                        "rawInput": {"CommandLine": "echo hi"},
                    },
                },
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-1",
                        "name": "run_command",
                        "status": "completed",
                        "title": "echo hi",
                        "rawInput": {"CommandLine": "echo hi"},
                    },
                },
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Done: "}}},
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}},
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 2000, "size": 1048576}},
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "future_unknown_update"}},
            })
            fut.set_result({
                "jsonrpc": "2.0",
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 1900, "outputTokens": 100, "cachedReadTokens": 500},
                },
            })

        client.prompt_handler = _script_turn
        await transport.submit_turn(handle, TurnInput(text="run echo hi"), "idem-1")
        stream = await transport.events(handle)
        events = [ev async for ev in stream]

        types = [ev.type for ev in events]
        self.assertEqual(
            types,
            [
                AgentEventType.TURN_NARRATION,
                AgentEventType.TOOL_STARTED,
                AgentEventType.TOOL_COMPLETED,
                AgentEventType.TURN_DELTA,
                AgentEventType.TURN_COMPLETED,
            ],
        )
        self.assertEqual(events[0].payload["text"], "Let me check that.")
        self.assertEqual(events[1].payload["summary"], "echo hi")
        self.assertEqual(events[2].payload["summary"], "echo hi")
        self.assertEqual(events[3].payload["text"], "Done: hi")
        self.assertEqual(events[4].payload["usage"]["input_tokens"], 1900)
        self.assertEqual(events[4].payload["usage"]["model_context_window"], 1048576)

        # Effort switching
        res = await transport.set_effort(handle, "medium")
        self.assertTrue(res.accepted)
        self.assertEqual(transport.thread_overrides("conv-1")["effort"], "medium")
        bad = await transport.set_effort(handle, "turbo")
        self.assertFalse(bad.accepted)

        # Resume
        resumed = await transport.resume(
            ResumeSpec(cwd="/tmp/repo", session_id="sess-1", resume_ref={"conversation_id": "conv-1"})
        )
        self.assertEqual(resumed.ref["conversation_id"], "conv-1")

        # Missing conversation id on resume raises CapabilityUnsupported
        with self.assertRaises(CapabilityUnsupported):
            await transport.resume(ResumeSpec(cwd="/tmp/repo", session_id="sess-1", resume_ref={}))

        # ask_user_question is unsupported
        with self.assertRaises(CapabilityUnsupported):
            await transport.answer_user_question(handle, "rid-1", {})

    async def test_permission_roundtrip_over_acp(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-2"))

        prompt_fut_holder: list[asyncio.Future] = []

        def _script_permission(_req_id, params, fut, cli):
            sid = params["sessionId"]
            prompt_fut_holder.append(fut)
            q = cli.queue_for(sid)
            q.put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call-perm-1",
                        "name": "run_command",
                        "status": "in_progress",
                        "title": "rm -rf /tmp/x",
                        "rawInput": {"CommandLine": "rm -rf /tmp/x"},
                    },
                },
            })
            q.put_nowait({
                "jsonrpc": "2.0",
                "id": "srv-1",
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {
                        "toolCallId": "call-perm-1",
                        "name": "run_command",
                        "kind": "execute",
                        "title": "rm -rf /tmp/x",
                        "rawInput": {"CommandLine": "rm -rf /tmp/x"},
                    },
                    "options": [
                        {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "always", "name": "Always Allow", "kind": "allow_always"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                    ],
                },
            })

        client.prompt_handler = _script_permission
        await transport.submit_turn(handle, TurnInput(text="run cmd"), "idem-perm")
        stream = await transport.events(handle)
        collected = []
        async for ev in stream:
            collected.append(ev)
            if ev.type == AgentEventType.PERMISSION_REQUESTED:
                self.assertTrue(ev.payload["high_risk"])
                self.assertEqual(ev.payload["actions"], ["allow", "always_allow", "deny"])
                await transport.approve_permission(handle, ev.payload["rid"], {"action": "allow"})
                # Simulate tool completion + prompt finish after permission response
                q = client.queue_for("conv-1")
                q.put_nowait({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "conv-1",
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "call-perm-1",
                            "name": "run_command",
                            "status": "completed",
                            "title": "rm -rf /tmp/x",
                        },
                    },
                })
                q.put_nowait({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "conv-1",
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All done."}},
                    },
                })
                prompt_fut_holder[0].set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

        self.assertEqual(
            client.responses,
            [("srv-1", {"outcome": {"outcome": "selected", "optionId": "allow"}}, None)],
        )
        self.assertIn(AgentEventType.PERMISSION_REQUESTED, [e.type for e in collected])
        self.assertIn(AgentEventType.TURN_COMPLETED, [e.type for e in collected])

    async def test_stream_failure_emits_session_error_and_marks_handle_dead(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-3"))

        def _crash(_req_id, params, _fut, cli):
            cli.alive = False
            cli.queue_for(params["sessionId"]).put_nowait(
                _AcpStreamFailure(TransportUnavailable("process crashed"), 1)
            )

        client.prompt_handler = _crash
        await transport.submit_turn(handle, TurnInput(text="hello"), "idem-crash")
        events = [ev async for ev in await transport.events(handle)]
        self.assertEqual([e.type for e in events], [AgentEventType.SESSION_ERROR])
        self.assertFalse(transport.handle_is_live(handle.handle_id))

    async def test_orchestrator_end_to_end_revival_and_reload(self) -> None:
        client = _FakeAcpClient()

        def _echo_turn(_req_id, params, fut, cli):
            sid = params["sessionId"]
            text = params["prompt"][0]["text"]
            cli.queue_for(sid).put_nowait({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Echo: {text}"}},
                },
            })
            fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

        client.prompt_handler = _echo_turn
        transport = AntigravityAcpTransport(client=client)
        channel = FakeChannelAdapter(
            "lark",
            ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
        )
        sessions = SessionRegistry()
        interactions = InteractionStore()
        outbox = DurableOutbox()
        authz = AuthorizationStore()
        orch = Orchestrator(
            sessions=sessions,
            interactions=interactions,
            outbox=outbox,
            channels={"lark": channel},
            transports={"antigravity_acp": transport},
            authz=authz,
        )
        binding = ChannelBinding("lark", "bot", "oc_chat", "omt_1", "om_root")
        owner = ActorRef("lark", "ou_owner", "Owner")
        session = await orch.start_session(binding, "antigravity_acp", "/tmp/repo", owner)
        self.assertEqual(session.model, "gemini-4-neon-high")
        self.assertEqual(_durable_resume_ref(session)["conversation_id"], "conv-1")

        res1 = await orch.submit_user_input(
            session.session_id, TurnInput(text="first"), actor=owner, generation=session.generation
        )
        self.assertTrue(res1.accepted)
        self.assertIn("Echo: first", channel.rendered_text())

        # Follow-up reuses live handle without calling session/resume
        res2 = await orch.submit_user_input(
            session.session_id, TurnInput(text="second"), actor=owner, generation=session.generation
        )
        self.assertTrue(res2.accepted)
        self.assertIn("Echo: second", channel.rendered_text())
        self.assertNotIn("session/resume", [m for m, _ in client.requests])

        # /reload restarts backend and stops session with backend_reload; next message revives via session/resume
        reload_res = await orch.reload_session_backend(session.session_id, actor=owner)
        self.assertTrue(reload_res.accepted)
        self.assertEqual(client.restarted, 1)
        self.assertEqual(session.stop_reason, "backend_reload")

        res3 = await orch.submit_user_input(
            session.session_id, TurnInput(text="after reload"), actor=owner, generation=session.generation
        )
        self.assertTrue(res3.accepted)
        self.assertIn("session/resume", [m for m, _ in client.requests])
        self.assertIn("Echo: after reload", channel.rendered_text())

        # /clear via start_new_agent_thread starts a fresh conversation in the same topic
        new_res = await orch.start_new_agent_thread(session.session_id, actor=owner)
        self.assertTrue(new_res.accepted)
        self.assertEqual(session.transport_ref["conversation_id"], "conv-2")

    async def test_real_stdio_client_against_subprocess_acp_server(self) -> None:
        server_code = textwrap.dedent(
            """\
            import json, sys
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "initialize":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}}), flush=True)
                elif method == "session/new":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "subproc-conv-1", "models": {"currentModelId": "gemini-4-neon-high", "availableModels": [{"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"}]}}}), flush=True)
                elif method == "session/prompt":
                    sid = params["sessionId"]
                    print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello from fake acp"}}}}), flush=True)
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 5}}}), flush=True)
                elif method == "session/close":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_acp.py"
            script.write_text(server_code, encoding="utf-8")
            client = AntigravityAcpClient(command=(sys.executable, str(script)))
            transport = AntigravityAcpTransport(client=client)
            try:
                handle = await transport.launch(LaunchSpec(cwd=tmp, session_id="sess-subproc"))
                self.assertEqual(handle.ref["conversation_id"], "subproc-conv-1")
                await transport.submit_turn(handle, TurnInput(text="ping"), "idem-subproc")
                events = [ev async for ev in await transport.events(handle)]
                self.assertEqual([e.type for e in events], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
                self.assertEqual(events[0].payload["text"], "hello from fake acp")
                await transport.shutdown(handle, "test_done")
            finally:
                await client.close()

    async def test_runtime_orphan_sweep_settles_antigravity_in_flight_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "state.json")
            config = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_PROFILE": "personal",
                    "WALKCODE_CHANNEL": "lark",
                    "WALKCODE_AGENT": "antigravity",
                    "LARK_APP_ID": "cli_test",
                    "LARK_APP_SECRET": "sec_test",
                    "LARK_ALLOWED_CHAT_IDS": "oc_1",
                    "WALKCODE_STATE_PATH": state_path,
                    "WALKCODE_CWD": tmp,
                }
            )
            client = _FakeAcpClient()
            transport = AntigravityAcpTransport(client=client)
            runtime = ChannelNativeRuntime.from_config(
                config, transports={"antigravity_acp": transport}
            )
            binding = ChannelBinding("lark", "bot", "oc_1", "omt_1", "om_root")
            owner = ActorRef("lark", "ou_1", "User")
            session = runtime.state.sessions.create_structured_session(
                session_id="sess-orphan",
                binding=binding,
                transport_kind="antigravity_acp",
                transport_ref={"handle_id": "old-h", "conversation_id": "conv-orphan"},
                cwd=tmp,
                owner=owner,
            )
            session.lifecycle_state = "ACTIVE"
            await runtime._settle_orphan_headless_sessions_once()
            self.assertEqual(session.status, "stopped")
            self.assertEqual(session.stop_reason, "runtime_restart")

    async def test_goal_multi_iteration_flushes_narration_and_strips_internal_markers(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-goal"))

        def _handle_prompt(req_id, params, fut, fake_client):
            sid = params["sessionId"]
            q = fake_client.queue_for(sid)
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Step 1 done"},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 1000, "size": 1048576},
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "continuing goal"},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "\n\nStep 2 done\n<!-- GOAL_COMPLETE -->"},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 2000, "size": 1048576},
                    },
                }
            )
            fut.set_result(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 2000, "outputTokens": 50}},
                }
            )

        client.prompt_handler = _handle_prompt
        await transport.submit_turn(handle, TurnInput(text="/goal finish two steps"), "idem-goal")
        events = [ev async for ev in await transport.events(handle)]
        self.assertEqual(
            [e.type for e in events],
            [AgentEventType.TURN_NARRATION, AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED],
        )
        self.assertEqual(events[0].payload["text"], "Step 1 done")
        self.assertEqual(events[1].payload["text"], "Step 2 done")

    async def test_mid_turn_followup_prompt_supersession_does_not_drop_reply_or_warn(self) -> None:
        """Reproduces the 10:02 AM incident: a follow-up session/prompt arrives while
        the first prompt is still thinking, causing agy to immediately resolve the first
        RPC with an empty end_turn and stream the merged turn's output onto the second RPC.
        """
        client = _FakeAcpClient()
        prompt_futures: list[tuple[int, asyncio.Future]] = []

        def _handle_prompt(req_id, params, fut, fake_client):
            prompt_futures.append((req_id, fut))
            if len(prompt_futures) == 2:
                # agy immediately supersedes req #1 with an empty end_turn (no usage).
                _first_id, first_fut = prompt_futures[0]
                if not first_fut.done():
                    first_fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

        client.prompt_handler = _handle_prompt
        transport = AntigravityAcpTransport(client=client)
        channel = FakeChannelAdapter(
            "lark",
            ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
        )
        orch = Orchestrator(
            sessions=SessionRegistry(),
            interactions=InteractionStore(),
            outbox=DurableOutbox(),
            channels={"lark": channel},
            transports={"antigravity_acp": transport},
            authz=AuthorizationStore(),
            defer_event_drain=True,
        )
        binding = ChannelBinding("lark", "bot", "oc_chat", "omt_overlap", "om_root")
        owner = ActorRef("lark", "ou_owner", "Owner")
        session = await orch.start_session(binding, "antigravity_acp", "/tmp/repo", owner)

        # Prompt #1 submitted; drain starts and is waiting while model thinks.
        res1 = await orch.submit_user_input(
            session.session_id, TurnInput(text="yes"), actor=owner, generation=session.generation
        )
        self.assertTrue(res1.accepted)
        await asyncio.sleep(0.01)

        # Prompt #2 submitted mid-turn BEFORE prompt #1 produces any output.
        res2 = await orch.submit_user_input(
            session.session_id, TurnInput(text="定时巡检建上"), actor=owner, generation=session.generation
        )
        self.assertTrue(res2.accepted)
        await asyncio.sleep(0.02)

        # Drain must still be alive (NOT exited with EMPTY_TURN_NOTICE).
        self.assertNotIn("没有返回任何内容", channel.rendered_text())

        # Now agy executes tool + streams final answer and resolves req #2.
        sid = session.transport_ref["conversation_id"]
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-cron",
                        "name": "schedule",
                        "status": "in_progress",
                        "title": "Run schedule",
                    },
                },
            },
        )
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "定时巡检已建好并实测跑通"},
                    },
                },
            },
        )
        prompt_futures[1][1].set_result(
            {
                "jsonrpc": "2.0",
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 500, "outputTokens": 40},
                },
            }
        )
        # Wait for background drain to finish.
        for _ in range(50):
            if session.lifecycle_state == "IDLE" and not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)

        rendered = channel.rendered_text()
        self.assertIn("定时巡检已建好并实测跑通", rendered)
        self.assertNotIn("没有返回任何内容", rendered)
        self.assertEqual(session.lifecycle_state, "IDLE")

    async def test_mid_turn_followup_stdin_drain_race_does_not_emit_empty_completion(self) -> None:
        """If agy resolves prompt #1 BEFORE start_request(prompt #2) returns (during stdin.drain()),
        _submitting_prompts holds off finalizing prompt #1 until prompt #2 is installed.
        """
        first_fut_holder: list[asyncio.Future] = []
        second_fut_holder: list[asyncio.Future] = []

        class _RacingClient(_FakeAcpClient):
            async def start_request(self, method: str, params: dict):
                self.requests.append((method, dict(params)))
                req_id = self.next_req_id
                self.next_req_id += 1
                fut: asyncio.Future = asyncio.get_running_loop().create_future()
                if len(first_fut_holder) == 0:
                    first_fut_holder.append(fut)
                else:
                    # Simulate agy resolving req #1 while start_request(req #2) is still awaiting stdin.drain()!
                    first_fut_holder[0].set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})
                    await asyncio.sleep(0.01)
                    second_fut_holder.append(fut)
                return req_id, fut

        client = _RacingClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-race"))
        await transport.submit_turn(handle, TurnInput(text="first"), "idem-1")

        collected = []

        async def _consume():
            async for ev in await transport.events(handle):
                collected.append(ev)

        drain_task = asyncio.create_task(_consume())
        await asyncio.sleep(0.01)

        await transport.submit_turn(handle, TurnInput(text="second"), "idem-2")
        await asyncio.sleep(0.01)
        self.assertFalse(drain_task.done())

        sid = handle.ref["conversation_id"]
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Merged answer"}},
                },
            },
        )
        second_fut_holder[0].set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})
        await asyncio.wait_for(drain_task, timeout=2.0)

        self.assertEqual([e.type for e in collected], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
        self.assertEqual(collected[0].payload["text"], "Merged answer")

    async def test_unsolicited_daemon_cron_wakeup_delivers_message_while_idle(self) -> None:
        """When an IsDaemon schedule cron fires while a session is IDLE (no active session/prompt),
        unsolicited session/update notifications wake a drain and deliver the alert to the channel.
        """
        client = _FakeAcpClient()

        def _finish_immediately(req_id, params, fut, cli):
            sid = params["sessionId"]
            cli.queue_for(sid).put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "CRON_SET"}},
                    },
                }
            )
            fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

        client.prompt_handler = _finish_immediately
        transport = AntigravityAcpTransport(
            client=client,
            unsolicited_settle_grace=0.05,
            unsolicited_thinking_grace=0.2,
        )
        channel = FakeChannelAdapter(
            "lark",
            ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
        )
        orch = Orchestrator(
            sessions=SessionRegistry(),
            interactions=InteractionStore(),
            outbox=DurableOutbox(),
            channels={"lark": channel},
            transports={"antigravity_acp": transport},
            authz=AuthorizationStore(),
            defer_event_drain=True,
        )
        binding = ChannelBinding("lark", "bot", "oc_chat", "omt_cron", "om_root")
        owner = ActorRef("lark", "ou_owner", "Owner")
        session = await orch.start_session(binding, "antigravity_acp", "/tmp/repo", owner)

        await orch.submit_user_input(
            session.session_id, TurnInput(text="set cron"), actor=owner, generation=session.generation
        )
        for _ in range(50):
            if session.lifecycle_state == "IDLE" and not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)
        self.assertIn("CRON_SET", channel.rendered_text())
        self.assertEqual(session.lifecycle_state, "IDLE")

        # Later, with NO active prompt and NO drain task, the daemon cron fires!
        sid = session.transport_ref["conversation_id"]
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "CRON_FIRED: 备案已通过"}},
                },
            },
        )
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": 2500, "size": 1048576},
                },
            },
        )

        for _ in range(80):
            if "CRON_FIRED: 备案已通过" in channel.rendered_text() and not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)
        self.assertIn("CRON_FIRED: 备案已通过", channel.rendered_text())
        self.assertEqual(session.lifecycle_state, "IDLE")

        # A silent cron wakeup (thought + usage only, no output) must NOT post EMPTY_TURN_NOTICE.
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "still IN_REVIEW, stay silent"}},
                },
            },
        )
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": 2600, "size": 1048576},
                },
            },
        )
        for _ in range(50):
            if not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.08)
        self.assertNotIn("没有返回任何内容", channel.rendered_text())

    async def test_reply_flushes_as_delta_while_background_task_holds_prompt_open(self) -> None:
        """When a non-daemon background task (e.g. gh auth login or timer) keeps
        session/prompt open after the model replies + emits usage_update, the reply
        must flush as a TURN_DELTA bubble after background_text_flush_grace instead
        of being held in text_buf until prompt_future resolves.
        """
        client = _FakeAcpClient()
        prompt_fut_holder: list[asyncio.Future] = []

        def _hold_open(req_id, params, fut, cli):
            prompt_fut_holder.append(fut)
            sid = params["sessionId"]
            q = cli.queue_for(sid)
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-bg-login",
                            "name": "run_command",
                            "status": "in_progress",
                            "title": "gh auth login",
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "请打开链接并输入授权码 ABCD-1234"},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 1200, "size": 1048576},
                    },
                }
            )

        client.prompt_handler = _hold_open
        transport = AntigravityAcpTransport(client=client, background_text_flush_grace=0.05)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-bg-flush"))
        await transport.submit_turn(handle, TurnInput(text="login gh"), "idem-bg-flush")

        collected = []

        async def _consume():
            async for ev in await transport.events(handle):
                collected.append(ev)

        drain_task = asyncio.create_task(_consume())
        # Even while prompt_future is STILL unresolved, the reply must arrive as TURN_DELTA!
        for _ in range(40):
            if any(e.type == AgentEventType.TURN_DELTA for e in collected):
                break
            await asyncio.sleep(0.01)

        self.assertFalse(prompt_fut_holder[0].done())
        self.assertFalse(drain_task.done())
        deltas = [e for e in collected if e.type == AgentEventType.TURN_DELTA]
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0].payload["text"], "请打开链接并输入授权码 ABCD-1234")

        # Later the background task completes and the model emits its follow-up answer.
        sid = handle.ref["conversation_id"]
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-bg-login",
                        "name": "run_command",
                        "status": "completed",
                        "title": "gh auth login",
                    },
                },
            },
        )
        client.push_session_message(
            sid,
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "授权已完成！"},
                    },
                },
            },
        )
        prompt_fut_holder[0].set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})
        await asyncio.wait_for(drain_task, timeout=2.0)

        all_deltas = [e.payload["text"] for e in collected if e.type == AgentEventType.TURN_DELTA]
        self.assertEqual(all_deltas, ["请打开链接并输入授权码 ABCD-1234", "授权已完成！"])
        self.assertEqual(collected[-1].type, AgentEventType.TURN_COMPLETED)

    async def test_silence_ceiling_clears_active_prompt_and_stops_runner_loop(self) -> None:
        """Regression for deep-review Critical #1: hitting event_silence_ceiling must
        pop _active_prompts so Orchestrator's runner() exits instead of looping forever.
        """
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client, event_silence_ceiling=0.05)
        channel = FakeChannelAdapter(
            "lark",
            ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
        )
        orch = Orchestrator(
            sessions=SessionRegistry(),
            interactions=InteractionStore(),
            outbox=DurableOutbox(),
            channels={"lark": channel},
            transports={"antigravity_acp": transport},
            authz=AuthorizationStore(),
            defer_event_drain=True,
        )
        binding = ChannelBinding("lark", "bot", "oc_chat", "omt_timeout", "om_root")
        owner = ActorRef("lark", "ou_owner", "Owner")
        session = await orch.start_session(binding, "antigravity_acp", "/tmp/repo", owner)

        await orch.submit_user_input(
            session.session_id, TurnInput(text="hang forever"), actor=owner, generation=session.generation
        )
        for _ in range(80):
            if session.lifecycle_state == "ERROR_RECOVERABLE" and not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)

        self.assertEqual(session.lifecycle_state, "ERROR_RECOVERABLE")
        self.assertEqual(orch._handle_event_drains, {})
        self.assertEqual(transport._active_prompts, {})

    async def test_unsolicited_message_during_terminal_yield_is_not_dropped_or_stranded(self) -> None:
        """Regression for deep-review Critical #2 & #3: an unsolicited message arriving
        while _turn_event_stream is yielding TURN_COMPLETED (or while runner() refreshes
        the status card) must neither be stolen by a lingering get_task nor stranded.
        """
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(
            client=client,
            unsolicited_settle_grace=0.04,
            unsolicited_thinking_grace=0.15,
        )
        channel = FakeChannelAdapter(
            "lark",
            ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
        )
        injected_during_refresh = False

        orig_send = channel.send_view

        async def _hooked_send(binding, view):
            nonlocal injected_during_refresh
            res = await orig_send(binding, view)
            if not injected_during_refresh and view.get("type") == "turn_delta" and "FIRST_DONE" in str(view.get("text", "")):
                injected_during_refresh = True
                # Push an unsolicited cron alert RIGHT WHILE the turn is yielding its terminal events!
                client.push_session_message(
                    "conv-1",
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "conv-1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "LATE_UNSOLICITED_ALERT"},
                            },
                        },
                    },
                )
                client.push_session_message(
                    "conv-1",
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "conv-1",
                            "update": {"sessionUpdate": "usage_update", "used": 100, "size": 1048576},
                        },
                    },
                )
            return res

        channel.send_view = _hooked_send  # type: ignore[method-assign]

        def _finish(req_id, params, fut, cli):
            sid = params["sessionId"]
            cli.queue_for(sid).put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "FIRST_DONE"}},
                    },
                }
            )
            fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

        client.prompt_handler = _finish
        orch = Orchestrator(
            sessions=SessionRegistry(),
            interactions=InteractionStore(),
            outbox=DurableOutbox(),
            channels={"lark": channel},
            transports={"antigravity_acp": transport},
            authz=AuthorizationStore(),
            defer_event_drain=True,
        )
        binding = ChannelBinding("lark", "bot", "oc_chat", "omt_winddown", "om_root")
        owner = ActorRef("lark", "ou_owner", "Owner")
        session = await orch.start_session(binding, "antigravity_acp", "/tmp/repo", owner)

        await orch.submit_user_input(
            session.session_id, TurnInput(text="first"), actor=owner, generation=session.generation
        )
        for _ in range(100):
            if "LATE_UNSOLICITED_ALERT" in channel.rendered_text() and not orch._handle_event_drains:
                break
            await asyncio.sleep(0.01)

        self.assertIn("FIRST_DONE", channel.rendered_text())
        self.assertIn("LATE_UNSOLICITED_ALERT", channel.rendered_text())
        self.assertEqual(session.lifecycle_state, "IDLE")

    async def test_stream_failure_cleans_up_active_prompt_and_wakeups(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-fail-clean"))

        def _crash(_req_id, params, fut, cli):
            cli.alive = False
            fut.set_exception(TransportUnavailable("wire died"))
            cli.queue_for(params["sessionId"]).put_nowait(
                _AcpStreamFailure(TransportUnavailable("wire died"), 1)
            )

        client.prompt_handler = _crash
        await transport.submit_turn(handle, TurnInput(text="boom"), "idem-boom")
        events = [ev async for ev in await transport.events(handle)]
        self.assertEqual([e.type for e in events], [AgentEventType.SESSION_ERROR])
        self.assertEqual(transport._active_prompts, {})
        self.assertEqual(transport._prompt_wakeups, {})
        self.assertEqual(transport._conv_to_handle, {})

    async def test_goal_marker_only_final_iteration_preserves_full_narration_as_final_delta(self) -> None:
        client = _FakeAcpClient()
        transport = AntigravityAcpTransport(client=client)
        handle = await transport.launch(LaunchSpec(cwd="/tmp/repo", session_id="sess-goal-marker"))
        long_summary = "Full summary: " + ("x" * 700)

        def _handle_prompt(req_id, params, fut, fake_client):
            sid = params["sessionId"]
            q = fake_client.queue_for(sid)
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": long_summary},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 1000, "size": 1048576},
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "verifying done"},
                        },
                    },
                }
            )
            q.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "<!-- GOAL_COMPLETE -->"},
                        },
                    },
                }
            )
            fut.set_result(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"stopReason": "end_turn"},
                }
            )

        client.prompt_handler = _handle_prompt
        await transport.submit_turn(handle, TurnInput(text="/goal finish cleanly"), "idem-goal-marker")
        events = [ev async for ev in await transport.events(handle)]
        self.assertEqual(
            [e.type for e in events],
            [AgentEventType.TURN_NARRATION, AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED],
        )
        self.assertEqual(events[1].payload["text"], long_summary)

    async def test_runtime_allows_antigravity_goal_from_root_and_preserves_prefix_on_thread_seed(self) -> None:
        from walkcode.channel_native.fakes import FakeAgentTransport
        from walkcode.channel_native.lark_adapter import LarkBotApi
        from walkcode.channel_native.models import TransportCapabilities

        class _SeedableLarkApi(LarkBotApi):
            def __init__(self):
                self.calls: list[tuple[str, dict]] = []
                self.root_items: dict[str, dict] = {}
                self.thread_items: dict[str, list[dict]] = {}
                super().__init__(caller=self._call)

            async def _call(self, method, payload):
                self.calls.append((method, dict(payload)))
                if method == "getMessage":
                    item = self.root_items.get(str(payload.get("message_id", "")))
                    return {"ok": True, "data": {"items": [item] if item else []}}
                if method == "listThreadMessages":
                    items = self.thread_items.get(str(payload.get("container_id", "")), [])
                    return {"ok": True, "data": {"items": list(items), "has_more": False}}
                return {"ok": True, "data": {"message_id": f"om_{len(self.calls)}"}}

        def _lark_msg(event_id: int, text: str, *, root_id: str = "") -> dict:
            message = {
                "message_id": f"om_msg_{event_id}",
                "chat_id": "oc_chat",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
            if root_id:
                message["root_id"] = root_id
            return {
                "event_id": f"evt-{event_id}",
                "event": {
                    "message": message,
                    "sender": {"sender_id": {"open_id": "ou_user"}, "sender_type": "user"},
                },
            }

        def _sent_texts(fake_api: _SeedableLarkApi) -> list[str]:
            return [
                str(payload.get("text", ""))
                for method, payload in fake_api.calls
                if method == "sendMessage"
            ]

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "demo"
            repo_dir.mkdir()
            cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_PROFILE": "personal",
                    "WALKCODE_CHANNEL": "lark",
                    "WALKCODE_AGENT": "antigravity",
                    "LARK_APP_ID": "cli_test",
                    "LARK_APP_SECRET": "sec_test",
                    "LARK_ALLOWED_CHAT_IDS": "oc_chat",
                    "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
                    "WALKCODE_CWD": tmp,
                    "WALKCODE_WORKSPACE_ROOTS": tmp,
                }
            )
            api = _SeedableLarkApi()
            caps = TransportCapabilities(
                structured_input=True,
                structured_output=True,
                permission_callback=True,
                ask_user_question=False,
                set_model=True,
                resume_after_complete=True,
                external_tui_takeover=True,
            )
            transport = FakeAgentTransport("antigravity_acp", caps)
            runtime = ChannelNativeRuntime.from_config(
                cfg,
                lark_api=api,
                transports={"antigravity_acp": transport},
            )

            # Root /goal starts a new session and normalizes @bot / uppercase.
            res_goal = await runtime.process_channel_event(
                _lark_msg(10, "/GOAL@bot finish the refactor")
            )
            self.assertTrue(res_goal.accepted)
            self.assertEqual(len(transport.submitted_turns), 1)
            self.assertEqual(transport.submitted_turns[0].text, "/goal finish the refactor")

            # Root /compact is still rejected because it needs an existing session.
            res_compact = await runtime.process_channel_event(_lark_msg(11, "/compact"))
            self.assertTrue(res_compact.accepted)
            self.assertEqual(res_compact.reason, "unknown_slash_command")
            self.assertEqual(len(transport.submitted_turns), 1)
            self.assertIn("已有会话话题", _sent_texts(api)[-1])

            # /repo <dir> /GOAL@bot <task> also normalizes the slash command.
            res_repo = await runtime.process_channel_event(
                _lark_msg(12, "/repo demo /GOAL@bot add tests")
            )
            self.assertTrue(res_repo.accepted)
            self.assertEqual(transport.submitted_turns[-1].text, "/goal add tests")

            # Seeding prior thread context keeps /goal at position 0.
            api.root_items["om_foreign_root"] = {
                "message_id": "om_foreign_root",
                "thread_id": "omt_foreign",
                "msg_type": "text",
                "sender_id": "ou_1",
                "content": json.dumps({"text": "Background: CI is failing on lint"}),
                "deleted": False,
            }
            api.thread_items["omt_foreign"] = [api.root_items["om_foreign_root"]]
            res_seed = await runtime.process_channel_event(
                _lark_msg(13, "/goal fix the CI issue", root_id="om_foreign_root")
            )
            self.assertTrue(res_seed.accepted)
            seeded_text = transport.submitted_turns[-1].text
            self.assertTrue(seeded_text.startswith("/goal fix the CI issue\n\n[话题已有讨论]\n"))
            self.assertIn("Background: CI is failing on lint", seeded_text)


class AntigravityTuiParityTests(unittest.IsolatedAsyncioTestCase):
    def test_process_classifiers_distinguish_tui_acp_print_and_subcommands(self) -> None:
        self.assertTrue(_command_is_antigravity_acp_process("/Users/alpha/.local/bin/agy acp --stdio"))
        self.assertFalse(_command_is_antigravity_tui_process("/Users/alpha/.local/bin/agy acp --stdio"))
        self.assertFalse(_command_is_external_tui_process("/Users/alpha/.local/bin/agy acp --stdio"))

        self.assertTrue(_command_is_antigravity_print_process("agy -p 'hello'"))
        self.assertTrue(_command_is_antigravity_print_process("agy --print=hello"))
        self.assertFalse(_command_is_antigravity_tui_process("agy -p 'hello'"))

        self.assertFalse(_command_is_antigravity_tui_process("agy models"))
        self.assertFalse(_command_is_antigravity_tui_process("agy conversations list"))

        self.assertTrue(_command_is_antigravity_tui_process("/Users/alpha/.local/bin/agy"))
        self.assertTrue(_command_is_antigravity_tui_process("agy --resume 12345678-1234-1234-1234-123456789abc"))
        self.assertTrue(_command_is_external_tui_process("/Users/alpha/.local/bin/agy --conversation 12345678-1234-1234-1234-123456789abc"))

        self.assertEqual(
            _terminate_ref_session_id({"command": "agy --conversation 12345678-1234-1234-1234-123456789abc"}),
            "12345678-1234-1234-1234-123456789abc",
        )
        self.assertEqual(
            _terminate_ref_session_id({"command": "agy -r 12345678-1234-1234-1234-123456789abc"}),
            "12345678-1234-1234-1234-123456789abc",
        )

    def test_gate_config_options_and_output_mapping(self) -> None:
        cfg = ChannelNativeConfig.from_env(
            {
                "WALKCODE_PROFILE": "personal",
                "WALKCODE_CHANNEL": "lark",
                "WALKCODE_AGENT": "antigravity",
                "LARK_APP_ID": "cli_test",
                "LARK_APP_SECRET": "sec_test",
                "LARK_ALLOWED_CHAT_IDS": "oc_1",
                "WALKCODE_ANTIGRAVITY_GATE_MODE": "auto",
                "WALKCODE_ANTIGRAVITY_GATE_TIMEOUT": "900",
                "WALKCODE_ANTIGRAVITY_GATE_TOOLS": "run_command,write_file",
            }
        )
        opts = cfg.agent_options["antigravity"]
        self.assertEqual(opts["gate_mode"], "auto")
        self.assertEqual(opts["gate_timeout"], 900.0)
        self.assertEqual(opts["gate_tools"], ["run_command", "write_file"])

        self.assertEqual(
            claude_gate.antigravity_pre_tool_use_output(
                claude_gate.KIND_PERMISSION, {"action": "allow"}, {}
            ),
            {"decision": "auto_approve"},
        )
        self.assertEqual(
            claude_gate.antigravity_pre_tool_use_output(
                claude_gate.KIND_PERMISSION, {"action": "deny", "reason": "nope"}, {}
            ),
            {"decision": "deny", "reason": "nope"},
        )
        self.assertEqual(
            claude_gate.antigravity_pre_tool_use_output(
                claude_gate.KIND_PERMISSION, {"action": "pass"}, {}
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            claude_gate.antigravity_pre_tool_use_output(
                claude_gate.KIND_PERMISSION,
                claude_gate.timeout_decision(claude_gate.KIND_PERMISSION),
                {},
            ),
            {
                "decision": "ask",
                "reason": "Feishu approval timed out; confirm in terminal.",
            },
        )

    def test_antigravity_cli_hook_stdout_contract_and_fail_open(self) -> None:
        import io
        import os
        import types
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch

        from walkcode.channel_native_runtime import _antigravity_hook_default_output, run_native_cli

        self.assertEqual(_antigravity_hook_default_output("PreToolUse"), {"decision": "allow"})
        self.assertEqual(_antigravity_hook_default_output("Stop"), {"decision": "allow"})
        self.assertEqual(_antigravity_hook_default_output("SessionStart"), {})
        self.assertEqual(_antigravity_hook_default_output("PreInvocation"), {})
        self.assertEqual(_antigravity_hook_default_output("PostToolUse"), {})

        # Missing env / misconfigured WalkCode must fail open on PreToolUse --gate
        # so Antigravity CLI tool execution is never bricked.
        args = types.SimpleNamespace(
            native_command="hook",
            hook_type="PreToolUse",
            agent="antigravity",
            defer=False,
            gate=True,
            json=False,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("sys.stdin", io.StringIO('{"conversationId":"c1","toolCall":{"id":"t1","name":"read_file","args":{}}}')),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as cm:
                run_native_cli(args)
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(json.loads(stdout.getvalue()), {"decision": "allow"})
        self.assertIn("channel-native config error", stderr.getvalue())

    def test_transcript_meta_narration_and_last_reply_for_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "transcript.jsonl"
            records = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Fix bug"},
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1200,
                    "cache_read_tokens": 800,
                    "output_tokens": 45,
                    "content": "Checking the file first.",
                    "tool_calls": [{"name": "read_file"}],
                },
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "file contents"},
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1500,
                    "cache_read_tokens": 900,
                    "output_tokens": 60,
                    "content": "All fixed!",
                },
            ]
            tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            payload = {"transcriptPath": str(tpath), "modelName": "gemini-4-neon-high"}
            model, usage = _transcript_meta_from_payload(payload)
            self.assertEqual(model, "gemini-4-neon-high")
            self.assertEqual(usage["input_tokens"], 1500)
            self.assertEqual(usage["cache_read_input_tokens"], 900)
            self.assertEqual(usage["output_tokens"], 60)
            self.assertEqual(usage["model_context_window"], 1_048_576)
            self.assertEqual(_antigravity_last_assistant_message(payload), "All fixed!")

            # Narration reader starts at offset 0 if cursor is established at start of file
            info = tpath.stat()
            cursor = (str(tpath), 0, (info.st_dev, info.st_ino), False)
            _new_cursor, texts = _read_transcript_narration(str(tpath), cursor)
            self.assertEqual(texts, ["Checking the file first.", "All fixed!"])

    async def test_tui_observation_dedup_takeover_and_pre_tool_gate_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            tpath = Path(tmp) / "transcript.jsonl"
            tpath.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Inspect repo"}) + "\n",
                encoding="utf-8",
            )
            config = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_PROFILE": "personal",
                    "WALKCODE_CHANNEL": "lark",
                    "WALKCODE_AGENT": "antigravity",
                    "LARK_APP_ID": "cli_test",
                    "LARK_APP_SECRET": "sec_test",
                    "LARK_ALLOWED_CHAT_IDS": "oc_chat_1",
                    "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                    "WALKCODE_STATE_PATH": str(state_path),
                    "WALKCODE_CWD": tmp,
                    "WALKCODE_ANTIGRAVITY_GEMINI_DIR": str(Path(tmp) / "gemini"),
                }
            )
            acp_client = _FakeAcpClient()

            def _echo(_req_id, params, fut, cli):
                sid = params["sessionId"]
                text = params["prompt"][0]["text"]
                cli.queue_for(sid).put_nowait({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"ACP reply: {text}"},
                        },
                    },
                })
                fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})

            acp_client.prompt_handler = _echo
            acp_transport = AntigravityAcpTransport(client=acp_client)
            gate_transport = ClaudeGateTransport(gate_state_path=state_path)
            fake_channel = FakeChannelAdapter(
                "lark",
                ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
            )
            fake_tui_ctrl = FakeExternalTuiController("process")
            runtime = ChannelNativeRuntime.from_config(
                config,
                transports={
                    "antigravity_acp": acp_transport,
                    CLAUDE_GATE_TRANSPORT_KEY: gate_transport,
                },
                external_tui_controllers={"process": fake_tui_ctrl},
            )
            runtime.channels["lark"] = fake_channel
            runtime.orchestrator.channels["lark"] = fake_channel
            runtime.outbox_dispatcher.channels["lark"] = fake_channel

            conv_id = "12345678-1234-1234-1234-123456789abc"
            tui_tree = [{"pid": 43210, "ppid": 1, "lstart": "Sun Dec 06 11:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}]

            # 1. Self-observation guard: hooks from agy acp --stdio are ignored
            acp_tree = [{"pid": 43211, "ppid": 1, "lstart": "Sun Dec 06 11:00:00 2026", "command": "/Users/alpha/.local/bin/agy acp --stdio"}]
            self.assertTrue(
                _tui_hook_is_walkcode_headless_transport(
                    "antigravity_acp",
                    {"_walkcode_hook_process_tree_entries": acp_tree},
                )
            )
            ignored = await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "should ignore",
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": acp_tree,
                },
            )
            self.assertEqual(ignored.reason, "internal_headless_hook_ignored")

            # 2. PreInvocation (invocationNum=0) from real TUI creates observed Feishu topic
            pre_inv_payload = {
                "conversationId": conv_id,
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": "Inspect repo",
                "modelName": "gemini-4-neon-high",
                "transcriptPath": str(tpath),
                "cwd": tmp,
                "_walkcode_infer_tui_pid": True,
                "_walkcode_hook_process_tree_entries": tui_tree,
            }
            res_create = await runtime.process_tui_hook(
                hook_type="PreInvocation", agent="antigravity", payload=dict(pre_inv_payload)
            )
            self.assertTrue(res_create.accepted)
            sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
            self.assertEqual(len(sessions), 1)
            session = runtime.state.sessions.get(sessions[0].session_id)
            self.assertEqual(session.transport_kind, "external_tui")
            self.assertEqual(session.model, "gemini-4-neon-high")
            self.assertIn("Inspect repo", fake_channel.rendered_text())

            # Duplicate PreInvocation fire is deduplicated
            res_dup = await runtime.process_tui_hook(
                hook_type="PreInvocation", agent="antigravity", payload=dict(pre_inv_payload)
            )
            self.assertEqual(res_dup.reason, "duplicate_inbound")

            # Mid-turn PreInvocation (invocationNum=1) is ignored
            mid_payload = {**pre_inv_payload, "invocationNum": 1, "initialNumSteps": 3}
            res_mid = await runtime.process_tui_hook(
                hook_type="PreInvocation", agent="antigravity", payload=mid_payload
            )
            self.assertEqual(res_mid.reason, "non_observation_hook")

            # 3. PreToolUse + PostToolUse (including error -> failed) mirror tool progress
            res_tool = await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-99", "name": "run_command", "args": {"CommandLine": "ls -la"}},
                    "transcriptPath": str(tpath),
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertTrue(res_tool.accepted)
            res_post_err = await runtime.process_tui_hook(
                hook_type="PostToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-99", "name": "run_command", "args": {"CommandLine": "ls -la"}},
                    "error": "exit status 1",
                    "transcriptPath": str(tpath),
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertTrue(res_post_err.accepted)

            # 4. PreToolUse --gate roundtrip via ClaudeGateTransport -> auto_approve
            claude_gate.touch_heartbeat(state_path)
            gate_payload = {
                "conversationId": conv_id,
                "toolCall": {"id": "gate-tc-1", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/demo"}},
                "cwd": tmp,
                "_walkcode_hook_process_tree_entries": tui_tree,
            }
            gate_task = asyncio.create_task(
                asyncio.to_thread(
                    runtime.gate_tui_hook,
                    hook_type="PreToolUse",
                    payload=gate_payload,
                    agent="antigravity",
                )
            )
            # Wait for pending file to appear, drain into Feishu card, then approve via orchestrator
            for _ in range(40):
                if claude_gate.list_pending(state_path):
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(await runtime.drain_claude_gate_requests(), 1)
            perm_views = [
                v["view"]
                for v in fake_channel.sent_views
                if v["view"].get("type") == "permission_prompt"
            ]
            self.assertEqual(len(perm_views), 1)
            allow_token = next(
                btn["token"] for btn in perm_views[0]["actions"] if btn["action"] == "allow"
            )
            callback_inbound = InboundEvent(
                event_id="cb-gate-1",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_cb_1",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={"token": allow_token},
            )
            cb_res = await runtime.orchestrator.handle_inbound_event(
                callback_inbound, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(cb_res.accepted)
            gate_output = await asyncio.wait_for(gate_task, timeout=5.0)
            self.assertEqual(gate_output, {"decision": "auto_approve"})

            # 5. Stop hook extracts final PLANNER_RESPONSE from transcript.jsonl
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 2000,
                            "output_tokens": 50,
                            "content": "Repo looks healthy!",
                        }
                    )
                    + "\n"
                )
            res_stop = await runtime.process_tui_hook(
                hook_type="Stop",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "executionNum": 0,
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "transcriptPath": str(tpath),
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertTrue(res_stop.accepted)
            self.assertIn("Repo looks healthy!", fake_channel.rendered_text())

            # 6. Takeover from Feishu: message triggers takeover card -> confirm kills TUI + resumes ACP
            msg_inbound = InboundEvent(
                event_id="ev-takeover-msg",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_user_2",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="Continue from Feishu",
            )
            blocked_res = await runtime.orchestrator.handle_inbound_event(
                msg_inbound, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertFalse(blocked_res.accepted)
            self.assertEqual(blocked_res.reason, "external_tui_readonly")

            takeover_views = [
                v["view"]
                for v in fake_channel.sent_views
                if v["view"].get("type") == "takeover_prompt"
            ]
            self.assertEqual(len(takeover_views), 1)
            takeover_token = next(
                btn["token"]
                for btn in takeover_views[0]["actions"]
                if btn["action"] in {"takeover_and_send", "request_takeover"}
            )
            takeover_cb = InboundEvent(
                event_id="ev-takeover-cb",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_cb_2",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={"token": takeover_token},
            )
            takeover_res = await runtime.orchestrator.handle_inbound_event(
                takeover_cb, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(takeover_res.accepted)
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertEqual(session.transport_kind, "antigravity_acp")
            self.assertEqual(session.writer_owner.kind, "orchestrator")
            self.assertIn("session/resume", [m for m, _ in acp_client.requests])
            self.assertIn("ACP reply: Continue from Feishu", fake_channel.rendered_text())

            # 7. Handback to terminal: a live `agy --resume <conv_id>` SessionStart reclaims TUI master
            with mock.patch(
                "walkcode.channel_native.tui_hooks._probe_process",
                return_value=mock.Mock(
                    status="ok",
                    lstart="Sun Dec 06 11:05:00 2026",
                    command=f"/Users/alpha/.local/bin/agy --resume {conv_id}",
                ),
            ):
                handback_tree = [
                    {
                        "pid": 54321,
                        "ppid": 1,
                        "lstart": "Sun Dec 06 11:05:00 2026",
                        "command": f"/Users/alpha/.local/bin/agy --resume {conv_id}",
                    }
                ]
                res_handback = await runtime.process_tui_hook(
                    hook_type="SessionStart",
                    agent="antigravity",
                    payload={
                        "conversationId": conv_id,
                        "cwd": tmp,
                        "transcriptPath": str(tpath),
                        "_walkcode_infer_tui_pid": True,
                        "_walkcode_hook_parent_pid": 54321,
                        "_walkcode_hook_process_tree_entries": handback_tree,
                    },
                )
            self.assertTrue(res_handback.accepted)
            self.assertEqual(session.transport_kind, "external_tui")
            self.assertEqual(session.writer_owner.kind, "external_tui")

    async def test_antigravity_pre_invocation_handback_vs_remnant_sentinel(self) -> None:
        import time

        from walkcode.channel_native.claude_gate_transport import (
            CLAUDE_GATE_TRANSPORT_KEY,
            ClaudeGateTransport,
        )
        from walkcode.channel_native_runtime import ChannelNativeRuntime

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            tpath = Path(tmp) / "transcript.jsonl"
            tpath.write_text("", encoding="utf-8")
            config = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_PROFILE": "personal",
                    "WALKCODE_CHANNEL": "lark",
                    "WALKCODE_AGENT": "antigravity",
                    "LARK_APP_ID": "cli_test",
                    "LARK_APP_SECRET": "sec_test",
                    "LARK_ALLOWED_CHAT_IDS": "oc_chat_1",
                    "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                    "WALKCODE_STATE_PATH": str(state_path),
                    "WALKCODE_CWD": tmp,
                    "WALKCODE_ANTIGRAVITY_GEMINI_DIR": str(Path(tmp) / "gemini"),
                }
            )
            acp_client = _FakeAcpClient()
            acp_transport = AntigravityAcpTransport(client=acp_client)
            gate_transport = ClaudeGateTransport(gate_state_path=state_path)
            fake_channel = FakeChannelAdapter(
                "lark",
                ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
            )
            fake_tui_ctrl = FakeExternalTuiController("process")
            runtime = ChannelNativeRuntime.from_config(
                config,
                transports={
                    "antigravity_acp": acp_transport,
                    CLAUDE_GATE_TRANSPORT_KEY: gate_transport,
                },
                external_tui_controllers={"process": fake_tui_ctrl},
            )
            runtime.channels["lark"] = fake_channel
            runtime.orchestrator.channels["lark"] = fake_channel
            runtime.outbox_dispatcher.channels["lark"] = fake_channel

            conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            now = time.time()
            # Create a channel-owned session (acquired at `now - 60`)
            binding = ChannelBinding(
                channel_kind="lark",
                account_id="bot",
                chat_id="oc_chat_1",
                thread_id="om_root_1",
                root_message_id="om_root_1",
            )
            session = runtime.state.sessions.create_structured_session(
                transport_kind="antigravity_acp",
                transport_ref={"conversation_id": conv_id, "session_id": conv_id, "cwd": tmp},
                cwd=tmp,
                binding=binding,
                owner=ActorRef(channel_kind="lark", actor_id="ou_owner", display_name="Owner"),
            )
            session.writer_owner.acquired_at = now - 60.0
            old_lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(now - 300.0))
            session.writer_owner.external_ref = {
                "superseded_tui": {"pid": 61111, "lstart": old_lstart}
            }

            # 1. Exact pre-takeover remnant (pid 61111 matches superseded_tui) -> sentinel kills it
            remnant_tree = [
                {
                    "pid": 61111,
                    "ppid": 1,
                    "lstart": old_lstart,
                    "command": f"/Users/alpha/.local/bin/agy --conversation={conv_id}",
                }
            ]
            with mock.patch.object(
                runtime,
                "_sentinel_process_controller",
                return_value=fake_tui_ctrl,
            ):
                res_remnant = await runtime.process_tui_hook(
                    hook_type="PreInvocation",
                    agent="antigravity",
                    payload={
                        "conversationId": conv_id,
                        "invocationNum": 0,
                        "initialNumSteps": 10,
                        "lastUserInput": "Accidental input in old window",
                        "cwd": tmp,
                        "transcriptPath": str(tpath),
                        "_walkcode_infer_tui_pid": True,
                        "_walkcode_hook_parent_pid": 61111,
                        "_walkcode_hook_process_tree_entries": remnant_tree,
                        "_walkcode_hook_captured_at": now,
                    },
                )
            self.assertEqual(res_remnant.reason, "unobserved_tui_hook")
            self.assertEqual(session.writer_owner.kind, "orchestrator")
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertIn("61111", json.dumps(fake_tui_ctrl.terminate_calls[0]))

            # 2. In-TUI `/resume` in an OLDER unrelated `agy` window (pid 62222 != superseded 61111,
            #    even though its lstart predates owner_acquired_at!) -> cleanly hands back to terminal!
            older_other_lstart = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(now - 600.0))
            resumed_tree = [
                {
                    "pid": 62222,
                    "ppid": 1,
                    "lstart": older_other_lstart,
                    "command": "/Users/alpha/.local/bin/agy",
                }
            ]
            with mock.patch(
                "walkcode.channel_native.tui_hooks._probe_process",
                return_value=mock.Mock(
                    status="ok",
                    lstart=older_other_lstart,
                    command="/Users/alpha/.local/bin/agy",
                ),
            ):
                res_resume = await runtime.process_tui_hook(
                    hook_type="PreInvocation",
                    agent="antigravity",
                    payload={
                        "conversationId": conv_id,
                        "invocationNum": 0,
                        "initialNumSteps": 12,
                        "lastUserInput": "Continuing from older terminal window!",
                        "cwd": tmp,
                        "transcriptPath": str(tpath),
                        "_walkcode_infer_tui_pid": True,
                        "_walkcode_hook_parent_pid": 62222,
                        "_walkcode_hook_process_tree_entries": resumed_tree,
                        "_walkcode_hook_captured_at": now,
                    },
                )
            self.assertTrue(res_resume.accepted)
            self.assertEqual(session.transport_kind, "external_tui")
            self.assertEqual(session.writer_owner.kind, "external_tui")
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertIn("Continuing from older terminal window!", fake_channel.rendered_text())

            # 3. Feishu-originated session (no prior takeover) resumed in any live `agy` window -> hands back!
            conv_lark = "11111111-2222-3333-4444-555555555555"
            binding2 = ChannelBinding(
                channel_kind="lark",
                account_id="bot",
                chat_id="oc_chat_1",
                thread_id="om_root_2",
                root_message_id="om_root_2",
            )
            sess2 = runtime.state.sessions.create_structured_session(
                transport_kind="antigravity_acp",
                transport_ref={"conversation_id": conv_lark, "session_id": conv_lark, "cwd": tmp},
                cwd=tmp,
                binding=binding2,
                owner=ActorRef(channel_kind="lark", actor_id="ou_owner", display_name="Owner"),
            )
            sess2.writer_owner.acquired_at = now - 30.0
            with mock.patch(
                "walkcode.channel_native.tui_hooks._probe_process",
                return_value=mock.Mock(
                    status="ok",
                    lstart=older_other_lstart,
                    command=f"/Users/alpha/.local/bin/agy --conversation={conv_lark}",
                ),
            ):
                res_lark_hb = await runtime.process_tui_hook(
                    hook_type="PreInvocation",
                    agent="antigravity",
                    payload={
                        "conversationId": conv_lark,
                        "invocationNum": 0,
                        "initialNumSteps": 4,
                        "lastUserInput": "Taking Feishu session to terminal",
                        "cwd": tmp,
                        "transcriptPath": str(tpath),
                        "_walkcode_infer_tui_pid": True,
                        "_walkcode_hook_parent_pid": 63333,
                        "_walkcode_hook_process_tree_entries": [
                            {
                                "pid": 63333,
                                "ppid": 1,
                                "lstart": older_other_lstart,
                                "command": f"/Users/alpha/.local/bin/agy --conversation={conv_lark}",
                            }
                        ],
                        "_walkcode_hook_captured_at": now,
                    },
                )
            self.assertTrue(res_lark_hb.accepted)
            self.assertEqual(sess2.writer_owner.kind, "external_tui")
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)


if __name__ == "__main__":
    unittest.main()
