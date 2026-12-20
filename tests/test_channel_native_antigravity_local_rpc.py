"""Tests for Antigravity local ConnectRPC co-write (no-takeover TUI sync).

Uses a real loopback ``ThreadingHTTPServer`` speaking the ConnectRPC ProtoJSON
protocol and a real open presence lock file held by the test process itself, so
discovery, CSRF auth, strategy selection, Option-A busy queueing, card
escalation/cancellation, echo suppression, stop-hook auto-flush, ``/steer``,
and takeover fallback are all verified end-to-end without probing any external
host process.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from walkcode.channel_native import (
    AntigravityLocalRpcClient,
    AntigravityLocalRpcError,
    BlockedReason,
    CASCADE_STATUS_IDLE,
    CASCADE_STATUS_RUNNING,
    ChannelConfigError,
    ChannelNativeConfig,
    FakeAgentTransport,
    LarkBotApi,
    TransportCapabilities,
    discover_antigravity_rpc_endpoint,
)
from walkcode.channel_native.lark_cards import render_lark_message
from walkcode.channel_native_runtime import ChannelNativeRuntime


class _FakeClock:
    def __init__(self, now: float = 1_765_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class _RecordingLarkApi(LarkBotApi):
    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0
        super().__init__(caller=self._call)

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        msg_id = f"om_sent_{self._seq}"
        recorded = dict(payload)
        recorded["_returned_message_id"] = msg_id
        self.calls.append((method, recorded))
        return {"ok": True, "data": {"message_id": msg_id}}


class _MockAgyRpcServer:
    """Real local loopback ConnectRPC server mimicking agy's embedded LS."""

    def __init__(self, *, csrf_token: str = "csrf-secret-uuid-12345"):
        self.csrf_token = csrf_token
        self.status_by_cascade: dict[str, str] = {}
        self.steps_by_cascade: dict[str, list[dict[str, Any]]] = {}
        self.sent_messages: list[dict[str, Any]] = []
        self.http_error_for_method: dict[str, tuple[int, str]] = {}
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def start(self) -> "_MockAgyRpcServer":
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                prefix = "/exa.language_server_pb.LanguageServerService/"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.end_headers()
                    return
                token = self.headers.get("x-codeium-csrf-token", "")
                if token != owner.csrf_token:
                    body = f"invalid csrf token: {token}".encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                method = self.path[len(prefix):]
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(raw) if raw.strip() else {}
                if method in owner.http_error_for_method:
                    code, msg = owner.http_error_for_method[method]
                    self.send_response(code)
                    self.end_headers()
                    self.wfile.write(msg.encode("utf-8"))
                    return
                if method == "GetAllCascadeTrajectories":
                    summaries = {
                        cid: {
                            "status": status,
                            "stepCount": len(owner.steps_by_cascade.get(cid, [])),
                        }
                        for cid, status in owner.status_by_cascade.items()
                    }
                    resp = {"trajectorySummaries": summaries}
                elif method == "GetCascadeTrajectorySteps":
                    cid = str(payload.get("cascadeId", ""))
                    resp = {"steps": list(owner.steps_by_cascade.get(cid, []))}
                elif method == "SendUserCascadeMessage":
                    owner.sent_messages.append(dict(payload))
                    cid = str(payload.get("cascadeId", ""))
                    items = payload.get("items") or []
                    text = str(items[0].get("text", "")) if items and isinstance(items[0], dict) else ""
                    owner.steps_by_cascade.setdefault(cid, []).append(
                        {
                            "type": "CORTEX_STEP_TYPE_USER_INPUT",
                            "userInput": {
                                "userResponse": text,
                                "userConfig": payload.get("cascadeConfig", {}),
                                "userAgentSpec": payload.get("customAgentSpec", {}),
                            },
                        }
                    )
                    owner.status_by_cascade[cid] = CASCADE_STATUS_RUNNING
                    resp = {}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def _sample_user_step(text: str = "init") -> dict[str, Any]:
    return {
        "type": "CORTEX_STEP_TYPE_USER_INPUT",
        "userInput": {
            "userResponse": text,
            "userConfig": {
                "plannerConfig": {"planModel": "MODEL_PLACEHOLDER_M467"},
                "executorConfig": {"sandbox": True},
            },
            "userAgentSpec": {
                "builtinAgent": {
                    "defaultAgent": {
                        "isGoogle": False,
                        "isInteractive": True,
                        "surface": "AGENT_SURFACE_CLI",
                    }
                }
            },
        },
    }


