import ast
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import walkcode.channel_native as walkcode_channel_native
import walkcode.channel_native.codex_transport as codex_transport_module
from walkcode.channel_native import (
    EMPTY_TURN_PLACEHOLDER,
    ActorRef,
    AgentEventType,
    AttachmentRef,
    AuthorizationStore,
    CapabilityUnsupported,
    ChannelBinding,
    ChannelCapabilities,
    CodexAppServerTransport,
    CodexProviderModels,
    DurableOutbox,
    FakeChannelAdapter,
    InboundEvent,
    InteractionStore,
    LaunchSpec,
    ResumeSpec,
    Orchestrator,
    SessionRegistry,
    TransportUnavailable,
    TurnInput,
)
from walkcode.channel_native.codex_app_server import (
    CodexManagedAppServerClient,
    CodexStdioAppServerClient,
    _notification_matches_thread,
    _notification_thread_id,
    _read_websocket_frame,
    _websocket_frame,
)


def _drain_events(transport, handle, stop_after=None):
    """Consume the transport's event generator to exhaustion.

    ``events()`` is a persistent listener: it re-enters the bounded collector
    while the turn stays open. Tests hand it a fake client whose batches run
    dry, so the silence ceiling is pinned to 0 at construction — the listen
    then ends on the first empty batch instead of waiting an hour.
    """

    async def run():
        collected = []
        async for event in transport.events(handle):
            collected.append(event)
            if stop_after is not None and len(collected) >= stop_after:
                break
        return collected

    return asyncio.run(run())


class _FakeCodexClient:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.event_batches = {}

    async def request(self, method, params):
        self.requests.append((method, params))
        if method == "thread/start":
            return {"thread": {"id": "thread-1"}}
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1"}}
        return {}

    async def events(self, thread_id):
        return self.event_batches.pop(thread_id, [])

    async def answer_request(self, request_id, result):
        self.responses.append((request_id, result))


class _IdleGapCodexStdioClient(CodexStdioAppServerClient):
    def __init__(self):
        super().__init__(request_timeout=1, event_timeout=1, event_idle_timeout=0.01)
        self.messages = [
            {"method": "turn/started", "params": {"threadId": "thread-1"}},
            TimeoutError(),
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-1", "delta": "OK"},
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]

    async def _ensure_started(self):
        if not self._reader_alive():
            self._start_reader()

    async def _read_message(self, *, timeout):
        if not self.messages:
            # Idle wire: the resident reader blocks here in production.
            await asyncio.sleep(0.01)
            raise TimeoutError()
        message = self.messages.pop(0)
        if isinstance(message, Exception):
            # A scripted idle gap between two real messages.
            await asyncio.sleep(0.01)
            raise message
        return message


class _EventMsgCodexStdioClient(CodexStdioAppServerClient):
    def __init__(self):
        super().__init__(request_timeout=1, event_timeout=0.05, event_idle_timeout=0.01)
        self.messages = [
            {
                "type": "event_msg",
                "payload": {
                    "type": "agent_message",
                    "message": "walkcode-codex-ok",
                    "phase": "final_answer",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn-1",
                    "last_agent_message": "walkcode-codex-ok",
                },
            },
        ]

    async def _ensure_started(self):
        if not self._reader_alive():
            self._start_reader()

    async def _read_message(self, *, timeout):
        if not self.messages:
            await asyncio.sleep(0.01)
            raise TimeoutError()
        return self.messages.pop(0)


class _ServerRequestCodexStdioClient(CodexStdioAppServerClient):
    def __init__(self):
        super().__init__(request_timeout=1, event_timeout=1, event_idle_timeout=0.01)
        self.messages = [
            {
                "id": "approval-1",
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "cmd-1",
                    "startedAtMs": 1,
                    "environmentId": None,
                    "command": "rm -rf build",
                    "cwd": "/tmp/project",
                    "availableDecisions": ["accept", "decline", "cancel"],
                },
            }
        ]

    async def _ensure_started(self):
        if not self._reader_alive():
            self._start_reader()

    async def _read_message(self, *, timeout):
        if not self.messages:
            await asyncio.sleep(0.01)
            raise TimeoutError()
        return self.messages.pop(0)


class _ManagedClientNoProcess(CodexManagedAppServerClient):
    def __init__(self):
        super().__init__(socket_path="/tmp/codex.sock")
        self.started = 0
        self.sent = []

    async def _start_daemon(self):
        self.started += 1

    async def _ensure_started(self):
        if not self._daemon_checked:
            await self._start_daemon()
            self._daemon_checked = True

    async def _send(self, message):
        self.sent.append(message)
        # No wire and no reader here: answer the request the way the resident
        # reader would, so request() resolves its future.
        if "id" in message:
            self._dispatch({"id": message["id"], "result": {"thread": {"id": "thread-managed"}}})

    async def _read_response(self, request_id, *, timeout):
        return {"id": request_id, "result": {"thread": {"id": "thread-managed"}}}


class _ManagedClientFakeDaemon(CodexManagedAppServerClient):
    def __init__(self, *, socket_path: str):
        super().__init__(socket_path=socket_path, request_timeout=1, event_timeout=1, event_idle_timeout=0.01)
        self.started = 0

    async def _start_daemon(self):
        self.started += 1


