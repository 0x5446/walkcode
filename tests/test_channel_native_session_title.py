"""Session-title refresh across the four turn-end paths.

The thread-root card shows ``session.cached_title``. Four different signals can
end a turn and each one used to be a place where a title rule could drift:

  claude TUI / codex TUI      -> hooks.json Stop + UserPromptSubmit
  codex app-server            -> event stream TURN_COMPLETED
  claude headless             -> event stream TURN_COMPLETED

codex is the reason the split exists: ``codex app-server`` never loads the
user-level hooks.json (it only emits hook events for source="plugin"), so a
Stop hook is not a fallback there — the event stream is the only signal.
"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from walkcode.channel_native import (
    ROOT_CARD_EDIT_RETRY_BUDGET,
    SESSION_TITLE_MATERIAL_CHARS,
    SESSION_TITLE_REFRESH_INTERVAL_SECONDS,
    ActorRef,
    AgentEvent,
    AgentEventType,
    ChannelBinding,
    ChannelCapabilities,
    ChannelNativeConfig,
    CodexAppServerTransport,
    DurableOutbox,
    FakeAgentTransport,
    FakeChannelAdapter,
    InteractionStore,
    JsonFileStateStore,
    Orchestrator,
    PermanentDeliveryError,
    SessionRegistry,
    LarkBotApi,
    TransportCapabilities,
    TurnInput,
    compose_session_title,
)
from walkcode.channel_native_runtime import ChannelNativeRuntime


class _Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _transport_caps() -> TransportCapabilities:
    return TransportCapabilities(
        structured_input=True,
        structured_output=True,
        permission_callback=True,
        ask_user_question=True,
        set_model=True,
        resume_after_complete=True,
        external_tui_takeover=True,
    )


def _channel_caps() -> ChannelCapabilities:
    return ChannelCapabilities(
        editable_message=True,
        private_callback_ack=True,
        attachment_download=True,
    )


def _binding() -> ChannelBinding:
    binding = ChannelBinding(
        channel_kind="fake",
        account_id="bot",
        chat_id="chat-1",
        thread_id="topic-1",
        root_message_id="root-1",
    )
    binding.capabilities["status_card"] = True
    return binding


def _actor() -> ActorRef:
    return ActorRef(channel_kind="fake", actor_id="user-1", display_name="User One")


class _TitleLarkApi(LarkBotApi):
    """Recording stub covering the calls a TUI hook turn makes."""

    def __init__(self):
        self.calls = []
        super().__init__(caller=self._call)

    async def _call(self, method, payload):
        self.calls.append((method, dict(payload)))
        return {"ok": True, "data": {"message_id": f"lark-msg-{len(self.calls)}"}}


_SEND_METHODS = {"sendMessage", "sendCard"}


def _tui_runtime(tmp: str, agent: str, api: _TitleLarkApi) -> ChannelNativeRuntime:
    cfg = ChannelNativeConfig.from_env(
        {
            "WALKCODE_CHANNEL": "lark",
            "LARK_APP_ID": "cli_x",
            "LARK_APP_SECRET": "s",
            "WALKCODE_AGENT": agent,
            "LARK_ALLOWED_CHAT_IDS": "oc_123",
            "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
            "WALKCODE_CWD": tmp,
        }
    )
    transport_kind = "codex_app_server" if agent == "codex" else "claude_headless"
    return ChannelNativeRuntime.from_config(
        cfg,
        lark_api=api,
        transports={transport_kind: FakeAgentTransport(transport_kind, _transport_caps())},
    )


def _only_session(runtime: ChannelNativeRuntime):
    summaries = runtime.state.sessions.list_sessions(channel_kind="lark")
    assert len(summaries) == 1, summaries
    return runtime.state.sessions.get(summaries[0].session_id)


def _structured_fixture(clock: _Clock, transport_kind: str, message: str):
    channel = FakeChannelAdapter("fake", _channel_caps())
    transport = FakeAgentTransport(
        transport_kind,
        _transport_caps(),
        scripted_events=[AgentEvent(AgentEventType.TURN_COMPLETED, {"message": message})],
    )
    orchestrator = Orchestrator(
        sessions=SessionRegistry(now=clock),
        interactions=InteractionStore(now=clock),
        outbox=DurableOutbox(now=clock),
        channels={"fake": channel},
        transports={transport_kind: transport},
        now=clock,
    )
    return orchestrator, channel


class _RealProtocolCodexClient:
    """Emits the JSON-RPC shape codex app-server actually sends on the wire.

    The distinction that matters here: `turn/completed` carries only threadId
    and turn — never the assistant text. That text arrived earlier as separate
    `item/agentMessage/delta` notifications. A test that fabricates a
    TURN_COMPLETED with a `message` field cannot catch a title path that only
    reads the completion payload.
    """

    def __init__(self, events):
        self.event_batches = {"thread-1": list(events)}
        self.requests = []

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
        return None


def _codex_delta(text: str) -> dict:
    return {
        "method": "item/agentMessage/delta",
        "params": {"threadId": "thread-1", "turnId": "turn-1", "delta": text},
    }


_CODEX_TURN_COMPLETED = {
    "method": "turn/completed",
    "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}},
}


class ComposeSessionTitleTests(unittest.TestCase):
    def test_user_text_wins_over_assistant_text(self):
        self.assertEqual(
            compose_session_title(user_text="改话题根标题", assistant_text="已经改好了"),
            ("改话题根标题", "initial_user_input"),
        )

    def test_assistant_text_is_the_fallback(self):
        self.assertEqual(
            compose_session_title(user_text="   ", assistant_text="已经改好了"),
            ("已经改好了", "turn_digest"),
        )

    def test_first_non_blank_line_collapsed_and_clipped(self):
        title, source = compose_session_title(user_text="\n\n  给   话题根   一个标题  \n第二行")
        self.assertEqual(title, "给 话题根 一个标题")
        self.assertEqual(source, "initial_user_input")
        long_title, _ = compose_session_title(user_text="标" * 90)
        self.assertEqual(len(long_title), 40)

    def test_no_material_yields_no_title(self):
        self.assertEqual(compose_session_title(user_text="", assistant_text=""), ("", ""))


class TuiHookTitlePathTests(unittest.TestCase):
    """claude TUI and codex TUI — both deliver turn end through hooks.json."""

    def test_claude_tui_topic_is_titled_by_the_first_prompt_from_the_start(self):
        # ADR 0066: SessionStart opens nothing; the first prompt opens the
        # topic, and its very first status card already carries the prompt.
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            runtime = _tui_runtime(tmp, "claude", api)

            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="SessionStart",
                    agent="claude",
                    payload={"session_id": "claude-title-1", "cwd": tmp},
                )
            )
            self.assertEqual(runtime.state.sessions.list_sessions(channel_kind="lark"), [])
            self.assertEqual([m for m, _ in api.calls if m in _SEND_METHODS], [])

            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="claude",
                    payload={
                        "session_id": "claude-title-1",
                        "cwd": tmp,
                        "prompt": "把话题根标题改成有意义的",
                    },
                )
            )

            session = _only_session(runtime)
            self.assertEqual(session.cached_title, "把话题根标题改成有意义的")
            self.assertEqual(session.title_source, "initial_user_input")
            sent = [p["text"] for m, p in api.calls if m in _SEND_METHODS]
            self.assertIn("把话题根标题改成有意义的", sent[0])
            self.assertFalse(any("claude-title-1" in text.split("\n")[0] for text in sent))

    def test_codex_tui_stop_hook_digests_when_the_prompt_had_no_text(self):
        # The first prompt opened the topic but carried no text (e.g. only an
        # attachment), so the stop bubble is the only title material.
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            runtime = _tui_runtime(tmp, "codex", api)

            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="codex",
                    payload={"session_id": "codex-title-1", "cwd": tmp},
                )
            )
            self.assertEqual(_only_session(runtime).title_source, "tui_hook")
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="Stop",
                    agent="codex",
                    payload={
                        "session_id": "codex-title-1",
                        "cwd": tmp,
                        "last_assistant_message": "常驻事件监听已经修好了",
                    },
                )
            )

            session = _only_session(runtime)
            self.assertEqual(session.cached_title, "常驻事件监听已经修好了")
            self.assertEqual(session.title_source, "turn_digest")

    def test_later_prompt_does_not_repaint_the_first_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            runtime = _tui_runtime(tmp, "claude", api)

            for prompt in ("第一个问题", "换个话题问第二个"):
                asyncio.run(
                    runtime.process_tui_hook(
                        hook_type="UserPromptSubmit",
                        agent="claude",
                        payload={"session_id": "claude-title-2", "cwd": tmp, "prompt": prompt},
                    )
                )

            session = _only_session(runtime)
            self.assertEqual(session.cached_title, "第一个问题")
            self.assertEqual(session.title_source, "initial_user_input")


class EventStreamTitlePathTests(unittest.TestCase):
    """codex app-server and claude headless — no hooks, only TURN_COMPLETED."""

    def _run_one_turn(self, transport_kind: str, message: str, clock: _Clock):
        orchestrator, channel = _structured_fixture(clock, transport_kind, message)
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind=transport_kind,
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )
        return session, channel

    def test_codex_app_server_turn_completed_sets_the_title(self):
        session, channel = self._run_one_turn(
            "codex_app_server", "常驻事件监听已经修好了", _Clock()
        )

        self.assertEqual(session.cached_title, "常驻事件监听已经修好了")
        self.assertEqual(session.title_source, "turn_digest")
        health_titles = [
            item["view"].get("title")
            for item in channel.sent_views
            if item["view"].get("type") == "health"
        ]
        self.assertIn("常驻事件监听已经修好了", health_titles)

    def test_claude_headless_turn_completed_sets_the_title(self):
        session, _ = self._run_one_turn("claude_headless", "补建话题根跑通了", _Clock())

        self.assertEqual(session.cached_title, "补建话题根跑通了")
        self.assertEqual(session.title_source, "turn_digest")

    def test_real_codex_protocol_completion_without_body_still_titles(self):
        # Regression for the bug the fabricated-event tests above cannot see:
        # on the real wire the completion notification has no assistant text,
        # so the title has to come from the deltas that preceded it.
        clock = _Clock()
        channel = FakeChannelAdapter("fake", _channel_caps())
        client = _RealProtocolCodexClient(
            [
                _codex_delta("常驻事件监听"),
                _codex_delta("已经修好了"),
                _CODEX_TURN_COMPLETED,
            ]
        )
        transport = CodexAppServerTransport(client=client, event_silence_ceiling=0)
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={"codex_app_server": transport},
            now=clock,
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertEqual(session.cached_title, "常驻事件监听已经修好了")
        self.assertEqual(session.title_source, "turn_digest")

    def test_failed_turn_text_does_not_leak_into_the_next_turn(self):
        # SESSION_ERROR closes a turn too. If the accumulator only reset on
        # completion, a failed turn's text would title the NEXT turn on this
        # long-lived stream.
        clock = _Clock()
        orchestrator, _ = _structured_fixture(clock, "codex_app_server", "unused")
        orchestrator.transports["codex_app_server"] = FakeAgentTransport(
            "codex_app_server",
            _transport_caps(),
            scripted_events=[
                AgentEvent(AgentEventType.TURN_DELTA, {"text": "这一轮失败了的正文"}),
                AgentEvent(AgentEventType.SESSION_ERROR, {"message": "boom"}),
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": ""}),
            ],
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertEqual(session.cached_title, "")
        self.assertEqual(session.title_source, "")

    def test_whitespace_completion_falls_back_to_accumulated_text(self):
        # A whitespace message is truthy; a bare `or` would let it shadow the
        # deltas and clean down to an empty title.
        clock = _Clock()
        orchestrator, _ = _structured_fixture(clock, "codex_app_server", "unused")
        orchestrator.transports["codex_app_server"] = FakeAgentTransport(
            "codex_app_server",
            _transport_caps(),
            scripted_events=[
                AgentEvent(AgentEventType.TURN_DELTA, {"text": "真正的正文在这里"}),
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "   \n  "}),
            ],
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertEqual(session.cached_title, "真正的正文在这里")

    def test_one_huge_delta_is_clipped_to_the_material_budget(self):
        # The transport coalesces a whole batch of deltas into ONE event, so
        # checking the length before appending the whole string would blow the
        # cap by orders of magnitude.
        clock = _Clock()
        orchestrator, _ = _structured_fixture(clock, "codex_app_server", "unused")
        captured: list[str] = []
        original = orchestrator._maybe_refresh_session_title

        async def _capture(session, *, user_text="", assistant_text=""):
            captured.append(assistant_text)
            return await original(session, user_text=user_text, assistant_text=assistant_text)

        orchestrator._maybe_refresh_session_title = _capture
        orchestrator.transports["codex_app_server"] = FakeAgentTransport(
            "codex_app_server",
            _transport_caps(),
            scripted_events=[
                AgentEvent(AgentEventType.TURN_DELTA, {"text": "标" * 50_000}),
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": ""}),
            ],
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertTrue(captured)
        self.assertLessEqual(len(captured[-1]), SESSION_TITLE_MATERIAL_CHARS)
        self.assertEqual(session.cached_title, "标" * 40)

    def test_channel_initiated_title_outranks_the_turn_digest(self):
        clock = _Clock()
        orchestrator, _ = _structured_fixture(clock, "codex_app_server", "助手说了别的")
        binding = _binding()
        binding.capabilities["initial_title"] = "用户在飞书里问的原话"
        session = asyncio.run(
            orchestrator.start_session(
                binding=binding,
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="跑一轮"),
                actor=_actor(),
                generation=session.generation,
            )
        )

        self.assertEqual(session.cached_title, "用户在飞书里问的原话")
        self.assertEqual(session.title_source, "initial_user_input")


class TitleRankAndThrottleTests(unittest.TestCase):
    def _orchestrator_and_session(self, clock: _Clock):
        orchestrator, _ = _structured_fixture(clock, "codex_app_server", "unused")
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        return orchestrator, session

    def test_same_rank_digest_refresh_is_throttled(self):
        clock = _Clock()
        orchestrator, session = self._orchestrator_and_session(clock)

        self.assertTrue(
            asyncio.run(
                orchestrator._maybe_refresh_session_title(session, assistant_text="第一段结论")
            )
        )
        clock.now += SESSION_TITLE_REFRESH_INTERVAL_SECONDS - 1
        self.assertFalse(
            asyncio.run(
                orchestrator._maybe_refresh_session_title(session, assistant_text="第二段结论")
            )
        )
        self.assertEqual(session.cached_title, "第一段结论")

        clock.now += 2
        self.assertTrue(
            asyncio.run(
                orchestrator._maybe_refresh_session_title(session, assistant_text="第三段结论")
            )
        )
        self.assertEqual(session.cached_title, "第三段结论")

    def test_rank_upgrade_ignores_the_throttle(self):
        clock = _Clock()
        orchestrator, session = self._orchestrator_and_session(clock)

        asyncio.run(orchestrator._maybe_refresh_session_title(session, assistant_text="助手结论"))
        # Same instant: a stronger source must not have to wait out the window.
        self.assertTrue(
            asyncio.run(orchestrator._maybe_refresh_session_title(session, user_text="用户原话"))
        )
        self.assertEqual(session.cached_title, "用户原话")
        self.assertEqual(session.title_source, "initial_user_input")

    def test_weaker_source_never_repaints_a_stronger_title(self):
        # A codex thread that hops TUI <-> app-server keeps flipping which
        # signal arrives; the digest must not undo the prompt title on a hop.
        clock = _Clock()
        orchestrator, session = self._orchestrator_and_session(clock)

        asyncio.run(orchestrator._maybe_refresh_session_title(session, user_text="用户原话"))
        clock.now += SESSION_TITLE_REFRESH_INTERVAL_SECONDS * 10
        self.assertFalse(
            asyncio.run(orchestrator._maybe_refresh_session_title(session, assistant_text="助手结论"))
        )
        self.assertEqual(session.cached_title, "用户原话")
        self.assertEqual(session.title_source, "initial_user_input")

    def test_identical_digest_does_not_move_the_watermark(self):
        clock = _Clock()
        orchestrator, session = self._orchestrator_and_session(clock)

        asyncio.run(orchestrator._maybe_refresh_session_title(session, assistant_text="同一句"))
        first_stamp = session.title_refreshed_at
        clock.now += SESSION_TITLE_REFRESH_INTERVAL_SECONDS * 2
        self.assertFalse(
            asyncio.run(orchestrator._maybe_refresh_session_title(session, assistant_text="同一句"))
        )
        self.assertEqual(session.title_refreshed_at, first_stamp)


class StatusCardFingerprintTests(unittest.TestCase):
    """Swapping the status card must not be swallowed by the dedup cache."""

    def _orchestrator_and_session(self, clock: _Clock):
        orchestrator, channel = _structured_fixture(clock, "codex_app_server", "unused")
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        return orchestrator, session, channel

    def test_unchanged_view_is_still_deduped(self):
        clock = _Clock()
        orchestrator, session, channel = self._orchestrator_and_session(clock)

        asyncio.run(orchestrator.refresh_session_status_card(session))
        before = len(channel.sent_views)
        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(len(channel.sent_views), before)

    def test_pointing_at_a_new_card_invalidates_the_fingerprint(self):
        # The rootless-Lark heal moves the status card onto a freshly sent
        # root. Nothing clears the cache for it — the (message_id, fingerprint)
        # key has to make the stale entry stop matching on its own, or the new
        # card freezes at whatever state it was created with.
        clock = _Clock()
        orchestrator, session, channel = self._orchestrator_and_session(clock)

        asyncio.run(orchestrator.refresh_session_status_card(session))
        session.channel_binding.health_message_id = "healed-root-card"
        before = len(channel.sent_views)
        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(len(channel.sent_views), before + 1)
        self.assertEqual(channel.sent_views[-1]["message_id"], "healed-root-card")
        self.assertTrue(channel.sent_views[-1]["edited"])

        # Second half of the contract: the fingerprint written by the edit
        # branch must itself dedup. Without this the edit branch could store a
        # stale-format key and every later event would re-patch the same card.
        asyncio.run(orchestrator.refresh_session_status_card(session))
        self.assertEqual(len(channel.sent_views), before + 1)

    def test_fingerprint_after_send_fallback_also_dedups(self):
        # The send path (edit failed on a non-root card) records its own
        # fingerprint; an unchanged view afterwards must not re-send.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1)
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={
                "codex_app_server": FakeAgentTransport(
                    "codex_app_server", _transport_caps(), scripted_events=[]
                )
            },
            now=clock,
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding=_binding(),
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        session.channel_binding.health_message_id = "child-card"

        asyncio.run(orchestrator.refresh_session_status_card(session))
        sends_after_fallback = channel.sends
        edits_after_fallback = channel.edit_attempts
        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.sends, sends_after_fallback)
        self.assertEqual(channel.edit_attempts, edits_after_fallback)


class _EditFailingChannel(FakeChannelAdapter):
    """Fails the first N edits, then behaves normally."""

    def __init__(self, kind, capabilities, fail_edits=1, raise_instead=False):
        super().__init__(kind, capabilities)
        self.fail_edits = fail_edits
        self.raise_instead = raise_instead
        self.sends = 0
        self.edit_attempts = 0

    async def send_view(self, binding, view_model):
        self.sends += 1
        return await super().send_view(binding, view_model)

    async def edit_view(self, binding, message_id, view_model):
        self.edit_attempts += 1
        if self.fail_edits > 0:
            self.fail_edits -= 1
            if self.raise_instead:
                raise RuntimeError("lark edit blew up")
            return False
        return await super().edit_view(binding, message_id, view_model)


class _PermanentEditFailureChannel(FakeChannelAdapter):
    """Every edit fails the way Lark reports a hopeless one."""

    def __init__(self, kind, capabilities):
        super().__init__(kind, capabilities)
        self.sends = 0
        self.edit_attempts = 0

    async def send_view(self, binding, view_model):
        self.sends += 1
        return await super().send_view(binding, view_model)

    async def edit_view(self, binding, message_id, view_model):
        self.edit_attempts += 1
        raise PermanentDeliveryError("message not found")


class RootCardEditFailureTests(unittest.TestCase):
    """A failed edit must not move the status card off the thread root."""

    def _session_on(self, channel, clock, *, root_is_status_card):
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={
                "codex_app_server": FakeAgentTransport(
                    "codex_app_server", _transport_caps(), scripted_events=[]
                )
            },
            now=clock,
        )
        binding = _binding()
        session = asyncio.run(
            orchestrator.start_session(
                binding=binding,
                transport_kind="codex_app_server",
                cwd="/tmp/project",
                owner=_actor(),
            )
        )
        # Mirror the Lark TUI observed binding: the thread root doubles as the
        # status card. The contrasting case pins the card to a child message.
        session.channel_binding.health_message_id = (
            session.channel_binding.root_message_id if root_is_status_card else "child-card"
        )
        return orchestrator, session

    def test_failed_root_edit_keeps_the_pointer_and_sends_nothing(self):
        # Lark cannot replace a thread root, so a replacement card would land
        # as a reply UNDER the root and strand the root on its old title.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)
        root_id = session.channel_binding.root_message_id

        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.edit_attempts, 1)
        self.assertEqual(channel.sends, 0)
        self.assertEqual(session.channel_binding.health_message_id, root_id)

    def test_root_edit_retries_on_the_next_refresh(self):
        # The failed attempt must not be recorded as a fingerprint, or the
        # retry would be deduped away and the root frozen forever.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)
        root_id = session.channel_binding.root_message_id

        asyncio.run(orchestrator.refresh_session_status_card(session))
        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.edit_attempts, 2)
        self.assertEqual(channel.sends, 0)
        self.assertEqual(session.channel_binding.health_message_id, root_id)
        self.assertTrue(channel.sent_views[-1].get("edited"))
        self.assertEqual(channel.sent_views[-1]["message_id"], root_id)

    def test_raising_root_edit_is_handled_like_a_false_return(self):
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1, raise_instead=True)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)
        root_id = session.channel_binding.root_message_id

        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.sends, 0)
        self.assertEqual(session.channel_binding.health_message_id, root_id)

    def test_permanently_broken_root_demotes_to_a_child_card(self):
        # A deleted / recalled / past-edit-window root fails identically every
        # time. Retrying forever burns quota and leaves the user with a status
        # card that never updates again — give up on the root instead.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=99)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)
        root_id = session.channel_binding.root_message_id

        for _ in range(ROOT_CARD_EDIT_RETRY_BUDGET + 2):
            asyncio.run(orchestrator.refresh_session_status_card(session))

        # Budget spent → exactly one demotion send, then the child card takes
        # over; the root is no longer hammered on every event.
        self.assertEqual(channel.sends, 1)
        self.assertEqual(channel.edit_attempts, ROOT_CARD_EDIT_RETRY_BUDGET)
        self.assertNotEqual(session.channel_binding.health_message_id, root_id)
        self.assertNotEqual(session.channel_binding.health_message_id, "")

    def test_permanent_delivery_error_demotes_without_spending_the_budget(self):
        # A permanent error is known-hopeless on attempt one; waiting out the
        # retry budget would just be three guaranteed failures.
        clock = _Clock()
        channel = _PermanentEditFailureChannel("fake", _channel_caps())
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)

        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.edit_attempts, 1)
        self.assertEqual(channel.sends, 1)

    def test_a_successful_edit_clears_the_failure_budget(self):
        # The budget exists to escape a broken root, not to tally lifetime
        # blips on a healthy one.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=True)

        asyncio.run(orchestrator.refresh_session_status_card(session))
        self.assertEqual(session.channel_binding.capabilities.get("root_card_edit_failures"), 1)
        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertNotIn("root_card_edit_failures", session.channel_binding.capabilities)
        self.assertEqual(channel.sends, 0)

    def test_non_root_status_card_still_falls_back_to_a_new_card(self):
        # The guard must be narrow: a status card that is NOT the root has no
        # reason to lose the existing recovery path.
        clock = _Clock()
        channel = _EditFailingChannel("fake", _channel_caps(), fail_edits=1)
        orchestrator, session = self._session_on(channel, clock, root_is_status_card=False)

        asyncio.run(orchestrator.refresh_session_status_card(session))

        self.assertEqual(channel.sends, 1)
        self.assertNotEqual(session.channel_binding.health_message_id, "child-card")
        self.assertNotEqual(session.channel_binding.health_message_id, "")


class TitlePersistenceTests(unittest.TestCase):
    def test_title_watermark_survives_a_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            runtime = _tui_runtime(tmp, "claude", api)
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="claude",
                    payload={"session_id": "claude-title-3", "cwd": tmp, "prompt": "保存后还在吗"},
                )
            )
            live = _only_session(runtime)

            snapshot = JsonFileStateStore(str(Path(tmp) / "state.json")).load()
            restored = snapshot.sessions.get(live.session_id)

            self.assertEqual(restored.cached_title, "保存后还在吗")
            self.assertEqual(restored.title_source, "initial_user_input")
            self.assertEqual(restored.title_refreshed_at, live.title_refreshed_at)
            self.assertGreater(restored.title_refreshed_at, 0.0)


class RootCardInlineTitleEditTests(unittest.TestCase):
    def _setup(self, *, channel=None, clock=None):
        from walkcode.channel_native import AuthorizationStore, InboundEvent, SessionRole

        clock = clock or _Clock()
        channel = channel or FakeChannelAdapter("fake", _channel_caps())
        authz = AuthorizationStore()
        saved = []
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            authz=authz,
            channels={"fake": channel},
            transports={"antigravity_acp": FakeAgentTransport("antigravity_acp", _transport_caps())},
            on_state_changed=lambda: saved.append(True),
            now=clock,
        )
        binding = _binding()
        binding.health_message_id = binding.root_message_id
        session = asyncio.run(
            orchestrator.start_session(binding, "antigravity_acp", "/tmp", _actor())
        )
        session.cached_title = "你说 HomePC 怎么休眠"
        session.title_source = "initial_user_input"
        return orchestrator, channel, session, clock, saved, InboundEvent, SessionRole

    def test_edit_title_button_only_on_editable_root_status_card(self):
        orchestrator, channel, session, _, _, _, _ = self._setup()
        # Default call (include_title_edit=False) omits edit_title
        self.assertEqual(orchestrator._status_card_actions(session), [])
        # Root status card includes edit_title
        actions = orchestrator._status_card_actions(session, include_title_edit=True)
        self.assertEqual([a["action"] for a in actions], ["edit_title"])
        # Demoted child status card omits edit_title
        session.channel_binding.health_message_id = "child-msg-9"
        self.assertEqual(
            orchestrator._status_card_actions(session, include_title_edit=True), []
        )

    def test_inline_edit_save_locks_title_with_zero_new_messages_and_blocks_overwrite(self):
        orchestrator, channel, session, clock, saved, InboundEvent, _ = self._setup()
        asyncio.run(orchestrator.refresh_session_status_card(session))
        edits_before = len(channel.sent_views)

        # 1. Click "✏️ 改标题" -> expands form in place, zero new messages
        open_ev = InboundEvent(
            event_id="ev-open",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={"token": "", "action": "edit_title", "data": "edit_title", "form": {}},
        )
        res = asyncio.run(
            orchestrator.handle_inbound_event(
                open_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.reason, "title_edit_opened")
        self.assertTrue(channel.sent_views[-1]["edited"])
        self.assertTrue(channel.sent_views[-1]["view"].get("editing_title"))
        self.assertEqual(channel.acknowledged_callback_details[-1]["message"], "✏️ 请在卡片内输入新标题")
        self.assertTrue(channel.acknowledged_callback_details[-1]["ok"])

        # 2. While editing, ordinary status refresh skips patching so typing isn't wiped
        count_while_editing = len(channel.sent_views)
        session.last_progress_event = "tool.started"
        asyncio.run(orchestrator.refresh_session_status_card(session))
        self.assertEqual(len(channel.sent_views), count_while_editing)

        # 3. Empty title submission is rejected without closing edit mode
        empty_ev = InboundEvent(
            event_id="ev-empty",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={"token": "", "action": "save_title", "data": "save_title", "form": {"title": "   "}},
        )
        res_empty = asyncio.run(
            orchestrator.handle_inbound_event(
                empty_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertFalse(res_empty.accepted)
        self.assertEqual(res_empty.reason, "empty_title")
        self.assertFalse(channel.acknowledged_callback_details[-1]["ok"])
        self.assertEqual(session.cached_title, "你说 HomePC 怎么休眠")

        # 4. Save valid title -> collapses card, updates title, zero new messages
        save_ev = InboundEvent(
            event_id="ev-save",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "save_title",
                "data": "save_title",
                "form": {"title": "HomePC 休眠配置"},
            },
        )
        res_save = asyncio.run(
            orchestrator.handle_inbound_event(
                save_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_save.accepted)
        self.assertEqual(session.cached_title, "HomePC 休眠配置")
        self.assertEqual(session.title_source, "user_custom")
        self.assertTrue(channel.sent_views[-1]["edited"])
        self.assertFalse(channel.sent_views[-1]["view"].get("editing_title"))
        self.assertEqual(channel.sent_views[-1]["view"]["title"], "HomePC 休眠配置")
        self.assertEqual(channel.acknowledged_callback_details[-1]["message"], "✅ 标题已更新")
        self.assertTrue(saved)
        # Every view after initial was an in-place edit (zero new messages sent)
        self.assertTrue(all(v.get("edited") for v in channel.sent_views[edits_before:]))

        # 5. Automatic title refreshes (agent_summary / llm_summary) never overwrite user_custom
        clock.now += 1000.0
        self.assertFalse(
            asyncio.run(
                orchestrator._maybe_refresh_session_title(
                    session, title="Auto Agent Title", source="agent_summary"
                )
            )
        )
        self.assertFalse(
            asyncio.run(
                orchestrator._maybe_refresh_session_title(
                    session, title="LLM 精炼标题", source="llm_summary"
                )
            )
        )
        self.assertEqual(session.cached_title, "HomePC 休眠配置")

    def test_cancel_edit_works_after_restart_and_enforces_authz(self):
        orchestrator, channel, session, _, _, InboundEvent, _ = self._setup()
        asyncio.run(orchestrator.refresh_session_status_card(session))
        # Simulate restart: _title_edit_sessions is empty, fingerprint is cached
        unauthorized_cancel = InboundEvent(
            event_id="ev-unauth-cancel",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="stranger-9",
            sender_display="Stranger",
            text="",
            callback={
                "token": "",
                "action": "cancel_edit_title",
                "data": "cancel_edit_title",
                "form": {},
            },
        )
        res_unauth = asyncio.run(
            orchestrator.handle_inbound_event(
                unauthorized_cancel, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertFalse(res_unauth.accepted)
        self.assertFalse(channel.acknowledged_callback_details[-1]["ok"])

        owner_cancel = InboundEvent(
            event_id="ev-owner-cancel",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "cancel_edit_title",
                "data": "cancel_edit_title",
                "form": {},
            },
        )
        res_ok = asyncio.run(
            orchestrator.handle_inbound_event(
                owner_cancel, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_ok.accepted)
        self.assertTrue(channel.sent_views[-1]["edited"])
        self.assertFalse(channel.sent_views[-1]["view"].get("editing_title"))
        self.assertEqual(channel.acknowledged_callback_details[-1]["message"], "已取消")

    def test_ttl_expiry_resumes_refresh_without_wedging_in_edit_mode(self):
        from walkcode.channel_native import TITLE_EDIT_TTL_SECONDS

        orchestrator, channel, session, clock, _, InboundEvent, _ = self._setup()
        asyncio.run(orchestrator.refresh_session_status_card(session))
        open_ev = InboundEvent(
            event_id="ev-open-ttl",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="root-1",
            message_id="root-1",
            root_message_id="root-1",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={"token": "", "action": "edit_title", "data": "edit_title", "form": {}},
        )
        asyncio.run(
            orchestrator.handle_inbound_event(
                open_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(channel.sent_views[-1]["view"].get("editing_title"))
        # Advance clock past TTL; ordinary refresh must repaint normal card even
        # though the normal view is identical to pre-edit!
        clock.now += TITLE_EDIT_TTL_SECONDS + 1.0
        asyncio.run(orchestrator.refresh_session_status_card(session))
        self.assertFalse(channel.sent_views[-1]["view"].get("editing_title"))

    def test_permanent_root_patch_failure_rolls_back_and_does_not_demote(self):
        channel = _PermanentEditFailureChannel("fake", _channel_caps())
        orchestrator, _, session, _, _, _, _ = self._setup(channel=channel)
        session.status = "stopped"  # stopped session must also be resolvable

        ok, reason, msg = asyncio.run(
            orchestrator.set_user_custom_title(session, "新标题")
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "root_card_uneditable")
        self.assertIn("根卡片", msg)
        # Rolled back cleanly, and zero child cards sent
        self.assertEqual(session.cached_title, "你说 HomePC 怎么休眠")
        self.assertEqual(session.title_source, "initial_user_input")
        self.assertEqual(channel.sends, 0)
        self.assertEqual(session.channel_binding.health_message_id, "root-1")

    def test_child_status_card_inline_edit_updates_both_root_and_status_card_with_cross_chat_guard(self):
        orchestrator, channel, session, _, _, InboundEvent, _ = self._setup()
        status_msg_id = "om_status_child_1"

        # 0. Untracked child message_id is rejected (prevents arbitrary message overwrite)
        untracked_ev = InboundEvent(
            event_id="ev-untracked-child",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id="om_arbitrary_card",
            message_id="om_arbitrary_card",
            root_message_id="om_arbitrary_card",
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        res_untracked = asyncio.run(
            orchestrator.handle_inbound_event(
                untracked_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertFalse(res_untracked.accepted)

        # Register the legitimate child /status card id
        orchestrator.register_status_card_message(session, status_msg_id)

        # 1. Cross-chat forged callback must fail closed even when attacker's chat also hosts a session
        other_binding = ChannelBinding(
            channel_kind="fake",
            account_id="bot",
            chat_id="other-chat-999",
            thread_id=status_msg_id,
            root_message_id=status_msg_id,
            health_message_id=status_msg_id,
            capabilities={"status_card": True},
        )
        other_session = asyncio.run(
            orchestrator.start_session(other_binding, "antigravity_acp", "/tmp", _actor())
        )
        other_session.cached_title = "另一个群的话题"
        forged_ev = InboundEvent(
            event_id="ev-forged-chat",
            channel_kind="fake",
            account_id="bot",
            chat_id="other-chat-999",
            thread_id=status_msg_id,
            message_id=status_msg_id,
            root_message_id=status_msg_id,
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        res_forged = asyncio.run(
            orchestrator.handle_inbound_event(
                forged_ev, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertFalse(res_forged.accepted)
        self.assertEqual(other_session.cached_title, "另一个群的话题")

        # 2. Clicking edit_title on registered child /status card expands ONLY the child card
        open_child = InboundEvent(
            event_id="ev-child-open",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id=status_msg_id,
            message_id=status_msg_id,
            root_message_id=status_msg_id,
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        res_open = asyncio.run(
            orchestrator.handle_inbound_event(
                open_child, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_open.accepted)
        self.assertEqual(channel.sent_views[-1]["message_id"], status_msg_id)
        self.assertTrue(channel.sent_views[-1]["view"].get("editing_title"))
        # Root card edit lock is NOT engaged when editing on a child /status card
        self.assertFalse(orchestrator._is_title_editing(session.session_id))

        # 3. Cancel on child /status card restores only the child card
        cancel_child = InboundEvent(
            event_id="ev-child-cancel",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id=status_msg_id,
            message_id=status_msg_id,
            root_message_id=status_msg_id,
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "cancel_edit_title",
                "data": "cancel_edit_title",
                "value": {"action": "cancel_edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        res_cancel = asyncio.run(
            orchestrator.handle_inbound_event(
                cancel_child, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_cancel.accepted)
        self.assertEqual(channel.sent_views[-1]["message_id"], status_msg_id)
        self.assertFalse(channel.sent_views[-1]["view"].get("editing_title"))

        # 4. Save on child /status card patches BOTH root card AND child /status card
        before_save = len(channel.sent_views)
        save_child = InboundEvent(
            event_id="ev-child-save",
            channel_kind="fake",
            account_id="bot",
            chat_id="chat-1",
            thread_id=status_msg_id,
            message_id=status_msg_id,
            root_message_id=status_msg_id,
            sender_id="user-1",
            sender_display="User One",
            text="",
            callback={
                "token": "",
                "action": "save_title",
                "data": "save_title",
                "value": {"action": "save_title", "session_id": session.session_id},
                "form": {"title": "从底部状态卡改的新标题"},
            },
        )
        res_save = asyncio.run(
            orchestrator.handle_inbound_event(
                save_child, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_save.accepted)
        self.assertEqual(session.cached_title, "从底部状态卡改的新标题")
        self.assertEqual(session.title_source, "user_custom")
        edited_ids = [v["message_id"] for v in channel.sent_views[before_save:] if v.get("edited")]
        self.assertEqual(edited_ids, ["root-1", status_msg_id])
        self.assertEqual(channel.sent_views[-1]["view"]["title"], "从底部状态卡改的新标题")
        self.assertFalse(channel.sent_views[-1]["view"].get("editing_title"))

    def test_runtime_status_command_registers_child_card_with_edit_title_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "claude",
                    "LARK_ALLOWED_CHAT_IDS": "oc_123",
                    "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                    "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
                    "WALKCODE_CWD": tmp,
                }
            )
            runtime = ChannelNativeRuntime.from_config(
                cfg,
                lark_api=api,
                transports={
                    "claude_headless": FakeAgentTransport("claude_headless", _transport_caps())
                },
            )
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="claude",
                    payload={"session_id": "claude-status-1", "cwd": tmp, "prompt": "原始标题"},
                )
            )
            session = _only_session(runtime)
            root_id = session.channel_binding.root_message_id
            before_calls = len(api.calls)

            status_ev = {
                "header": {"event_id": "evt-status-1", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                    "message": {
                        "message_id": "om_status_cmd",
                        "root_id": root_id,
                        "chat_id": "oc_123",
                        "message_type": "text",
                        "content": '{"text": "/status"}',
                    },
                },
            }
            res = asyncio.run(runtime.process_channel_event(status_ev))
            self.assertTrue(res.accepted)
            send_calls = [p for m, p in api.calls[before_calls:] if m == "sendCard"]
            self.assertEqual(len(send_calls), 1)
            actions = send_calls[0]["view"].get("actions", [])
            edit_actions = [a for a in actions if a.get("action") == "edit_title"]
            self.assertEqual(len(edit_actions), 1)
            self.assertEqual(edit_actions[0].get("session_id"), session.session_id)
            tracked = session.channel_binding.capabilities.get("status_card_message_ids", [])
            self.assertEqual(len(tracked), 1)


class AutoTitleAndSilentCommandTests(unittest.TestCase):
    def test_session_title_event_updates_without_sealing_tool_burst_or_progress(self):
        clock = _Clock()
        channel = FakeChannelAdapter("fake", _channel_caps())
        transport = FakeAgentTransport(
            "antigravity_acp",
            _transport_caps(),
            scripted_events=[
                AgentEvent(AgentEventType.TOOL_STARTED, {"tool_id": "t1", "tool_name": "read_file", "summary": "a.py"}),
                AgentEvent(AgentEventType.SESSION_TITLE, {"title": "HomePC 休眠配置"}),
                AgentEvent(AgentEventType.TOOL_COMPLETED, {"tool_id": "t1", "tool_name": "read_file", "summary": "a.py"}),
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "搞定了"}),
            ],
        )
        saved = []
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={"antigravity_acp": transport},
            on_state_changed=lambda: saved.append(True),
            now=clock,
        )
        binding = _binding()
        binding.health_message_id = binding.root_message_id
        session = asyncio.run(
            orchestrator.start_session(binding, "antigravity_acp", "/tmp", _actor())
        )
        session.cached_title = "你说 HomePC 的话怎么休眠"
        session.title_source = "initial_user_input"
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="你说 HomePC 的话怎么休眠"),
                actor=_actor(),
                generation=session.generation,
            )
        )
        self.assertEqual(session.cached_title, "HomePC 休眠配置")
        self.assertEqual(session.title_source, "agent_summary")
        self.assertTrue(saved)
        # Tool burst was NOT split by SESSION_TITLE (only 1 non-edited tool_progress card sent)
        tool_sends = [
            v for v in channel.sent_views
            if v["view"].get("type") == "tool_progress" and not v.get("edited")
        ]
        self.assertEqual(len(tool_sends), 1)
        # Never posted a literal session.title debug bubble
        self.assertFalse(
            any(v["view"].get("type") == "unknown_event" for v in channel.sent_views)
        )

    def test_async_llm_summarizer_refines_once_and_respects_user_custom_race(self):
        async def _run():
            clock = _Clock()
            channel = FakeChannelAdapter("fake", _channel_caps())
            calls = []
            gate = asyncio.Event()

            async def _summarizer(*, user_text: str = "", assistant_text: str = "") -> str:
                calls.append((user_text, assistant_text))
                await gate.wait()
                return "企查查盈利分析"

            transport = FakeAgentTransport(
                "antigravity_acp",
                _transport_caps(),
                scripted_events=[AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "分析完毕"})],
            )
            saved = []
            orchestrator = Orchestrator(
                sessions=SessionRegistry(now=clock),
                interactions=InteractionStore(now=clock),
                outbox=DurableOutbox(now=clock),
                channels={"fake": channel},
                transports={"antigravity_acp": transport},
                on_state_changed=lambda: saved.append(True),
                title_summarizer=_summarizer,
                now=clock,
            )
            binding = _binding()
            binding.health_message_id = binding.root_message_id
            session = await orchestrator.start_session(binding, "antigravity_acp", "/tmp", _actor())
            session.cached_title = "深挖企查查的盈利模式是怎么做的"
            session.title_source = "initial_user_input"

            await orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="深挖企查查的盈利模式是怎么做的"),
                actor=_actor(),
                generation=session.generation,
            )
            self.assertEqual(len(orchestrator._title_summary_tasks), 1)
            gate.set()
            await asyncio.gather(*list(orchestrator._title_summary_tasks))
            self.assertEqual(session.cached_title, "企查查盈利分析")
            self.assertEqual(session.title_source, "llm_summary")
            self.assertEqual(len(calls), 1)
            self.assertTrue(saved)

            # Second turn does NOT re-invoke summarizer
            self.assertIsNone(
                orchestrator.schedule_llm_title_summary(session, assistant_text="又聊了一轮")
            )
            self.assertEqual(len(calls), 1)

            # Race test: user sets custom title while LLM summarizer is in flight ->
            # late llm_summary must NOT overwrite user_custom!
            gate2 = asyncio.Event()

            async def _slow_summarizer(*, user_text: str = "", assistant_text: str = "") -> str:
                await gate2.wait()
                return "迟到的模型总结"

            orchestrator.title_summarizer = _slow_summarizer
            binding2 = ChannelBinding(
                channel_kind="fake",
                account_id="bot",
                chat_id="chat-1",
                thread_id="topic-2",
                root_message_id="root-2",
                health_message_id="root-2",
                capabilities={"status_card": True},
            )
            session2 = await orchestrator.start_session(binding2, "antigravity_acp", "/tmp", _actor())
            session2.cached_title = "初始长标题"
            session2.title_source = "initial_user_input"
            task2 = orchestrator.schedule_llm_title_summary(session2, assistant_text="回答")
            self.assertIsNotNone(task2)
            ok, _, _ = await orchestrator.set_user_custom_title(session2, "手动锁定标题")
            self.assertTrue(ok)
            gate2.set()
            await task2
            self.assertEqual(session2.cached_title, "手动锁定标题")
            self.assertEqual(session2.title_source, "user_custom")

        asyncio.run(_run())

    def test_http_title_summarizer_against_local_loopback_server(self):
        import http.server
        import json
        import threading
        from walkcode.channel_native_runtime import _summarize_title_via_http

        received = {}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                received["path"] = self.path
                received["auth"] = self.headers.get("Authorization")
                length = int(self.headers.get("Content-Length", "0") or 0)
                received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                resp = json.dumps(
                    {"choices": [{"message": {"content": "「HomePC 远程休眠」。"}}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            title = asyncio.run(
                _summarize_title_via_http(
                    f"http://127.0.0.1:{port}/v1",
                    "sk-test-secret",
                    "gpt-4o-mini",
                    user_text="你说 HomePC 的话怎么配无操作自动休眠",
                    assistant_text="已配置好 systemd 休眠",
                )
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(received["path"], "/v1/chat/completions")
        self.assertEqual(received["auth"], "Bearer sk-test-secret")
        self.assertEqual(received["body"]["model"], "gpt-4o-mini")
        self.assertEqual(title, "HomePC 远程休眠")

    def test_silent_title_command_patches_root_without_reply_bubble(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "claude",
                    "LARK_ALLOWED_CHAT_IDS": "oc_123",
                    "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                    "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
                    "WALKCODE_CWD": tmp,
                }
            )
            runtime = ChannelNativeRuntime.from_config(
                cfg,
                lark_api=api,
                transports={
                    "claude_headless": FakeAgentTransport("claude_headless", _transport_caps())
                },
            )
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="claude",
                    payload={"session_id": "claude-cmd-1", "cwd": tmp, "prompt": "原始冗长标题"},
                )
            )
            session = _only_session(runtime)
            root_id = session.channel_binding.root_message_id
            # Mark stopped to verify /title works on stopped threads too
            session.status = "stopped"
            api.calls.clear()

            payload = {
                "header": {"event_id": "evt-title-1", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                    "message": {
                        "message_id": "om_cmd_1",
                        "root_id": root_id,
                        "chat_id": "oc_123",
                        "message_type": "text",
                        "content": '{"text": "/title 精简新标题"}',
                    },
                },
            }
            res = asyncio.run(runtime.process_channel_event(payload))
            self.assertTrue(res.accepted)
            self.assertEqual(res.reason, "title_updated")
            self.assertEqual(session.cached_title, "精简新标题")
            self.assertEqual(session.title_source, "user_custom")
            methods = [m for m, _ in api.calls]
            self.assertIn("editCard", methods)
            # Zero text reply bubbles! Only editCard + reaction
            self.assertNotIn("sendMessage", methods)
            self.assertNotIn("sendCard", methods)
            self.assertIn("reactMessage", methods)

    def test_claude_print_process_excluded_from_tui_hooks(self):
        from walkcode.channel_native.process_control import (
            _command_is_claude_print_process,
            _command_is_claude_tui_process,
        )
        from walkcode.channel_native.tui_hooks import _tui_hook_is_walkcode_headless_transport

        cmd = "claude -p --model haiku --no-session-persistence --output-format text hello"
        self.assertTrue(_command_is_claude_print_process(cmd))
        self.assertFalse(_command_is_claude_tui_process(cmd))
        self.assertTrue(
            _tui_hook_is_walkcode_headless_transport(
                "claude_headless", {"_walkcode_hook_process_tree": [cmd]}
            )
        )

    def test_title_summary_config_validation(self):
        from walkcode.channel_native import ChannelConfigError

        base = {
            "WALKCODE_CHANNEL": "lark",
            "LARK_APP_ID": "cli_x",
            "LARK_APP_SECRET": "s",
            "WALKCODE_AGENT": "antigravity",
        }
        cfg = ChannelNativeConfig.from_env(base)
        self.assertEqual(cfg.title_summary, "auto")
        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env({**base, "WALKCODE_TITLE_SUMMARY": "bogus"})
        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env({**base, "WALKCODE_TITLE_SUMMARY": "http"})
        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env({**base, "WALKCODE_TITLE_SUMMARY": "claude"})
        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env(
                {**base, "WALKCODE_TITLE_LLM_URL": "https://api.example.com/v1"}
            )
        valid_http = ChannelNativeConfig.from_env(
            {
                **base,
                "WALKCODE_TITLE_SUMMARY": "http",
                "WALKCODE_TITLE_LLM_URL": "https://api.example.com/v1",
                "WALKCODE_TITLE_LLM_MODEL": "gpt-4o-mini",
            }
        )
        self.assertEqual(valid_http.title_llm_model, "gpt-4o-mini")

    def test_codex_thread_name_updated_yields_session_title_without_splitting_deltas(self):
        client = _RealProtocolCodexClient(
            [
                _codex_delta("第一段"),
                {"method": "thread/name/updated", "params": {"threadId": "thread-1", "threadName": "Codex 精炼标题"}},
                _codex_delta("第二段"),
                _CODEX_TURN_COMPLETED,
            ]
        )
        transport = CodexAppServerTransport(client=client)
        clock = _Clock()
        channel = FakeChannelAdapter("fake", _channel_caps())
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={"codex_app_server": transport},
            now=clock,
        )
        binding = _binding()
        binding.health_message_id = binding.root_message_id
        session = asyncio.run(
            orchestrator.start_session(binding, "codex_app_server", "/tmp", _actor())
        )
        session.cached_title = "初始问题"
        session.title_source = "initial_user_input"
        asyncio.run(
            orchestrator.submit_user_input(
                session.session_id,
                TurnInput(text="初始问题"),
                actor=_actor(),
                generation=session.generation,
            )
        )
        self.assertEqual(session.cached_title, "Codex 精炼标题")
        self.assertEqual(session.title_source, "agent_summary")
        delta_views = [v["view"]["text"] for v in channel.sent_views if v["view"].get("type") == "turn_delta"]
        self.assertEqual(delta_views, ["第一段第二段"])

    def test_lark_live_caller_ack_callback_supports_custom_toast_and_error(self):
        from walkcode.channel_native.lark_live import AckRegistry, LarkLiveCaller

        registry = AckRegistry()
        caller = LarkLiveCaller(lambda op: {}, ack_registry=registry)

        fut_ok = registry.register("ev-ok")
        asyncio.run(
            caller("ackCallback", {"event_id": "lark:ev-ok", "message": "✅ 标题已更新", "ok": True})
        )
        self.assertEqual(
            fut_ok.result(timeout=1.0),
            {"toast": {"type": "success", "content": "✅ 标题已更新"}},
        )

        fut_err = registry.register("ev-err")
        asyncio.run(
            caller("ackCallback", {"event_id": "lark:ev-err", "message": "⚠️ 标题不能为空", "ok": False})
        )
        self.assertEqual(
            fut_err.result(timeout=1.0),
            {"toast": {"type": "error", "content": "⚠️ 标题不能为空"}},
        )

        # Inline card_view renders into P2CardActionTriggerResponse card={"type":"raw","data":...}
        fut_card = registry.register("ev-card")
        res_card = asyncio.run(
            caller(
                "ackCallback",
                {
                    "event_id": "lark:ev-card",
                    "message": "✏️ 请在卡片内输入新标题",
                    "ok": True,
                    "card_view": {
                        "type": "health",
                        "status": "idle",
                        "title": "原标题",
                        "session_id": "sess-1",
                        "editing_title": True,
                    },
                },
            )
        )
        self.assertTrue(res_card["resolved"])
        self.assertTrue(res_card["card_resolved"])
        resolved_payload = fut_card.result(timeout=1.0)
        self.assertEqual(
            resolved_payload["toast"],
            {"type": "success", "content": "✏️ 请在卡片内输入新标题"},
        )
        self.assertEqual(resolved_payload["card"]["type"], "raw")
        tags = [el.get("tag") for el in resolved_payload["card"]["data"]["elements"]]
        self.assertIn("form", tags)

        # Non-interactive card_view (degrades to post) reports card_resolved=False
        fut_non_card = registry.register("ev-non-card")
        res_non_card = asyncio.run(
            caller(
                "ackCallback",
                {
                    "event_id": "lark:ev-non-card",
                    "message": "ok",
                    "ok": True,
                    "card_view": {"type": "text", "text": "plain text"},
                },
            )
        )
        self.assertTrue(res_non_card["resolved"])
        self.assertFalse(res_non_card["card_resolved"])
        self.assertNotIn("card", fut_non_card.result(timeout=1.0))

        # AckRegistry TOCTOU race: resolve() wins right before discard() -> discard returns payload
        fut_raced = registry.register("ev-raced")
        self.assertTrue(
            registry.resolve(
                "ev-raced",
                {"toast": {"type": "success", "content": "ok"}, "card": {"type": "raw", "data": {}}},
            )
        )
        raced_payload = registry.discard("ev-raced", future=fut_raced)
        self.assertIsNotNone(raced_payload)
        self.assertIn("card", raced_payload)

        # AckRegistry TOCTOU race: discard() wins before resolve() -> resolve() returns False
        fut_timed_out = registry.register("ev-timed-out")
        self.assertIsNone(registry.discard("ev-timed-out", future=fut_timed_out))
        self.assertFalse(registry.resolve("ev-timed-out", {"toast": {"type": "success", "content": "late"}}))

    def test_lark_inline_callback_card_updates_atomically_without_inflight_patch(self):
        from walkcode.channel_native import InboundEvent, LarkChannelAdapter
        from walkcode.channel_native.lark_live import AckRegistry, LarkLiveCaller

        clock = _Clock()
        registry = AckRegistry()
        transport_ops = []

        def _transport(op):
            transport_ops.append(dict(op))
            return {"ok": True, "data": {"message_id": f"om_sent_{len(transport_ops)}"}}

        caller = LarkLiveCaller(_transport, ack_registry=registry)
        channel = LarkChannelAdapter(LarkBotApi(caller=caller))
        saved = []
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"lark": channel},
            transports={"antigravity_acp": FakeAgentTransport("antigravity_acp", _transport_caps())},
            on_state_changed=lambda: saved.append(True),
            now=clock,
        )
        binding = ChannelBinding(
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id="om_root_1",
            root_message_id="om_root_1",
            health_message_id="om_root_1",
            capabilities={"status_card": True},
        )
        session = asyncio.run(
            orchestrator.start_session(
                binding, "antigravity_acp", "/tmp", ActorRef("lark", "ou_1", "User")
            )
        )
        session.cached_title = "初始标题"
        session.title_source = "llm_summary"
        child_id = "om_status_1"
        orchestrator.register_status_card_message(session, child_id)
        transport_ops.clear()

        # 1. edit_title on child /status card: returns form inline via AckRegistry, ZERO PATCH!
        fut_open = registry.register("ev-open-child")
        ev_open = InboundEvent(
            event_id="lark:ev-open-child",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id=child_id,
            message_id=child_id,
            root_message_id=child_id,
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        res_open = asyncio.run(
            orchestrator.handle_inbound_event(
                ev_open, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_open.accepted)
        self.assertEqual(transport_ops, [])
        open_resp = fut_open.result(timeout=1.0)
        self.assertEqual(open_resp["toast"]["content"], "✏️ 请在卡片内输入新标题")
        self.assertEqual(open_resp["card"]["type"], "raw")
        self.assertIn("form", [el.get("tag") for el in open_resp["card"]["data"]["elements"]])

        # 2. save_title on child /status card: PATCHes ONLY root_message_id; child collapses inline!
        fut_save = registry.register("ev-save-child")
        ev_save = InboundEvent(
            event_id="lark:ev-save-child",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id=child_id,
            message_id=child_id,
            root_message_id=child_id,
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "save_title",
                "data": "save_title",
                "value": {"action": "save_title", "session_id": session.session_id},
                "form": {"title": "新标题A"},
            },
        )
        res_save = asyncio.run(
            orchestrator.handle_inbound_event(
                ev_save, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertTrue(res_save.accepted)
        self.assertEqual(session.cached_title, "新标题A")
        self.assertEqual(session.title_source, "user_custom")
        self.assertEqual([op["message_id"] for op in transport_ops], ["om_root_1"])
        save_resp = fut_save.result(timeout=1.0)
        self.assertEqual(save_resp["card"]["data"]["header"]["title"]["content"], "新标题A")
        self.assertNotIn("form", [el.get("tag") for el in save_resp["card"]["data"]["elements"]])

        # 3. edit_title + save_title on root card: BOTH inline via AckRegistry, ZERO PATCH!
        transport_ops.clear()
        fut_root_open = registry.register("ev-root-open")
        ev_root_open = InboundEvent(
            event_id="lark:ev-root-open",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id="om_root_1",
            message_id="om_root_1",
            root_message_id="om_root_1",
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        self.assertTrue(
            asyncio.run(
                orchestrator.handle_inbound_event(
                    ev_root_open, agent_transport_kind="antigravity_acp", cwd="/tmp"
                )
            ).accepted
        )
        self.assertEqual(transport_ops, [])
        self.assertTrue(orchestrator._is_title_editing(session.session_id))
        self.assertIn(
            "form",
            [el.get("tag") for el in fut_root_open.result(timeout=1.0)["card"]["data"]["elements"]],
        )

        fut_root_save = registry.register("ev-root-save")
        ev_root_save = InboundEvent(
            event_id="lark:ev-root-save",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id="om_root_1",
            message_id="om_root_1",
            root_message_id="om_root_1",
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "save_title",
                "data": "save_title",
                "value": {"action": "save_title", "session_id": session.session_id},
                "form": {"title": "新标题B"},
            },
        )
        self.assertTrue(
            asyncio.run(
                orchestrator.handle_inbound_event(
                    ev_root_save, agent_transport_kind="antigravity_acp", cwd="/tmp"
                )
            ).accepted
        )
        self.assertEqual(transport_ops, [])
        self.assertEqual(session.cached_title, "新标题B")
        self.assertFalse(orchestrator._is_title_editing(session.session_id))
        root_save_resp = fut_root_save.result(timeout=1.0)
        self.assertEqual(root_save_resp["card"]["data"]["header"]["title"]["content"], "新标题B")

        # 4. Timeout fallback: when AckRegistry future is already gone, falls back to PATCH cleanly
        transport_ops.clear()
        ev_timeout_open = InboundEvent(
            event_id="lark:ev-already-timed-out",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id=child_id,
            message_id=child_id,
            root_message_id=child_id,
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "edit_title",
                "data": "edit_title",
                "value": {"action": "edit_title", "session_id": session.session_id},
                "form": {},
            },
        )
        self.assertTrue(
            asyncio.run(
                orchestrator.handle_inbound_event(
                    ev_timeout_open, agent_transport_kind="antigravity_acp", cwd="/tmp"
                )
            ).accepted
        )
        self.assertEqual([op["kind"] for op in transport_ops], ["patch"])
        self.assertEqual([op["message_id"] for op in transport_ops], [child_id])

        # 5. Empty message_id must fail closed (never misclassified as root card)
        transport_ops.clear()
        ev_empty_mid = InboundEvent(
            event_id="lark:ev-empty-mid",
            channel_kind="lark",
            account_id="bot",
            chat_id="oc_1",
            thread_id="",
            message_id="",
            root_message_id="",
            sender_id="ou_1",
            sender_display="",
            text="",
            callback={
                "token": "",
                "action": "save_title",
                "data": "save_title",
                "value": {"action": "save_title", "session_id": session.session_id},
                "form": {"title": "不应生效"},
            },
        )
        res_empty = asyncio.run(
            orchestrator.handle_inbound_event(
                ev_empty_mid, agent_transport_kind="antigravity_acp", cwd="/tmp"
            )
        )
        self.assertFalse(res_empty.accepted)
        self.assertEqual(session.cached_title, "新标题B")
        self.assertEqual(transport_ops, [])

    def test_antigravity_acp_session_info_update_emits_session_title(self):
        from walkcode.channel_native.antigravity_transport import AntigravityAcpTransport

        class _FakeAcpClient:
            def __init__(self):
                self._queue = asyncio.Queue()
                self._queue.put_nowait(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "conv-1",
                            "update": {
                                "sessionUpdate": "session_info_update",
                                "title": "WalkCode 标题优化",
                            },
                        },
                    }
                )
                self._queue.put_nowait(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "conv-1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "完成"},
                            },
                        },
                    }
                )

            def queue_for(self, conv_id):
                return self._queue

            def set_session_message_callback(self, cb):
                pass

            async def start_request(self, method, params):
                fut = asyncio.get_running_loop().create_future()
                fut.set_result({"result": {"stopReason": "end_turn"}})
                return 1, fut

            async def request(self, method, params, **kwargs):
                if method == "session/new":
                    return {"sessionId": "conv-1"}
                return {}

        async def _run():
            transport = AntigravityAcpTransport(client=_FakeAcpClient())
            from walkcode.channel_native import LaunchSpec

            handle = await transport.launch(LaunchSpec(cwd="/tmp", session_id="s1"))
            await transport.submit_turn(handle, TurnInput(text="hi"), idempotency_key="k1")
            events = []
            async for ev in await transport.events(handle):
                events.append(ev)
                if ev.type == AgentEventType.TURN_COMPLETED:
                    break
            return events

        events = asyncio.run(_run())
        title_events = [e for e in events if e.type == AgentEventType.SESSION_TITLE]
        self.assertEqual(len(title_events), 1)
        self.assertEqual(title_events[0].payload["title"], "WalkCode 标题优化")

    def test_antigravity_tui_stop_pulls_cascade_summary_from_local_rpc(self):
        from walkcode.channel_native.antigravity_local_rpc import (
            AntigravityCascadeState,
            AntigravityLocalRpcEndpoint,
        )

        class _FakeAgyRpc:
            async def ainspect_cascade(self, cascade_id: str, **kwargs):
                return AntigravityCascadeState(
                    endpoint=AntigravityLocalRpcEndpoint(pid=123, http_port=9999, csrf_token="tok"),
                    cascade_id=cascade_id,
                    status="CASCADE_RUN_STATUS_IDLE",
                    step_count=4,
                    summary="HomePC 休眠排查",
                )

        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "antigravity",
                    "LARK_ALLOWED_CHAT_IDS": "oc_123",
                    "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
                    "WALKCODE_CWD": tmp,
                }
            )
            runtime = ChannelNativeRuntime.from_config(
                cfg,
                lark_api=api,
                transports={
                    "antigravity_acp": FakeAgentTransport("antigravity_acp", _transport_caps())
                },
                antigravity_local_rpc_client=_FakeAgyRpc(),
            )
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="antigravity",
                    payload={
                        "session_id": "12345678-1234-1234-1234-123456789abc",
                        "cwd": tmp,
                        "prompt": "你说 HomePC 怎么配休眠啊",
                    },
                )
            )
            session = _only_session(runtime)
            self.assertEqual(session.cached_title, "你说 HomePC 怎么配休眠啊")
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="Stop",
                    agent="antigravity",
                    payload={
                        "session_id": "12345678-1234-1234-1234-123456789abc",
                        "cwd": tmp,
                        "last_assistant_message": "搞定了",
                    },
                )
            )
            self.assertEqual(session.cached_title, "HomePC 休眠排查")
            self.assertEqual(session.title_source, "agent_summary")

    def test_title_command_edge_cases_and_custom_title_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _TitleLarkApi()
            cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "claude",
                    "LARK_ALLOWED_CHAT_IDS": "oc_123",
                    "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                    "WALKCODE_STATE_PATH": str(Path(tmp) / "state.json"),
                    "WALKCODE_CWD": tmp,
                }
            )
            runtime = ChannelNativeRuntime.from_config(
                cfg,
                lark_api=api,
                transports={
                    "claude_headless": FakeAgentTransport("claude_headless", _transport_caps())
                },
            )
            # 1. /title outside any thread -> NOT_FOUND with hint reply
            outside = {
                "header": {"event_id": "evt-out", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                    "message": {
                        "message_id": "om_out",
                        "chat_id": "oc_123",
                        "message_type": "text",
                        "content": '{"text": "/title 外部标题"}',
                    },
                },
            }
            res_out = asyncio.run(runtime.process_channel_event(outside))
            self.assertFalse(res_out.accepted)
            self.assertEqual(api.calls[-1][0], "sendMessage")

            # Create a session thread
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="UserPromptSubmit",
                    agent="claude",
                    payload={"session_id": "claude-edge-1", "cwd": tmp, "prompt": "原始标题"},
                )
            )
            session = _only_session(runtime)
            root_id = session.channel_binding.root_message_id
            api.calls.clear()

            # 2. /title with no args -> replies with current title
            show = {
                "header": {"event_id": "evt-show", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                    "message": {
                        "message_id": "om_show",
                        "root_id": root_id,
                        "chat_id": "oc_123",
                        "message_type": "text",
                        "content": '{"text": "/title"}',
                    },
                },
            }
            res_show = asyncio.run(runtime.process_channel_event(show))
            self.assertTrue(res_show.accepted)
            self.assertIn("原始标题", api.calls[-1][1]["text"])

            # 3. /title <new> -> persists user_custom across reload and resists auto refresh
            rename = {
                "header": {"event_id": "evt-ren", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_id": {"open_id": "ou_owner"}, "sender_type": "user"},
                    "message": {
                        "message_id": "om_ren",
                        "root_id": root_id,
                        "chat_id": "oc_123",
                        "message_type": "text",
                        "content": '{"text": "/title 持久化锁定标题"}',
                    },
                },
            }
            self.assertTrue(asyncio.run(runtime.process_channel_event(rename)).accepted)
            reloaded = JsonFileStateStore(str(Path(tmp) / "state.json")).load().sessions.get(session.session_id)
            self.assertEqual(reloaded.cached_title, "持久化锁定标题")
            self.assertEqual(reloaded.title_source, "user_custom")

    def test_http_url_query_preservation_redirect_refusal_and_repr_secret_hiding(self):
        from walkcode.channel_native_runtime import (
            _build_title_summarizer,
            _scrub_secret_from_text,
            _title_chat_completions_url,
        )

        self.assertEqual(
            _title_chat_completions_url("https://example.openai.azure.com/openai/deployments/m?api-version=2024-06-01"),
            "https://example.openai.azure.com/openai/deployments/m/chat/completions?api-version=2024-06-01",
        )
        self.assertEqual(
            _title_chat_completions_url("https://api.example.com/v1/chat/completions"),
            "https://api.example.com/v1/chat/completions",
        )
        scrubbed = _scrub_secret_from_text(
            "HTTPError key=sk-secret-999 at https://u:pw@host/v1?api-key=abc",
            api_key="sk-secret-999",
            url="https://u:pw@host/v1?api-key=abc",
        )
        self.assertNotIn("sk-secret-999", scrubbed)
        self.assertNotIn("pw", scrubbed)
        self.assertNotIn("api-key=abc", scrubbed)

        cfg = ChannelNativeConfig.from_env(
            {
                "WALKCODE_CHANNEL": "lark",
                "LARK_APP_ID": "cli_x",
                "LARK_APP_SECRET": "s",
                "WALKCODE_AGENT": "claude",
                "WALKCODE_TITLE_SUMMARY": "off",
                "WALKCODE_TITLE_LLM_URL": "https://api.example.com/v1",
                "WALKCODE_TITLE_LLM_API_KEY": "sk-super-secret",
            }
        )
        self.assertNotIn("sk-super-secret", repr(cfg))
        self.assertIsNone(_build_title_summarizer(cfg))

        claude_cfg = ChannelNativeConfig.from_env(
            {
                "WALKCODE_CHANNEL": "lark",
                "LARK_APP_ID": "cli_x",
                "LARK_APP_SECRET": "s",
                "WALKCODE_AGENT": "claude",
                "WALKCODE_TITLE_SUMMARY": "claude",
            }
        )
        self.assertIsNone(_build_title_summarizer(claude_cfg, custom_transports=True))
        self.assertIsNotNone(_build_title_summarizer(claude_cfg, custom_transports=False))

    def test_root_demotion_omits_edit_title_on_fallback_child_card(self):
        clock = _Clock()
        channel = _PermanentEditFailureChannel("fake", _channel_caps())
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"fake": channel},
            transports={"antigravity_acp": FakeAgentTransport("antigravity_acp", _transport_caps())},
            now=clock,
        )
        binding = _binding()
        binding.health_message_id = binding.root_message_id
        session = asyncio.run(
            orchestrator.start_session(binding, "antigravity_acp", "/tmp", _actor())
        )
        asyncio.run(orchestrator.refresh_session_status_card(session))
        self.assertEqual(channel.sends, 1)
        child_actions = [a.get("action") for a in channel.sent_views[-1]["view"].get("actions", [])]
        self.assertNotIn("edit_title", child_actions)

    def test_antigravity_print_title_summarizer_runs_and_cleans_up_conversation(self):
        import io
        import json
        import os
        import stat
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from walkcode.channel_native import ChannelConfigError
        from walkcode.channel_native.process_control import (
            _command_is_antigravity_print_process,
            _command_is_antigravity_tui_process,
        )
        from walkcode.channel_native_runtime import (
            _build_title_summarizer,
            _cleanup_antigravity_conversation,
            _parse_antigravity_print_json,
            _summarize_title_via_antigravity_cli,
            run_native_cli,
        )

        # 1. Parser supports noisy single-line JSON, multi-line JSON, and stream-json NDJSON
        cid, resp = _parse_antigravity_print_json(
            'some log line\n{"conversation_id":"conv-abc-123","status":"SUCCESS","response":"「HomePC 自动休眠」\\n"}'
        )
        self.assertEqual(cid, "conv-abc-123")
        self.assertIn("HomePC 自动休眠", resp)
        cid_pretty, resp_pretty = _parse_antigravity_print_json(
            '{\n  "conversation_id": "conv-pretty-1",\n  "status": "SUCCESS",\n  "response": "多行标题"\n}'
        )
        self.assertEqual((cid_pretty, resp_pretty), ("conv-pretty-1", "多行标题"))
        cid_stream, resp_stream = _parse_antigravity_print_json(
            '{"event":"init","conversation_id":"conv-stream-1"}\n'
            '{"unrelated": true}\n'
            '{"event":"result","result":{"conversation_id":"conv-stream-1","status":"SUCCESS","response":"流式标题\\n"}}'
        )
        self.assertEqual((cid_stream, resp_stream), ("conv-stream-1", "流式标题\n"))
        cid_err, resp_err = _parse_antigravity_print_json(
            '{"conversation_id":"conv-err-1","status":"ERROR","response":"should ignore"}'
        )
        self.assertEqual(cid_err, "conv-err-1")
        self.assertEqual(resp_err, "")

        # 2. Fake agy binary verifies locked isolation flags, stream-json, and guaranteed cleanup
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "invocations.jsonl"
            fake_agy = Path(tmp) / "agy"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys, time\n"
                f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'suppress': os.environ.get('WALKCODE_SUPPRESS_HOOKS', '')}) + '\\n')\n"
                "if len(sys.argv) >= 3 and sys.argv[1] == 'conversations' and sys.argv[2] == 'clean':\n"
                "    if sys.argv[-1] == 'fail-clean':\n"
                "        sys.exit(2)\n"
                "    print('Deleted 1 conversation(s)')\n"
                "    sys.exit(0)\n"
                "if 'TIMEOUT_TEST' in ' '.join(sys.argv):\n"
                "    print(json.dumps({'event': 'init', 'conversation_id': 'tmp-timeout-77'}), flush=True)\n"
                "    time.sleep(30)\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'tmp-conv-99'}), flush=True)\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'tmp-conv-99', 'status': 'SUCCESS', 'response': 'HomePC 远程休眠\\n'}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

            title = asyncio.run(
                _summarize_title_via_antigravity_cli(
                    {"cli_path": str(fake_agy)},
                    user_text="你说 HomePC 怎么自动休眠",
                    assistant_text="已经配好 systemd 休眠",
                )
            )
            self.assertEqual(title, "HomePC 远程休眠")
            invocations = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(invocations), 2)
            argv0 = invocations[0]["argv"]
            self.assertIn("--no-server", argv0)
            self.assertIn("--sandbox", argv0)
            self.assertIn("--settings", argv0)
            self.assertIn("stream-json", argv0)
            self.assertIn("--model", argv0)
            self.assertIn("gemini-helium-low", argv0)
            self.assertIn("--disable-slash-commands", argv0)
            self.assertEqual(invocations[0]["suppress"], "1")
            self.assertNotEqual(invocations[0]["cwd"], os.getcwd())
            self.assertEqual(
                invocations[1]["argv"],
                ["conversations", "clean", "--yes", "tmp-conv-99"],
            )

            # 3. Leading-dash conv_id is rejected (no option injection)
            log_path.write_text("", encoding="utf-8")
            asyncio.run(
                _cleanup_antigravity_conversation(
                    str(fake_agy), "--older-than", env=dict(os.environ)
                )
            )
            self.assertEqual(log_path.read_text(encoding="utf-8"), "")

            # 4. Non-zero exit from conversations clean raises so degrade logs fire
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    _cleanup_antigravity_conversation(
                        str(fake_agy), "fail-clean", env=dict(os.environ)
                    )
                )

            # 5. Timeout after stream-json init STILL cleans up tmp-timeout-77
            log_path.write_text("", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    _summarize_title_via_antigravity_cli(
                        {"cli_path": str(fake_agy)},
                        user_text="TIMEOUT_TEST",
                        timeout=0.3,
                    )
                )
            after_timeout = [
                json.loads(line)["argv"]
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertIn(["conversations", "clean", "--yes", "tmp-timeout-77"], after_timeout)

            # Config & builder checks (including leftover URL without model in antigravity mode)
            agy_cfg = ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "antigravity",
                    "WALKCODE_ANTIGRAVITY_CLI_PATH": str(fake_agy),
                    "WALKCODE_TITLE_SUMMARY": "agy",
                    "WALKCODE_TITLE_LLM_URL": "https://leftover.example.com/v1",
                }
            )
            self.assertEqual(agy_cfg.title_summary, "antigravity")
            self.assertIsNotNone(_build_title_summarizer(agy_cfg, custom_transports=False))
            self.assertIsNone(_build_title_summarizer(agy_cfg, custom_transports=True))

        # antigravity mode rejected on non-antigravity agent
        with self.assertRaises(ChannelConfigError):
            ChannelNativeConfig.from_env(
                {
                    "WALKCODE_CHANNEL": "lark",
                    "LARK_APP_ID": "cli_x",
                    "LARK_APP_SECRET": "s",
                    "WALKCODE_AGENT": "claude",
                    "WALKCODE_TITLE_SUMMARY": "antigravity",
                }
            )
        # Process matcher covers print mode AND excludes `agy server` from TUI classification
        self.assertTrue(_command_is_antigravity_print_process("agy --model gemini-helium-low -p hello"))
        self.assertTrue(_command_is_antigravity_print_process("agy --model gemini-helium-low -p=hello"))
        self.assertFalse(_command_is_antigravity_tui_process("agy server run"))
        self.assertFalse(_command_is_antigravity_tui_process("agy agentview"))

        # WALKCODE_SUPPRESS_HOOKS=1 short-circuits `walkcode native hook` with fail-open JSON
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"WALKCODE_SUPPRESS_HOOKS": "1"}):
            with mock.patch("sys.stdout", buf):
                run_native_cli(
                    SimpleNamespace(
                        native_command="hook",
                        agent="antigravity",
                        hook_type="Stop",
                        defer=True,
                        gate=False,
                    )
                )
        self.assertEqual(json.loads(buf.getvalue().strip()), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