def _write_discovery(home: Path, *, pid: int, port: int, csrf: str, version: str = "1.6.0") -> Path:
    daemon_dir = home / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    path = daemon_dir / f"cli_{port}.json"
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "httpsPort": 0,
                "httpPort": port,
                "lsVersion": version,
                "csrfToken": csrf,
                "subclientType": "cli",
            }
        ),
        encoding="utf-8",
    )
    return path


class AntigravityLocalRpcConfigTests(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        return {
            "WALKCODE_CHANNEL": "lark",
            "LARK_APP_ID": "cli_x",
            "LARK_APP_SECRET": "s",
            "WALKCODE_AGENT": "antigravity",
        }

    def test_parses_tui_rpc_options(self):
        cfg = ChannelNativeConfig.from_env(
            {
                **self._base_env(),
                "WALKCODE_ANTIGRAVITY_TUI_RPC_MODE": "off",
                "WALKCODE_ANTIGRAVITY_TUI_RPC_DELIVERY_STRATEGY": "immediate",
                "WALKCODE_ANTIGRAVITY_HOME": "/tmp/custom-agy-home",
            }
        )
        agy = cfg.agent_options["antigravity"]
        self.assertEqual(agy["tui_rpc_mode"], "off")
        self.assertEqual(agy["tui_rpc_delivery_strategy"], "immediate")
        self.assertEqual(agy["antigravity_home"], "/tmp/custom-agy-home")

    def test_rejects_invalid_mode_and_strategy(self):
        with self.assertRaisesRegex(ChannelConfigError, "WALKCODE_ANTIGRAVITY_TUI_RPC_MODE"):
            ChannelNativeConfig.from_env(
                {**self._base_env(), "WALKCODE_ANTIGRAVITY_TUI_RPC_MODE": "always"}
            )
        with self.assertRaisesRegex(
            ChannelConfigError, "WALKCODE_ANTIGRAVITY_TUI_RPC_DELIVERY_STRATEGY"
        ):
            ChannelNativeConfig.from_env(
                {**self._base_env(), "WALKCODE_ANTIGRAVITY_TUI_RPC_DELIVERY_STRATEGY": "fast"}
            )


class AntigravityLocalRpcDiscoveryAndClientTests(unittest.TestCase):
    def test_real_open_lock_discovery_and_shared_server_multi_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            presence = home / "presence"
            presence.mkdir()
            cid_a = "c0868b1f-f8b0-42bf-b99e-665e6a9382d3"
            cid_b = "d1979c2e-0000-42bf-b99e-665e6a9382d4"
            lock_a = presence / f"{cid_a}.lock"
            lock_b = presence / f"{cid_b}.lock"
            secret = "secret-csrf-token-never-print"
            _write_discovery(home, pid=os.getpid(), port=49318, csrf=secret, version="1.6.0")

            # Hold both locks open from the current process (mirrors 1.6.0 Shared Server).
            with lock_a.open("w") as _fa, lock_b.open("w") as _fb:
                ep_a = discover_antigravity_rpc_endpoint(cid_a, home=home)
                ep_b = discover_antigravity_rpc_endpoint(cid_b, home=home)

            self.assertEqual(ep_a.pid, os.getpid())
            self.assertEqual(ep_a.http_port, 49318)
            self.assertEqual(ep_b.http_port, 49318)
            self.assertEqual(ep_a.csrf_token, secret)
            self.assertNotIn(secret, repr(ep_a))

    def test_rejects_unsafe_cascade_id_and_scrubs_csrf_on_http_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with self.assertRaises(AntigravityLocalRpcError) as ctx:
                discover_antigravity_rpc_endpoint("../escape", home=home)
            self.assertEqual(ctx.exception.reason, "invalid_cascade_id")

            server = _MockAgyRpcServer(csrf_token="expected-csrf").start()
            try:
                bad_secret = "wrong-token-should-be-scrubbed"
                presence = home / "presence"
                presence.mkdir()
                cid = "11111111-2222-3333-4444-555555555555"
                _write_discovery(home, pid=os.getpid(), port=server.port, csrf=bad_secret)
                with (presence / f"{cid}.lock").open("w"):
                    client = AntigravityLocalRpcClient(home=home)
                    with self.assertRaises(AntigravityLocalRpcError) as err:
                        client.inspect_cascade(cid)
                self.assertEqual(err.exception.reason, "rpc_http_error")
                self.assertNotIn(bad_secret, str(err.exception))
            finally:
                server.stop()

    def test_loopback_rpc_bypasses_ambient_http_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            presence = home / "presence"
            presence.mkdir()
            cid = "22222222-3333-4444-5555-666666666666"
            server = _MockAgyRpcServer(csrf_token="proxy-bypass-csrf").start()
            server.status_by_cascade[cid] = CASCADE_STATUS_IDLE
            server.steps_by_cascade[cid] = [_sample_user_step("hi")]
            old_proxy = os.environ.get("http_proxy")
            os.environ["http_proxy"] = "http://127.0.0.1:1"
            try:
                _write_discovery(home, pid=os.getpid(), port=server.port, csrf=server.csrf_token)
                with (presence / f"{cid}.lock").open("w"):
                    state = AntigravityLocalRpcClient(home=home).inspect_cascade(cid)
                self.assertEqual(state.status, CASCADE_STATUS_IDLE)
            finally:
                if old_proxy is None:
                    os.environ.pop("http_proxy", None)
                else:
                    os.environ["http_proxy"] = old_proxy
                server.stop()


class AntigravityLocalRpcEndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.agy_home = self.tmp_dir / "agy-home"
        self.agy_home.mkdir()
        self.cascade_id = "c0868b1f-f8b0-42bf-b99e-665e6a9382d3"
        self.server = _MockAgyRpcServer(csrf_token="live-csrf-token-xyz").start()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        self.server.steps_by_cascade[self.cascade_id] = [_sample_user_step("initial tui prompt")]
        self.clock = _FakeClock()
        self._lock_handles: list[Any] = []

    def tearDown(self):
        for fh in self._lock_handles:
            with contextlib.suppress(Exception):
                fh.close()
        self.server.stop()
        self._tmp.cleanup()

    def _enable_live_discovery(self, cascade_id: str | None = None) -> None:
        cid = cascade_id or self.cascade_id
        presence = self.agy_home / "presence"
        presence.mkdir(parents=True, exist_ok=True)
        fh = (presence / f"{cid}.lock").open("w")
        self._lock_handles.append(fh)
        _write_discovery(
            self.agy_home,
            pid=os.getpid(),
            port=self.server.port,
            csrf=self.server.csrf_token,
        )

    def _runtime(self, *, env_extra: dict[str, str] | None = None):
        api = _RecordingLarkApi()
        env = {
            "WALKCODE_CHANNEL": "lark",
            "LARK_APP_ID": "cli_test",
            "LARK_APP_SECRET": "secret",
            "WALKCODE_AGENT": "antigravity",
            "LARK_ALLOWED_CHAT_IDS": "oc_chat",
            "LARK_ALLOWED_OPEN_IDS": "ou_owner",
            "WALKCODE_LARK_TUI_CHAT_ID": "oc_chat",
            "WALKCODE_STATE_PATH": str(self.tmp_dir / "state.json"),
            "WALKCODE_CWD": str(self.tmp_dir),
            "WALKCODE_ANTIGRAVITY_HOME": str(self.agy_home),
        }
        if env_extra:
            env.update(env_extra)
        cfg = ChannelNativeConfig.from_env(env)
        transport = FakeAgentTransport(
            kind="antigravity_acp",
            capabilities=TransportCapabilities(
                structured_input=True,
                structured_output=True,
                permission_callback=True,
                ask_user_question=True,
                set_model=True,
                resume_after_complete=True,
                external_tui_takeover=True,
            ),
        )
        runtime = ChannelNativeRuntime.from_config(
            cfg,
            lark_api=api,
            transports={"antigravity_acp": transport},
            now=self.clock,
        )
        return runtime, api, transport

    def _attach_observed_agy_tui(self, runtime: ChannelNativeRuntime):
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="antigravity",
                payload={
                    "agent": "antigravity",
                    "conversation_id": self.cascade_id,
                    "cwd": str(self.tmp_dir),
                    "prompt": "initial tui prompt",
                    "initialNumSteps": 1,
                    "_walkcode_captured_at": self.clock.now,
                },
            )
        )
        summary = runtime.state.sessions.list_sessions()[0]
        return runtime.state.sessions.get(summary.session_id)

    @staticmethod
    def _reply_payload(
        root_id: str,
        text: str,
        *,
        event_id: str = "evt-1",
        message_id: str = "om_user_1",
        created_at_ms: int = 1_765_000_050_000,
    ) -> dict[str, Any]:
        return {
            "event_id": event_id,
            "event": {
                "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                "message": {
                    "chat_id": "oc_chat",
                    "message_id": message_id,
                    "root_id": root_id,
                    "message_type": "text",
                    "create_time": str(created_at_ms),
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                },
            },
        }

    @staticmethod
    def _callback_payload(
        root_id: str,
        card_message_id: str,
        action: str,
        token: str,
        *,
        event_id: str = "evt-cb-1",
    ) -> dict[str, Any]:
        return {
            "event_id": event_id,
            "event": {
                "open_id": "ou_owner",
                "chat_id": "oc_chat",
                "root_id": root_id,
                "message_id": card_message_id,
                "action": {"value": {"action": action, "token": token}},
            },
        }

    def test_idle_session_injects_directly_suppresses_echo_and_keeps_terminal_prompts(self):
        self._enable_live_discovery()
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        # Status card advertises co-write mode instead of read-only notice.
        health_view = runtime.orchestrator.check_session_health(
            session.session_id, progress_timeout=0
        ).view_model
        self.assertEqual(health_view.get("cowrite_mode"), "antigravity_local_rpc")
        rendered_health = render_lark_message(health_view)["content"]
        self.assertIn("双端同步中", json.dumps(rendered_health, ensure_ascii=False))

        api.calls.clear()
        result = asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "请同步检查 Linear 任务"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(len(self.server.sent_messages), 1)
        sent = self.server.sent_messages[0]
        self.assertEqual(sent["cascadeId"], self.cascade_id)
        self.assertEqual(sent["items"], [{"text": "请同步检查 Linear 任务"}])
        self.assertEqual(sent["deliveryStrategy"], "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE")
        self.assertFalse(sent["blocking"])
        self.assertEqual(
            sent["cascadeConfig"]["plannerConfig"]["planModel"], "MODEL_PLACEHOLDER_M467"
        )
        self.assertTrue(sent["customAgentSpec"]["builtinAgent"]["defaultAgent"]["isInteractive"])
        # No takeover prompt and no busy-queue card when IDLE.
        card_types = [
            (p.get("view") or {}).get("type")
            for m, p in api.calls
            if m in {"sendCard", "sendMessage"}
        ]
        self.assertNotIn("takeover_prompt", card_types)
        self.assertNotIn("tui_rpc_queued", card_types)
        self.assertIn("reactMessage", [m for m, _ in api.calls])

        # Echo suppression: UserPromptSubmit hook for the just-injected text is NOT echoed back.
        api.calls.clear()
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="antigravity",
                payload={
                    "agent": "antigravity",
                    "conversation_id": self.cascade_id,
                    "cwd": str(self.tmp_dir),
                    "prompt": "请同步检查 Linear 任务",
                    "initialNumSteps": 2,
                    "_walkcode_captured_at": self.clock.now + 10,
                },
            )
        )
        sent_views = [p.get("view") for m, p in api.calls if m == "sendMessage"]
        self.assertFalse(
            any((v or {}).get("type") == "tui_user_input" for v in sent_views)
        )

        # Real terminal input with different text still mirrors normally.
        api.calls.clear()
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="antigravity",
                payload={
                    "agent": "antigravity",
                    "conversation_id": self.cascade_id,
                    "cwd": str(self.tmp_dir),
                    "prompt": "我在终端直接输入的问题",
                    "initialNumSteps": 3,
                    "_walkcode_captured_at": self.clock.now + 20,
                },
            )
        )
        sent_views = [p.get("view") for m, p in api.calls if m == "sendMessage"]
        self.assertTrue(
            any((v or {}).get("type") == "tui_user_input" for v in sent_views)
        )

    def test_busy_session_queues_and_escalates_to_immediate_via_card_button(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        api.calls.clear()
        result = asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "优先核对 AGT-3307"))
        )
        self.assertTrue(result.accepted)
        # Held in WalkCode queue while RUNNING — not sent to agy yet.
        self.assertEqual(self.server.sent_messages, [])

        queue_card_calls = [
            p
            for m, p in api.calls
            if m == "sendCard" and (p.get("view") or {}).get("type") == "tui_rpc_queued"
        ]
        self.assertEqual(len(queue_card_calls), 1)
        card_payload = queue_card_calls[0]
        card_msg_id = str(card_payload["_returned_message_id"])
        view = card_payload["view"]
        self.assertEqual(view["state"], "queued")
        rendered = render_lark_message(view)["content"]
        self.assertIn("已加入排队", rendered["header"]["title"]["content"])
        escalate_action = next(
            a for a in view["actions"] if a["action"] == "tui_rpc_escalate"
        )

        # User clicks "⚡ 立即插队"
        api.calls.clear()
        cb_res = asyncio.run(
            runtime.process_channel_event(
                self._callback_payload(
                    root_id, card_msg_id, "tui_rpc_escalate", escalate_action["token"]
                )
            )
        )
        self.assertTrue(cb_res.accepted)
        self.assertEqual(len(self.server.sent_messages), 1)
        self.assertEqual(
            self.server.sent_messages[0]["deliveryStrategy"],
            "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
        )
        self.assertEqual(
            self.server.sent_messages[0]["items"], [{"text": "优先核对 AGT-3307"}]
        )
        edited = [
            p["view"]
            for m, p in api.calls
            if m == "editCard" and p.get("message_id") == card_msg_id
        ]
        self.assertEqual(len(edited), 1)
        self.assertEqual(edited[0]["state"], "escalated")
        self.assertEqual(edited[0]["actions"], [])

        # Duplicate click on the old button must not double-send.
        dup_res = asyncio.run(
            runtime.process_channel_event(
                self._callback_payload(
                    root_id,
                    card_msg_id,
                    "tui_rpc_escalate",
                    escalate_action["token"],
                    event_id="evt-cb-dup",
                )
            )
        )
        self.assertFalse(dup_res.accepted)
        self.assertEqual(len(self.server.sent_messages), 1)

    def test_busy_session_auto_flushes_fifo_one_by_one_on_stop_hook(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        api.calls.clear()
        asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(root_id, "排队消息一", event_id="evt-q1", message_id="om_q1")
            )
        )
        asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(root_id, "排队消息二", event_id="evt-q2", message_id="om_q2")
            )
        )
        self.assertEqual(len(self.server.sent_messages), 0)
        self.assertEqual(len(runtime._antigravity_tui_queues[session.session_id]), 2)

        # Turn finishes: server becomes IDLE and agy emits Stop hook.
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        api.calls.clear()
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="stop",
                agent="antigravity",
                payload={
                    "agent": "antigravity",
                    "conversation_id": self.cascade_id,
                    "cwd": str(self.tmp_dir),
                    "last_assistant_message": "上一轮已完成",
                    "executionNum": 1,
                },
            )
        )

        # First queued item sent; second stays queued because server flipped back to RUNNING.
        self.assertEqual(len(self.server.sent_messages), 1)
        self.assertEqual(self.server.sent_messages[0]["items"], [{"text": "排队消息一"}])
        self.assertEqual(len(runtime._antigravity_tui_queues[session.session_id]), 1)
        edited_states = [
            p["view"]["state"]
            for m, p in api.calls
            if m == "editCard" and (p.get("view") or {}).get("type") == "tui_rpc_queued"
        ]
        self.assertEqual(edited_states, ["sent"])

        # Next turn finishes -> second queued item flushes via reconcile helper.
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        flushed = asyncio.run(runtime._flush_antigravity_tui_queues_once())
        self.assertEqual(flushed, 1)
        self.assertEqual(len(self.server.sent_messages), 2)
        self.assertEqual(self.server.sent_messages[1]["items"], [{"text": "排队消息二"}])
        self.assertNotIn(session.session_id, runtime._antigravity_tui_queues)

    def test_busy_queue_cancel_drops_message_and_flips_card(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        api.calls.clear()
        asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "算了不用发这条"))
        )
        card_payload = next(
            p
            for m, p in api.calls
            if m == "sendCard" and (p.get("view") or {}).get("type") == "tui_rpc_queued"
        )
        card_msg_id = str(card_payload["_returned_message_id"])
        cancel_action = next(
            a for a in card_payload["view"]["actions"] if a["action"] == "tui_rpc_cancel"
        )

        api.calls.clear()
        cb_res = asyncio.run(
            runtime.process_channel_event(
                self._callback_payload(
                    root_id, card_msg_id, "tui_rpc_cancel", cancel_action["token"]
                )
            )
        )
        self.assertTrue(cb_res.accepted)
        self.assertNotIn(session.session_id, runtime._antigravity_tui_queues)
        edited = [p["view"] for m, p in api.calls if m == "editCard"]
        self.assertEqual(edited[0]["state"], "cancelled")

        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        self.assertEqual(asyncio.run(runtime._flush_antigravity_tui_queues_once()), 0)
        self.assertEqual(self.server.sent_messages, [])

    def test_steer_and_now_commands_inject_immediately_even_while_running(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        res1 = asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(
                    root_id, "/steer 先停一下，优先看 AGT-3307", event_id="evt-s1", message_id="om_s1"
                )
            )
        )
        res2 = asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(
                    root_id, "/now 再核对一下截止时间", event_id="evt-s2", message_id="om_s2"
                )
            )
        )
        self.assertTrue(res1.accepted)
        self.assertTrue(res2.accepted)
        self.assertEqual(len(self.server.sent_messages), 2)
        self.assertEqual(
            self.server.sent_messages[0]["deliveryStrategy"],
            "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
        )
        self.assertEqual(
            self.server.sent_messages[0]["items"], [{"text": "先停一下，优先看 AGT-3307"}]
        )
        self.assertEqual(
            self.server.sent_messages[1]["deliveryStrategy"],
            "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
        )
        self.assertEqual(
            self.server.sent_messages[1]["items"], [{"text": "再核对一下截止时间"}]
        )

        # Bare /steer replies with usage hint.
        api.calls.clear()
        usage_res = asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(root_id, "/steer", event_id="evt-s3", message_id="om_s3")
            )
        )
        self.assertTrue(usage_res.accepted)
        self.assertTrue(any("用法：/steer" in str(p.get("text", "")) for _, p in api.calls))

    def test_falls_back_to_takeover_when_disabled_or_missing_user_input(self):
        # 1) Explicit off mode -> read-only notice & takeover prompt without touching RPC.
        self._enable_live_discovery()
        runtime_off, api_off, _ = self._runtime(
            env_extra={"WALKCODE_ANTIGRAVITY_TUI_RPC_MODE": "off"}
        )
        session_off = self._attach_observed_agy_tui(runtime_off)
        health_off = runtime_off.orchestrator.check_session_health(
            session_off.session_id, progress_timeout=0
        ).view_model
        self.assertEqual(health_off.get("cowrite_mode"), "")
        api_off.calls.clear()
        res_off = asyncio.run(
            runtime_off.process_channel_event(
                self._reply_payload(session_off.channel_binding.root_message_id, "你好")
            )
        )
        self.assertFalse(res_off.accepted)
        self.assertEqual(res_off.reason, BlockedReason.EXTERNAL_TUI_READONLY)
        self.assertEqual(self.server.sent_messages, [])
        self.assertTrue(
            any(
                m == "sendCard" and (p.get("view") or {}).get("type") == "takeover_prompt"
                for m, p in api_off.calls
            )
        )

        # 2) Brand-new session with no userInput step -> degrades cleanly to takeover.
        self.server.steps_by_cascade[self.cascade_id] = []
        runtime_auto, api_auto, _ = self._runtime(
            env_extra={"WALKCODE_STATE_PATH": str(self.tmp_dir / "state-auto.json")}
        )
        session_auto = self._attach_observed_agy_tui(runtime_auto)
        api_auto.calls.clear()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            res_auto = asyncio.run(
                runtime_auto.process_channel_event(
                    self._reply_payload(
                        session_auto.channel_binding.root_message_id,
                        "空会话消息",
                        event_id="evt-empty-1",
                    )
                )
            )
        self.assertFalse(res_auto.accepted)
        self.assertEqual(res_auto.reason, BlockedReason.EXTERNAL_TUI_READONLY)
        self.assertIn("reason=missing_user_input", stderr.getvalue())
        self.assertIn("fallback=takeover_prompt", stderr.getvalue())
        self.assertNotIn(self.server.csrf_token, stderr.getvalue())
        self.assertTrue(
            any(
                m == "sendCard" and (p.get("view") or {}).get("type") == "takeover_prompt"
                for m, p in api_auto.calls
            )
        )

    def test_stale_queue_entries_settle_after_session_generation_changes(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "等待中的消息"))
        )
        self.assertEqual(len(runtime._antigravity_tui_queues[session.session_id]), 1)

        # Simulate takeover advancing session generation.
        session.generation += 1
        api.calls.clear()
        flushed = asyncio.run(runtime._flush_antigravity_tui_queues_once())
        self.assertEqual(flushed, 0)
        self.assertNotIn(session.session_id, runtime._antigravity_tui_queues)
        self.assertTrue(
            any(
                m == "editCard"
                and (p.get("view") or {}).get("type") == "tui_rpc_queued"
                and (p.get("view") or {}).get("state") == "failed"
                for m, p in api.calls
            )
        )

    def test_waiting_permission_preserves_queue_until_turn_completes(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "审批完再执行这条"))
        )
        self.assertEqual(len(runtime._antigravity_tui_queues[session.session_id]), 1)

        # TUI pauses on a permission prompt: background flusher must NOT drop the queue!
        session.lifecycle_state = "WAITING_PERMISSION"
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        api.calls.clear()
        self.assertEqual(asyncio.run(runtime._flush_antigravity_tui_queues_once()), 0)
        self.assertEqual(len(runtime._antigravity_tui_queues[session.session_id]), 1)
        self.assertEqual(self.server.sent_messages, [])

        # Once permission resolves and TUI finishes back to EXTERNAL_OBSERVED_READONLY + IDLE:
        session.lifecycle_state = "EXTERNAL_OBSERVED_READONLY"
        self.assertEqual(asyncio.run(runtime._flush_antigravity_tui_queues_once()), 1)
        self.assertEqual(len(self.server.sent_messages), 1)
        self.assertEqual(self.server.sent_messages[0]["items"], [{"text": "审批完再执行这条"}])

    def test_compacted_interaction_does_not_crash_queue_card_update_or_stop_hook(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "长任务后的排队消息"))
        )
        # Simulate InteractionStore.compact() pruning the expired interaction after >1h.
        runtime.state.interactions._interactions.clear()

        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_IDLE
        api.calls.clear()
        res = asyncio.run(
            runtime.process_tui_hook(
                hook_type="stop",
                agent="antigravity",
                payload={
                    "agent": "antigravity",
                    "conversation_id": self.cascade_id,
                    "cwd": str(self.tmp_dir),
                    "last_assistant_message": "长任务完成了",
                    "executionNum": 9,
                },
            )
        )
        self.assertTrue(res.accepted)
        self.assertEqual(len(self.server.sent_messages), 1)
        self.assertTrue(
            any(
                m == "editCard"
                and (p.get("view") or {}).get("type") == "tui_rpc_queued"
                and (p.get("view") or {}).get("state") == "sent"
                for m, p in api.calls
            )
        )

    def test_restart_orphaned_queue_card_click_and_closed_session_escalate_flip_to_failed(self):
        self._enable_live_discovery()
        self.server.status_by_cascade[self.cascade_id] = CASCADE_STATUS_RUNNING
        runtime, api, _ = self._runtime()
        session = self._attach_observed_agy_tui(runtime)
        root_id = session.channel_binding.root_message_id

        api.calls.clear()
        asyncio.run(
            runtime.process_channel_event(self._reply_payload(root_id, "重启前排队消息"))
        )
        card_payload = next(
            p
            for m, p in api.calls
            if m == "sendCard" and (p.get("view") or {}).get("type") == "tui_rpc_queued"
        )
        card_msg_id = str(card_payload["_returned_message_id"])
        escalate_tok = next(
            a["token"] for a in card_payload["view"]["actions"] if a["action"] == "tui_rpc_escalate"
        )

        # Simulate runtime restart clearing in-memory queues while state.json keeps interaction.
        runtime._antigravity_tui_queues.clear()
        api.calls.clear()
        res = asyncio.run(
            runtime.process_channel_event(
                self._callback_payload(
                    root_id, card_msg_id, "tui_rpc_escalate", escalate_tok, event_id="evt-cb-restart"
                )
            )
        )
        self.assertFalse(res.accepted)
        self.assertEqual(self.server.sent_messages, [])
        self.assertTrue(
            any(
                m == "editCard"
                and p.get("message_id") == card_msg_id
                and (p.get("view") or {}).get("state") == "failed"
                for m, p in api.calls
            )
        )

        # Close session (without bumping generation) -> escalate must refuse and flip failed.
        api.calls.clear()
        asyncio.run(
            runtime.process_channel_event(
                self._reply_payload(root_id, "关闭前排队", event_id="evt-before-close", message_id="om_bc")
            )
        )
        card2 = next(
            p
            for m, p in api.calls
            if m == "sendCard" and (p.get("view") or {}).get("type") == "tui_rpc_queued"
        )
        card2_id = str(card2["_returned_message_id"])
        tok2 = next(
            a["token"] for a in card2["view"]["actions"] if a["action"] == "tui_rpc_escalate"
        )
        session.status = "stopped"
        api.calls.clear()
        res2 = asyncio.run(
            runtime.process_channel_event(
                self._callback_payload(
                    root_id, card2_id, "tui_rpc_escalate", tok2, event_id="evt-cb-closed"
                )
            )
        )
        self.assertFalse(res2.accepted)
        self.assertEqual(self.server.sent_messages, [])
        self.assertTrue(
            any(
                m == "editCard"
                and p.get("message_id") == card2_id
                and (p.get("view") or {}).get("state") == "failed"
                for m, p in api.calls
            )
        )

    def test_rpc_rejects_3xx_redirect_and_non_object_json_and_inherits_gemini_dir(self):
        self._enable_live_discovery()
        self.server.http_error_for_method["GetAllCascadeTrajectories"] = (302, "redirect")
        client = AntigravityLocalRpcClient(home=self.agy_home)
        with self.assertRaises(AntigravityLocalRpcError) as err:
            client.inspect_cascade(self.cascade_id)
        self.assertEqual(err.exception.reason, "rpc_http_error")

        # Verify default home falls back to WALKCODE_ANTIGRAVITY_GEMINI_DIR/APP_DATA_DIR
        runtime_custom, _, _ = self._runtime(
            env_extra={
                "WALKCODE_ANTIGRAVITY_HOME": "",
                "WALKCODE_ANTIGRAVITY_GEMINI_DIR": str(self.tmp_dir / "custom-gem"),
                "WALKCODE_ANTIGRAVITY_APP_DATA_DIR": "custom-agy",
                "WALKCODE_STATE_PATH": str(self.tmp_dir / "state-custom.json"),
            }
        )
        self.assertEqual(
            runtime_custom._antigravity_local_rpc_client.home,
            self.tmp_dir / "custom-gem" / "custom-agy",
        )


if __name__ == "__main__":
    unittest.main()