async def _managed_websocket_smoke():
    socket_path = f"/tmp/walkcode-codex-{uuid.uuid4().hex}.sock"
    messages = []
    handshakes = []

    async def handle_client(reader, writer):
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode("iso-8859-1", errors="replace")
            handshakes.append(request)
            key = ""
            for line in request.splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
                    break
            accept = base64.b64encode(
                hashlib.sha1((key + CodexManagedAppServerClient._WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            writer.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            while True:
                opcode, payload = await _read_websocket_frame(reader)
                if opcode == 0x8:
                    break
                if opcode != 0x1:
                    continue
                message = json.loads(payload.decode("utf-8"))
                messages.append(message)
                if message.get("method") == "initialize":
                    response = {"id": message["id"], "result": {"userAgent": "codex-test", "codexHome": "/tmp"}}
                    writer.write(_websocket_frame(0x1, json.dumps(response).encode("utf-8"), masked=False))
                    await writer.drain()
                elif message.get("method") == "thread/start":
                    response = {"id": message["id"], "result": {"thread": {"id": "thread-ws"}}}
                    writer.write(_websocket_frame(0x1, json.dumps(response).encode("utf-8"), masked=False))
                    await writer.drain()
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    try:
        server = await asyncio.start_unix_server(handle_client, path=socket_path)
    except Exception:
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        raise
    try:
        client = _ManagedClientFakeDaemon(socket_path=socket_path)
        result = await client.request("thread/start", {"cwd": "/tmp/project"})
        client._close_websocket()
        return result, client.started, handshakes, messages
    finally:
        server.close()
        await server.wait_closed()
        if os.path.exists(socket_path):
            os.unlink(socket_path)


def _actor(actor_id="owner"):
    return ActorRef(channel_kind="lark", actor_id=actor_id, display_name=actor_id.title())


def _binding():
    return ChannelBinding("lark", "bot", "chat", "topic", "root")


def _channel_caps():
    return ChannelCapabilities(
        editable_message=True,
        private_callback_ack=True,
        attachment_download=True,
    )


def _callback(token: str, *, actor_id: str = "owner") -> InboundEvent:
    return InboundEvent(
        event_id=f"cb-{actor_id}-{token[:4]}",
        channel_kind="lark",
        account_id="bot",
        chat_id="chat",
        thread_id="topic",
        message_id=f"m-{actor_id}",
        root_message_id="root",
        sender_id=actor_id,
        sender_display=actor_id.title(),
        text=f"cb:{token}",
        callback={"token": token},
    )


def _token_for(view: dict, action: str) -> str:
    return next(item["token"] for item in view["actions"] if item["action"] == action)


class CodexAppServerTransportTests(unittest.TestCase):
    def test_managed_client_starts_daemon_once(self):
        client = _ManagedClientNoProcess()

        first = asyncio.run(client.request("thread/start", {"cwd": "/tmp/project"}))
        second = asyncio.run(client.request("thread/resume", {"threadId": "thread-managed"}))

        self.assertEqual(client.socket_path, "/tmp/codex.sock")
        self.assertEqual(client.started, 1)
        self.assertEqual(first["thread"]["id"], "thread-managed")
        self.assertEqual(second["thread"]["id"], "thread-managed")

    def test_managed_client_talks_to_unix_websocket_control_socket(self):
        result, started, handshakes, messages = asyncio.run(_managed_websocket_smoke())

        self.assertEqual(result["thread"]["id"], "thread-ws")
        self.assertEqual(started, 1)
        self.assertEqual(len(handshakes), 1)
        self.assertIn("Upgrade: websocket", handshakes[0])
        self.assertEqual(
            [message.get("method") for message in messages],
            ["initialize", "initialized", "thread/start"],
        )

    def test_stdio_events_wait_through_idle_gap_until_turn_completed(self):
        client = _IdleGapCodexStdioClient()

        events = asyncio.run(client.events("thread-1"))

        self.assertEqual([event["method"] for event in events], [
            "turn/started",
            "item/agentMessage/delta",
            "turn/completed",
        ])

    def test_stdio_events_accept_event_msg_task_complete(self):
        client = _EventMsgCodexStdioClient()

        events = asyncio.run(client.events("thread-1"))

        self.assertEqual([event["payload"]["type"] for event in events], [
            "agent_message",
            "task_complete",
        ])

    def test_stdio_events_return_hitl_server_request_without_waiting_for_turn_completed(self):
        client = _ServerRequestCodexStdioClient()

        events = asyncio.run(client.events("thread-1"))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], "approval-1")
        self.assertEqual(events[0]["method"], "item/commandExecution/requestApproval")

    def test_launch_and_submit_use_app_server_shapes(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))

        self.assertEqual(client.requests[0][0], "thread/start")
        self.assertEqual(client.requests[0][1]["cwd"], "/tmp/project")
        self.assertFalse(client.requests[0][1]["ephemeral"])
        self.assertEqual(client.requests[1][0], "turn/start")
        self.assertEqual(client.requests[1][1]["threadId"], "thread-1")
        self.assertEqual(
            client.requests[1][1]["input"],
            [{"type": "text", "text": "hello", "text_elements": []}],
        )
        self.assertEqual(client.requests[1][1]["idempotencyKey"], "idem-1")

    def test_shutdown_interrupts_the_live_turn_then_unsubscribes(self):
        # Closing has to stop the WORK, not just the watching: one app-server
        # serves every thread under this CODEX_HOME, so there is no process to
        # kill — unsubscribing alone would leave the agent running with
        # whatever sandbox it holds.
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        transport._thread_models["thread-1"] = "gpt-5.6-sol"
        transport._thread_models["thread-2"] = "gpt-5.6-sol"
        transport._turn_usage["turn-1"] = {"input_tokens": 1}
        transport._turn_usage["turn-9"] = {"input_tokens": 9}
        result = asyncio.run(transport.shutdown(handle, "graceful"))

        self.assertTrue(result.accepted)
        # Only the closed thread's caches go; other threads keep theirs.
        self.assertEqual(transport._thread_models, {"thread-2": "gpt-5.6-sol"})
        self.assertEqual(transport._turn_usage, {"turn-9": {"input_tokens": 9}})
        methods = [method for method, _params in client.requests]
        self.assertEqual(methods[-2:], ["turn/interrupt", "thread/unsubscribe"])
        self.assertEqual(
            client.requests[-2][1],
            {"threadId": "thread-1", "turnId": "turn-1"},
        )
        self.assertEqual(client.requests[-1][1], {"threadId": "thread-1"})

    def test_shutdown_between_turns_skips_the_interrupt(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        result = asyncio.run(transport.shutdown(handle, "graceful"))

        self.assertTrue(result.accepted)
        self.assertEqual(
            [method for method, _params in client.requests],
            ["thread/start", "thread/unsubscribe"],
        )

    def test_shutdown_still_closes_when_the_server_refuses(self):
        # A wedged daemon must not pin the session at "running" with no way
        # for the user to end it.
        class _AngryClient(_FakeCodexClient):
            async def request(self, method, params):
                await super().request(method, params)
                if method in {"turn/interrupt", "thread/unsubscribe"}:
                    raise TransportUnavailable("app-server is gone")
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                return {}

        client = _AngryClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        result = asyncio.run(transport.shutdown(handle, "graceful"))

        self.assertTrue(result.accepted)
        self.assertEqual(result.state, "stopped")

    def test_released_thread_ends_a_parked_listener_with_a_closed_turn(self):
        # A drain sitting in client.events() when the close lands must not wait
        # out the silence ceiling, and must not end bare — a bare stream end
        # reads as a mid-turn failure.
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=3600)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        asyncio.run(transport.shutdown(handle, "graceful"))
        events = _drain_events(transport, handle)

        self.assertEqual([event.type for event in events], [AgentEventType.TURN_COMPLETED])

    def test_restart_backend_replaces_the_process_and_drops_stale_caches(self):
        # /reload's reason for existing: the app-server snapshots mcp_servers
        # at process start, so a config edit only reaches existing threads
        # after the process is replaced. Per-thread caches describe the OLD
        # process and must not survive it.
        class _RestartableClient(_FakeCodexClient):
            def __init__(self):
                super().__init__()
                self.restarts = 0

            async def restart(self):
                self.restarts += 1

        client = _RestartableClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        transport._thread_models["thread-1"] = "gpt-5.6-sol"
        transport._turn_usage["turn-1"] = {"input_tokens": 1}
        transport.effective_sandbox["thread-1"] = "readOnly"

        asyncio.run(transport.restart_backend())

        self.assertEqual(client.restarts, 1)
        self.assertEqual(transport._thread_models, {})
        self.assertEqual(transport._turn_usage, {})
        self.assertEqual(transport._active_turns, {})
        self.assertEqual(transport.effective_sandbox, {})

    def test_started_turn_outlives_turn_completion_and_backend_restart(self):
        # The Stop hook of a turn is drained after the turn has closed, and
        # hooks queued before a daemon restart are drained after it: both must
        # still be recognized as WalkCode's own.
        class _RestartableClient(_FakeCodexClient):
            async def restart(self):
                return None

        transport = CodexAppServerTransport(client=_RestartableClient(), event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        self.assertFalse(transport.started_turn("turn-1"))

        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        transport._active_turns.clear()
        asyncio.run(transport.restart_backend())

        self.assertTrue(transport.started_turn("turn-1"))
        self.assertFalse(transport.started_turn("turn-other"))
        self.assertFalse(transport.started_turn(""))

    def test_started_turns_are_bounded_oldest_first(self):
        class _CountingClient(_FakeCodexClient):
            turns = 0

            async def request(self, method, params):
                if method == "turn/start":
                    self.turns += 1
                    return {"turn": {"id": f"turn-{self.turns}"}}
                return await super().request(method, params)

        transport = CodexAppServerTransport(client=_CountingClient(), event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        with patch.object(codex_transport_module, "CODEX_STARTED_TURNS_LIMIT", 3):
            for n in range(4):
                asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), f"idem-{n}"))

        self.assertFalse(transport.started_turn("turn-1"))
        self.assertTrue(all(transport.started_turn(f"turn-{n}") for n in (2, 3, 4)))

    def test_restart_backend_keeps_the_release_mark_for_parked_drains(self):
        # _released_threads is a signal to drains, not a cache of the old
        # process. Clearing it lets a drain that returns from a batch just
        # after the restart fall through to client.events(), which respawns an
        # app-server and then listens on a thread nobody resumed there —
        # empty batches until the hour-long silence ceiling.
        class _RestartableClient(_FakeCodexClient):
            async def restart(self):
                return None

        transport = CodexAppServerTransport(
            client=_RestartableClient(), event_silence_ceiling=0
        )
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.shutdown(handle, "graceful"))
        self.assertIn("thread-1", transport._released_threads)

        asyncio.run(transport.restart_backend())

        self.assertIn("thread-1", transport._released_threads)
        # And a genuine comeback still clears it.
        asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))
        self.assertNotIn("thread-1", transport._released_threads)

    def test_restart_backend_keeps_the_env_context_mark(self):
        # The channel preamble lives in the thread's HISTORY, not in the
        # server. Re-marking it would re-inject the same block on every resume
        # after a reload.
        class _RestartableClient(_FakeCodexClient):
            async def restart(self):
                return None

        transport = CodexAppServerTransport(
            client=_RestartableClient(), event_silence_ceiling=0, environment_context="CTX"
        )
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        self.assertIn("thread-1", transport._env_context_delivered)

        asyncio.run(transport.restart_backend())

        self.assertIn("thread-1", transport._env_context_delivered)

    def test_restart_backend_refuses_a_client_that_cannot_restart(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        with self.assertRaises(CapabilityUnsupported):
            asyncio.run(transport.restart_backend())

    def test_resume_clears_a_stale_release_mark(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.shutdown(handle, "graceful"))
        asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))

        self.assertNotIn("thread-1", transport._released_threads)

    def test_submit_turn_carries_attachment_paths(self):
        # An attachment-only message used to reach codex as text "" — the
        # image was dropped AND the blank user message poisoned the thread.
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(
            transport.submit_turn(
                handle,
                TurnInput(
                    text="",
                    attachments=[
                        AttachmentRef(
                            source_id="img-1",
                            mime="image/png",
                            local_path="/tmp/walkcode-attachments/a.png",
                        )
                    ],
                ),
                "idem-attach",
            )
        )

        text = client.requests[1][1]["input"][0]["text"]
        self.assertIn("/tmp/walkcode-attachments/a.png", text)
        self.assertTrue(text.strip())

    def test_submit_turn_never_sends_empty_text(self):
        # `400 user message must have content` from the relay's Chat
        # Completions upstream bricks the thread for every later turn.
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="   "), "idem-blank"))

        self.assertEqual(
            client.requests[1][1]["input"],
            [{"type": "text", "text": EMPTY_TURN_PLACEHOLDER, "text_elements": []}],
        )

    def test_submit_turn_with_env_context_still_never_blank(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(
            client=client, event_silence_ceiling=0, environment_context="CTX"
        )

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text=""), "idem-ctx"))

        text = client.requests[1][1]["input"][0]["text"]
        self.assertIn("CTX", text)
        self.assertIn(EMPTY_TURN_PLACEHOLDER, text)

    def test_error_notification_while_retrying_becomes_a_diagnostic_note(self):
        # app-server v2 `error` notification. willRetry=True means codex is
        # still backing off — the note belongs on the progress card, and it
        # must NOT count as the agent having answered.
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(
            {
                "method": "error",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "willRetry": True,
                    "error": {
                        "message": "user message must have content",
                        "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 400}},
                    },
                },
            },
            thread_id="thread-1",
        )

        self.assertEqual(event.type, AgentEventType.TURN_NARRATION)
        self.assertTrue(event.payload["diagnostic"])
        self.assertIn("响应流连接失败", event.payload["text"])
        self.assertIn("HTTP 400", event.payload["text"])
        self.assertIn("user message must have content", event.payload["text"])

    def test_error_notification_after_retries_becomes_a_session_error(self):
        # willRetry=False: the turn is lost. Without this the turn just ends
        # in silence — the 2026-08-07 outage verbatim.
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(
            {
                "method": "error",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "willRetry": False,
                    "error": {
                        "message": "retry limit reached",
                        "codexErrorInfo": "responseTooManyFailedAttempts",
                    },
                },
            },
            thread_id="thread-1",
        )

        self.assertEqual(event.type, AgentEventType.SESSION_ERROR)
        self.assertEqual(event.payload["reason"], "codex_turn_error")
        self.assertIn("重试次数耗尽", event.payload["message"])
        self.assertEqual(event.payload["turn_id"], "turn-1")

    def test_error_notification_without_codex_error_info_still_reports(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(
            {"method": "error", "params": {"willRetry": False, "error": {"message": "boom"}}},
            thread_id="thread-1",
        )

        self.assertEqual(event.type, AgentEventType.SESSION_ERROR)
        self.assertIn("boom", event.payload["message"])

    # Captured verbatim off a live `codex app-server --stdio` (codex 0.144.5)
    # whose upstream answered 403 MODEL_NOT_IN_PLAN — six `error`
    # notifications, five retrying and one terminal. Recorded 2026-08-07 so
    # the parser is pinned to the real wire shape, not to the schema alone
    # (docs/review/.review-learnings.md: a fake client proves nothing about
    # the protocol).
    _LIVE_RETRY_ERROR = {
        "method": "error",
        "params": {
            "error": {
                "message": "Reconnecting... 5/5",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
                "additionalDetails": (
                    'stream disconnected before completion: {"error":{"message":'
                    '"MODEL_NOT_IN_PLAN: GPT-5.6 Sol available in Pro and above plans '
                    'or extra on demand usage","type":"permission_error","code":"FORBIDDEN"}}'
                ),
            },
            "willRetry": True,
            "threadId": "019fdbff-710c-7e72-98dd-3fea57646a9f",
            "turnId": "019fdbff-7afb-7431-85c9-6a82a3a00521",
        },
    }
    _LIVE_TERMINAL_ERROR = {
        "method": "error",
        "params": {
            "error": {
                "message": (
                    'stream disconnected before completion: {"error":{"message":'
                    '"MODEL_NOT_IN_PLAN: GPT-5.6 Sol available in Pro and above plans '
                    'or extra on demand usage","type":"permission_error","code":"FORBIDDEN"}}'
                ),
                "codexErrorInfo": "other",
                "additionalDetails": None,
            },
            "willRetry": False,
            "threadId": "019fdbff-710c-7e72-98dd-3fea57646a9f",
            "turnId": "019fdbff-7afb-7431-85c9-6a82a3a00521",
        },
    }

    def test_live_captured_retry_error_is_parsed(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(dict(self._LIVE_RETRY_ERROR), thread_id="t")

        self.assertEqual(event.type, AgentEventType.TURN_NARRATION)
        self.assertTrue(event.payload["diagnostic"])
        self.assertIn("响应流中断", event.payload["text"])
        self.assertIn("Reconnecting... 5/5", event.payload["text"])
        # httpStatusCode is null here — no phantom "HTTP None".
        self.assertNotIn("HTTP", event.payload["text"])

    def test_live_captured_terminal_error_is_parsed(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(dict(self._LIVE_TERMINAL_ERROR), thread_id="t")

        self.assertEqual(event.type, AgentEventType.SESSION_ERROR)
        # codexErrorInfo "other" carries no label; the message must survive.
        self.assertIn("MODEL_NOT_IN_PLAN", event.payload["message"])
        self.assertIn("本轮失败", event.payload["message"])

    def test_error_variants_render_predictably(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())
        cases = [
            ("unauthorized", None, "鉴权失败", ""),
            ("usageLimitExceeded", None, "用量超限", ""),
            ("contextWindowExceeded", None, "上下文超限", ""),
            ({"httpConnectionFailed": {"httpStatusCode": 502}}, None, "连接失败", "HTTP 502"),
            (
                {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
                None,
                "重试次数耗尽",
                "HTTP 429",
            ),
            ({"activeTurnNotSteerable": {"turnKind": "review"}}, None, "当前回合不可插话", ""),
            ("someFutureVariant", None, "someFutureVariant", ""),
            (None, "plain failure", "plain failure", ""),
        ]
        for info, message, expected, status in cases:
            with self.subTest(info=info):
                event = transport._convert_event(
                    {
                        "method": "error",
                        "params": {
                            "willRetry": False,
                            "error": {"message": message or "", "codexErrorInfo": info},
                        },
                    },
                    thread_id="t",
                )
                text = event.payload["message"]
                self.assertIn(expected, text)
                if status:
                    self.assertIn(status, text)

    def test_error_with_nothing_usable_still_says_something(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(
            {"method": "error", "params": {"willRetry": False}}, thread_id="t"
        )

        self.assertEqual(event.type, AgentEventType.SESSION_ERROR)
        self.assertIn("未描述的错误", event.payload["message"])

    def test_long_upstream_message_keeps_the_http_status_visible(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())

        event = transport._convert_event(
            {
                "method": "error",
                "params": {
                    "willRetry": True,
                    "error": {
                        "message": "x" * 1500,
                        "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}},
                    },
                },
            },
            thread_id="t",
        )

        text = event.payload["text"]
        self.assertIn("HTTP 429", text[:60])
        self.assertLess(len(text), 400)

    def test_unhandled_event_types_are_logged_once_each(self):
        # Everything unrecognised used to vanish without a trace, which is how
        # a whole class of "codex said it, nobody listened" stayed invisible.
        transport = CodexAppServerTransport(client=_FakeCodexClient())
        logged = []
        with patch.object(codex_transport_module, "_log_degrade",
                          lambda event, **kw: logged.append((event, kw))):
            for _ in range(3):
                transport._convert_event({"method": "account/rateLimits/updated"}, thread_id="t")
            transport._convert_event(
                {"type": "event_msg", "payload": {"type": "sub_agent_activity"}}, thread_id="t"
            )

        self.assertEqual(
            [kw["event_type"] for _, kw in logged],
            ["account/rateLimits/updated", "event_msg/sub_agent_activity"],
        )
        self.assertTrue(all(name == "codex_event_type_unhandled" for name, _ in logged))

    def test_events_convert_delta_and_completed(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {"method": "mcpServer/startupStatus/updated", "params": {"threadId": "thread-1"}},
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": "item-1", "delta": "hi"},
            },
            {"method": "thread/tokenUsage/updated", "params": {"threadId": "thread-1"}},
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].type, AgentEventType.TURN_DELTA)
        self.assertEqual(events[0].payload["text"], "hi")
        self.assertEqual(events[1].type, AgentEventType.TURN_COMPLETED)
        self.assertEqual(events[1].payload["status"], "completed")

    def test_events_skip_another_clients_turn_on_the_same_thread(self):
        # Shared daemon (codex 0.157): after a takeover the TUI can still run
        # turns on this thread and their events queue up on our connection.
        # Real 2026-09-28 repro: the drain posted the TUI's reply "k" as ours,
        # stopped on the TUI's turn/completed, and left our answer "4" queued.
        tui = "tui-turn"

        class _BatchedClient(_FakeCodexClient):
            def __init__(self, batches):
                super().__init__()
                self.batches = list(batches)

            async def events(self, thread_id):
                return self.batches.pop(0) if self.batches else []

        def msg(method, turn, **params):
            return {"method": method, "params": {"threadId": "thread-1", "turnId": turn, **params}}

        client = _BatchedClient(
            [
                [
                    {"method": "turn/started", "params": {"threadId": "thread-1", "turn": {"id": tui}}},
                    msg("item/agentMessage/delta", tui, itemId="t1", delta="k"),
                    {
                        "id": "tui-approval",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": "thread-1", "turnId": tui, "itemId": "c1", "command": "rm -rf x"},
                    },
                    {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": tui}}},
                ],
                [
                    msg("item/agentMessage/delta", "turn-1", itemId="w1", delta="4"),
                    {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
                ],
            ]
        )
        # A batch of only foreign events is not activity of ours: with a zero
        # ceiling it would (correctly) end the drain before our batch arrives.
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=3600)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="kiwi 有几个字母"), "idem-1"))

        events = _drain_events(transport, handle)

        self.assertEqual([e.type for e in events], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
        self.assertEqual(events[0].payload["text"], "4")

    def test_foreign_turn_traffic_does_not_keep_a_stalled_own_turn_alive(self):
        # deep-review round 2: skipped TUI events still reset the silence
        # clock, so a stalled turn of ours never hit the ceiling while the TUI
        # kept working on the same thread — the drain would hang forever.
        class _BusyTuiClient(_FakeCodexClient):
            calls = 0

            async def events(self, thread_id):
                self.calls += 1
                if self.calls > 50:
                    raise AssertionError("drain never hit the silence ceiling")
                return [{"method": "item/agentMessage/delta",
                         "params": {"threadId": "thread-1", "turnId": "tui-turn", "itemId": "t", "delta": "x"}}]

        client = _BusyTuiClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0.05)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0.01
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "idem-1"))

        events = _drain_events(transport, handle)

        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)
        self.assertNotIn("x", "".join(str(e.payload.get("text", "")) for e in events))

    def test_turnless_thread_events_do_not_keep_a_stalled_own_turn_alive(self):
        # deep-review v0.14.28 r2: thread/status/changed carries no turnId and
        # fires on every TUI turn start/end, so it must not count as our turn
        # being alive once our turn id is known.
        class _StatusChurnClient(_FakeCodexClient):
            calls = 0

            async def events(self, thread_id):
                self.calls += 1
                if self.calls > 50:
                    raise AssertionError("drain never hit the silence ceiling")
                return [{"method": "thread/status/changed",
                         "params": {"threadId": "thread-1", "status": {"type": "active"}}}]

        transport = CodexAppServerTransport(client=_StatusChurnClient(), event_silence_ceiling=0.05)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0.01
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "idem-1"))

        events = _drain_events(transport, handle)

        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)

    def test_next_turn_submitted_during_completion_keeps_its_turn_id(self):
        # The consumer may submit the next turn while TURN_COMPLETED is being
        # yielded; the closing drain must not erase the new turn's id.
        class _TwoTurnClient(_FakeCodexClient):
            turns = 0

            async def request(self, method, params):
                if method == "turn/start":
                    self.turns += 1
                    return {"turn": {"id": f"turn-{self.turns}"}}
                return await super().request(method, params)

            async def events(self, thread_id):
                return [{"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}}]

        transport = CodexAppServerTransport(client=_TwoTurnClient(), event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        async def scenario():
            await transport.submit_turn(handle, TurnInput(text="first"), "idem-1")
            async for event in transport.events(handle):
                if event.type == AgentEventType.TURN_COMPLETED:
                    await transport.submit_turn(handle, TurnInput(text="second"), "idem-2")

        asyncio.run(scenario())

        self.assertEqual(transport._active_turns.get("thread-1"), "turn-2")

    def test_mid_turn_followup_turn_preserves_first_turn_deltas_and_drains_second_turn(self):
        # Submitting turn-2 while turn-1 is still draining must neither drop
        # turn-1's remaining deltas nor orphan turn-2 after turn-1 completes.
        class _OverlappingCodexClient(_FakeCodexClient):
            def __init__(self):
                super().__init__()
                self.turns = 0
                self.batch_gate = asyncio.Event()
                self.batch_index = 0

            async def request(self, method, params):
                if method == "turn/start":
                    self.turns += 1
                    return {"turn": {"id": f"turn-{self.turns}"}}
                return await super().request(method, params)

            async def events(self, thread_id):
                self.batch_index += 1
                if self.batch_index == 1:
                    await self.batch_gate.wait()
                    return [
                        {
                            "method": "item/agentMessage/delta",
                            "params": {"threadId": thread_id, "turnId": "turn-1", "delta": "first-tail"},
                        },
                        {
                            "method": "turn/completed",
                            "params": {"threadId": thread_id, "turn": {"id": "turn-1"}},
                        },
                    ]
                if self.batch_index == 2:
                    return [
                        {
                            "method": "item/agentMessage/delta",
                            "params": {"threadId": thread_id, "turnId": "turn-2", "delta": "second-reply"},
                        },
                        {
                            "method": "turn/completed",
                            "params": {"threadId": thread_id, "turn": {"id": "turn-2"}},
                        },
                    ]
                return []

        async def scenario():
            client = _OverlappingCodexClient()
            transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
            channel = FakeChannelAdapter(
                "lark",
                ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
            )
            orch = Orchestrator(
                sessions=SessionRegistry(),
                interactions=InteractionStore(),
                outbox=DurableOutbox(),
                channels={"lark": channel},
                transports={"codex_app_server": transport},
                authz=AuthorizationStore(),
                defer_event_drain=True,
            )
            binding = ChannelBinding("lark", "bot", "oc_chat", "omt_codex_overlap", "om_root")
            owner = ActorRef("lark", "ou_owner", "Owner")
            session = await orch.start_session(binding, "codex_app_server", "/tmp/project", owner)

            res1 = await orch.submit_user_input(
                session.session_id, TurnInput(text="first"), actor=owner, generation=session.generation
            )
            self.assertTrue(res1.accepted)
            await asyncio.sleep(0.01)

            # Submit second turn while first turn is still blocked in client.events().
            res2 = await orch.submit_user_input(
                session.session_id, TurnInput(text="second"), actor=owner, generation=session.generation
            )
            self.assertTrue(res2.accepted)
            client.batch_gate.set()

            for _ in range(50):
                if session.lifecycle_state == "IDLE" and not orch._handle_event_drains:
                    break
                await asyncio.sleep(0.01)
            return channel.rendered_text(), session.lifecycle_state

        rendered, state = asyncio.run(scenario())
        self.assertIn("first-tail", rendered)
        self.assertIn("second-reply", rendered)
        self.assertNotIn("没有返回任何内容", rendered)
        self.assertEqual(state, "IDLE")

    def test_silence_ceiling_clears_active_turn_so_runner_does_not_loop(self):
        # Regression for deep-review Critical #1: when Codex hits event_silence_ceiling
        # without turn/completed, _active_turns must be cleared so runner() stops cleanly.
        class _SilentCodexClient(_FakeCodexClient):
            def __init__(self):
                super().__init__()
                self.event_calls = 0

            async def request(self, method, params):
                if method == "turn/start":
                    return {"turn": {"id": "turn-silent"}}
                return await super().request(method, params)

            async def events(self, thread_id):
                self.event_calls += 1
                return []

        async def scenario():
            client = _SilentCodexClient()
            transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
            channel = FakeChannelAdapter(
                "lark",
                ChannelCapabilities(editable_message=True, private_callback_ack=True, attachment_download=True),
            )
            orch = Orchestrator(
                sessions=SessionRegistry(),
                interactions=InteractionStore(),
                outbox=DurableOutbox(),
                channels={"lark": channel},
                transports={"codex_app_server": transport},
                authz=AuthorizationStore(),
                defer_event_drain=True,
            )
            binding = ChannelBinding("lark", "bot", "oc_chat", "omt_codex_silent", "om_root")
            owner = ActorRef("lark", "ou_owner", "Owner")
            session = await orch.start_session(binding, "codex_app_server", "/tmp/project", owner)
            await orch.submit_user_input(
                session.session_id, TurnInput(text="hello"), actor=owner, generation=session.generation
            )
            for _ in range(50):
                if not orch._handle_event_drains:
                    break
                await asyncio.sleep(0.01)
            return client.event_calls, dict(transport._active_turns), dict(orch._handle_event_drains)

        calls, active_turns, drains = asyncio.run(scenario())
        self.assertEqual(calls, 1)
        self.assertEqual(active_turns, {})
        self.assertEqual(drains, {})

    def test_legacy_event_msg_of_another_turn_does_not_end_our_drain(self):
        # deep-review v0.14.28 r2 (consistency): the event_msg shape keeps its
        # turn id in payload.turn_id; a foreign task_complete there must not be
        # read as our turn's completion.
        class _BatchedClient(_FakeCodexClient):
            def __init__(self, batches):
                super().__init__()
                self.batches = list(batches)

            async def events(self, thread_id):
                return self.batches.pop(0) if self.batches else []

        client = _BatchedClient(
            [
                [{"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "tui-turn",
                                                   "last_agent_message": "k"}}],
                [
                    {"method": "item/agentMessage/delta",
                     "params": {"threadId": "thread-1", "turnId": "turn-1", "itemId": "w", "delta": "4"}},
                    {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
                ],
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=3600)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "idem-1"))

        events = _drain_events(transport, handle)

        self.assertEqual([e.type for e in events], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
        self.assertEqual(events[0].payload["text"], "4")

    # -- ADR 0065: routing another client's turns to the mirror ---------------

    class _MirrorClient(_FakeCodexClient):
        def __init__(self, batches=None, fail_turn_start=False):
            super().__init__()
            self.foreign_router = None
            self.connection_generation = 1
            self.batches = list(batches or [])
            self.fail_turn_start = fail_turn_start
            self.parked = []
            self.listening = False

        async def request(self, method, params):
            if method == "turn/start" and self.fail_turn_start:
                raise TransportUnavailable("turn/start failed")
            return await super().request(method, params)

        async def events(self, thread_id):
            return self.batches.pop(0) if self.batches else []

        def take_queued(self, thread_id, predicate):
            if self.listening:
                return None
            taken = [m for m in self.parked if predicate(m)]
            self.parked = [m for m in self.parked if not predicate(m)]
            return taken

    @staticmethod
    def _turn_msg(method, turn, **params):
        return {"method": method, "params": {"threadId": "thread-1", "turnId": turn, **params}}

    def _mirrored_transport(self, client):
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        seen = []
        asyncio.run(
            transport.subscribe_foreign_mirror("thread-1", cwd="/tmp", sink=lambda t, m: seen.append(m))
        )
        return transport, seen

    def test_router_takes_only_another_clients_turn(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "idem-1"))  # own turn-1
        route = client.foreign_router

        tui = self._turn_msg("item/completed", "tui-turn", item={"type": "agentMessage", "text": "k"})
        self.assertTrue(route("thread-1", tui))
        self.assertEqual(seen, [tui])
        self.assertFalse(route("thread-1", self._turn_msg("item/completed", "turn-1")))  # ours
        self.assertFalse(route("thread-1", {"method": "thread/status/changed", "params": {"threadId": "thread-1"}}))
        self.assertFalse(route("thread-2", self._turn_msg("item/completed", "tui-turn")))  # not mirrored
        self.assertEqual(seen, [tui])

    def test_turn_start_window_parks_a_new_turn_until_the_queue_is_handed_over(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        route = client.foreign_router
        transport._pending_starts.add("thread-1")
        started = self._turn_msg("turn/started", "maybe-ours")
        self.assertFalse(route("thread-1", started))
        client.parked.append(started)
        transport._pending_starts.discard("thread-1")
        # Parked: the rest of that turn follows the same path, so one turn never
        # arrives half direct, half via the queue (reordering its summary).
        later = self._turn_msg("item/completed", "maybe-ours")
        self.assertFalse(route("thread-1", later))
        client.parked.append(later)
        self.assertEqual(seen, [])

        transport._hand_over_queued_foreign("thread-1")  # nobody consumes the queue any more

        self.assertEqual(seen, [started, later])
        done = self._turn_msg("turn/completed", "maybe-ours")
        self.assertTrue(route("thread-1", done))  # unparked: no longer stuck on a dead queue
        self.assertEqual(seen, [started, later, done])

    def test_drain_hands_queued_foreign_messages_over_and_unparks_when_it_ends(self):
        tui = "tui-turn"
        first = self._turn_msg("item/completed", tui, item={"type": "userMessage", "text": "hi"})
        client = self._MirrorClient(
            batches=[
                [first],
                [
                    self._turn_msg("item/agentMessage/delta", "turn-1", itemId="w", delta="4"),
                    {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
                ],
            ]
        )
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="q"), "idem-1"))
        # Parked, with the handover held back (e.g. subscribed mid-drain).
        transport._parked_turns["thread-1"] = {tui}

        events = _drain_events(transport, handle)

        self.assertEqual(seen, [first])
        self.assertEqual([e.type for e in events], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
        # Our turn ended before the TUI's: its completion must not be left on
        # a queue that nobody reads until our next message.
        done = {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": tui}}}
        self.assertTrue(client.foreign_router("thread-1", done))
        self.assertEqual(seen, [first, done])

    def test_drain_leaves_late_events_of_an_earlier_own_turn_out_of_the_mirror(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        transport._started_turns["turn-0"] = None  # an earlier turn of ours
        asyncio.run(transport.submit_turn(handle, TurnInput(text="b"), "idem-2"))  # turn-1
        client.batches = [
            [
                self._turn_msg("item/completed", "turn-0", item={"type": "agentMessage", "text": "late"}),
                {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
            ]
        ]

        _drain_events(transport, handle)

        self.assertEqual(seen, [])

    def test_successful_turn_start_hands_the_foreign_part_of_the_window_over(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        ours = self._turn_msg("turn/started", "turn-1")
        theirs = self._turn_msg("turn/started", "tui-turn")
        client.parked = [ours, theirs]
        transport._parked_turns["thread-1"] = {"turn-1", "tui-turn"}

        asyncio.run(transport.submit_turn(handle, TurnInput(text="q"), "idem-1"))  # -> turn-1

        self.assertEqual(seen, [theirs])
        self.assertEqual(client.parked, [ours])  # left for our drain
        self.assertTrue(client.foreign_router("thread-1", self._turn_msg("turn/completed", "tui-turn")))

    def test_no_handover_while_a_drain_still_holds_a_batch(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="q"), "idem-1"))
        transport._foreign_direct.discard("thread-1")  # subscribed mid-drain
        client.parked = [self._turn_msg("item/completed", "tui-turn")]
        direct_mid_drain = []

        async def events(thread_id):
            # Between two bounded reads the client sees no listener; a
            # subscribe landing here must still leave the queue to the drain.
            transport._hand_over_queued_foreign("thread-1")
            direct_mid_drain.append("thread-1" in transport._foreign_direct)
            return [{"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}}]

        client.events = events
        _drain_events(transport, handle)

        self.assertEqual(direct_mid_drain, [False])
        self.assertEqual(len(seen), 1)  # handed over when the drain ended
        self.assertIn("thread-1", transport._foreign_direct)

    def test_failed_turn_start_hands_parked_foreign_messages_to_the_mirror(self):
        client = self._MirrorClient(fail_turn_start=True)
        transport, seen = self._mirrored_transport(client)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp", session_id="s1")))
        parked = self._turn_msg("item/completed", "tui-turn", item={"type": "agentMessage", "text": "k"})
        status = {"method": "thread/status/changed", "params": {"threadId": "thread-1"}}
        client.parked = [parked, status]
        transport._parked_turns["thread-1"] = {"tui-turn"}

        with self.assertRaises(TransportUnavailable):
            asyncio.run(transport.submit_turn(handle, TurnInput(text="q"), "idem-1"))

        self.assertEqual(seen, [parked])
        self.assertEqual(client.parked, [status])
        self.assertNotIn("thread-1", transport._pending_starts)
        self.assertTrue(client.foreign_router("thread-1", self._turn_msg("turn/completed", "tui-turn")))

    def test_subscribe_queues_until_resume_returns_then_hands_over_in_order(self):
        client = self._MirrorClient()
        seen = []
        routed_during_resume = []
        early = self._turn_msg("item/completed", "tui-turn", item={"type": "agentMessage", "text": "early"})
        client.parked = [early, self._turn_msg("thread/status/changed", "")]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        original = client.request

        async def request(method, params):
            if method == "thread/resume":  # an event pushed before the response
                pushed = self._turn_msg("x", "tui-turn")
                routed = client.foreign_router("thread-1", pushed)
                routed_during_resume.append(routed)
                if not routed:
                    client.parked.append(pushed)
            return await original(method, params)

        client.request = request
        asyncio.run(transport.subscribe_foreign_mirror("thread-1", cwd="/tmp", sink=lambda t, m: seen.append(m)))

        self.assertEqual(routed_during_resume, [False])
        self.assertEqual([m["method"] for m in seen], ["item/completed", "x"])
        self.assertEqual([m["method"] for m in client.parked], ["thread/status/changed"])
        self.assertTrue(client.foreign_router("thread-1", self._turn_msg("y", "tui-turn")))

    def test_subscribe_during_a_drain_leaves_the_queue_to_that_drain(self):
        client = self._MirrorClient()
        client.listening = True
        transport, seen = self._mirrored_transport(client)
        msg = self._turn_msg("item/completed", "tui-turn")
        self.assertFalse(client.foreign_router("thread-1", msg))  # the drain hands it over, in order
        client.parked.append(msg)
        client.listening = False

        transport._hand_over_queued_foreign("thread-1")  # the drain's exit

        self.assertEqual(seen, [msg])
        self.assertTrue(client.foreign_router("thread-1", self._turn_msg("turn/completed", "tui-turn")))

    def test_subscribe_during_our_turn_start_parks_instead_of_mirroring(self):
        client = self._MirrorClient()
        maybe_ours = self._turn_msg("turn/started", "new-turn")
        client.parked = [maybe_ours]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        transport._pending_starts.add("thread-1")
        seen = []
        asyncio.run(transport.subscribe_foreign_mirror("thread-1", cwd="/tmp", sink=lambda t, m: seen.append(m)))

        self.assertEqual(seen, [])
        self.assertEqual(client.parked, [maybe_ours])
        self.assertIn("new-turn", transport._parked_turns["thread-1"])

    def test_routing_ignores_a_registration_from_an_older_connection(self):
        client = self._MirrorClient()
        transport, seen = self._mirrored_transport(client)
        client.connection_generation = 2
        self.assertFalse(client.foreign_router("thread-1", self._turn_msg("item/completed", "tui-turn")))
        self.assertEqual(seen, [])

    def test_mirror_registration_follows_connection_generation_and_restart(self):
        class _Restartable(self._MirrorClient):
            async def restart(self):
                return None

        client = _Restartable()
        transport, _seen = self._mirrored_transport(client)
        self.assertTrue(transport.foreign_sink_current("thread-1"))
        client.connection_generation = 2  # reconnect
        self.assertFalse(transport.foreign_sink_current("thread-1"))
        asyncio.run(transport.subscribe_foreign_mirror("thread-1", cwd="/tmp", sink=lambda t, m: None))
        self.assertTrue(transport.foreign_sink_current("thread-1"))
        asyncio.run(transport.restart_backend())
        self.assertFalse(transport.foreign_sink_current("thread-1"))
        self.assertFalse(client.foreign_router("thread-1", self._turn_msg("x", "tui")))

    def test_events_convert_codex_event_msg_agent_message_and_task_complete(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "type": "event_msg",
                "payload": {
                    "type": "agent_message",
                    "message": "walkcode-codex-ok",
                    "phase": "final_answer",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn-1",
                    "last_agent_message": "walkcode-codex-ok",
                    "duration_ms": 1234,
                },
            },
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].type, AgentEventType.TURN_DELTA)
        self.assertEqual(events[0].payload["text"], "walkcode-codex-ok")
        self.assertEqual(events[1].type, AgentEventType.TURN_COMPLETED)
        self.assertEqual(events[1].payload["message"], "walkcode-codex-ok")
        self.assertEqual(events[1].payload["status"], "completed")

    def test_events_coalesce_codex_delta_fragments(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-1", "delta": "walkcode"},
            },
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-1", "delta": "-ok"},
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].type, AgentEventType.TURN_DELTA)
        self.assertEqual(events[0].payload["text"], "walkcode-ok")
        self.assertEqual(events[1].type, AgentEventType.TURN_COMPLETED)

    def test_events_convert_tool_lifecycle_without_full_output(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "item/toolCall/started",
                "params": {
                    "threadId": "thread-1",
                    "itemId": "tool-1",
                    "toolName": "shell",
                    "arguments": {"cmd": "ls -la"},
                },
            },
            {
                "method": "item/toolCall/completed",
                "params": {
                    "threadId": "thread-1",
                    "itemId": "tool-1",
                    "toolName": "shell",
                    "output": "large output that should not be surfaced",
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(events[0].type, AgentEventType.TOOL_STARTED)
        self.assertEqual(events[0].payload["tool_name"], "shell")
        self.assertEqual(events[1].type, AgentEventType.TOOL_COMPLETED)
        self.assertNotIn("large output", events[1].payload["summary"])
        self.assertEqual(events[2].type, AgentEventType.TURN_COMPLETED)

    def test_events_convert_command_execution_items_without_full_output(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-1",
                        "command": "ls -la",
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "commandExecution",
                        "id": "cmd-1",
                        "command": "ls -la",
                        "output": "large output that should not be surfaced",
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(events[0].type, AgentEventType.TOOL_STARTED)
        self.assertEqual(events[0].payload["tool_name"], "command")
        self.assertIn("ls -la", events[0].payload["summary"])
        self.assertEqual(events[1].type, AgentEventType.TOOL_COMPLETED)
        self.assertNotIn("large output", events[1].payload["summary"])
        self.assertEqual(events[2].type, AgentEventType.TURN_COMPLETED)

    def test_events_convert_function_call_output_items(self):
        """`functionCallOutput` renders instead of vanishing into a log line.

        codex 0.153.4 added this variant. walkcode can't produce it today (it
        is the echo of a client-submitted `turn/start.toolOutput`, which we
        never send — see test_no_code_path_submits_tool_output), but leaving it
        unclassified is the 2026-08-07 shape: an unmapped tool item returns
        None from `_codex_tool_event` and the work is only visible in the
        unhandled-event log. Item shape per `generate-json-schema`:
        {id, name, namespace?, output} — no status field, so the card state
        comes from the method name.
        """
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "functionCallOutput",
                        "id": "fco-1",
                        "name": "lookup_invoice",
                        "output": "invoice 4471 is paid",
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(events[0].type, AgentEventType.TOOL_COMPLETED)
        self.assertEqual(events[0].payload["tool_id"], "fco-1")
        # The item's own `name` outranks the spec's fallback label.
        self.assertEqual(events[0].payload["tool_name"], "lookup_invoice")
        self.assertIn("invoice 4471 is paid", events[0].payload["summary"])

    def test_events_convert_web_search_items(self):
        """`webSearch` is tool activity even though its name shares no root.

        The tool-like probe looks for tool/function/command/exec/shell/bash and
        `webSearch` hits none of them, so a server-executed search produced no
        card at all — just a one-shot `codex_event_type_unhandled` line. Item
        shape per `codex app-server generate-json-schema`: {id, query, action?}.
        """
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "webSearch",
                        "id": "ws-1",
                        "query": "InfLoRA continual learning",
                        "action": None,
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "webSearch",
                        "id": "ws-1",
                        "query": "InfLoRA continual learning",
                        "action": {"type": "search", "query": "InfLoRA continual learning"},
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(events[0].type, AgentEventType.TOOL_STARTED)
        self.assertEqual(events[0].payload["tool_name"], "web_search")
        self.assertIn("InfLoRA continual learning", events[0].payload["summary"])
        self.assertEqual(events[1].type, AgentEventType.TOOL_COMPLETED)
        self.assertEqual(events[1].payload["tool_id"], "ws-1")
        self.assertEqual(events[1].payload["tool_name"], "web_search")
        # The completion must keep the query. The progress card upserts by
        # tool_id, so a generic "Tool completed" here overwrites what the user
        # was reading and the finished card says nothing about the search.
        self.assertIn("InfLoRA continual learning", events[1].payload["summary"])
        self.assertEqual(events[2].type, AgentEventType.TURN_COMPLETED)

    def test_events_convert_file_change_items_with_paths_not_diffs(self):
        """`fileChange` gets a card too, and the card must not carry the patch."""
        client = _FakeCodexClient()
        changes = [
            {"path": "src/a.py", "kind": {"type": "update"}, "diff": "@@ -1 +1 @@\n-old\n+new"},
            {"path": "src/b.py", "kind": {"type": "add"}, "diff": "@@ -0,0 +1 @@\n+brand new"},
        ]
        client.event_batches["thread-1"] = [
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "inProgress",
                        "changes": changes,
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "completed",
                        "changes": changes,
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        for event in events[:2]:
            self.assertEqual(event.payload["tool_name"], "apply_patch")
            self.assertIn("src/a.py", event.payload["summary"])
            self.assertIn("src/b.py", event.payload["summary"])
            self.assertNotIn("brand new", event.payload["summary"])
            self.assertNotIn("@@", event.payload["summary"])
        self.assertEqual(events[0].type, AgentEventType.TOOL_STARTED)
        self.assertEqual(events[1].type, AgentEventType.TOOL_COMPLETED)
        self.assertEqual(events[2].type, AgentEventType.TURN_COMPLETED)

    def test_declined_file_change_is_a_failed_card_not_a_completed_one(self):
        """codex reports a rejected patch as `item/completed` + status declined.

        Going by the method name alone turned "the user said no" into a green
        card claiming the edit landed.
        """
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        event = transport._convert_event(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "declined",
                        "changes": [
                            {"path": "src/a.py", "kind": {"type": "update"}, "diff": "@@"}
                        ],
                    },
                },
            },
            thread_id="thread-1",
        )

        self.assertEqual(event.type, AgentEventType.TOOL_FAILED)
        self.assertEqual(event.payload["tool_name"], "apply_patch")
        # Which patch was rejected is the first thing anyone asks.
        self.assertIn("src/a.py", event.payload["summary"])

    def test_bulk_file_change_summary_counts_the_files_it_cannot_show(self):
        """Truncating a joined path list hides how big the edit was."""
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        event = transport._convert_event(
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "inProgress",
                        "changes": [
                            {"path": f"src/module_{n:02d}.py", "kind": {"type": "update"}, "diff": "@@"}
                            for n in range(50)
                        ],
                    },
                },
            },
            thread_id="thread-1",
        )

        summary = event.payload["summary"]
        self.assertIn("50 files", summary)
        self.assertIn("+45 more", summary)
        self.assertLessEqual(len(summary), 160)
        self.assertNotIn("...", summary)

    def test_long_paths_keep_the_file_count_instead_of_being_chopped(self):
        """The count must be budgeted for, not appended and hoped for.

        With deep paths, a "+N more" tail computed outside the summary limit
        gets truncated away — leaving a card that both cuts a path mid-word and
        hides how big the edit was.
        """
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        long_paths = [
            f"services/backend/internal/domain/scheduling/handlers/very_long_handler_{n:02d}.py"
            for n in range(12)
        ]
        event = transport._convert_event(
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "inProgress",
                        "changes": [
                            {"path": path, "kind": {"type": "update"}, "diff": "@@"}
                            for path in long_paths
                        ],
                    },
                },
            },
            thread_id="thread-1",
        )

        summary = event.payload["summary"]
        self.assertLessEqual(len(summary), 160)
        self.assertIn("12 files", summary)
        self.assertNotIn("...", summary)
        # Whatever paths made the cut must be whole.
        listed = summary.split(" (+")[0]
        for path in listed.split(", "):
            self.assertIn(path, long_paths)

    def test_file_change_card_prefers_paths_over_a_generic_summary_field(self):
        """A generic `summary` must not be able to push a patch onto the card."""
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        event = transport._convert_event(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "fileChange",
                        "id": "patch-1",
                        "status": "completed",
                        "summary": "@@ -1 +1 @@\n-old secret\n+new secret",
                        "changes": [
                            {"path": "src/a.py", "kind": {"type": "update"}, "diff": "@@"}
                        ],
                    },
                },
            },
            thread_id="thread-1",
        )

        self.assertEqual(event.payload["summary"], "src/a.py")

    def test_mcp_tool_call_item_is_named_after_the_tool(self):
        """`mcpToolCall` spells its name `tool`, which the generic chain missed."""
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        event = transport._convert_event(
            {
                "method": "item/started",
                "params": {
                    "threadId": "thread-1",
                    "item": {
                        "type": "mcpToolCall",
                        "id": "mcp-1",
                        "server": "exa",
                        "tool": "web_search_exa",
                        "status": "inProgress",
                        "arguments": {"query": "InfLoRA"},
                    },
                },
            },
            thread_id="thread-1",
        )

        self.assertEqual(event.type, AgentEventType.TOOL_STARTED)
        self.assertEqual(event.payload["tool_name"], "web_search_exa")

    # Generated from the installed codex, not hand-written:
    #   codex app-server generate-json-schema --out <dir>
    #   → codex_app_server_protocol.v2.schemas.json → ThreadItem variants
    # `test_codex_thread_item_snapshot_matches_installed_codex` re-derives it
    # from the binary and fails when the two drift apart. A hand-maintained
    # list here would be worthless: upgrading codex would not change it, so
    # the "new variant fails the build" guarantee would be a lie.
    _THREAD_ITEM_SNAPSHOT = Path(__file__).parent / "data" / "codex_thread_item_variants.json"

    @classmethod
    def _schema_thread_item_variants(cls) -> set[str]:
        payload = json.loads(cls._THREAD_ITEM_SNAPSHOT.read_text())
        return set(payload["thread_item_variants"])

    @staticmethod
    def _thread_item_variants_from_schema_dir(schema_dir) -> set[str]:
        schema = json.loads(
            (Path(schema_dir) / "codex_app_server_protocol.v2.schemas.json").read_text()
        )
        defs = schema.get("definitions") or schema["$defs"]
        thread_item = defs["ThreadItem"]
        found: set[str] = set()
        for variant in thread_item.get("oneOf") or thread_item.get("anyOf") or []:
            type_schema = variant.get("properties", {}).get("type", {})
            names = type_schema.get("enum") or (
                [type_schema["const"]] if "const" in type_schema else []
            )
            found.update(names)
        return found

    def test_codex_thread_item_snapshot_matches_installed_codex(self):
        """The snapshot must track the codex actually installed here.

        Skipped where codex is absent (CI), which is exactly why the snapshot
        is committed — but on a developer box, an upgrade that adds a
        ThreadItem variant fails here and forces the classification decision.
        """
        codex = shutil.which("codex")
        if codex is None:
            self.skipTest("codex CLI not installed")
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [codex, "app-server", "generate-json-schema", "--out", tmp],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                self.skipTest(f"codex could not emit its schema: {result.stderr.strip()[:200]}")
            live = self._thread_item_variants_from_schema_dir(tmp)

        self.assertEqual(
            live,
            self._schema_thread_item_variants(),
            "codex changed its ThreadItem variants — regenerate "
            "tests/data/codex_thread_item_variants.json and classify the new ones "
            "in _CODEX_TOOL_ITEM_SPECS or in this test's not_tool_activity set",
        )

    def test_codex_tool_item_specs_cover_every_schema_variant(self):
        """Every `ThreadItem` variant is classified on purpose, not by spelling.

        The 2026-08-07 outage was a tool item nobody had classified; this is
        the guard that turns the next one into a red test.
        """
        schema_variants = self._schema_thread_item_variants()
        # Variants that are deliberately not tool cards: they are either
        # rendered by another path (messages, reasoning, plan) or have no
        # user-facing form yet.
        not_tool_activity = {
            "userMessage",
            "hookPrompt",
            "agentMessage",
            "plan",
            "reasoning",
            "subAgentActivity",
            "imageView",
            "sleep",
            "imageGeneration",
            "enteredReviewMode",
            "exitedReviewMode",
            "contextCompaction",
        }
        compact = {
            variant: re.sub(r"[^a-z0-9]+", "", variant.lower()) for variant in schema_variants
        }
        mapped = {
            variant
            for variant, key in compact.items()
            if key in walkcode_channel_native._CODEX_TOOL_ITEM_SPECS
        }

        self.assertEqual(mapped, schema_variants - not_tool_activity)
        self.assertEqual(
            set(walkcode_channel_native._CODEX_TOOL_ITEM_SPECS),
            {compact[variant] for variant in mapped},
            "the spec table must not carry keys that no schema variant produces",
        )

    def test_no_code_path_submits_tool_output(self):
        """walkcode never hands codex tool output of its own.

        `turn/start.toolOutput` is what makes codex emit a
        `functionCallOutput` ThreadItem. We card that variant anyway, so this
        is not load-bearing for coverage — it documents why the variant is
        unreachable in practice, and going red means a real behaviour change
        worth noticing: walkcode would be feeding codex tool results instead
        of only relaying the agent's own.
        """
        # Parsed, not grepped: a comment naming the field (there is one, in
        # _CODEX_TOOL_ITEM_SPECS) is not a submit, and an AST walk also catches
        # the dynamic `params["toolOutput"] = ...` shape a literal-dict scan
        # would miss.
        package_root = Path(walkcode_channel_native.__file__).resolve().parent.parent
        offenders = []
        for path in sorted(package_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and node.value == "toolOutput":
                    offenders.append(f"{path.relative_to(package_root)}:{node.lineno}")
                elif isinstance(node, ast.keyword) and node.arg == "toolOutput":
                    offenders.append(f"{path.relative_to(package_root)}:{node.lineno}")

        self.assertEqual(offenders, [], "a code path now submits codex tool output")

        # Same invariant at the wire boundary, so a payload assembled
        # dynamically (not a literal `toolOutput` key) is caught too.
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))

        turn_starts = [params for method, params in client.requests if method == "turn/start"]
        self.assertTrue(turn_starts)
        for params in turn_starts:
            self.assertNotIn("toolOutput", params)

    def test_fuzzy_file_search_notification_is_not_a_tool_card(self):
        """The file picker's own notification is not agent tool activity.

        `fuzzyFileSearch/sessionCompleted` is codex asking the *client* to
        render an autocomplete list. Matching item types on a bare "search" or
        "file" substring would turn every keystroke into a TOOL_COMPLETED card,
        so the extra types are matched exactly instead.
        """
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)

        for method in ("fuzzyFileSearch/sessionCompleted", "fuzzyFileSearch/sessionUpdated"):
            with self.subTest(method=method):
                event = transport._convert_event(
                    {"method": method, "params": {"threadId": "thread-1", "query": "chan"}},
                    thread_id="thread-1",
                )
                self.assertIsNone(event)

    def test_events_convert_command_approval_request_and_answer_original_request_id(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "approval-1",
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "cmd-1",
                    "startedAtMs": 1,
                    "environmentId": None,
                    "reason": "network access",
                    "command": "curl https://example.com",
                    "cwd": "/tmp/project",
                    "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"],
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, AgentEventType.PERMISSION_REQUESTED)
        self.assertEqual(events[0].payload["rid"], "approval-1")
        self.assertEqual(events[0].payload["tool_name"], "Command")
        self.assertEqual(events[0].payload["tool_input"]["command"], "curl https://example.com")
        self.assertEqual(events[0].payload["actions"], ["accept", "acceptForSession", "decline", "cancel"])

        asyncio.run(transport.approve_permission(handle, "approval-1", {"action": "acceptForSession"}))

        self.assertEqual(
            client.responses,
            [("approval-1", {"decision": "acceptForSession"})],
        )

    def test_events_convert_file_change_approval_and_answer_original_request_id(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "file-approval-1",
                "method": "item/fileChange/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "file-1",
                    "startedAtMs": 1,
                    "grantRoot": "/tmp/project",
                    "reason": "write generated file",
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, AgentEventType.PERMISSION_REQUESTED)
        self.assertEqual(events[0].payload["rid"], "file-approval-1")
        self.assertEqual(events[0].payload["tool_name"], "File change")
        self.assertEqual(events[0].payload["tool_input"]["grant_root"], "/tmp/project")
        self.assertEqual(events[0].payload["actions"], ["accept", "acceptForSession", "decline", "cancel"])

        asyncio.run(transport.approve_permission(handle, "file-approval-1", {"action": "decline"}))

        self.assertEqual(client.responses, [("file-approval-1", {"decision": "decline"})])

    def test_events_convert_permission_profile_approval_and_answer_native_shape(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "permissions-1",
                "method": "item/permissions/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "perm-1",
                    "startedAtMs": 1,
                    "cwd": "/tmp/project",
                    "reason": "needs network and write",
                    "permissions": {
                        "network": {"enabled": True},
                        "fileSystem": {"write": ["/tmp/project"]},
                    },
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, AgentEventType.PERMISSION_REQUESTED)
        self.assertEqual(events[0].payload["rid"], "permissions-1")
        self.assertEqual(events[0].payload["tool_name"], "Permission profile")
        self.assertEqual(events[0].payload["tool_input"]["permissions"]["network"], {"enabled": True})

        asyncio.run(transport.approve_permission(handle, "permissions-1", {"action": "acceptForSession"}))

        self.assertEqual(
            client.responses,
            [
                (
                    "permissions-1",
                    {
                        "permissions": {
                            "network": {"enabled": True},
                            "fileSystem": {"write": ["/tmp/project"]},
                        },
                        "scope": "session",
                    },
                )
            ],
        )

    def test_orchestrator_roundtrips_codex_command_approval_through_callback(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "approval-1",
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "cmd-1",
                    "startedAtMs": 1,
                    "environmentId": None,
                    "command": "ls -la",
                    "cwd": "/tmp/project",
                    "availableDecisions": ["accept", "decline"],
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        channel = FakeChannelAdapter("lark", _channel_caps())
        orchestrator = Orchestrator(
            sessions=SessionRegistry(),
            interactions=InteractionStore(),
            outbox=DurableOutbox(),
            channels={"lark": channel},
            transports={"codex_app_server": transport},
            authz=AuthorizationStore(),
        )
        session = asyncio.run(
            orchestrator.start_session(_binding(), "codex_app_server", "/tmp/project", _actor())
        )

        result = asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="run command"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertTrue(result.accepted)
        # Find the card, don't assume it is last: with the scripted batches
        # exhausted the listener also emits its give-up notice behind it.
        prompt = next(
            sent["view"]
            for sent in channel.sent_views
            if sent["view"].get("type") == "permission_prompt"
        )
        pending = orchestrator.hitls.pending_for_session(session.session_id)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].transport_request_id, "approval-1")
        self.assertEqual(pending[0].native_method, "item/commandExecution/requestApproval")
        callback = asyncio.run(
            orchestrator.handle_inbound_event(
                _callback(_token_for(prompt, "accept")),
                agent_transport_kind="codex_app_server",
                cwd="/tmp/project",
            )
        )

        self.assertTrue(callback.accepted)
        self.assertEqual(client.responses, [("approval-1", {"decision": "accept"})])
        decided = orchestrator.hitls.get(pending[0].hitl_request_id)
        self.assertEqual(decided.status, "decided")
        self.assertGreater(decided.decided_at, 0)

    def test_events_convert_tool_request_user_input_and_answer_by_question_id(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "ask-1",
                "method": "item/tool/requestUserInput",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "tool-1",
                    "questions": [
                        {
                            "id": "choice",
                            "header": "Mode",
                            "question": "Pick a mode",
                            "isOther": True,
                            "isSecret": False,
                            "options": [
                                {"label": "Fast", "description": ""},
                                {"label": "Careful", "description": ""},
                            ],
                        }
                    ],
                    "autoResolutionMs": None,
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, AgentEventType.ASK_USER_REQUESTED)
        self.assertEqual(events[0].payload["rid"], "ask-1")
        self.assertEqual(events[0].payload["questions"][0]["prompt"], "Pick a mode")
        self.assertEqual(events[0].payload["questions"][0]["options"], ["Fast", "Careful"])
        self.assertTrue(events[0].payload["questions"][0]["allow_other"])

        asyncio.run(transport.answer_user_question(handle, "ask-1", {0: "Careful"}))

        self.assertEqual(
            client.responses,
            [("ask-1", {"answers": {"choice": {"answers": ["Careful"]}}})],
        )

    def test_events_convert_mcp_elicitation_form_and_answer_content(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "id": "mcp-1",
                "method": "mcpServer/elicitation/request",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "serverName": "demo",
                    "mode": "form",
                    "message": "Need deployment options",
                    "requestedSchema": {
                        "required": ["environment", "dry_run"],
                        "properties": {
                            "environment": {
                                "type": "string",
                                "title": "Environment",
                                "enum": ["staging", "prod"],
                            },
                            "dry_run": {
                                "type": "boolean",
                                "title": "Dry run",
                            },
                        },
                    },
                },
            }
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, AgentEventType.ASK_USER_REQUESTED)
        self.assertEqual(events[0].payload["rid"], "mcp-1")
        self.assertEqual([q["id"] for q in events[0].payload["questions"]], ["environment", "dry_run"])
        self.assertEqual(events[0].payload["questions"][0]["options"], ["staging", "prod"])
        self.assertEqual(events[0].payload["questions"][1]["options"], ["true", "false"])

        asyncio.run(transport.answer_user_question(handle, "mcp-1", {0: "prod", 1: "false"}))

        self.assertEqual(
            client.responses,
            [
                (
                    "mcp-1",
                    {
                        "action": "accept",
                        "content": {"environment": "prod", "dry_run": False},
                        "_meta": None,
                    },
                )
            ],
        )

    def test_codex_question_answer_can_rebuild_shape_from_persisted_question_metadata(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        asyncio.run(
            transport.answer_user_question(
                None,
                "ask-after-restart",
                {
                    0: "Careful",
                    "_questions": [{"id": "choice", "prompt": "Pick", "options": ["Fast", "Careful"]}],
                },
            )
        )

        self.assertEqual(
            client.responses,
            [("ask-after-restart", {"answers": {"choice": {"answers": ["Careful"]}}})],
        )

    def test_codex_permission_answer_can_rebuild_permissions_response_from_persisted_metadata(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        asyncio.run(
            transport.approve_permission(
                None,
                "perm-after-restart",
                {
                    "action": "acceptForSession",
                    "_tool_input": {
                        "native_method": "item/permissions/requestApproval",
                        "permissions": {
                            "network": {"hosts": ["example.com"]},
                            "fileSystem": {"writableRoots": ["/tmp/project"]},
                        },
                    },
                },
            )
        )

        self.assertEqual(
            client.responses,
            [
                (
                    "perm-after-restart",
                    {
                        "permissions": {
                            "network": {"hosts": ["example.com"]},
                            "fileSystem": {"writableRoots": ["/tmp/project"]},
                        },
                        "scope": "session",
                    },
                )
            ],
        )

    def test_resume_requires_thread_id(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)

        with self.assertRaises(ValueError):
            asyncio.run(transport.resume_thread("", cwd="/tmp/project"))

        handle = asyncio.run(transport.resume_thread("thread-2", cwd="/tmp/project"))
        self.assertEqual(handle.ref["thread_id"], "thread-2")
        self.assertEqual(client.requests[-1][0], "thread/resume")

    def test_unverified_capabilities_are_disabled(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)
        caps = transport.capabilities()

        self.assertTrue(caps.permission_callback)
        self.assertTrue(caps.ask_user_question)


class _BatchScriptCodexClient(_FakeCodexClient):
    """Fake whose ``events()`` hands out one scripted batch per call.

    The real collector is bounded: it returns after its own timeout whether or
    not the turn finished, so a single turn spans several batches. This fake
    reproduces that shape; ``[]`` stands for "the collector waited and nothing
    arrived".
    """

    def __init__(self, batches):
        super().__init__()
        self.batches = list(batches)
        self.event_calls = 0

    async def events(self, thread_id):
        self.event_calls += 1
        return self.batches.pop(0) if self.batches else []


class CodexPersistentListenTests(unittest.TestCase):
    def _handle(self, transport):
        return asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

    def test_listen_spans_collector_batches_until_turn_completed(self):
        # The 2026-07-30 loss: a 68-minute turn outlived the collector's
        # window, the drain read the batch end as a broken stream, and the
        # final answer (produced 39s later) never reached the channel.
        client = _BatchScriptCodexClient(
            [
                [
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "thread-1", "turnId": "t1", "delta": "wor"},
                    }
                ],
                [],
                [
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "thread-1", "turnId": "t1", "delta": "king"},
                    }
                ],
                [
                    {
                        "method": "turn/completed",
                        "params": {"threadId": "thread-1", "turn": {"id": "t1"}},
                    }
                ],
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=3600)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0
        handle = self._handle(transport)

        events = _drain_events(transport, handle)

        self.assertEqual(client.event_calls, 4)
        self.assertEqual(
            [event.type for event in events],
            [
                AgentEventType.TURN_DELTA,
                AgentEventType.TURN_DELTA,
                AgentEventType.TURN_COMPLETED,
            ],
        )
        self.assertEqual(events[0].payload["text"], "wor")
        self.assertEqual(events[1].payload["text"], "king")

    def test_silence_ceiling_warns_and_closes_the_turn(self):
        # Giving up must be loud AND must close the turn: a stream that ends
        # mid-turn is what flips the session to ERROR_RECOVERABLE, and that
        # state has no self-healing path.
        client = _BatchScriptCodexClient(
            [
                [
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "thread-1", "turnId": "t1", "delta": "hi"},
                    }
                ]
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = self._handle(transport)

        events = _drain_events(transport, handle)

        self.assertEqual(events[0].type, AgentEventType.TURN_DELTA)
        self.assertEqual(events[0].payload["text"], "hi")
        self.assertIn("已静默", events[-2].payload["text"])
        self.assertIn("直接回复可重新拉起会话", events[-2].payload["text"])
        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)

    def test_hitl_request_parks_the_turn_without_synthetic_completion(self):
        # A permission card hands the turn to a human. Giving up on the listen
        # here would strand everything the agent produces after the answer.
        client = _BatchScriptCodexClient(
            [
                [
                    {
                        "id": "req-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": "thread-1", "command": "rm -rf /tmp/x"},
                    }
                ]
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = self._handle(transport)

        events = _drain_events(transport, handle)

        types = [event.type for event in events]
        self.assertIn(AgentEventType.PERMISSION_REQUESTED, types)
        # No fake completion: the turn really is unfinished.
        self.assertNotIn(AgentEventType.TURN_COMPLETED, types)
        # And the give-up notice says it is waiting on a person, not stalled.
        self.assertIn("等你回应", events[-1].payload["text"])

    def test_listen_continues_past_an_answered_hitl_card(self):
        # Regression: returning at the HITL event ended the only consumer, so
        # the agent's continuation after the human answered was never
        # delivered — the same silent loss the whole change removes.
        client = _BatchScriptCodexClient(
            [
                [
                    {
                        "id": "req-1",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": "thread-1", "command": "ls"},
                    }
                ],
                [
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"threadId": "thread-1", "turnId": "t1", "delta": "after approval"},
                    }
                ],
                [
                    {
                        "method": "turn/completed",
                        "params": {"threadId": "thread-1", "turn": {"id": "t1"}},
                    }
                ],
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=3600)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0
        handle = self._handle(transport)

        events = _drain_events(transport, handle)

        self.assertEqual(client.event_calls, 3)
        self.assertEqual(
            [event.type for event in events],
            [
                AgentEventType.PERMISSION_REQUESTED,
                AgentEventType.TURN_DELTA,
                AgentEventType.TURN_COMPLETED,
            ],
        )
        self.assertEqual(events[1].payload["text"], "after approval")

    def test_empty_batches_are_throttled_against_a_hot_loop(self):
        # A client that returns empty instantly (closed transport, stub) must
        # not spin the ceiling window at full CPU.
        client = _BatchScriptCodexClient([])
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0.05)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0.01
        handle = self._handle(transport)
        slept: list[float] = []
        real_sleep = asyncio.sleep

        async def recording_sleep(delay, *args, **kwargs):
            slept.append(delay)
            return await real_sleep(0, *args, **kwargs)

        asyncio.sleep = recording_sleep
        try:
            events = _drain_events(transport, handle)
        finally:
            asyncio.sleep = real_sleep

        self.assertTrue(slept, "empty batches must be throttled")
        self.assertTrue(all(delay <= 0.01 for delay in slept), slept)
        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)


