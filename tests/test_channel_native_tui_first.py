"""Tests for shared `tui_first` mode (TUI-native prompt + debounced Feishu Takeover card).

Covers both Claude Code and Antigravity (`agy`):
- PreToolUse --gate never blocks in `tui_first` mode (timeout irrelevant)
- Debounce cancels cleanly when the user approves in the terminal
- Waiting card retires to "已在终端处理" if answered in terminal after posting
- One-click Takeover + Approve / Deny / Takeover-only on permission cards
- One-click Takeover + Option / Form submit on AskUserQuestion & ask_question cards
- Claude native PermissionRequest fires immediately as an actionable takeover card
- Lark interactive card rendering for permission, single-question, and form variants
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from walkcode.channel_native import (
    AntigravityAcpTransport,
    ChannelCapabilities,
    ChannelNativeConfig,
    FakeChannelAdapter,
    FakeExternalTuiController,
    InboundEvent,
    claude_gate,
)
from walkcode.channel_native.claude_gate_transport import (
    CLAUDE_GATE_TRANSPORT_KEY,
    ClaudeGateTransport,
)
from walkcode.channel_native.lark_cards import render_lark_message
from walkcode.channel_native_runtime import ChannelNativeRuntime


class _FakeAcpClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.submitted_prompts: list[str] = []
        self._queues: dict[str, asyncio.Queue] = {}

    def queue_for(self, session_id: str) -> asyncio.Queue:
        return self._queues.setdefault(session_id, asyncio.Queue())

    def subscribe_session(self, session_id: str) -> asyncio.Queue:
        return self.queue_for(session_id)

    def unsubscribe_session(self, session_id: str, queue: asyncio.Queue) -> None:
        return None

    def is_running(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
        payload = dict(params or {})
        self.requests.append((method, payload))
        if method in {"session/new", "session/resume"}:
            sid = str(payload.get("sessionId") or "conv-new-1")
            return {
                "sessionId": sid,
                "models": {"currentModelId": "gemini-4-neon-high", "availableModels": []},
                "modes": {"currentModeId": "default", "availableModes": []},
                "configOptions": [],
            }
        return {}

    async def start_request(self, method: str, params: dict[str, Any] | None = None):
        payload = dict(params or {})
        self.requests.append((method, payload))
        fut = asyncio.get_running_loop().create_future()
        if method == "session/prompt":
            sid = str(payload.get("sessionId") or "")
            text = str((payload.get("prompt") or [{}])[0].get("text", ""))
            self.submitted_prompts.append(text)
            self.queue_for(sid).put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"Continued: {text}"},
                        },
                    },
                }
            )
            fut.set_result({"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}})
        else:
            fut.set_result({"jsonrpc": "2.0", "result": {}})
        return 1, fut

    async def respond(self, req_id: Any, *, result: Any = None, error: Any = None) -> None:
        return None

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.requests.append((method, dict(params or {})))


def _make_runtime(
    tmp: str,
    *,
    agent: str = "antigravity",
    notify_delay: float = 0.0,
    acp_client: _FakeAcpClient | None = None,
    antigravity_settings: dict[str, Any] | None = None,
    gate_mode: str = "tui_first",
) -> tuple[ChannelNativeRuntime, FakeChannelAdapter, FakeExternalTuiController, _FakeAcpClient]:
    state_path = Path(tmp) / "state.json"
    gemini_dir = Path(tmp) / "gemini"
    if antigravity_settings is not None:
        settings_file = gemini_dir / "antigravity-cli" / "settings.json"
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(json.dumps(antigravity_settings), encoding="utf-8")
    env = {
        "WALKCODE_PROFILE": "personal",
        "WALKCODE_CHANNEL": "lark",
        "WALKCODE_AGENT": agent,
        "LARK_APP_ID": "cli_test",
        "LARK_APP_SECRET": "sec_test",
        "LARK_ALLOWED_CHAT_IDS": "oc_chat_1",
        "LARK_ALLOWED_OPEN_IDS": "ou_owner",
        "WALKCODE_STATE_PATH": str(state_path),
        "WALKCODE_CWD": tmp,
        "WALKCODE_TUI_PROMPT_NOTIFY_DELAY": str(notify_delay),
    }
    if agent == "antigravity":
        env["WALKCODE_ANTIGRAVITY_GATE_MODE"] = gate_mode
        env["WALKCODE_ANTIGRAVITY_GEMINI_DIR"] = str(gemini_dir)
    else:
        env["WALKCODE_CLAUDE_GATE_MODE"] = gate_mode
    config = ChannelNativeConfig.from_env(env)
    client = acp_client or _FakeAcpClient()
    transport = AntigravityAcpTransport(client=client)
    transports: dict[str, Any] = {
        "antigravity_acp": transport,
        CLAUDE_GATE_TRANSPORT_KEY: ClaudeGateTransport(gate_state_path=state_path),
    }
    fake_channel = FakeChannelAdapter(
        "lark",
        ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
    )
    fake_tui_ctrl = FakeExternalTuiController("process")
    runtime = ChannelNativeRuntime.from_config(
        config,
        transports=transports,
        external_tui_controllers={"process": fake_tui_ctrl},
    )
    runtime.channels["lark"] = fake_channel
    runtime.orchestrator.channels["lark"] = fake_channel
    runtime.outbox_dispatcher.channels["lark"] = fake_channel
    return runtime, fake_channel, fake_tui_ctrl, client


class TuiFirstUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_gate_never_blocks_in_tui_first_mode_for_claude_and_antigravity(self) -> None:
        self.assertEqual(
            claude_gate.should_gate(
                tool_name="Bash",
                tool_input={"command": "rm -rf /tmp/x"},
                gate_mode="tui_first",
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_gate(
                tool_name="AskUserQuestion",
                tool_input={"questions": []},
                gate_mode="tui_first",
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="Bash",
                tool_input={"command": "npm test"},
                gate_mode="tui_first",
            ),
            claude_gate.KIND_PERMISSION,
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="ask_question",
                tool_input={"questions": [{"question": "Pick one", "options": ["A", "B"]}]},
                gate_mode="tui_first",
                gate_tools=list(claude_gate.ANTIGRAVITY_DEFAULT_GATE_TOOLS),
            ),
            claude_gate.KIND_ASK_USER,
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="read_file",
                tool_input={"Path": "/tmp/a"},
                gate_mode="tui_first",
                gate_tools=list(claude_gate.ANTIGRAVITY_DEFAULT_GATE_TOOLS),
            ),
            "",
        )
        # Blocking modes must NOT trigger tui_first notification
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="Bash",
                tool_input={"command": "npm test"},
                gate_mode="auto",
            ),
            "",
        )

    def test_gate_tui_hook_returns_immediately_without_pending_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.0)
            claude_gate.touch_heartbeat(runtime.state_store.path)
            tui_tree = [
                {"pid": 51001, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            out = runtime.gate_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": "conv-fast-1",
                    "toolCall": {"id": "tc-1", "name": "run_command", "args": {"CommandLine": "ls"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertIsNone(out)
            self.assertEqual(claude_gate.list_pending(runtime.state_store.path), [])

    async def test_debounce_cancels_when_user_approves_fast_in_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.25)
            conv_id = "conv-debounce-1"
            tui_tree = [
                {"pid": 51002, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Run tests",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-fast", "name": "run_command", "args": {"CommandLine": "echo hi"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            # Fast terminal approval -> PostToolUse arrives before debounce fires
            await asyncio.sleep(0.05)
            await runtime.process_tui_hook(
                hook_type="PostToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-fast", "name": "run_command", "args": {"CommandLine": "echo hi"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await asyncio.sleep(0.30)
            wait_views = [
                v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"
            ]
            self.assertEqual(wait_views, [])

    async def test_waiting_card_retires_when_resolved_in_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.0)
            conv_id = "conv-retire-1"
            tui_tree = [
                {"pid": 51003, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Check disk",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-wait", "name": "run_command", "args": {"CommandLine": "df -h"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_views = [
                v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"
            ]
            self.assertEqual(len(wait_views), 1)
            self.assertEqual(wait_views[0]["prompt_kind"], "permission")
            # Verify Lark card renders cleanly with 3 takeover buttons
            lark_msg = render_lark_message(wait_views[0])
            self.assertEqual(lark_msg["msg_type"], "interactive")
            self.assertIn("终端等待", lark_msg["content"]["header"]["title"]["content"])

            # User answers in terminal -> PostToolUse retires the Feishu card
            await runtime.process_tui_hook(
                hook_type="PostToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-wait", "name": "run_command", "args": {"CommandLine": "df -h"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            edited_results = [
                e["view"]
                for e in fake_channel.sent_views
                if e.get("edited") and e["view"].get("type") == "decision_result"
            ]
            self.assertTrue(any(v.get("action") == "terminal" for v in edited_results))

    async def test_permission_card_one_click_takeover_and_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, fake_tui_ctrl, client = _make_runtime(
                tmp, agent="antigravity", notify_delay=0.0
            )
            conv_id = "conv-perm-takeover-1"
            tui_tree = [
                {"pid": 51004, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Deploy app",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-deploy", "name": "run_command", "args": {"CommandLine": "npm run deploy"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
            session = runtime.state.sessions.get(sessions[0].session_id)
            wait_views = [
                v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"
            ]
            self.assertEqual(len(wait_views), 1)
            approve_tok = next(
                btn["token"] for btn in wait_views[0]["actions"] if btn["action"] == "takeover_approve"
            )
            cb = InboundEvent(
                event_id="cb-perm-approve",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_card_perm",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={"token": approve_tok},
            )
            res = await runtime.orchestrator.handle_inbound_event(
                cb, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(res.accepted)
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertEqual(session.transport_kind, "antigravity_acp")
            self.assertEqual(session.writer_owner.kind, "orchestrator")
            self.assertTrue(any("已从终端接管并批准" in p and "npm run deploy" in p for p in client.submitted_prompts))

    async def test_ask_question_form_card_one_click_takeover_and_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, fake_tui_ctrl, client = _make_runtime(
                tmp, agent="antigravity", notify_delay=0.0
            )
            conv_id = "conv-ask-takeover-1"
            tui_tree = [
                {"pid": 51005, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Configure project",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {
                        "id": "tc-ask-1",
                        "name": "ask_question",
                        "args": {
                            "questions": [
                                {
                                    "question": "Which version?",
                                    "options": ["0.15.0", "0.14.48"],
                                    "is_multi_select": False,
                                },
                                {
                                    "question": "Select targets",
                                    "options": ["Claude", "Antigravity"],
                                    "is_multi_select": True,
                                },
                            ]
                        },
                    },
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
            session = runtime.state.sessions.get(sessions[0].session_id)
            wait_views = [
                v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"
            ]
            self.assertEqual(len(wait_views), 1)
            view = wait_views[0]
            self.assertEqual(view["prompt_kind"], "ask_user_question")
            self.assertEqual(len(view["questions"]), 2)
            # Verify Lark form card renders with form submit + standalone takeover_only button
            lark_card = render_lark_message(view)
            self.assertEqual(lark_card["msg_type"], "interactive")
            self.assertIn("接管并提交回答", json.dumps(lark_card, ensure_ascii=False))
            self.assertIn("仅接管会话", json.dumps(lark_card, ensure_ascii=False))

            submit_tok = view["submit"]["token"]
            cb = InboundEvent(
                event_id="cb-ask-form",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_card_ask",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={
                    "token": submit_tok,
                    "form": {"q0": "0", "q1": ["0", "1"]},
                },
            )
            res = await runtime.orchestrator.handle_inbound_event(
                cb, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(res.accepted)
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertEqual(session.transport_kind, "antigravity_acp")
            self.assertTrue(
                any(
                    "已从终端接管并回答刚才的问题" in p and "0.15.0" in p and "Claude, Antigravity" in p
                    for p in client.submitted_prompts
                ),
                f"unexpected prompts: {client.submitted_prompts}",
            )

    async def test_claude_permission_request_fires_immediately_as_actionable_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="claude", notify_delay=10.0)
            sid = "5ca3e37c-1111-2222-3333-444455556666"
            tui_tree = [
                {"pid": 52001, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/usr/local/bin/claude"}
            ]
            await runtime.process_tui_hook(
                hook_type="UserPromptSubmit",
                agent="claude",
                payload={
                    "session_id": sid,
                    "prompt": "Fix lint",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            # Claude native PermissionRequest fires immediately (even with 10s debounce!)
            await runtime.process_tui_hook(
                hook_type="PermissionRequest",
                agent="claude",
                payload={
                    "session_id": sid,
                    "tool_name": "Bash",
                    "tool_input": {"command": "pytest"},
                    "tool_use_id": "toolu_perm_1",
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_views = [
                v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"
            ]
            self.assertEqual(len(wait_views), 1)
            self.assertEqual(wait_views[0]["tool_name"], "Bash")
            self.assertEqual(
                [btn["action"] for btn in wait_views[0]["actions"]],
                ["takeover_approve", "takeover_deny", "takeover_only"],
            )

    async def test_permission_card_takeover_deny_and_takeover_only(self) -> None:
        # 1. takeover_deny sends refusal continuation text
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, fake_tui_ctrl, client = _make_runtime(
                tmp, agent="antigravity", notify_delay=0.0
            )
            conv_id = "conv-perm-deny-1"
            tui_tree = [
                {"pid": 53001, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Clean files",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-rm", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/x"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            session = runtime.state.sessions.get(
                runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
            )
            wait_view = [v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"][0]
            deny_tok = next(b["token"] for b in wait_view["actions"] if b["action"] == "takeover_deny")
            cb = InboundEvent(
                event_id="cb-perm-deny",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_card_deny",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={"token": deny_tok},
            )
            res = await runtime.orchestrator.handle_inbound_event(
                cb, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(res.accepted)
            self.assertTrue(any("已从终端接管并拒绝" in p and "rm -rf /tmp/x" in p for p in client.submitted_prompts))

        # 2. takeover_only hands session to Feishu without submitting a prompt
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, fake_tui_ctrl, client = _make_runtime(
                tmp, agent="antigravity", notify_delay=0.0
            )
            conv_id = "conv-perm-only-1"
            tui_tree = [
                {"pid": 53002, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Check repo",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-only", "name": "run_command", "args": {"CommandLine": "git status"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            session = runtime.state.sessions.get(
                runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
            )
            wait_view = [v["view"] for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"][0]
            only_tok = next(b["token"] for b in wait_view["actions"] if b["action"] == "takeover_only")
            cb = InboundEvent(
                event_id="cb-perm-only",
                channel_kind="lark",
                account_id=session.channel_binding.account_id,
                chat_id=session.channel_binding.chat_id,
                thread_id=session.channel_binding.thread_id,
                message_id="om_card_only",
                root_message_id=session.channel_binding.root_message_id,
                sender_id="ou_owner",
                sender_display="Owner",
                text="",
                callback={"token": only_tok},
            )
            res = await runtime.orchestrator.handle_inbound_event(
                cb, agent_transport_kind="antigravity_acp", cwd=tmp
            )
            self.assertTrue(res.accepted)
            self.assertEqual(len(fake_tui_ctrl.terminate_calls), 1)
            self.assertEqual(session.writer_owner.kind, "orchestrator")
            self.assertEqual(client.submitted_prompts, [])

    def test_antigravity_permission_mode_and_allow_rules_classification(self) -> None:
        agy_tools = list(claude_gate.ANTIGRAVITY_DEFAULT_GATE_TOOLS)
        # always-proceed suppresses permission cards but keeps ask_question
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="run_command",
                tool_input={"CommandLine": "playwright-cli open https://example.com"},
                permission_mode="always-proceed",
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="ask_question",
                tool_input={"questions": [{"question": "Continue?", "options": ["Yes", "No"]}]},
                permission_mode="always-proceed",
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            claude_gate.KIND_ASK_USER,
        )
        # Claude permission_mode="auto" stays gated (no silent behavior change for Claude)
        self.assertEqual(
            claude_gate.should_gate(
                tool_name="Bash",
                tool_input={"command": "npm test"},
                permission_mode="auto",
                gate_mode="auto",
            ),
            claude_gate.KIND_PERMISSION,
        )
        # accept-edits suppresses Antigravity file edits, keeps run_command
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="edit_file",
                tool_input={"Path": "/tmp/a.py"},
                permission_mode="accept-edits",
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="run_command",
                tool_input={"CommandLine": "pytest"},
                permission_mode="accept-edits",
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            claude_gate.KIND_PERMISSION,
        )
        # Antigravity allow rules: command(*), write_file(*), mcp(*), exact/prefix; regex/boundary/chaining stay safe
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="run_command",
                tool_input={"CommandLine": "git status"},
                permission_mode="request-review",
                allow_rules=["command(*)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="run_command",
                tool_input={"CommandLine": "git diff HEAD"},
                permission_mode="request-review",
                allow_rules=["command(git :*)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )
        for unsafe_cmd in (
            "gitx status",
            "git status && rm -rf /tmp/x",
            "git log | sh",
            "git status & rm -rf /tmp/x",
            "git status <(rm -rf /tmp/x)",
            "git diff >(sh)",
            "git status > /tmp/out",
        ):
            self.assertEqual(
                claude_gate.should_notify_tui_wait(
                    tool_name="run_command",
                    tool_input={"CommandLine": unsafe_cmd},
                    permission_mode="request-review",
                    allow_rules=["command(git :*)"],
                    gate_mode="tui_first",
                    gate_tools=agy_tools,
                ),
                claude_gate.KIND_PERMISSION,
            )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="run_command",
                tool_input={"CommandLine": "rm -rf /tmp/x"},
                permission_mode="request-review",
                allow_rules=["command(regex:rm .*)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            claude_gate.KIND_PERMISSION,
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="edit_file",
                tool_input={"Path": "/tmp/a.py"},
                permission_mode="request-review",
                allow_rules=["write_file(*)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="write_file",
                tool_input={"Path": "/tmp/a.py"},
                permission_mode="request-review",
                allow_rules=["write_file(/tmp)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            claude_gate.KIND_PERMISSION,
        )
        self.assertEqual(
            claude_gate.should_notify_tui_wait(
                tool_name="call_mcp_tool",
                tool_input={"ServerName": "linear"},
                permission_mode="request-review",
                allow_rules=["mcp(*)"],
                gate_mode="tui_first",
                gate_tools=agy_tools,
            ),
            "",
        )

    async def test_antigravity_settings_always_proceed_skips_permission_card_but_keeps_ask_question(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(
                tmp,
                agent="antigravity",
                notify_delay=0.0,
                antigravity_settings={
                    "toolPermission": "always-proceed",
                    "permissions": {"allow": ["command(*)", "write_file(*)"]},
                },
            )
            conv_id = "conv-agy-auto-1"
            tui_tree = [
                {"pid": 54001, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Release 0.2.4",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            # Slow run_command in auto mode must NOT post a tui_waiting_takeover card
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-auto-cmd", "name": "run_command", "args": {"CommandLine": "sleep 5"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(wait_cards, [])

            # ask_question must STILL post a tui_waiting_takeover card even in always-proceed mode
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {
                        "id": "tc-auto-ask",
                        "name": "ask_question",
                        "args": {"questions": [{"question": "Ship now?", "options": ["Yes", "No"]}]},
                    },
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(len(wait_cards), 1)
            self.assertEqual(wait_cards[0]["view"].get("prompt_kind"), "ask_user_question")

    async def test_antigravity_settings_request_review_respects_allow_rules_and_blocking_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(
                tmp,
                agent="antigravity",
                notify_delay=0.0,
                antigravity_settings={
                    "toolPermission": "request-review",
                    "permissions": {"allow": ["command(*)"]},
                },
            )
            conv_id = "conv-agy-review-1"
            tui_tree = [
                {"pid": 54002, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Edit and run",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            # command(*) allowed -> no waiting card for run_command
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-allowed-cmd", "name": "run_command", "args": {"CommandLine": "npm test"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertEqual(
                [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"],
                [],
            )
            # write_file NOT allowed -> posts waiting card
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-unallowed-write", "name": "write_file", "args": {"Path": "/tmp/foo.txt"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(len(wait_cards), 1)
            self.assertEqual(wait_cards[0]["view"].get("tool_name"), "write_file")

        # Blocking gate_tui_hook also respects Antigravity always-proceed settings
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _, _, _ = _make_runtime(
                tmp,
                agent="antigravity",
                notify_delay=0.0,
                gate_mode="auto",
                antigravity_settings={"toolPermission": "always-proceed"},
            )
            claude_gate.touch_heartbeat(runtime.state_store.path)
            tui_tree = [
                {"pid": 54003, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            out = runtime.gate_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": "conv-agy-block-auto",
                    "toolCall": {"id": "tc-block-auto", "name": "run_command", "args": {"CommandLine": "echo ok"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertIsNone(out)
            self.assertEqual(claude_gate.list_pending(runtime.state_store.path), [])

    async def test_pre_invocation_mid_turn_retires_leftover_waiting_card_and_timer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.0)
            conv_id = "conv-reinv-retire-1"
            tui_tree = [
                {"pid": 54004, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Run step",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-denied-no-post", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/z"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(len(wait_cards), 1)
            # Stale (older) mid-turn PreInvocation must NOT retire a newer waiting card
            stale_res = await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 1,
                    "initialNumSteps": 2,
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": 1.0,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertEqual(stale_res.reason, "non_observation_hook")
            self.assertEqual(
                [
                    e["view"]
                    for e in fake_channel.sent_views
                    if e.get("edited") and e["view"].get("type") == "decision_result"
                ],
                [],
            )
            # Fresh next model step arrives without an intervening PostToolUse -> retires card
            res = await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 2,
                    "initialNumSteps": 3,
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            self.assertEqual(res.reason, "non_observation_hook")
            edited_results = [
                e["view"]
                for e in fake_channel.sent_views
                if e.get("edited") and e["view"].get("type") == "decision_result"
            ]
            self.assertTrue(any(v.get("action") == "terminal" for v in edited_results))

        # Pending debounce timer is also cancelled when PreInvocation(invocationNum > 0) arrives
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.25)
            conv_id = "conv-reinv-timer-1"
            tui_tree = [
                {"pid": 54005, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Run step",
                    "cwd": tmp,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-timer-cancel", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/z"}},
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 1,
                    "initialNumSteps": 3,
                    "cwd": tmp,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await asyncio.sleep(0.30)
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(wait_cards, [])

        # Deferred replay: PreToolUse captured at t0, PreInvocation(inv>0) captured at t0+0.2,
        # both drained later at now — must compare capture-time vs capture-time, not drain-time.
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.25)
            conv_id = "conv-reinv-deferred-1"
            tui_tree = [
                {"pid": 54006, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            t0 = time.time() - 5.0
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Run deferred step",
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0 - 0.5,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-deferred-cancel", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/z"}},
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 1,
                    "initialNumSteps": 3,
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0 + 0.2,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await asyncio.sleep(0.30)
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(wait_cards, [])

        # Deferred replay with posted card (notify_delay=0.0): PreToolUse captured at t0
        # posts card at drain time (ctx.created_at=now), follow-up PreInvocation captured
        # at t0+0.2 must still retire that card despite t0+0.2 < ctx.created_at.
        with tempfile.TemporaryDirectory() as tmp:
            runtime, fake_channel, _, _ = _make_runtime(tmp, agent="antigravity", notify_delay=0.0)
            conv_id = "conv-reinv-deferred-posted-1"
            tui_tree = [
                {"pid": 54007, "ppid": 1, "lstart": "Sun Dec 06 13:00:00 2026", "command": "/Users/alpha/.local/bin/agy"}
            ]
            t0 = time.time() - 5.0
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "lastUserInput": "Run deferred posted step",
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0 - 0.5,
                    "_walkcode_infer_tui_pid": True,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            await runtime.process_tui_hook(
                hook_type="PreToolUse",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "toolCall": {"id": "tc-deferred-posted", "name": "run_command", "args": {"CommandLine": "rm -rf /tmp/z"}},
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            wait_cards = [v for v in fake_channel.sent_views if v["view"].get("type") == "tui_waiting_takeover"]
            self.assertEqual(len(wait_cards), 1)
            await runtime.process_tui_hook(
                hook_type="PreInvocation",
                agent="antigravity",
                payload={
                    "conversationId": conv_id,
                    "invocationNum": 1,
                    "initialNumSteps": 3,
                    "cwd": tmp,
                    "_walkcode_hook_captured_at": t0 + 0.2,
                    "_walkcode_hook_process_tree_entries": tui_tree,
                },
            )
            edited_results = [
                e["view"]
                for e in fake_channel.sent_views
                if e.get("edited") and e["view"].get("type") == "decision_result"
            ]
            self.assertTrue(any(v.get("action") == "terminal" for v in edited_results))


if __name__ == "__main__":
    unittest.main()