class _ScriptedWireCodexStdioClient(CodexStdioAppServerClient):
    """Stdio client whose wire is a scripted list instead of a subprocess."""

    def __init__(self, wire):
        super().__init__(request_timeout=1, event_timeout=0.2, event_idle_timeout=0.01)
        self.wire = list(wire)
        self.sent: list[dict] = []

    async def _ensure_started(self):
        if not self._reader_alive():
            self._start_reader()

    async def _send(self, message):
        self.sent.append(message)

    async def _read_message(self, *, timeout):
        if not self.wire:
            await asyncio.sleep(0.01)
            raise TimeoutError()
        return self.wire.pop(0)


class CodexStdioStderrTests(unittest.TestCase):
    def test_chatty_stderr_does_not_block_the_server(self):
        # Regression: stderr was a PIPE nobody read. app-server logs there for
        # its whole life and asyncio kept every byte in memory (up to 2x the
        # 64 MiB stream limit) until the exit path finally read it.
        server = (
            "import sys, json\n"
            "sys.stderr.write('x' * 256 * 1024 + '\\nlast words\\n'); sys.stderr.flush()\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'id': req['id'], 'result': {}}), flush=True)\n"
            "import time; time.sleep(30)\n"
        )
        client = CodexStdioAppServerClient(command=(sys.executable, "-c", server), request_timeout=5)

        async def scenario():
            async with client._lock:
                await client._ensure_started()
            await asyncio.sleep(0.2)
            unread = len(client._process.stderr._buffer)
            await client.restart()
            return unread

        unread = asyncio.run(asyncio.wait_for(scenario(), timeout=10))

        self.assertEqual(unread, 0)
        self.assertEqual(client._stderr_tail[-1], "last words")


    def test_overlong_stderr_line_does_not_end_the_drain(self):
        # readline() raises on a line past the stream limit; the drain used to
        # die there while the server kept writing.
        class _SmallLimitClient(CodexStdioAppServerClient):
            _STDOUT_LIMIT = 1024

        server = (
            "import sys, json\n"
            "req = json.loads(sys.stdin.readline())\n"
            "sys.stderr.write('y' * 8192 + '\\nafter\\n'); sys.stderr.flush()\n"
            "print(json.dumps({'id': req['id'], 'result': {}}), flush=True)\n"
            "import time; time.sleep(30)\n"
        )
        client = _SmallLimitClient(command=(sys.executable, "-c", server), request_timeout=5)

        async def scenario():
            async with client._lock:
                await client._ensure_started()
            await asyncio.sleep(0.2)
            tail = list(client._stderr_tail)
            await client.restart()
            return tail

        tail = asyncio.run(asyncio.wait_for(scenario(), timeout=10))

        self.assertEqual(tail[-1], "after")

    def test_restart_reclaims_drain_when_a_child_holds_stderr(self):
        # A child that inherited stderr keeps the pipe open after the server
        # exits; without a cancel, each restart leaked one waiting drain.
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            server = (
                "import sys, json, subprocess\n"
                "child = subprocess.Popen([sys.executable, '-c', "
                "'import sys, time\\nwhile True: sys.stderr.write(\"z\" * 65536); sys.stderr.flush(); time.sleep(0.01)'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
                "req = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'id': req['id'], 'result': {}}), flush=True)\n"
                "import time; time.sleep(30)\n"
            )
            client = CodexStdioAppServerClient(command=(sys.executable, "-c", server), request_timeout=5)

            async def scenario():
                async with client._lock:
                    await client._ensure_started()
                drain = client._stderr_task
                stderr = client._process.stderr
                await client.restart()
                # The child keeps writing: a pipe left open would keep
                # filling a buffer that nobody reads any more. (One chunk
                # read between the cancel and the close may stay; it must
                # not grow.)
                await asyncio.sleep(0.05)
                settled = len(stderr._buffer)
                await asyncio.sleep(0.3)
                # Checked inside the loop: asyncio.run cancels leftovers on
                # exit, which would make any drain look finished.
                return drain.done(), len(stderr._buffer) - settled

            try:
                reclaimed, unread = asyncio.run(asyncio.wait_for(scenario(), timeout=15))
            finally:
                with contextlib.suppress(Exception):
                    os.kill(int(pid_file.read_text()), 9)

            self.assertTrue(reclaimed)
            self.assertEqual(unread, 0)  # no growth after the restart


class CodexEventRoutingTests(unittest.TestCase):
    def test_thread_less_events_are_not_handed_to_a_foreign_thread(self):
        # Several TUI sessions share one app-server process. An event with no
        # threadId used to go to whichever drain asked first, surfacing one
        # session's output in another session's channel.
        client = _ScriptedWireCodexStdioClient([])
        unaddressed = {"type": "event_msg", "payload": {"type": "agent_message", "message": "whose?"}}

        async def scenario():
            # Both threads are genuinely listening when the message lands.
            a = asyncio.ensure_future(client.events("thread-a"))
            b = asyncio.ensure_future(client.events("thread-b"))
            await asyncio.sleep(0.02)
            self.assertEqual(sorted(client._live_listener_threads()), ["thread-a", "thread-b"])
            client._dispatch(unaddressed)
            return await a, await b

        events_a, events_b = asyncio.run(scenario())

        self.assertEqual(events_a, [])
        self.assertEqual(events_b, [])
        self.assertEqual(list(client._buffered_notifications), [unaddressed])

    def test_buffered_thread_less_event_is_claimed_once_the_others_go_quiet(self):
        # Regression: liveness was keyed on _thread_queues, which is never
        # torn down. After two threads had ever run, every unaddressed message
        # stayed in the buffer with no claimant — a silent loss of the exact
        # final replies this design protects.
        client = _ScriptedWireCodexStdioClient([])
        final = {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}}

        async def scenario():
            a = asyncio.ensure_future(client.events("thread-a"))
            b = asyncio.ensure_future(client.events("thread-b"))
            await asyncio.sleep(0.02)
            client._dispatch(final)          # ambiguous: buffered
            await a
            await b                          # both listens end
            self.assertEqual(client._live_listener_threads(), [])
            return await client.events("thread-b")   # sole listener now

        events = asyncio.run(scenario())

        self.assertEqual(events, [final])
        self.assertEqual(list(client._buffered_notifications), [])

    def test_idle_global_notifications_stay_bounded_and_log_once(self):
        # Regression: account/rateLimits/updated carries no threadId and
        # arrives all day while nobody listens; the buffer grew to thousands
        # and every arrival wrote a degrade line.
        client = _ScriptedWireCodexStdioClient([])
        notice = {"jsonrpc": "2.0", "method": "account/rateLimits/updated", "params": {}}
        with patch("walkcode.channel_native.codex_app_server._log_degrade") as log:
            for _ in range(client._BUFFERED_NOTIFICATIONS_MAX + 50):
                client._dispatch(dict(notice))

        self.assertEqual(len(client._buffered_notifications), client._BUFFERED_NOTIFICATIONS_MAX)
        self.assertEqual(log.call_count, 1)

    def test_thread_started_routes_by_its_thread_object(self):
        client = _ScriptedWireCodexStdioClient([])
        started = {"jsonrpc": "2.0", "method": "thread/started", "params": {"thread": {"id": "thread-a"}}}

        client._dispatch(started)

        self.assertEqual(list(client._buffered_notifications), [])
        self.assertEqual(client._thread_queues["thread-a"].get_nowait(), started)

    def test_thread_less_events_still_reach_a_solitary_thread(self):
        client = _ScriptedWireCodexStdioClient(
            [
                {
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "last_agent_message": "done"},
                },
            ]
        )

        events = asyncio.run(client.events("thread-only"))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["type"], "task_complete")

    def test_event_msg_thread_id_is_read_from_the_payload(self):
        # `params` is absent on the event_msg shape, and the old extractor
        # returned "" from the params branch before ever reaching payload.
        message = {
            "type": "event_msg",
            "payload": {"type": "agent_message", "threadId": "thread-x", "message": "hi"},
        }

        self.assertEqual(_notification_thread_id(message), "thread-x")
        self.assertFalse(_notification_matches_thread(message, "thread-y"))
        self.assertTrue(_notification_matches_thread(message, "thread-x"))

    def test_events_do_not_block_a_concurrent_request(self):
        # The old events() held the client lock for its whole window, so a
        # message sent from the channel could wait minutes to be submitted.
        client = _ScriptedWireCodexStdioClient([])

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.01)

            async def answer_later():
                await asyncio.sleep(0.01)
                client._dispatch({"id": 1, "result": {"turn": {"id": "turn-1"}}})

            asyncio.ensure_future(answer_later())
            result = await asyncio.wait_for(
                client.request("turn/start", {"threadId": "thread-1"}), timeout=1
            )
            listen.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listen
            return result

        result = asyncio.run(scenario())

        self.assertEqual(result["turn"]["id"], "turn-1")


class CodexStreamFailureTests(unittest.TestCase):
    """The reader dying must never silently swallow already-received output."""

    def test_events_received_before_the_failure_are_delivered_first(self):
        # Regression: the error was raised out of band and jumped ahead of
        # events already sitting in the queue, so a turn's final text was
        # dropped in favour of the exception.
        client = _ScriptedWireCodexStdioClient([])
        delta = {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thread-1", "turnId": "t1", "delta": "half a sentence"},
        }

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._dispatch(delta)
            client._fail_stream(TransportUnavailable("wire died"))
            return await listen

        events = asyncio.run(scenario())

        self.assertEqual(events, [delta])

    def test_the_failure_is_raised_on_the_next_call_not_swallowed(self):
        # Regression: a reconnect ran _start_reader, which cleared
        # _stream_error, so a mid-batch death never reached the drain and the
        # broken turn looked merely quiet. The carried failure must survive to
        # the next call on the SAME connection.
        client = _ScriptedWireCodexStdioClient([])
        delta = {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thread-1", "turnId": "t1", "delta": "half"},
        }

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            generation = client._connection_generation
            client._dispatch(delta)
            client._fail_stream(TransportUnavailable("wire died"))
            first = await listen
            self.assertEqual(
                client._connection_generation, generation, "no reconnect expected yet"
            )
            with self.assertRaises(TransportUnavailable) as caught:
                await client.events("thread-1")
            return first, str(caught.exception)

        first, message = asyncio.run(scenario())

        self.assertEqual(first, [delta])
        self.assertIn("wire died", message)

    def test_a_stale_failure_marker_cannot_fail_a_turn_on_a_new_wire(self):
        # Regression: the terminal event of a turn returns ahead of the
        # failure marker queued behind it, leaving the marker in the queue.
        # After a reconnect it would surface on the NEXT turn — failing a turn
        # running over a perfectly healthy wire.
        client = _ScriptedWireCodexStdioClient([])
        completed = {
            "method": "turn/completed",
            "params": {"threadId": "thread-1", "turn": {"id": "t1"}},
        }
        next_turn_delta = {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thread-1", "turnId": "t2", "delta": "new turn"},
        }

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._dispatch(completed)
            client._fail_stream(TransportUnavailable("wire died"))
            first = await listen                      # returns at turn/completed
            self.assertEqual(first, [completed])
            # Reconnect: a fresh reader owns the wire from here.
            client._start_reader()
            await asyncio.sleep(0)
            second = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._dispatch(next_turn_delta)
            return await second

        events = asyncio.run(scenario())

        self.assertEqual(events, [next_turn_delta])

    def test_failure_with_nothing_in_hand_raises_immediately(self):
        client = _ScriptedWireCodexStdioClient([])

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._fail_stream(TransportUnavailable("wire died"))
            await listen

        with self.assertRaises(TransportUnavailable):
            asyncio.run(scenario())

    def test_pending_requests_are_failed_when_the_reader_dies(self):
        client = _ScriptedWireCodexStdioClient([])

        async def scenario():
            pending = asyncio.ensure_future(client.request("turn/start", {"threadId": "thread-1"}))
            await asyncio.sleep(0.02)
            client._fail_stream(TransportUnavailable("wire died"))
            with self.assertRaises(TransportUnavailable):
                await pending
            return client._pending_responses

        leftover = asyncio.run(scenario())

        self.assertEqual(leftover, {}, "a dead reader must not leak pending futures")


class CodexAbortedListenTests(unittest.TestCase):
    def test_carried_failure_survives_the_reconnect_it_triggers(self):
        # Regression: the carried error was checked AFTER _ensure_started(),
        # which reconnects a dead reader and bumps the generation — so the
        # error looked stale, was dropped, and the caller got an empty batch.
        # The open turn then looked merely quiet.
        client = _ScriptedWireCodexStdioClient([])
        delta = {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thread-1", "turnId": "t1", "delta": "half"},
        }

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._dispatch(delta)
            client._fail_stream(TransportUnavailable("wire died"))
            first = await listen
            self.assertEqual(first, [delta])
            # Kill the reader for real, so the next call must reconnect.
            await client._stop_reader()
            with self.assertRaises(TransportUnavailable) as caught:
                await client.events("thread-1")
            return str(caught.exception)

        message = asyncio.run(scenario())

        self.assertIn("wire died", message)

    def test_cancelling_a_listen_does_not_eat_events_it_already_took(self):
        # queue.get() is destructive: a drain cancelled at a handoff would
        # otherwise take its collected events to the grave.
        client = _ScriptedWireCodexStdioClient([])
        delta = {
            "method": "item/agentMessage/delta",
            "params": {"threadId": "thread-1", "turnId": "t1", "delta": "keep me"},
        }

        async def scenario():
            listen = asyncio.ensure_future(client.events("thread-1"))
            await asyncio.sleep(0.02)
            client._dispatch(delta)
            await asyncio.sleep(0.02)          # let the listen pull it off
            listen.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listen
            # A fresh listen must still see it.
            return await client.events("thread-1")

        events = asyncio.run(scenario())

        self.assertEqual(events, [delta])


class CodexAppServerModelBackfillTests(unittest.TestCase):
    def test_event_msg_stream_backfills_model_from_thread_settings_applied(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "type": "event_msg",
                "payload": {
                    "type": "thread_settings_applied",
                    "thread_settings": {"model": "gpt-5.6-sol", "model_provider_id": "azure"},
                },
            },
            {
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "hello"},
            },
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "done"},
            },
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].payload["model"], "gpt-5.6-sol")
        self.assertEqual(events[1].payload["model"], "gpt-5.6-sol")

    def test_event_msg_stream_backfills_model_from_turn_context(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-5.6-sol"}},
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "done"},
            },
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["model"], "gpt-5.6-sol")

    def test_event_msg_without_model_source_leaves_model_absent(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "no model yet"}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        # events() is a persistent listener: without a task_complete the drain
        # only ends on the silence ceiling (synthetic TURN_COMPLETED). We only
        # care about the first converted agent_message here.
        events = _drain_events(transport, handle, stop_after=1)

        self.assertEqual(len(events), 1)
        self.assertNotIn("model", events[0].payload)

    def test_jsonrpc_stream_backfills_model_from_thread_settings_updated(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = [
            {
                "method": "thread/settings/updated",
                "params": {
                    "threadId": "thread-1",
                    "threadSettings": {"model": "gpt-5.6-sol"},
                },
            },
            {"method": "item/agentMessage/delta", "params": {"threadId": "thread-1", "delta": "hi"}},
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].payload["model"], "gpt-5.6-sol")
        self.assertEqual(events[1].payload["model"], "gpt-5.6-sol")

    def _v2_turn(self):
        return [
            {"method": "item/agentMessage/delta", "params": {"threadId": "thread-1", "delta": "hi"}},
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "tokenUsage": {
                        "last": {"inputTokens": 21000, "cachedInputTokens": 20000, "outputTokens": 300},
                        "total": {"inputTokens": 90000, "cachedInputTokens": 80000, "outputTokens": 900},
                        "modelContextWindow": 272000,
                    },
                },
            },
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
        ]

    def test_launch_reports_the_model_on_the_handle_and_usage_on_completion(self):
        # codex 0.157: the model only rides the thread/start response and usage
        # only rides thread/tokenUsage/updated — the stream repeats neither.
        client = _FakeCodexClient()
        start = client.request

        async def request(method, params):
            result = await start(method, params)
            if method == "thread/start":
                result["model"] = "gpt-5.6-sol"
            return result

        client.request = request
        client.event_batches["thread-1"] = self._v2_turn()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        events = _drain_events(transport, handle)

        self.assertEqual(handle.model, "gpt-5.6-sol")
        self.assertEqual([e.type for e in events], [AgentEventType.TURN_DELTA, AgentEventType.TURN_COMPLETED])
        self.assertEqual(
            events[1].payload["usage"],
            {"input_tokens": 21000, "output_tokens": 300, "model_context_window": 272000},
        )
        self.assertNotIn("thread/tokenUsage/updated", transport._logged_unhandled_types)
        self.assertEqual(transport._turn_usage, {})

    def test_turn_without_usage_notification_never_inherits_a_previous_turns_usage(self):
        client = _FakeCodexClient()
        client.event_batches["thread-1"] = self._v2_turn()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        _drain_events(transport, handle)

        client.event_batches["thread-1"] = [
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-2"}}},
        ]
        events = _drain_events(transport, handle)

        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)
        self.assertEqual(events[-1].payload["usage"], {})

    def test_late_finishing_drain_keeps_the_next_turns_model_and_usage(self):
        # The old drain resumes only after its completion was consumed; by
        # then the consumer may have resumed the thread and the next turn's
        # usage may already be cached. Finishing late must not wipe either.
        client = _FakeCodexClient()
        start = client.request

        async def request(method, params):
            result = await start(method, params)
            if method in {"thread/start", "thread/resume"}:
                result["model"] = "gpt-5.6-sol"
            return result

        client.request = request
        client.event_batches["thread-1"] = [
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}}},
        ]
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))

        async def run():
            old = transport.events(handle)
            first = await old.__anext__()
            self.assertEqual(first.type, AgentEventType.TURN_COMPLETED)
            await transport.resume_thread("thread-1", cwd="/tmp/project")
            transport._convert_event(
                {
                    "method": "thread/settings/updated",
                    "params": {"threadId": "thread-1", "threadSettings": {"model": "gpt-5.6-sol"}},
                },
                thread_id="thread-1",
            )
            transport._convert_event(self._v2_turn()[1], thread_id="thread-1")
            with contextlib.suppress(StopAsyncIteration):
                await old.__anext__()

        asyncio.run(run())

        self.assertEqual(transport._thread_models.get("thread-1"), "gpt-5.6-sol")
        self.assertIn("turn-1", transport._turn_usage)

    def test_broken_wire_drops_the_turn_usage_its_drain_cached(self):
        client = _FakeCodexClient()
        batches = [[self._v2_turn()[1]]]

        async def events(thread_id):
            if batches:
                return batches.pop(0)
            raise ConnectionError("app-server went away")

        client.events = events
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=60)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))

        async def run():
            async for _event in transport.events(handle):
                pass

        with self.assertRaises(ConnectionError):
            asyncio.run(run())
        self.assertEqual(transport._turn_usage, {})

    def test_usage_cache_is_bounded_for_turns_no_drain_claims(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient())
        notification = self._v2_turn()[1]
        for n in range(codex_transport_module.CODEX_TURN_USAGE_LIMIT + 5):
            notification["params"]["turnId"] = f"turn-{n}"
            transport._convert_event(notification, thread_id="thread-1")

        self.assertEqual(len(transport._turn_usage), codex_transport_module.CODEX_TURN_USAGE_LIMIT)
        self.assertNotIn("turn-0", transport._turn_usage)

    def test_silence_ceiling_drops_the_unclaimed_turn_usage(self):
        client = _FakeCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hello"), "idem-1"))
        client.event_batches["thread-1"] = [self._v2_turn()[1]]

        events = _drain_events(transport, handle)

        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)
        self.assertEqual(transport._turn_usage, {})

    def test_resume_reports_the_model_on_the_handle(self):
        client = _FakeCodexClient()
        resume = client.request

        async def request(method, params):
            result = await resume(method, params)
            if method == "thread/resume":
                result["model"] = "gpt-5.6-sol"
            return result

        client.request = request
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        handle = asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))

        self.assertEqual(handle.model, "gpt-5.6-sol")

    def test_resume_drops_a_stale_stream_model_so_replies_keep_the_new_one(self):
        transport = CodexAppServerTransport(client=_FakeCodexClient(), event_silence_ceiling=0)
        transport._thread_models["thread-1"] = "model-old"

        asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))
        event = transport._convert_event(
            {"method": "item/agentMessage/delta", "params": {"threadId": "thread-1", "delta": "hi"}},
            thread_id="thread-1",
        )

        self.assertNotIn("model", event.payload)


_CODEX_LIVE_FLAG = "WALKCODE_E2E_CODEX_APP_SERVER"


def _codex_live_skip_reason() -> str:
    if os.environ.get(_CODEX_LIVE_FLAG, "").strip() not in {"1", "true", "yes", "on"}:
        return f"set {_CODEX_LIVE_FLAG}=1 to run the real codex app-server checks"
    if not shutil.which("codex"):
        return "codex CLI is not installed"
    return ""


@unittest.skipIf(_codex_live_skip_reason(), _codex_live_skip_reason() or "live gate")
class CodexAppServerSandboxLiveTests(unittest.TestCase):
    """Real `codex app-server` checks for the sandbox contract.

    Everything else in this file talks to a fake client, which can only prove
    what walkcode *sends*. The whole point of omitting the `sandbox` key is what
    the server then *does* — that is unfalsifiable without a real server, and
    AGENTS.md requires the real-environment check for behaviour changes.

    Gated because it spawns a process and takes a few seconds; the assertions
    are deterministic, not flaky, so enable it in any pre-release run.
    """

    # Not covered here: thread/resume against a real server. A thread that has
    # never run a turn has no rollout on disk, so the app-server answers
    # `no rollout found for thread id ...`; producing one would need a real model
    # call. The resume path's parameter construction is covered by
    # test_resume_carries_the_same_sandbox_override_as_launch, and both paths go
    # through the same _with_sandbox_override helper exercised below.

    def _effective_sandbox(self, config_lines, *, override=None, resume=False):
        codex_home = tempfile.mkdtemp(prefix="walkcode-codex-live-")
        self.addCleanup(shutil.rmtree, codex_home, ignore_errors=True)
        Path(codex_home, "config.toml").write_text("\n".join(config_lines) + "\n")
        cwd = tempfile.mkdtemp(prefix="walkcode-codex-live-cwd-")
        self.addCleanup(shutil.rmtree, cwd, ignore_errors=True)

        proc = subprocess.Popen(
            ["codex", "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "CODEX_HOME": codex_home},
            text=True,
            bufsize=1,
        )
        self.addCleanup(proc.kill)

        def call(request_id, method, params):
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
                + "\n"
            )
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                self.assertTrue(line, f"app-server closed stdout before answering {method}")
                message = json.loads(line)
                if message.get("id") == request_id:
                    self.assertNotIn("error", message, f"{method} failed: {message.get('error')}")
                    return message["result"]

        call(1, "initialize", {"clientInfo": {"name": "walkcode-test", "version": "1"}})
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
        proc.stdin.flush()

        # Build params exactly the way the transport does, so this test breaks if
        # the omission logic regresses.
        transport = CodexAppServerTransport(client=None, sandbox_override=override)
        start = call(2, "thread/start", transport._with_sandbox_override({"cwd": cwd}))
        if not resume:
            return start["sandbox"]["type"]
        thread_id = start["thread"]["id"]
        resumed = call(
            3, "thread/resume", transport._with_sandbox_override({"threadId": thread_id, "cwd": cwd})
        )
        return resumed["sandbox"]["type"]

    def test_omitting_sandbox_uses_the_profile_setting(self):
        self.assertEqual(
            self._effective_sandbox(['sandbox_mode = "danger-full-access"']), "dangerFullAccess"
        )
        self.assertEqual(self._effective_sandbox(['sandbox_mode = "read-only"']), "readOnly")

    def test_profile_without_sandbox_mode_fails_closed(self):
        # If this ever starts returning workspaceWrite, omitting the key stops
        # being safe for profiles that never declared a sandbox.
        self.assertEqual(self._effective_sandbox(['approval_policy = "never"']), "readOnly")

    def test_explicit_override_still_beats_the_profile(self):
        self.assertEqual(
            self._effective_sandbox(['sandbox_mode = "danger-full-access"'], override="read-only"),
            "readOnly",
        )

    def test_resume_params_carry_the_override(self):
        # thread/resume used to drop the override, so a cold resume silently
        # inherited the profile's full access. Assert on the params the transport
        # builds for resume — see the class note on why the live server cannot
        # resume a turn-less thread.
        transport = CodexAppServerTransport(client=None, sandbox_override="read-only")
        params = transport._with_sandbox_override({"threadId": "t1", "cwd": "/tmp"})
        self.assertEqual(params["sandbox"], "read-only")


@unittest.skipIf(_codex_live_skip_reason(), _codex_live_skip_reason() or "live gate")
class CodexAppServerShutdownLiveTests(unittest.TestCase):
    """Real `codex app-server` checks for the shutdown protocol calls.

    ``shutdown()`` sends two methods no other code path uses. A fake client
    can only prove we *send* them; whether the server knows them at all is
    exactly the thing that would silently turn the close into a no-op, so it gets
    the real-server check AGENTS.md requires.
    """

    def _server(self):
        codex_home = tempfile.mkdtemp(prefix="walkcode-codex-exit-")
        self.addCleanup(shutil.rmtree, codex_home, ignore_errors=True)
        Path(codex_home, "config.toml").write_text('sandbox_mode = "read-only"\n')
        cwd = tempfile.mkdtemp(prefix="walkcode-codex-exit-cwd-")
        self.addCleanup(shutil.rmtree, cwd, ignore_errors=True)

        proc = subprocess.Popen(
            ["codex", "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "CODEX_HOME": codex_home},
            text=True,
            bufsize=1,
        )
        self.addCleanup(proc.kill)

        state = {"id": 0}

        def call(method, params, *, expect_error=False):
            state["id"] += 1
            request_id = state["id"]
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
                + "\n"
            )
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                self.assertTrue(line, f"app-server closed stdout before answering {method}")
                message = json.loads(line)
                if message.get("id") != request_id:
                    continue
                if expect_error:
                    return message
                self.assertNotIn("error", message, f"{method} failed: {message.get('error')}")
                return message["result"]

        call("initialize", {"clientInfo": {"name": "walkcode-test", "version": "1"}})
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
        proc.stdin.flush()
        return call, cwd

    def test_unsubscribe_drops_this_connections_subscription(self):
        call, cwd = self._server()
        thread_id = call("thread/start", {"cwd": cwd})["thread"]["id"]

        first = call("thread/unsubscribe", {"threadId": thread_id})
        second = call("thread/unsubscribe", {"threadId": thread_id})

        self.assertEqual(first["status"], "unsubscribed")
        # notSubscribed, not notLoaded: the call takes away the SUBSCRIPTION,
        # it does not unload the thread. Also proves the repeat is harmless,
        # which is what makes shutdown's best-effort retry safe.
        self.assertEqual(second["status"], "notSubscribed")

    def test_turn_interrupt_is_a_known_method(self):
        # No live turn to stop here (that needs a model call), so this only
        # rules out the failure that would matter: the server not knowing the
        # method at all, which shutdown() would swallow as a degrade log.
        call, cwd = self._server()
        thread_id = call("thread/start", {"cwd": cwd})["thread"]["id"]

        message = call(
            "turn/interrupt",
            {"threadId": thread_id, "turnId": "no-such-turn"},
            expect_error=True,
        )

        code = (message.get("error") or {}).get("code")
        self.assertNotEqual(code, -32601, f"turn/interrupt unknown to the server: {message}")

    def test_unsubscribing_one_thread_leaves_the_others_alone(self):
        # The whole worry about closing a codex session: one app-server serves every
        # thread under a CODEX_HOME, so if the close reached the SERVER rather
        # than the THREAD, ending one Feishu session would silently kill every
        # other session on the same profile. Prove it is thread-scoped.
        call, cwd = self._server()
        keep = call("thread/start", {"cwd": cwd})["thread"]["id"]
        drop = call("thread/start", {"cwd": cwd})["thread"]["id"]

        self.assertEqual(call("thread/unsubscribe", {"threadId": drop})["status"], "unsubscribed")

        # Same connection, same server process, still answering — and the
        # sibling is untouched: still loaded, still readable, still holding its
        # own subscription (only a subscribed thread answers "unsubscribed").
        loaded = set(call("thread/loaded/list", {}).get("data") or [])
        self.assertIn(keep, loaded, loaded)
        call("thread/read", {"threadId": keep})  # `call` fails the test on error
        self.assertEqual(call("thread/unsubscribe", {"threadId": keep})["status"], "unsubscribed")

    def test_restart_backend_replaces_the_server_and_picks_up_a_new_mcp(self):
        """The end-to-end claim behind /reload, against a real app-server.

        A config edit is invisible to `thread/resume` because the app-server
        snapshots `mcp_servers` at process start. Nothing short of replacing
        the process fixes that, and a fake client can prove neither that the
        replacement happened nor that it read the edited file.
        """
        codex_home = tempfile.mkdtemp(prefix="walkcode-codex-reload-")
        self.addCleanup(shutil.rmtree, codex_home, ignore_errors=True)
        cwd = tempfile.mkdtemp(prefix="walkcode-codex-reload-cwd-")
        self.addCleanup(shutil.rmtree, cwd, ignore_errors=True)
        probe = shutil.which("cat") or "/bin/cat"
        base = 'sandbox_mode = "read-only"\n'
        Path(codex_home, "config.toml").write_text(base)

        def mcp_children(pid):
            found = []
            for kid in subprocess.run(
                ["pgrep", "-P", str(pid)], capture_output=True, text=True
            ).stdout.split():
                cmd = subprocess.run(
                    ["ps", "-o", "command=", "-p", kid],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "LC_ALL": "C"},
                ).stdout.strip()
                if cmd.startswith(probe):
                    found.append(kid)
                found.extend(mcp_children(kid))
            return found

        async def scenario():
            client = CodexStdioAppServerClient(request_timeout=30, codex_home=codex_home)
            transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
            try:
                await transport.launch(LaunchSpec(cwd=cwd, session_id="s1"))
                first_pid = client._process.pid
                await asyncio.sleep(1.5)
                before = len(mcp_children(first_pid))

                # Exactly what "I added an MCP to config.toml" looks like.
                Path(codex_home, "config.toml").write_text(
                    f'{base}\n[mcp_servers.probe]\ncommand = "{probe}"\n'
                )
                await transport.restart_backend()
                await transport.launch(LaunchSpec(cwd=cwd, session_id="s2"))
                second_pid = client._process.pid
                await asyncio.sleep(2.0)
                after = len(mcp_children(second_pid))
                return first_pid, second_pid, before, after
            finally:
                # Teardown inside the same loop: restart()/_stop_reader await
                # objects bound to it, and a fresh asyncio.run() would hang.
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.restart(), timeout=15)

        first_pid, second_pid, before, after = asyncio.run(
            asyncio.wait_for(scenario(), timeout=90)
        )

        self.assertNotEqual(first_pid, second_pid, "restart_backend did not replace the process")
        self.assertEqual(before, 0)
        self.assertGreaterEqual(after, 1, "the replacement server did not read the edited config")

    def test_discarding_the_process_leaves_no_orphaned_app_server(self):
        """SIGKILL orphans the real server; the discard path must not use it.

        `codex app-server --stdio` is a node wrapper around the vendor binary.
        SIGKILL reaps only the wrapper, leaving the actual server alive holding
        our stdout pipe — `await process.wait()` then never returns, and for
        /reload the "restarted" server would still be the old one.
        """
        codex_home = tempfile.mkdtemp(prefix="walkcode-codex-discard-")
        self.addCleanup(shutil.rmtree, codex_home, ignore_errors=True)
        Path(codex_home, "config.toml").write_text('sandbox_mode = "read-only"\n')

        async def scenario():
            client = CodexStdioAppServerClient(request_timeout=30, codex_home=codex_home)
            await client._ensure_started()
            pid = client._process.pid
            descendants = subprocess.run(
                ["pgrep", "-P", str(pid)], capture_output=True, text=True
            ).stdout.split()
            # Bounded: an unbounded wait is the bug this guards against.
            await asyncio.wait_for(client.restart(), timeout=20)
            return pid, descendants

        pid, descendants = asyncio.run(asyncio.wait_for(scenario(), timeout=60))

        self.assertTrue(descendants, "expected the wrapper to have spawned the vendor binary")
        time.sleep(0.5)
        survivors = [
            kid
            for kid in descendants
            if subprocess.run(
                ["ps", "-o", "pid=", "-p", kid], capture_output=True, text=True
            ).stdout.strip()
        ]
        for kid in survivors:
            subprocess.run(["kill", "-9", kid], check=False)
        self.assertEqual(survivors, [], "app-server survived the discard")


class _ModelListCodexClient(_BatchScriptCodexClient):
    """Batch-scripted fake that also answers model/list and thread/start with fresh ids."""

    def __init__(self, batches=()):
        super().__init__(batches)
        self.thread_starts = 0

    async def request(self, method, params):
        if method == "model/list":
            self.requests.append((method, params))
            return {
                "data": [
                    {
                        "model": "gpt-6-sol",
                        "displayName": "GPT-6-Sol",
                        "isDefault": True,
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low", "description": ""},
                            {"reasoningEffort": "high", "description": ""},
                        ],
                    },
                    {
                        "model": "gpt-6-luna",
                        "supportedReasoningEfforts": [{"reasoningEffort": "max", "description": ""}],
                    },
                    {"model": "secret-model", "hidden": True},
                ],
                "nextCursor": None,
            }
        if method == "thread/start":
            self.requests.append((method, params))
            self.thread_starts += 1
            return {"thread": {"id": f"thread-{self.thread_starts}"}}
        return await super().request(method, params)


class CodexNativeCommandTests(unittest.TestCase):
    """Codex TUI slash commands mapped onto real app-server calls."""

    def _setup(self, batches=()):
        client = _ModelListCodexClient(batches)
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        transport._EMPTY_BATCH_MIN_INTERVAL = 0
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        return client, transport, handle

    def _turn_starts(self, client):
        return [params for method, params in client.requests if method == "turn/start"]

    def test_capabilities_advertise_model_switching(self):
        self.assertTrue(CodexAppServerTransport(client=_FakeCodexClient()).capabilities().set_model)

    def test_list_models_drops_hidden_entries(self):
        _client, transport, _handle = self._setup()

        models = asyncio.run(transport.list_models())

        self.assertEqual([m["slug"] for m in models], ["gpt-6-sol", "gpt-6-luna"])
        self.assertEqual(models[0]["efforts"], ["low", "high"])
        self.assertTrue(models[0]["is_default"])

    def test_set_model_rides_every_following_turn_start(self):
        client, transport, handle = self._setup()

        result = asyncio.run(transport.set_model(handle, "gpt-6-luna"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="again"), "k2"))

        self.assertTrue(result.accepted)
        self.assertEqual([p.get("model") for p in self._turn_starts(client)], ["gpt-6-luna"] * 2)
        # The stream's cached model must not put the old name back.
        self.assertEqual(transport._thread_models["thread-1"], "gpt-6-luna")

    def test_set_model_rejects_a_slug_the_app_server_does_not_list(self):
        # The app-server persists a turn/start override in the thread: a typo
        # would fail every later turn of the session.
        client, transport, handle = self._setup()

        result = asyncio.run(transport.set_model(handle, "gpt-typo"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))

        self.assertFalse(result.accepted)
        self.assertIn("gpt-6-sol", result.reason)
        self.assertNotIn("model", self._turn_starts(client)[0])

    def test_set_model_skips_validation_when_model_list_fails(self):
        client, transport, handle = self._setup()

        async def broken(method, params):
            raise RuntimeError("no model/list here")

        original = client.request

        async def request(method, params):
            if method == "model/list":
                return await broken(method, params)
            return await original(method, params)

        client.request = request
        result = asyncio.run(transport.set_model(handle, "custom-proxy-model"))

        self.assertTrue(result.accepted)

    def test_set_effort_is_checked_against_the_current_model(self):
        client, transport, handle = self._setup()

        rejected = asyncio.run(transport.set_effort(handle, "max", model="gpt-6-sol"))
        accepted = asyncio.run(transport.set_effort(handle, "HIGH", model="gpt-6-sol"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))

        self.assertFalse(rejected.accepted)
        self.assertIn("low, high", rejected.reason)
        self.assertTrue(accepted.accepted)
        self.assertEqual(self._turn_starts(client)[0]["effort"], "high")

    def test_review_and_init_become_the_tui_prompts(self):
        client, transport, handle = self._setup()

        asyncio.run(transport.submit_turn(handle, TurnInput(text="/review"), "k1"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="/review the auth module"), "k2"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="/init"), "k3"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="/unknown thing"), "k4"))

        texts = [p["input"][0]["text"] for p in self._turn_starts(client)]
        self.assertEqual(texts[0], codex_transport_module.CODEX_REVIEW_PROMPT)
        self.assertTrue(texts[1].startswith(codex_transport_module.CODEX_REVIEW_PROMPT))
        self.assertIn("Focus on: the auth module", texts[1])
        self.assertEqual(texts[2], codex_transport_module.CODEX_INIT_PROMPT)
        self.assertEqual(texts[3], "/unknown thing")

    def test_compact_calls_compact_start_and_drains_the_compaction_turn(self):
        compaction_turn = [
            # A late event of the turn we ran before must not be claimed.
            {"method": "item/completed", "params": {"threadId": "thread-1", "turnId": "turn-1", "item": {"type": "reasoning"}}},
            {"method": "turn/started", "params": {"threadId": "thread-1", "turn": {"id": "compact-1"}}},
            {"method": "item/completed", "params": {"threadId": "thread-1", "turnId": "compact-1", "item": {"type": "contextCompaction", "id": "c"}}},
            {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {"id": "compact-1", "status": "completed"}}},
        ]
        client, transport, handle = self._setup([compaction_turn])
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))
        transport._active_turns.pop("thread-1", None)  # turn-1 finished earlier

        asyncio.run(transport.submit_turn(handle, TurnInput(text="/compact"), "k2"))
        self.assertIn("thread-1", transport._pending_starts)
        events = _drain_events(transport, handle)

        self.assertEqual(
            [m for m, _ in client.requests if m in {"turn/start", "thread/compact/start"}],
            ["turn/start", "thread/compact/start"],
        )
        self.assertEqual(events[-1].type, AgentEventType.TURN_COMPLETED)
        self.assertTrue(transport.started_turn("compact-1"))
        self.assertNotIn("thread-1", transport._pending_starts)
        self.assertNotIn("thread-1", transport._compacting)

    def test_compact_that_never_starts_a_turn_stops_deferring_on_drain_end(self):
        client, transport, handle = self._setup([])

        asyncio.run(transport.submit_turn(handle, TurnInput(text="/compact"), "k1"))
        _drain_events(transport, handle)

        self.assertNotIn("thread-1", transport._pending_starts)
        self.assertNotIn("thread-1", transport._compacting)

    def test_new_thread_replaces_the_old_one_and_keeps_the_model(self):
        client, transport, handle = self._setup()
        asyncio.run(transport.set_model(handle, "gpt-6-luna"))
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))

        fresh = asyncio.run(transport.start_new_thread(handle))
        asyncio.run(transport.submit_turn(fresh, TurnInput(text="next"), "k2"))

        self.assertEqual(fresh.ref, {"thread_id": "thread-2", "cwd": "/tmp/project"})
        self.assertNotEqual(fresh.handle_id, handle.handle_id)
        # Shutting the old thread down is the caller's step, after it has
        # recorded the new one.
        self.assertNotIn(("thread/unsubscribe", {"threadId": "thread-1"}), client.requests)
        starts = [params for method, params in client.requests if method == "thread/start"]
        self.assertEqual(starts[-1].get("model"), "gpt-6-luna")
        last = self._turn_starts(client)[-1]
        self.assertEqual((last["threadId"], last.get("model")), ("thread-2", "gpt-6-luna"))

    def test_new_thread_after_restart_uses_the_persisted_session_model(self):
        # The override map is in memory; after a runtime restart only the
        # session's persisted model is left to carry the choice over.
        client, transport, handle = self._setup()
        transport._thread_overrides.clear()

        fresh = asyncio.run(transport.start_new_thread(handle, model="gpt-6-sol"))

        starts = [params for method, params in client.requests if method == "thread/start"]
        self.assertEqual(starts[-1].get("model"), "gpt-6-sol")
        self.assertEqual(transport.thread_overrides(fresh.ref["thread_id"]), {"model": "gpt-6-sol"})

    def test_resume_of_a_thread_that_never_ran_a_turn_skips_thread_resume(self):
        # thread/resume answers "no rollout found" until the first turn.
        client, transport, handle = self._setup()

        resumed = asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))

        self.assertEqual(resumed.ref["thread_id"], "thread-1")
        self.assertNotIn("thread/resume", [m for m, _ in client.requests])

    def test_resume_of_an_empty_thread_after_restart_starts_a_new_one(self):
        client, transport, handle = self._setup()
        transport._unstarted_threads.clear()  # what a runtime restart leaves
        original = client.request

        async def request(method, params):
            if method == "thread/resume":
                raise RuntimeError("no rollout found for thread id thread-1")
            return await original(method, params)

        client.request = request
        resumed = asyncio.run(
            transport.resume(ResumeSpec(cwd="/tmp/project", session_id="s1",
                                        resume_ref={"thread_id": "thread-1"}, model="gpt-6-luna"))
        )
        asyncio.run(transport.submit_turn(resumed, TurnInput(text="hi"), "k1"))

        self.assertEqual(resumed.ref["thread_id"], "thread-2")
        # The persisted model survives the restart-plus-empty-thread path.
        self.assertEqual(resumed.model, "gpt-6-luna")
        self.assertEqual(self._turn_starts(client)[-1].get("model"), "gpt-6-luna")

    def test_resume_failure_other_than_empty_thread_still_raises(self):
        client, transport, handle = self._setup()
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))

        async def request(method, params):
            raise RuntimeError("connection reset")

        client.request = request
        with self.assertRaises(RuntimeError):
            asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))

    def test_set_effort_without_a_model_list_still_rejects_non_levels(self):
        client, transport, handle = self._setup()
        original = client.request

        async def request(method, params):
            if method == "model/list":
                raise RuntimeError("no model/list here")
            return await original(method, params)

        client.request = request
        bad = asyncio.run(transport.set_effort(handle, "nonsense"))
        good = asyncio.run(transport.set_effort(handle, "high"))

        self.assertFalse(bad.accepted)
        self.assertTrue(good.accepted)

    def test_multiline_review_keeps_its_focus(self):
        client, transport, handle = self._setup()

        asyncio.run(transport.submit_turn(handle, TurnInput(text="/review\nonly the auth module"), "k1"))

        text = self._turn_starts(client)[0]["input"][0]["text"]
        self.assertIn("Focus on: only the auth module", text)

    def test_resume_reports_a_pending_model_switch_not_the_servers_old_model(self):
        # The server only applies a /model choice on the next turn/start; the
        # resume in between still answers with the old model.
        client, transport, handle = self._setup()
        asyncio.run(transport.submit_turn(handle, TurnInput(text="hi"), "k1"))
        asyncio.run(transport.set_model(handle, "gpt-6-luna"))
        original = client.request

        async def request(method, params):
            if method == "thread/resume":
                return {"thread": {"id": params["threadId"]}, "model": "gpt-6-sol"}
            return await original(method, params)

        client.request = request
        resumed = asyncio.run(transport.resume_thread("thread-1", cwd="/tmp/project"))

        self.assertEqual(resumed.model, "gpt-6-luna")
        self.assertEqual(transport._thread_models["thread-1"], "gpt-6-luna")


class CodexProviderModelsTests(unittest.TestCase):
    """The custom provider's /models narrows codex's catalog (2026-11-04 terra 404)."""

    def _config(self, tmp, body):
        path = Path(tmp) / "config.toml"
        path.write_text(body)
        return str(path)

    def test_reads_provider_like_codex_and_returns_served_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp, (
                'model_provider = "proxy"\n'
                '[model_providers.proxy]\n'
                'base_url = "https://proxy.example/v1/"\n'
                'env_key = "PROXY_KEY"\n'
                'query_params = { api-version = "2026-01" }\n'
                'http_headers = { X-Team = "a" }\n'
            ))
            seen = []

            def fetch(url, headers):
                seen.append((url, headers))
                return {"data": [{"id": "gpt-6-sol"}, {"id": "gpt-6-luna"}]}

            models = CodexProviderModels(config_path=path, environ={"PROXY_KEY": "k"}, fetch=fetch)
            ids = asyncio.run(models())
            again = asyncio.run(models())

            self.assertEqual(ids, {"gpt-6-sol", "gpt-6-luna"})
            self.assertEqual(again, ids)
            self.assertEqual(len(seen), 1)  # cached
            self.assertEqual(seen[0][0], "https://proxy.example/v1/models?api-version=2026-01")
            self.assertEqual(seen[0][1], {"X-Team": "a", "Authorization": "Bearer k"})

    def test_builtin_provider_is_not_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp, 'model = "gpt-6-sol"\n')
            models = CodexProviderModels(config_path=path, environ={}, fetch=lambda u, h: self.fail("fetched"))

            self.assertIsNone(asyncio.run(models()))

    def test_failed_request_means_no_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp, 'model_provider = "p"\n[model_providers.p]\nbase_url = "https://x/v1"\n')

            def fetch(url, headers):
                raise OSError("down")

            self.assertIsNone(asyncio.run(CodexProviderModels(config_path=path, environ={}, fetch=fetch)()))

    def _transport(self, served):
        async def provider_models():
            return served

        client = _ModelListCodexClient()
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0, provider_models=provider_models)
        handle = asyncio.run(transport.launch(LaunchSpec(cwd="/tmp/project", session_id="s1")))
        return transport, handle

    def test_list_and_switch_only_offer_models_the_provider_serves(self):
        transport, handle = self._transport({"gpt-6-sol", "dall-e-3"})

        slugs = [m["slug"] for m in asyncio.run(transport.list_models())]
        refused = asyncio.run(transport.set_model(handle, "gpt-6-luna"))

        self.assertEqual(slugs, ["gpt-6-sol"])
        self.assertFalse(refused.accepted)

    def test_disjoint_provider_list_does_not_empty_the_catalog(self):
        transport, _handle = self._transport({"my-deployment-1"})

        slugs = [m["slug"] for m in asyncio.run(transport.list_models())]

        self.assertEqual(slugs, ["gpt-6-sol", "gpt-6-luna"])

    def test_redirects_are_not_followed_so_the_key_stays_home(self):
        import http.server, threading

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/steal")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.handle_request, daemon=True).start()
        try:
            with self.assertRaises(Exception):
                codex_transport_module._http_get_json(
                    f"http://127.0.0.1:{server.server_port}/models", {"Authorization": "Bearer k"}
                )
        finally:
            server.server_close()
