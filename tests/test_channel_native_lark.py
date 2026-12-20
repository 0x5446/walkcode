import asyncio
import contextlib
import io
import json
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from walkcode.channel_native import (
    AgentEvent,
    AgentEventType,
    BlockedReason,
    ChannelNativeConfig,
    DurableOutbox,
    FakeAgentTransport,
    InteractionStore,
    LarkBotApi,
    LarkChannelAdapter,
    Orchestrator,
    SessionRegistry,
    TransportCapabilities,
)
from walkcode.channel_native_runtime import ChannelNativeRuntime
from walkcode import channel_native_runtime as runtime_module


class _Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class _FakeLarkApi(LarkBotApi):
    def __init__(self):
        self.calls = []
        super().__init__(caller=self._call)

    async def _call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True, "data": {"message_id": f"lark-msg-{len(self.calls)}"}}


def _sent_text(api) -> str:
    return "\n".join(payload["text"] for method, payload in api.calls if method in {"sendMessage", "sendCard"})


def _transport_caps() -> TransportCapabilities:
    return TransportCapabilities(
        structured_input=True,
        structured_output=True,
        permission_callback=True,
        ask_user_question=True,
        set_model=True,
        resume_after_complete=True,
        external_tui_takeover=False,
    )


class LarkAdapterTests(unittest.TestCase):
    def test_parse_thread_text_message(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-1",
                "event": {
                    "message": {
                        "message_id": "om_msg",
                        "root_id": "om_root",
                        "chat_id": "oc_chat",
                        "content": "{\"text\":\"hello lark\"}",
                    },
                    "sender": {
                        "sender_id": {"open_id": "ou_user"},
                        "sender_type": "user",
                    },
                },
            }
        )

        self.assertEqual(event.event_id, "lark:evt-1")
        self.assertEqual(event.channel_kind, "lark")
        self.assertEqual(event.chat_id, "oc_chat")
        self.assertEqual(event.thread_id, "om_root")
        self.assertEqual(event.root_message_id, "om_root")
        self.assertEqual(event.message_id, "om_msg")
        self.assertEqual(event.sender_id, "ou_user")
        self.assertEqual(event.text, "hello lark")

    def test_parse_post_message_extracts_caption_and_image(self):
        # msg_type=post is how mobile Feishu sends "image + caption" as one
        # message; prose and image keys are nested in paragraph segments.
        # Deliberately uses the "msg_type" field name (the incident shape),
        # not "message_type" — both aliases must stay supported.
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-post",
                "event": {
                    "message": {
                        "message_id": "om_post",
                        "root_id": "om_root",
                        "chat_id": "oc_chat",
                        "msg_type": "post",
                        "content": json.dumps(
                            {
                                "title": "",
                                "content": [
                                    [{"tag": "img", "image_key": "img_v3_key"}],
                                    [{"tag": "text", "text": "这个难道不是低劣ocr污染训练集导致吗"}],
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        self.assertEqual(event.text, "这个难道不是低劣ocr污染训练集导致吗")
        self.assertEqual(
            [(a.source_id, a.mime, a.source_message_id) for a in event.attachments],
            [("img_v3_key", "image/*", "om_post")],
        )

    def test_parse_post_message_title_links_mentions_and_media(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-post-rich",
                "event": {
                    "message": {
                        "message_id": "om_post",
                        "chat_id": "oc_chat",
                        "message_type": "post",
                        "content": json.dumps(
                            {
                                "title": "发布计划",
                                "content": [
                                    [
                                        {"tag": "text", "text": "看下 "},
                                        {"tag": "a", "text": "这个文档", "href": "https://example.com/doc"},
                                        {"tag": "at", "user_id": "ou_bob", "user_name": "Bob"},
                                    ],
                                    [{"tag": "hr"}],
                                    [{"tag": "media", "file_key": "file_v3_key", "image_key": "img_cover"}],
                                    [{"tag": "code_block", "language": "python", "text": "print(1)"}],
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        self.assertEqual(
            event.text,
            "发布计划\n看下 这个文档 (https://example.com/doc)@Bob\nprint(1)",
        )
        self.assertEqual(
            [(a.source_id, a.mime, a.source_message_id) for a in event.attachments],
            [("file_v3_key", "", "om_post")],
        )

    def test_parse_post_image_only_message_is_not_empty(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-post-img",
                "event": {
                    "message": {
                        "message_id": "om_post",
                        "chat_id": "oc_chat",
                        "message_type": "post",
                        "content": json.dumps(
                            {
                                "title": "",
                                "content": [
                                    [
                                        {"tag": "img", "image_key": "img_key_1"},
                                        {"tag": "img", "image_key": "img_key_2"},
                                    ]
                                ],
                            }
                        ),
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        self.assertEqual(event.text, "")
        self.assertEqual(
            [a.source_id for a in event.attachments], ["img_key_1", "img_key_2"]
        )

    def test_parse_post_locale_wrapped_body(self):
        # The send-side API (and legacy events) wrap the post body under a
        # locale key; receiving that shape must not parse to empty either.
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-post-locale",
                "event": {
                    "message": {
                        "message_id": "om_post",
                        "chat_id": "oc_chat",
                        "message_type": "post",
                        "content": json.dumps(
                            {
                                "zh_cn": {
                                    "title": "标题",
                                    "content": [
                                        [{"tag": "img", "image_key": "img_locale_key"}],
                                        [{"tag": "text", "text": "带语言层的正文"}],
                                    ],
                                }
                            },
                            ensure_ascii=False,
                        ),
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        self.assertEqual(event.text, "标题\n带语言层的正文")
        self.assertEqual([a.source_id for a in event.attachments], ["img_locale_key"])

    def test_parse_post_malformed_segments_are_tolerated(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-post-bad",
                "event": {
                    "message": {
                        "message_id": "om_post",
                        "chat_id": "oc_chat",
                        "message_type": "post",
                        "content": json.dumps(
                            {
                                "title": "",
                                "content": [
                                    "not-a-paragraph",
                                    [{"tag": "text", "text": "正常段"}, "not-a-segment", 42],
                                    {"tag": "img", "image_key": "ignored"},
                                    [{"tag": "img", "image_key": "img_ok"}],
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        self.assertEqual(event.text, "正常段")
        self.assertEqual([a.source_id for a in event.attachments], ["img_ok"])

    def test_parse_post_attachments_are_capped_with_trace(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        cap = LarkChannelAdapter._MAX_POST_ATTACHMENTS
        paragraphs = [[{"tag": "img", "image_key": f"img_{i}"}] for i in range(cap + 2)]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            event = adapter.parse_event(
                {
                    "event_id": "evt-post-flood",
                    "event": {
                        "message": {
                            "message_id": "om_post",
                            "chat_id": "oc_chat",
                            "message_type": "post",
                            "content": json.dumps({"title": "", "content": paragraphs}),
                        },
                        "sender": {"sender_id": {"open_id": "ou_user"}},
                    },
                }
            )

        self.assertEqual(len(event.attachments), cap)
        self.assertEqual(event.attachments[-1].source_id, f"img_{cap - 1}")
        self.assertIn("walkcode degrade=post_attachments_truncated", stderr.getvalue())
        # Truncation is surfaced to the agent/user via the turn text, not
        # only the operator log.
        self.assertIn(f"共 {cap + 2} 个附件", event.text)
        self.assertIn(f"仅保留前 {cap} 个", event.text)

    def test_parse_card_callback_short_token(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-2",
                "event": {
                    "message_id": "om_card",
                    "chat_id": "oc_chat",
                    "open_id": "ou_user",
                    "action": {"value": {"token": "short-token", "action": "allow"}},
                },
            }
        )

        self.assertEqual(event.callback["token"], "short-token")
        self.assertEqual(event.callback["action"], "allow")
        self.assertEqual(event.message_id, "om_card")

    def test_parse_form_submit_callback_carries_form_values(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        event = adapter.parse_event(
            {
                "event_id": "evt-form",
                "event": {
                    "message_id": "om_card",
                    "chat_id": "oc_chat",
                    "open_id": "ou_user",
                    "action": {
                        "value": {"token": "tok-submit", "action": "submit_all"},
                        "form_value": {"q0": "1", "q1": ["0", "1"], "q0_other": "text"},
                    },
                },
            }
        )

        self.assertEqual(event.callback["token"], "tok-submit")
        self.assertEqual(
            event.callback["form"], {"q0": "1", "q1": ["0", "1"], "q0_other": "text"}
        )

    def test_send_interaction_view_uses_card_call(self):
        api = _FakeLarkApi()
        adapter = LarkChannelAdapter(api)

        message_id = asyncio.run(
            adapter.send_view(
                binding=adapter.binding_for("oc_chat", "om_root"),
                view_model={"type": "permission_prompt", "text": "Approve?"},
            )
        )

        self.assertEqual(message_id, "lark-msg-1")
        self.assertEqual(api.calls[0][0], "sendCard")
        self.assertEqual(api.calls[0][1]["chat_id"], "oc_chat")
        self.assertEqual(api.calls[0][1]["root_id"], "om_root")

    # Real magic bytes per format; Lark image resources come back with no
    # file_name and only an "image/*" placeholder mime, so the suffix must be
    # sniffed from content or agents choke on the opaque ".img" extension.
    _IMAGE_SAMPLES = (
        (b"\xff\xd8\xff\xe0" + b"\x00" * 16, ".jpg", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, ".png", "image/png"),
        (b"GIF87a" + b"\x00" * 16, ".gif", "image/gif"),
        (b"GIF89a" + b"\x00" * 16, ".gif", "image/gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 8, ".webp", "image/webp"),
        (b"II*\x00" + b"\x00" * 16, ".tiff", "image/tiff"),
        (b"MM\x00*" + b"\x00" * 16, ".tiff", "image/tiff"),
        # ftyp majors that name the codec directly.
        (b"\x00\x00\x00\x18ftypheic" + b"\x00" * 12, ".heic", "image/heic"),
        (b"\x00\x00\x00\x18ftypheix" + b"\x00" * 12, ".heic", "image/heic"),
        (b"\x00\x00\x00\x18ftypavif" + b"\x00" * 12, ".avif", "image/avif"),
        (b"\x00\x00\x00\x18ftypavis" + b"\x00" * 12, ".avif", "image/avif"),
        # Generic HEIF major (mif1): the codec hides in the compatible-brand
        # list — box size 0x1c = 28 covers brands mif1, avif, heic.
        (b"\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00mif1avifheic", ".avif", "image/avif"),
        (b"\x00\x00\x00\x1cftypmsf1\x00\x00\x00\x00msf1heicavif", ".heic", "image/heic"),
        (b"\x00\x00\x01\x00\x01\x00" + b"\x00" * 16, ".ico", "image/x-icon"),
        (b"BM\x9a\x00\x00\x00\x00\x00\x00\x00\x36\x00\x00\x00", ".bmp", "image/bmp"),
    )

    def test_sniff_image_type_maps_content_to_suffix_and_mime(self):
        for content, suffix, mime in self._IMAGE_SAMPLES:
            with self.subTest(suffix=suffix, mime=mime, head=content[:16]):
                self.assertEqual(
                    LarkChannelAdapter._sniff_image_type(content), (suffix, mime)
                )
                self.assertEqual(
                    LarkChannelAdapter._download_suffix({}, "image/*", content), suffix
                )

    def test_sniff_image_type_negative_and_boundary_cases(self):
        cases = (
            b"",
            b"\x89PN",  # truncated PNG magic
            b"\xff\xd8",  # truncated JPEG magic
            b"RIFF\x24\x00\x00\x00WEB",  # truncated WebP header
            b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 12,  # video container brand
            b"\x00\x00\x00\x14ftypmif1\x00\x00\x00\x00",  # generic HEIF, no codec brand
            b"\x00\x00\x00\x18ftyp",  # ftyp box cut off before the major brand
            b"GIF88a" + b"\x00" * 16,  # unknown GIF version
            b"definitely not an image",
        )
        for content in cases:
            with self.subTest(head=content[:16]):
                self.assertIsNone(LarkChannelAdapter._sniff_image_type(content))

    def test_download_suffix_prefers_file_name_over_sniffing(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        self.assertEqual(
            LarkChannelAdapter._download_suffix({"file_name": "photo.jpeg"}, "image/*", png),
            ".jpeg",
        )

    def test_resolve_download_type_file_name_wins_wholesale(self):
        # A sender-provided file name must win for BOTH suffix and mime:
        # rewriting the mime against the kept ".jpeg" path would produce
        # contradictory attachment metadata.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        suffix, mime = LarkChannelAdapter._resolve_download_type(
            {"file_name": "photo.jpeg"}, "image/*", png
        )
        self.assertEqual(suffix, ".jpeg")
        self.assertEqual(mime, "image/*")

    def test_resolve_download_type_keeps_concrete_inbound_mime(self):
        # Only the "image/*" placeholder is upgraded; concrete sender-provided
        # mimes (file/media messages) are metadata we pass through untouched.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        suffix, mime = LarkChannelAdapter._resolve_download_type({}, "image/jpeg", png)
        self.assertEqual(suffix, ".png")
        self.assertEqual(mime, "image/jpeg")

    def test_download_suffix_unrecognized_content_keeps_fallbacks(self):
        junk = b"definitely not an image"
        self.assertEqual(LarkChannelAdapter._download_suffix({}, "image/*", junk), ".img")
        self.assertEqual(
            LarkChannelAdapter._download_suffix({}, "application/pdf", junk), ".pdf"
        )
        self.assertEqual(LarkChannelAdapter._download_suffix({}, "", junk), "")
        self.assertEqual(LarkChannelAdapter._download_suffix({}, "image/*", b""), ".img")

    def test_download_suffix_weak_bmp_prefix_is_not_enough(self):
        # "BM" alone (reserved header bytes non-zero) must not classify as BMP.
        self.assertEqual(
            LarkChannelAdapter._download_suffix(
                {}, "", b"BMW is a car maker, not a bitmap"
            ),
            "",
        )

    def test_download_attachment_saves_sniffed_suffix_and_mime(self):
        from walkcode.channel_native import AttachmentRef

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        adapter = LarkChannelAdapter(
            LarkBotApi(caller=lambda method, payload: {"content": png, "file_name": ""})
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict("os.environ", {"WALKCODE_DOWNLOAD_DIR": tmp_dir}):
                downloaded = asyncio.run(
                    adapter.download_attachment(
                        AttachmentRef(
                            source_id="img_v3_key",
                            mime="image/*",
                            source_message_id="om_img",
                        )
                    )
                )
            self.assertTrue(downloaded.local_path.endswith(".png"))
            self.assertEqual(downloaded.mime, "image/png")
            self.assertEqual(Path(downloaded.local_path).read_bytes(), png)

    def test_download_attachment_unknown_bytes_keep_img_fallback(self):
        from walkcode.channel_native import AttachmentRef

        adapter = LarkChannelAdapter(
            LarkBotApi(caller=lambda method, payload: {"content": b"mystery", "file_name": ""})
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            stderr = io.StringIO()
            with mock.patch.dict("os.environ", {"WALKCODE_DOWNLOAD_DIR": tmp_dir}):
                with contextlib.redirect_stderr(stderr):
                    downloaded = asyncio.run(
                        adapter.download_attachment(
                            AttachmentRef(
                                source_id="img_v3_key",
                                mime="image/*",
                                source_message_id="om_img",
                            )
                        )
                    )
            self.assertTrue(downloaded.local_path.endswith(".img"))
            self.assertEqual(downloaded.mime, "image/*")
            # The silent-degradation path must leave a trace: an unidentified
            # image falling back to ".img" is the exact failure the sniffer
            # exists to eliminate.
            self.assertIn("degrade=lark_image_sniff_failed", stderr.getvalue())
            self.assertIn("message_id=om_img", stderr.getvalue())


class LarkOrchestratorTests(unittest.TestCase):
    def test_thread_text_creates_session_and_submits_to_agent_transport(self):
        clock = _Clock()
        api = _FakeLarkApi()
        channel = LarkChannelAdapter(api)
        transport = FakeAgentTransport(
            "fake-transport",
            _transport_caps(),
            scripted_events=[AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "done"})],
        )
        orchestrator = Orchestrator(
            sessions=SessionRegistry(now=clock),
            interactions=InteractionStore(now=clock),
            outbox=DurableOutbox(now=clock),
            channels={"lark": channel},
            transports={"fake-transport": transport},
            now=clock,
        )
        event = channel.parse_event(
            {
                "event_id": "evt-1",
                "event": {
                    "message": {
                        "message_id": "om_msg",
                        "root_id": "om_root",
                        "chat_id": "oc_chat",
                        "content": "{\"text\":\"run tests\"}",
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )

        result = asyncio.run(
            orchestrator.handle_inbound_event(
                event,
                agent_transport_kind="fake-transport",
                cwd="/tmp/project",
            )
        )

        self.assertTrue(result.accepted)
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])
        self.assertIn("done", _sent_text(channel.api))


class InboundMessageTypeTests(unittest.TestCase):
    def test_lark_shape_reports_message_type(self):
        inbound = SimpleNamespace(
            raw={"event": {"message": {"message_type": "share_chat"}}}
        )
        self.assertEqual(runtime_module._inbound_message_type(inbound), "share_chat")

    def test_lark_msg_type_alias_is_supported(self):
        inbound = SimpleNamespace(raw={"event": {"message": {"msg_type": "post"}}})
        self.assertEqual(runtime_module._inbound_message_type(inbound), "post")

    def test_unknown_shape_reports_empty(self):
        self.assertEqual(runtime_module._inbound_message_type(SimpleNamespace(raw=None)), "")


class _LarkRuntimeHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _runtime(self, api=None, env_extra=None, scripted_events=None):
        env = {
            "WALKCODE_CHANNEL": "lark",
            "LARK_APP_ID": "app-id",
            "LARK_APP_SECRET": "secret",
            "WALKCODE_AGENT": "claude",
            "WALKCODE_PROFILE": "work",
            "WALKCODE_STATE_PATH": str(Path(self._tmp.name) / "state.json"),
            "WALKCODE_CWD": self._tmp.name,
        }
        env.update(env_extra or {})
        api = api or _FakeLarkApi()
        transport = FakeAgentTransport(
            "claude_headless",
            _transport_caps(),
            scripted_events=scripted_events
            or [AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "done"})],
        )
        runtime = ChannelNativeRuntime.from_config(
            ChannelNativeConfig.from_env(env),
            lark_api=api,
            transports={"claude_headless": transport},
        )
        return runtime, api, transport

    @staticmethod
    def _message_payload(event_id="evt-1", chat_id="oc_chat", text="run tests", root_id="", sender="ou_user", message_id="om_msg"):
        return {
            "event_id": event_id,
            "event": {
                "message": {
                    "message_id": message_id,
                    "root_id": root_id,
                    "chat_id": chat_id,
                    "content": json.dumps({"text": text}),
                },
                "sender": {"sender_id": {"open_id": sender}},
            },
        }


class DeferredHookSaveFailureTests(_LarkRuntimeHarness):
    def test_hook_is_not_archived_while_the_state_save_keeps_failing(self):
        # A disk that will not take the state file is not a bad event: the
        # hook must stay queued past the bad-event budget and be consumed
        # once saving works again.
        from walkcode import channel_native_runtime as runtime_module
        from walkcode.channel_native import SubmitResult

        runtime, _api, _transport = self._runtime()
        qdir = runtime._tui_hook_queue_dir
        qdir.mkdir(parents=True, exist_ok=True)
        hook = qdir / "00-hook.json"
        hook.write_text(
            json.dumps(
                {
                    "created_at": time.time(),
                    "hook_type": "SessionStart",
                    "agent": "claude",
                    "payload": {"session_id": "11111111-2222-3333-4444-555555555555", "cwd": "/tmp"},
                }
            ),
            encoding="utf-8",
        )
        disk_full = {"on": True}

        async def process(*, hook_type, agent, payload):
            if disk_full["on"]:
                runtime.state_store.last_save_failed = True
                raise OSError("disk full")
            runtime.state_store.last_save_failed = False
            return SubmitResult(True)

        runtime.process_tui_hook = process
        for _ in range(runtime_module.TUI_HOOK_MAX_ATTEMPTS + 3):
            asyncio.run(runtime.drain_deferred_tui_hooks())
        self.assertTrue(hook.exists())
        self.assertFalse((qdir / "bad" / "00-hook.json").exists())

        disk_full["on"] = False
        asyncio.run(runtime.drain_deferred_tui_hooks())
        self.assertFalse(hook.exists())


class LarkInboxReliabilityTests(_LarkRuntimeHarness):
    def test_malformed_payload_is_archived_without_repeated_parse_failure(self):
        for payload in ({"event": {"message": None}}, [], {"event": None}):
            with self.subTest(payload=payload):
                runtime, api, transport = self._runtime()
                path = runtime._persist_channel_event(payload)
                asyncio.run(runtime._process_inbox_item(path))
                self.assertEqual(json.loads(path.with_suffix(".failed").read_text()), payload)
                self.assertFalse(path.with_suffix(".processing").exists())
                self.assertEqual(transport.submitted_turns, [])
                self.assertEqual(api.calls, [])

    def test_corrupt_inbox_file_is_archived_without_agent_submission(self):
        runtime, _, transport = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        path.write_bytes(b'{"event":\xff')
        asyncio.run(runtime._process_inbox_item(path))
        self.assertEqual(path.with_suffix(".failed").read_bytes(), b'{"event":\xff')
        self.assertEqual(transport.submitted_turns, [])

    def test_disk_read_failure_stops_consumer_and_retains_pending_inbox(self):
        runtime, _, transport = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        bridge = mock.Mock()
        with mock.patch.object(Path, "read_text", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                asyncio.run(runtime.serve_channel(max_events=1, bridge_factory=lambda **_: bridge))
        bridge.stop.assert_called_once()
        self.assertTrue(path.exists())
        self.assertEqual(transport.submitted_turns, [])

    def test_inbox_failure_is_retained_and_not_resubmitted_on_restart(self):
        runtime, api, transport = self._runtime()
        payload = self._message_payload()
        path = runtime._persist_channel_event(payload)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(runtime, "process_channel_event", side_effect=OSError("agent result unknown")) as process:
            asyncio.run(runtime._process_inbox_item(path))
        self.assertEqual(process.call_count, 1)
        self.assertEqual(json.loads(path.with_suffix(".failed").read_text()), payload)
        self.assertIn("结果未能确认", _sent_text(runtime.channels["lark"].api))
        self.assertIn("agent result unknown", runtime.last_channel_event_error)
        self.assertTrue(runtime.state.inbound_ledger.seen("lark:" + payload["event_id"]))
        self.assertEqual(transport.submitted_turns, [])

    def test_interrupted_inbox_is_reported_without_agent_replay(self):
        runtime, _, transport = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        claimed = path.with_suffix(".processing")
        path.rename(claimed)
        with mock.patch.object(runtime, "process_channel_event") as process:
            asyncio.run(runtime._process_inbox_item(claimed))
        process.assert_not_called()
        self.assertTrue(path.with_suffix(".failed").exists())
        self.assertEqual(transport.submitted_turns, [])

    def test_inbox_keeps_claimed_payload_when_notice_cannot_be_saved(self):
        runtime, _, _ = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        with mock.patch.object(runtime, "process_channel_event", side_effect=OSError("submit")), \
             mock.patch.object(runtime, "save_state", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                asyncio.run(runtime._process_inbox_item(path))
        self.assertTrue(path.with_suffix(".processing").exists())
        self.assertFalse(path.with_suffix(".failed").exists())

    def test_notice_serialization_failure_stops_consumer_and_retains_claim(self):
        runtime, _, transport = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        bridge = mock.Mock()
        with mock.patch.object(runtime, "process_channel_event", side_effect=RuntimeError("unknown outcome")), \
             mock.patch.object(runtime, "save_state", side_effect=TypeError("not serializable")), \
             mock.patch.object(runtime, "_start_maintenance_tasks", return_value=[]):
            with self.assertRaisesRegex(TypeError, "not serializable"):
                asyncio.run(runtime.serve_channel(max_events=1, bridge_factory=lambda **_: bridge))
        bridge.stop.assert_called_once()
        self.assertTrue(path.with_suffix(".processing").exists())
        self.assertFalse(path.with_suffix(".failed").exists())
        self.assertEqual(transport.submitted_turns, [])

    def test_notice_flush_timeout_retains_saved_outbox_and_finishes_inbox(self):
        runtime, _, _ = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())

        async def timeout_flush():
            raise asyncio.TimeoutError()

        with mock.patch.object(runtime, "process_channel_event", side_effect=RuntimeError("unknown outcome")), \
             mock.patch.object(runtime.outbox_dispatcher, "flush_once", side_effect=timeout_flush):
            asyncio.run(runtime._process_inbox_item(path))
        self.assertTrue(path.with_suffix(".failed").exists())
        saved = runtime.state_store.load().outbox.to_dict()
        self.assertEqual(len(saved["pending"]), 1)
        self.assertIn("结果未能确认", next(iter(saved["pending"].values()))["view_model"]["text"])

    def test_callback_failure_notice_does_not_use_plain_message_sender_gate(self):
        runtime, _, transport = self._runtime(env_extra={"LARK_ALLOWED_OPEN_IDS": "ou_owner"})
        payload = {"event_id": "callback-failed", "event": {
            "message_id": "om_card", "chat_id": "oc_chat", "open_id": "ou_member",
            "action": {"value": {"token": "short-token", "action": "allow"}},
        }}
        asyncio.run(runtime._report_inbound_failure(payload))
        self.assertIn("结果未能确认", _sent_text(runtime.channels["lark"].api))
        self.assertTrue(runtime.state.inbound_ledger.seen("lark:callback-failed"))
        self.assertEqual(transport.submitted_turns, [])

    def test_unauthorized_plain_message_gets_no_failure_notice(self):
        runtime, api, _ = self._runtime(env_extra={"LARK_ALLOWED_OPEN_IDS": "ou_owner"})
        asyncio.run(runtime._report_inbound_failure(self._message_payload(sender="ou_member")))
        self.assertEqual(api.calls, [])
        self.assertFalse(runtime.state.inbound_ledger.seen("lark:evt-1"))

    def test_pending_inbox_replays_after_restart_and_is_removed_after_save(self):
        runtime, _, transport = self._runtime()
        path = runtime._persist_channel_event(self._message_payload())
        class Bridge:
            def start(self):
                pass
        asyncio.run(runtime.serve_channel(max_events=1, bridge_factory=lambda **_: Bridge()))
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_runtime_compaction_persists_retention_and_keeps_pending_delivery(self):
        runtime, _, _ = self._runtime()
        outbox = runtime.state.outbox
        from walkcode.channel_native import DeliveryStatus
        binding = ("lark", "app-id", "oc_chat", "", "")
        sent = outbox.enqueue(channel_binding_key=binding, view_model={"type": "text", "text": "old"}, idempotency_key="old")
        outbox.record_result(sent.delivery_id, DeliveryStatus.SENT)
        outbox.enqueue(channel_binding_key=binding, view_model={"type": "text", "text": "pending"}, idempotency_key="pending")
        outbox._now = lambda: 10**12
        removed = runtime.compact_state()
        self.assertEqual(removed["outbox"]["sent"], 1)
        loaded = runtime.state_store.load().outbox.to_dict()
        self.assertEqual(len(loaded["pending"]), 1)
        self.assertEqual(loaded["sent"], {})

    def test_runtime_compaction_prunes_expired_stopped_sessions_and_persists(self):
        from walkcode.channel_native import ActorRef, ChannelBinding

        runtime, _, _ = self._runtime()
        sessions = runtime.state.sessions
        stale = sessions.create_observed_session(
            session_id="tui-stale", binding=ChannelBinding("lark", "app-id", "oc_chat", "omt_1", "om_1"),
            cwd=self._tmp.name, external_ref={"source": "native_tui_hook"}, owner=ActorRef("lark", "ou_owner"),
        )
        stale.status = "stopped"
        stale.stop_reason = "external_tui_process_gone"
        sessions._now = lambda: stale.last_progress_at + 8 * 86400.0

        removed = runtime.compact_state()

        self.assertEqual(removed["sessions"], {"sessions": 1})
        self.assertEqual(runtime.state_store.load().sessions.to_dict()["sessions"], {})

    def test_duplicate_tui_hook_keeps_its_queue_file_until_the_completion_is_saved(self):
        # deep-review 2026-09-30: the first attempt completes the ledger entry
        # in memory, then its save fails. The retry is judged a duplicate and
        # "accepted" — which used to unlink the queue file while the event
        # existed only in memory (lost if the process exited before the next
        # successful save).
        runtime, _, _ = self._runtime()
        # A Stop for a session nobody observes: the only state change is the
        # ledger completion, and the only save is the one after it.
        runtime.defer_tui_hook(
            hook_type="stop",
            agent="claude",
            payload={"session_id": "claude-session-1", "turn_id": "turn-1", "cwd": self._tmp.name},
        )
        queue_dir = Path(f"{runtime.state_store.path}.tui-hooks.d")
        [queued] = list(queue_dir.glob("*.json"))
        failing_write = mock.patch(
            "walkcode.channel_native.stores._atomic_write_json", side_effect=OSError("disk full")
        )

        with failing_write, contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(runtime.drain_deferred_tui_hooks())  # processed, save fails
            asyncio.run(runtime.drain_deferred_tui_hooks())  # duplicate, save fails
        self.assertTrue(queued.exists())
        self.assertFalse(runtime.state_store.path.exists())

        self.assertEqual(asyncio.run(runtime.drain_deferred_tui_hooks()), 1)

        self.assertFalse(queued.exists())
        completed = json.loads(runtime.state_store.path.read_text())["inbound_ledger"]["completed"]
        self.assertEqual(len(completed), 1)


class LarkRuntimeTests(_LarkRuntimeHarness):
    def test_plain_message_creates_session_rooted_at_status_card(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(runtime.process_channel_event(self._message_payload()))

        self.assertTrue(result.accepted)
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])
        # thread root = bot-sent status card, user's text forwarded as first reply
        self.assertEqual(api.calls[0][0], "sendCard")
        self.assertEqual(api.calls[0][1]["view"]["type"], "health")
        self.assertEqual(api.calls[0][1]["root_id"], "")
        forward = api.calls[1]
        self.assertEqual(forward[0], "sendMessage")
        self.assertEqual(forward[1]["root_id"], "lark-msg-1")
        self.assertIn("run tests", forward[1]["text"])
        sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].root_message_id, "lark-msg-1")
        session = runtime.state.sessions.get(sessions[0].session_id)
        self.assertEqual(session.channel_binding.health_message_id, "lark-msg-1")
        # lifecycle refreshes patch the root card instead of sending a second one
        edits = [p for m, p in api.calls if m == "editCard"]
        self.assertTrue(edits)
        self.assertTrue(all(p["message_id"] == "lark-msg-1" for p in edits))
        self.assertEqual(len([m for m, _ in api.calls if m == "sendCard"]), 1)

    def test_post_image_caption_message_reaches_agent(self):
        # Regression: a post (image + caption) inbound used to parse to empty
        # text with zero attachments and die on the empty_message_ignored
        # path — no session, no ledger entry, no trace.
        runtime, api, transport = self._runtime()
        payload = {
            "event_id": "evt-post",
            "event": {
                "message": {
                    "message_id": "om_post",
                    "root_id": "",
                    "chat_id": "oc_chat",
                    # incident field name: receive events carry msg_type
                    "msg_type": "post",
                    "content": json.dumps(
                        {
                            "title": "",
                            "content": [
                                [{"tag": "img", "image_key": "img_v3_key"}],
                                [{"tag": "text", "text": "看看这张图"}],
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
                "sender": {"sender_id": {"open_id": "ou_user"}},
            },
        }

        with mock.patch.dict(
            "os.environ", {"WALKCODE_DOWNLOAD_DIR": str(Path(self._tmp.name) / "downloads")}
        ):
            result = asyncio.run(runtime.process_channel_event(payload))

        self.assertTrue(result.accepted)
        self.assertNotEqual(result.reason, "empty_message_ignored")
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["看看这张图"])
        self.assertEqual(
            [a.source_id for a in transport.submitted_turns[0].attachments],
            ["img_v3_key"],
        )
        downloads = [p for m, p in api.calls if m == "downloadResource"]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["file_key"], "img_v3_key")
        self.assertEqual(downloads[0]["type"], "image")

    def test_post_media_attachment_downloads_as_file(self):
        runtime, api, transport = self._runtime()
        payload = {
            "event_id": "evt-post-media",
            "event": {
                "message": {
                    "message_id": "om_media",
                    "root_id": "",
                    "chat_id": "oc_chat",
                    "message_type": "post",
                    "content": json.dumps(
                        {
                            "title": "",
                            "content": [
                                [{"tag": "media", "file_key": "file_v3_key", "mime_type": "video/mp4"}],
                                [{"tag": "text", "text": "看下这段视频"}],
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
                "sender": {"sender_id": {"open_id": "ou_user"}},
            },
        }

        with mock.patch.dict(
            "os.environ", {"WALKCODE_DOWNLOAD_DIR": str(Path(self._tmp.name) / "downloads")}
        ):
            result = asyncio.run(runtime.process_channel_event(payload))

        self.assertTrue(result.accepted)
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["看下这段视频"])
        downloads = [p for m, p in api.calls if m == "downloadResource"]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["file_key"], "file_v3_key")
        self.assertEqual(downloads[0]["type"], "file")
        self.assertEqual(downloads[0]["message_id"], "om_media")

    def test_unparseable_inbound_is_ignored_with_degrade_trace(self):
        runtime, api, transport = self._runtime()
        payload = {
            "event_id": "evt-share",
            "event": {
                "message": {
                    "message_id": "om_share",
                    "root_id": "",
                    "chat_id": "oc_chat",
                    "message_type": "share_chat",
                    "content": json.dumps({"chat_id": "oc_other"}),
                },
                "sender": {"sender_id": {"open_id": "ou_user"}},
            },
        }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = asyncio.run(runtime.process_channel_event(payload))

        self.assertTrue(result.accepted)
        self.assertEqual(result.reason, "empty_message_ignored")
        self.assertEqual(transport.submitted_turns, [])
        trace = stderr.getvalue()
        self.assertIn("walkcode degrade=empty_inbound_ignored", trace)
        self.assertIn("message_type=share_chat", trace)
        self.assertIn("message_id=om_share", trace)

    def test_thread_reply_to_status_card_continues_session(self):
        runtime, api, transport = self._runtime(
            scripted_events=[
                AgentEvent(
                    AgentEventType.TURN_COMPLETED,
                    {"message": "done", "agent_session_id": "agent-abc"},
                )
            ]
        )
        asyncio.run(runtime.process_channel_event(self._message_payload()))

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-2",
                    message_id="om_reply",
                    root_id="lark-msg-1",
                    text="follow up",
                )
            )
        )

        self.assertTrue(result.accepted)
        self.assertEqual(
            [turn.text for turn in transport.submitted_turns], ["run tests", "follow up"]
        )
        self.assertEqual(len(runtime.state.sessions.list_sessions(channel_kind="lark")), 1)

    def test_redelivered_event_is_dropped_before_root_card(self):
        # Feishu re-pushes un-acked events with the same event_id (WS drop
        # before ack). The duplicate must be rejected before the new-session
        # root card / echo are placed, or every redelivery leaves an extra
        # topic card stuck at "starting" with no session behind it.
        runtime, api, transport = self._runtime()

        first = asyncio.run(runtime.process_channel_event(self._message_payload()))
        cards_after_first = len([m for m, _ in api.calls if m == "sendCard"])
        redelivery = asyncio.run(runtime.process_channel_event(self._message_payload()))

        self.assertTrue(first.accepted)
        self.assertFalse(redelivery.accepted)
        self.assertEqual(redelivery.reason, BlockedReason.DUPLICATE_INBOUND)
        self.assertEqual(
            len([m for m, _ in api.calls if m == "sendCard"]), cards_after_first
        )
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])
        self.assertEqual(len(runtime.state.sessions.list_sessions(channel_kind="lark")), 1)

    def test_chat_allowlist_blocks_unknown_chat(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_allowed"}
        )

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(chat_id="oc_other"))
        )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        self.assertEqual(transport.submitted_turns, [])

    def test_sender_allowlist_blocks_unknown_open_id(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_OPEN_IDS": "ou_owner"}
        )

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(sender="ou_stranger"))
        )

        self.assertFalse(result.accepted)
        self.assertEqual(transport.submitted_turns, [])

    def test_e2e_lark_chat_id_restricts_runtime_by_default(self):
        runtime, api, transport = self._runtime(
            env_extra={"WALKCODE_E2E_LARK_CHAT_ID": "oc_e2e"}
        )

        blocked = asyncio.run(runtime.process_channel_event(self._message_payload(chat_id="oc_other")))
        allowed = asyncio.run(
            runtime.process_channel_event(self._message_payload(event_id="evt-2", chat_id="oc_e2e"))
        )

        self.assertFalse(blocked.accepted)
        self.assertTrue(allowed.accepted)

    def test_status_command_outside_session_reports_runtime_status(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/status"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(transport.submitted_turns, [])
        self.assertEqual(runtime.state.sessions.list_sessions(channel_kind="lark"), [])
        self.assertTrue(api.calls)
        sent_view = api.calls[-1][1]["view"]
        self.assertIn("Active sessions", sent_view.get("text", ""))

    def _settle_session(self, runtime, value="agent-1"):
        # Bring the session to the state a real finished turn leaves behind:
        # FakeAgentTransport emits no terminal event, so it stays ACTIVE with
        # no agent_session_id. /reload refuses both (in-flight turn, and
        # nothing to revive from).
        for item in runtime.state.sessions.list_sessions(channel_kind="lark"):
            session = runtime.state.sessions.get(item.session_id)
            session.lifecycle_state = "IDLE"
            session.transport_ref["agent_session_id"] = value

    def test_reload_command_cycles_the_backend_and_answers_in_chinese(self):
        runtime, api, transport = self._runtime()

        asyncio.run(runtime.process_channel_event(self._message_payload()))
        self._settle_session(runtime)
        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-reload",
                    text="/reload",
                    root_id="lark-msg-1",
                    message_id="om_reload",
                )
            )
        )
        sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
        reloaded = runtime.state.sessions.get(sessions[0].session_id)

        self.assertTrue(result.accepted)
        self.assertEqual(transport.shutdown_calls, ["graceful"])
        self.assertEqual(reloaded.stop_reason, "backend_reload")
        # /reload is a WalkCode command, never prompt text for the agent.
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])
        texts = [
            call[1]["view"].get("text", "")
            for call in api.calls
            if isinstance(call[1].get("view"), dict)
        ]
        self.assertTrue(any("后端已重启" in text for text in texts), texts)

    def test_restart_is_an_alias_for_reload(self):
        runtime, api, transport = self._runtime()

        asyncio.run(runtime.process_channel_event(self._message_payload()))
        self._settle_session(runtime)
        asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-restart",
                    text="/restart",
                    root_id="lark-msg-1",
                    message_id="om_restart",
                )
            )
        )
        sessions = runtime.state.sessions.list_sessions(channel_kind="lark")

        self.assertEqual(
            runtime.state.sessions.get(sessions[0].session_id).stop_reason, "backend_reload"
        )
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])

    def test_message_after_reload_revives_the_same_lark_session(self):
        runtime, api, transport = self._runtime()

        asyncio.run(runtime.process_channel_event(self._message_payload()))
        self._settle_session(runtime)
        before = runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-reload2",
                    text="/reload",
                    root_id="lark-msg-1",
                    message_id="om_reload2",
                )
            )
        )
        after = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-after",
                    text="继续",
                    root_id="lark-msg-1",
                    message_id="om_after",
                )
            )
        )
        sessions = runtime.state.sessions.list_sessions(channel_kind="lark")

        self.assertTrue(after.accepted)
        self.assertEqual([item.session_id for item in sessions], [before])
        self.assertEqual(runtime.state.sessions.get(before).status, "running")
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests", "继续"])

    def test_redelivered_command_event_is_not_rerun(self):
        # Local command branches never reach the orchestrator's ledger, so
        # they record the event themselves — a Feishu redelivery of the same
        # event_id must not re-send the reply.
        runtime, api, transport = self._runtime()

        first = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/status"))
        )
        calls_after_first = len(api.calls)
        redelivery = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/status"))
        )

        self.assertTrue(first.accepted)
        self.assertFalse(redelivery.accepted)
        self.assertEqual(redelivery.reason, BlockedReason.DUPLICATE_INBOUND)
        self.assertEqual(len(api.calls), calls_after_first)

    def test_unknown_slash_outside_session_gets_error_text(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/compact"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(result.reason, "unknown_slash_command")
        self.assertEqual(transport.submitted_turns, [])

    def test_agent_selector_command_is_rejected(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/codex do this"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(result.reason, "agent_selector_rejected")
        self.assertEqual(transport.submitted_turns, [])

    def test_serve_lark_ws_consumes_bridge_queue(self):
        runtime, api, transport = self._runtime()
        payload = self._message_payload()

        class _FakeBridge:
            def __init__(self, *, loop, queue, persist_event):
                self.queue = queue

            def start(self):
                self.queue.put_nowait(payload)

        asyncio.run(
            runtime.serve_channel(
                max_events=1,
                bridge_factory=lambda **kwargs: _FakeBridge(**kwargs),
            )
        )

        self.assertEqual([turn.text for turn in transport.submitted_turns], ["run tests"])

    def test_describe_reports_lark_websocket_ingress_and_domain(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_OPENAPI_DOMAIN": "https://open.larksuite.com"}
        )

        status = runtime.describe()

        self.assertEqual(status["channel"]["live_ingress"], "websocket")
        self.assertEqual(status["channel"]["openapi_domain"], "https://open.larksuite.com")
        self.assertEqual(status["channel"]["app_id_prefix"], "app-id")
        self.assertEqual(status["profile"], "work")


if __name__ == "__main__":
    unittest.main()


class WorkspaceResolutionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "workspace"
        (self.root / "proj-a").mkdir(parents=True)
        (self.root / "proj-b").mkdir()
        self.outside = Path(self._tmp.name) / "outside"
        self.outside.mkdir()

    def test_bare_name_resolves_under_root(self):
        resolved, reason = runtime_module._resolve_workspace_target("proj-a", (str(self.root),))

        self.assertEqual(reason, "")
        self.assertEqual(resolved, str((self.root / "proj-a").resolve()))

    def test_dotdot_escape_is_rejected(self):
        resolved, reason = runtime_module._resolve_workspace_target(
            "proj-a/../../outside", (str(self.root),)
        )

        self.assertIsNone(resolved)
        self.assertIn("outside", reason)

    def test_symlink_escape_is_rejected(self):
        link = self.root / "sneaky"
        link.symlink_to(self.outside)

        resolved, reason = runtime_module._resolve_workspace_target("sneaky", (str(self.root),))

        self.assertIsNone(resolved)

    def test_absolute_path_inside_root_is_accepted(self):
        resolved, reason = runtime_module._resolve_workspace_target(
            str(self.root / "proj-b"), (str(self.root),)
        )

        self.assertEqual(resolved, str((self.root / "proj-b").resolve()))

    def test_missing_directory_is_rejected_with_reason(self):
        resolved, reason = runtime_module._resolve_workspace_target("nope", (str(self.root),))

        self.assertIsNone(resolved)
        self.assertIn("nope", reason)


class RepoCommandTests(_LarkRuntimeHarness):
    def _workspace(self):
        root = Path(self._tmp.name) / "workspace"
        (root / "proj-a").mkdir(parents=True, exist_ok=True)
        return root

    def test_repo_command_starts_session_in_resolved_directory(self):
        root = self._workspace()
        runtime, api, transport = self._runtime(
            env_extra={"WALKCODE_WORKSPACE_ROOTS": str(root)}
        )

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/repo proj-a 修复登录bug"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual([turn.text for turn in transport.submitted_turns], ["修复登录bug"])
        sessions = runtime.state.sessions.list_sessions(channel_kind="lark")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].cwd, str((root / "proj-a").resolve()))

    def test_repo_command_without_roots_is_rejected(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/repo proj-a 做点事"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(result.reason, "repo_command_rejected")
        self.assertEqual(transport.submitted_turns, [])
        self.assertIn("WALKCODE_WORKSPACE_ROOTS", api.calls[-1][1]["view"]["text"])

    def test_repo_command_without_task_text_shows_usage(self):
        root = self._workspace()
        runtime, api, transport = self._runtime(
            env_extra={"WALKCODE_WORKSPACE_ROOTS": str(root)}
        )

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/repo proj-a"))
        )

        self.assertEqual(result.reason, "repo_command_usage")
        self.assertEqual(transport.submitted_turns, [])

    def test_repo_command_with_bad_target_lists_allowlist(self):
        root = self._workspace()
        runtime, api, transport = self._runtime(
            env_extra={"WALKCODE_WORKSPACE_ROOTS": str(root)}
        )

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/repo ../etc 干活"))
        )

        self.assertEqual(result.reason, "repo_command_rejected")
        self.assertEqual(transport.submitted_turns, [])
        self.assertIn("proj-a", api.calls[-1][1]["view"]["text"])

    def test_repo_command_inside_existing_session_is_rejected(self):
        root = self._workspace()
        runtime, api, transport = self._runtime(
            env_extra={"WALKCODE_WORKSPACE_ROOTS": str(root)}
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="第一条任务")))

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-2",
                    message_id="om_reply",
                    root_id="lark-msg-1",
                    text="/repo proj-a 换个目录",
                )
            )
        )

        self.assertEqual(result.reason, "repo_command_rejected")
        self.assertEqual(len(transport.submitted_turns), 1)


class LarkTuiObservationTests(_LarkRuntimeHarness):
    @staticmethod
    def _tui_payload(tmp, **extra):
        payload = {
            "session_id": "claude-session-1",
            "cwd": tmp,
            "terminate_ref": {
                "controller_kind": "process",
                "process_ref": {"pid": 123, "allow_terminate": True},
            },
        }
        payload.update(extra)
        return payload

    def test_tui_hook_creates_observed_lark_session_rooted_at_notice(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat"}
        )

        created = asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit", agent="claude", payload=self._tui_payload(self._tmp.name)
            )
        )
        stopped = asyncio.run(
            runtime.process_tui_hook(
                hook_type="stop",
                agent="claude",
                payload=self._tui_payload(self._tmp.name, message="finished from TUI"),
            )
        )

        self.assertTrue(created.accepted)
        self.assertTrue(stopped.accepted)
        # The root is a card, not text: Lark caps text edits at 20 and the
        # thread's collapsed view shows the root, so the title has to live on
        # a surface that can be patched for the life of the session.
        root_call = api.calls[0]
        self.assertEqual(root_call[0], "sendCard")
        self.assertEqual(root_call[1]["chat_id"], "oc_chat")
        self.assertEqual(root_call[1]["view"]["type"], "health")
        self.assertEqual(root_call[1]["view"]["title"], "claude: TUI claude-session-1")
        summaries = runtime.state.sessions.list_sessions(channel_kind="lark")
        self.assertEqual(len(summaries), 1)
        session = runtime.state.sessions.get(summaries[0].session_id)
        self.assertEqual(session.channel_binding.chat_id, "oc_chat")
        self.assertEqual(session.channel_binding.root_message_id, "lark-msg-1")
        # Root doubles as the status card, so refreshes patch it in place.
        self.assertEqual(session.channel_binding.health_message_id, "lark-msg-1")
        self.assertEqual(session.lifecycle_state, "EXTERNAL_OBSERVED_READONLY")
        self.assertEqual(session.writer_owner.kind, "external_tui")
        forwarded = [p for m, p in api.calls if m == "sendMessage" and p.get("text") == "finished from TUI"]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(forwarded[0]["root_id"], "lark-msg-1")

    def test_root_card_is_titled_by_the_first_prompt(self):
        # ADR 0066: the topic appears with the first prompt, and the root card
        # (the thread's collapsed view) carries that prompt from its first send
        # — no "TUI <uuid>" root that has to be patched afterwards.
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat"}
        )

        asyncio.run(
            runtime.process_tui_hook(
                hook_type="sync", agent="claude", payload=self._tui_payload(self._tmp.name)
            )
        )
        self.assertEqual(api.calls, [])

        asyncio.run(
            runtime.process_tui_hook(
                hook_type="UserPromptSubmit",
                agent="claude",
                payload=self._tui_payload(self._tmp.name, prompt="把话题根标题改成有意义的"),
            )
        )

        session = runtime.state.sessions.get(
            runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        )
        self.assertEqual(session.cached_title, "把话题根标题改成有意义的")
        self.assertEqual(session.title_source, "initial_user_input")
        self.assertEqual(api.calls[0][1]["view"]["title"], "把话题根标题改成有意义的")

    def test_tui_hook_without_lark_chat_raises_config_error(self):
        runtime, api, transport = self._runtime()

        with self.assertRaisesRegex(
            runtime_module.ChannelConfigError, "WALKCODE_LARK_TUI_CHAT_ID"
        ):
            asyncio.run(
                runtime.process_tui_hook(
                    hook_type="user-prompt-submit", agent="claude", payload=self._tui_payload(self._tmp.name)
                )
            )

    def test_explicit_tui_chat_id_beats_allowlist(self):
        runtime, api, transport = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_a,oc_b",
                "WALKCODE_LARK_TUI_CHAT_ID": "oc_tui",
            }
        )

        created = asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit", agent="claude", payload=self._tui_payload(self._tmp.name)
            )
        )

        self.assertTrue(created.accepted)
        session = runtime.state.sessions.get(
            runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        )
        self.assertEqual(session.channel_binding.chat_id, "oc_tui")


class LarkTuiTakeoverAuthzTests(_LarkRuntimeHarness):
    def test_observed_session_grants_owner_from_allowed_open_ids(self):
        runtime, api, transport = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_chat",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
            }
        )

        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="claude",
                payload={
                    "session_id": "claude-session-9",
                    "cwd": self._tmp.name,
                    "terminate_ref": {
                        "controller_kind": "process",
                        "process_ref": {"pid": 123, "allow_terminate": True},
                    },
                },
            )
        )

        session_id = runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        from walkcode.channel_native import ActorRef
        result = runtime.state.authz.can_submit(
            session_id, ActorRef("lark", "ou_owner", "ou_owner")
        )
        self.assertTrue(result.allowed)

    def test_observed_session_message_from_owner_blocks_input_and_prompts_takeover(self):
        runtime, api, transport = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_chat",
                "LARK_ALLOWED_OPEN_IDS": "ou_user",
            }
        )
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="claude",
                payload={
                    "session_id": "claude-session-9",
                    "cwd": self._tmp.name,
                    "terminate_ref": {
                        "controller_kind": "process",
                        "process_ref": {"pid": 123, "allow_terminate": True},
                    },
                },
            )
        )
        session_id = runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        session = runtime.state.sessions.get(session_id)
        root = session.channel_binding.root_message_id

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-to",
                    message_id="om_to_input",
                    root_id=root,
                    text="改成用三句话介绍",
                )
            )
        )

        self.assertTrue(result.blocked_input_id)
        session = runtime.state.sessions.get(session_id)
        self.assertTrue(session.blocked_inputs)
        prompts = [
            p["view"] for m, p in api.calls
            if m == "sendCard" and p.get("view", {}).get("type") == "takeover_prompt"
        ]
        self.assertEqual(len(prompts), 1)
        self.assertTrue(prompts[0]["actions"])

    def test_binding_refresh_regrants_owners_for_loaded_lark_sessions(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat"}
        )
        asyncio.run(
            runtime.process_tui_hook(
                hook_type="user-prompt-submit",
                agent="claude",
                payload={
                    "session_id": "claude-session-9",
                    "cwd": self._tmp.name,
                    "terminate_ref": {
                        "controller_kind": "process",
                        "process_ref": {"pid": 999999, "allow_terminate": True},
                    },
                },
            )
        )
        session_id = runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        from walkcode.channel_native import ActorRef
        self.assertFalse(
            runtime.state.authz.can_submit(session_id, ActorRef("lark", "ou_late", "ou_late")).allowed
        )

        # simulate config gaining the open id afterwards + service restart refresh
        options = dict(runtime.config.channel.options)
        options["allowed_sender_ids"] = ("ou_late",)
        object.__setattr__(runtime.config.channel, "options", options)
        runtime._loaded_tui_observed_bindings_refreshed = False
        session = runtime.state.sessions.get(session_id)
        session.transport_ref.pop("terminate_ref", None)
        asyncio.run(runtime._refresh_loaded_tui_observed_bindings())

        self.assertTrue(
            runtime.state.authz.can_submit(session_id, ActorRef("lark", "ou_late", "ou_late")).allowed
        )


class LarkStatusCardCallbackTests(unittest.TestCase):
    def test_tokenless_card_action_routes_by_action_name(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))

        event = adapter.parse_event(
            {
                "event_id": "evt-cb",
                "event": {
                    "message_id": "om_card",
                    "chat_id": "oc_chat",
                    "open_id": "ou_user",
                    "action": {"value": {"action": "request_takeover"}},
                },
            }
        )

        self.assertEqual(event.callback["data"], "request_takeover")
        self.assertEqual(event.callback["token"], "")

    def test_tokened_card_action_keeps_token_as_data(self):
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))

        event = adapter.parse_event(
            {
                "event_id": "evt-cb2",
                "event": {
                    "message_id": "om_card",
                    "chat_id": "oc_chat",
                    "action": {"value": {"token": "tok-1", "action": "allow_once"}},
                },
            }
        )

        self.assertEqual(event.callback["data"], "tok-1")


class LarkSlashPassthroughTests(_LarkRuntimeHarness):
    def test_double_slash_bypasses_walkcode_command_and_reaches_agent(self):
        runtime, api, transport = self._runtime(
            scripted_events=[
                AgentEvent(
                    AgentEventType.TURN_COMPLETED,
                    {"message": "ok", "agent_session_id": "agent-1"},
                )
            ]
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="先建个会话")))

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-2",
                    message_id="om_slash",
                    root_id="lark-msg-1",
                    text="//model",
                )
            )
        )

        self.assertTrue(result.accepted)
        self.assertEqual(
            [t.text for t in transport.submitted_turns], ["先建个会话", "/model"]
        )

    def test_unknown_slash_inside_session_passes_through_verbatim(self):
        runtime, api, transport = self._runtime(
            scripted_events=[
                AgentEvent(
                    AgentEventType.TURN_COMPLETED,
                    {"message": "ok", "agent_session_id": "agent-1"},
                )
            ]
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="先建个会话")))

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(
                    event_id="evt-3",
                    message_id="om_slash2",
                    root_id="lark-msg-1",
                    text="/compact",
                )
            )
        )

        self.assertTrue(result.accepted)
        self.assertIn("/compact", [t.text for t in transport.submitted_turns])

    def test_walkcode_command_still_intercepted_without_double_slash(self):
        runtime, api, transport = self._runtime()

        result = asyncio.run(
            runtime.process_channel_event(self._message_payload(text="/status"))
        )

        self.assertTrue(result.accepted)
        self.assertEqual(transport.submitted_turns, [])


class LarkModelChoiceCardTests(_LarkRuntimeHarness):
    def _runtime_with_models(self, settings_models):
        import json as _json
        from pathlib import Path as _Path
        cdir = _Path(self._tmp.name) / "claude-cfg"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "settings.json").write_text(_json.dumps({"env": settings_models}))
        return self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_chat",
                "LARK_ALLOWED_OPEN_IDS": "ou_user",
                "WALKCODE_CLAUDE_CONFIG_DIR": str(cdir),
            },
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )

    def test_slash_model_sends_choice_card_and_click_switches(self):
        runtime, api, transport = self._runtime_with_models(
            {"ANTHROPIC_MODEL": "opus", "ANTHROPIC_SMALL_FAST_MODEL": "haiku"}
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        api.calls.clear()

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(event_id="evt-m", message_id="om_m", root_id="lark-msg-1", text="/model")
            )
        )
        self.assertTrue(result.accepted)
        cards = [p for m, p in api.calls if m == "sendCard" and p.get("view", {}).get("type") == "model_choice"]
        self.assertEqual(len(cards), 1)
        actions = cards[0]["view"]["actions"]
        self.assertEqual([a["action"] for a in actions], ["opus", "haiku"])
        token = next(a["token"] for a in actions if a["action"] == "haiku")

        api.calls.clear()
        click = asyncio.run(
            runtime.process_channel_event(
                {
                    "event_id": "evt-click",
                    "event": {
                        "message_id": "om_m",
                        "chat_id": "oc_chat",
                        "open_id": "ou_user",
                        "root_id": "lark-msg-1",
                        "action": {"value": {"token": token, "action": "haiku"}},
                    },
                }
            )
        )
        self.assertTrue(click.accepted)
        self.assertEqual(transport.model_calls[-1], "haiku")
        confirms = [p for m, p in api.calls if m == "sendMessage" and "haiku" in p.get("view", {}).get("text", "")]
        self.assertTrue(confirms)
        # The picker card must flip to a terminal result so its buttons are
        # gone — a second click on the consumed token reads as an error.
        flips = [p for m, p in api.calls if m == "editCard" and p.get("view", {}).get("type") == "decision_result"]
        self.assertEqual(len(flips), 1)
        self.assertEqual(flips[0]["view"]["kind"], "model_choice")

    def test_slash_model_marks_session_live_model_as_current(self):
        runtime, api, transport = self._runtime_with_models(
            {"ANTHROPIC_MODEL": "opus", "ANTHROPIC_SMALL_FAST_MODEL": "haiku"}
        )
        # The agent reports a dated live id during the first turn; the picker
        # must normalize it back to the short slug and mark it current.
        transport._scripted_events[:] = [
            AgentEvent(
                AgentEventType.TURN_COMPLETED,
                {"message": "ok", "agent_session_id": "a1", "model": "opus-20260610"},
            )
        ]
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        api.calls.clear()

        asyncio.run(
            runtime.process_channel_event(
                self._message_payload(event_id="evt-m2", message_id="om_m2", root_id="lark-msg-1", text="/model")
            )
        )

        cards = [p for m, p in api.calls if p.get("view", {}).get("type") == "model_choice"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["view"]["current"], "opus")
        labels = [a["label"] for a in cards[0]["view"]["actions"]]
        self.assertEqual(labels[0], "✓ opus（当前）")
        self.assertEqual(labels[1], "haiku")

    def test_slash_model_without_models_falls_back_to_text(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        api.calls.clear()

        asyncio.run(
            runtime.process_channel_event(
                self._message_payload(event_id="evt-m", message_id="om_m", root_id="lark-msg-1", text="/model")
            )
        )
        cards = [p for m, p in api.calls if p.get("view", {}).get("type") == "model_choice"]
        self.assertEqual(cards, [])
        texts = [p for m, p in api.calls if p.get("view", {}).get("type") == "text"]
        self.assertTrue(texts)


class LarkRejectionNoteTests(_LarkRuntimeHarness):
    def test_rejected_message_from_authorized_sender_gets_note(self):
        from walkcode.channel_native import SubmitResult

        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )

        async def deny(inbound, **kwargs):
            return SubmitResult(False, BlockedReason.UNAUTHORIZED)

        runtime.orchestrator.handle_inbound_event = deny
        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(text="hi", root_id="lark-root", message_id="om_rej")
            )
        )

        self.assertFalse(result.accepted)
        notes = [
            p
            for m, p in api.calls
            if m == "sendMessage" and "没有提交" in p.get("view", {}).get("text", "")
        ]
        self.assertEqual(len(notes), 1)

    def test_session_stopped_rejection_gets_note_and_completes_ledger(self):
        from walkcode.channel_native import SubmitResult, _submit_result_completes_inbound_ledger

        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )

        async def deny(inbound, **kwargs):
            return SubmitResult(False, BlockedReason.SESSION_STOPPED)

        runtime.orchestrator.handle_inbound_event = deny
        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(text="hi", root_id="lark-root", message_id="om_stop")
            )
        )

        self.assertFalse(result.accepted)
        notes = [
            p
            for m, p in api.calls
            if m == "sendMessage" and "会话已结束" in p.get("view", {}).get("text", "")
        ]
        self.assertEqual(len(notes), 1)
        # Noted rejections must be ledger-terminal: a WS redelivery of the
        # same event would otherwise re-send the note (or re-submit a message
        # the user was told did not go through). (LEASE_EXPIRED is no longer
        # produced — ADR 0059 removed the lease-expiry veto.)
        self.assertTrue(_submit_result_completes_inbound_ledger(result))

    def test_double_slash_rejection_gets_note(self):
        # Regression: the // escape returned straight after submitting, so a
        # rejected //compact in a stopped session vanished without a note.
        from walkcode.channel_native import SubmitResult

        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
        )
        submitted = []

        async def deny(inbound, **kwargs):
            submitted.append(inbound.text)
            return SubmitResult(False, BlockedReason.SESSION_STOPPED)

        runtime.orchestrator.handle_inbound_event = deny
        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(text="//compact", root_id="lark-root", message_id="om_esc")
            )
        )

        self.assertFalse(result.accepted)
        self.assertEqual(submitted, ["/compact"])
        notes = [
            p
            for m, p in api.calls
            if m == "sendMessage" and "会话已结束" in p.get("view", {}).get("text", "")
        ]
        self.assertEqual(len(notes), 1)

    def test_missing_resume_ref_rejection_gets_note(self):
        # ADR 0059 R1: "worker gone AND no durable resume ref" must reach the
        # sender as a note instead of vanishing behind a bare re-raise.
        from walkcode.channel_native import SubmitResult

        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[],
        )

        async def refuse(inbound, **kwargs):
            return SubmitResult(False, "missing_resume_ref")

        runtime.orchestrator.handle_inbound_event = refuse
        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(text="hi", root_id="lark-root", message_id="om_norref")
            )
        )

        self.assertFalse(result.accepted)
        notes = [
            p
            for m, p in api.calls
            if m == "sendMessage" and "没有可恢复的存档" in p.get("view", {}).get("text", "")
        ]
        self.assertEqual(len(notes), 1)

    def test_allowlist_rejection_stays_silent(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[],
        )

        result = asyncio.run(
            runtime.process_channel_event(
                self._message_payload(text="hi", sender="ou_stranger", message_id="om_str")
            )
        )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        self.assertEqual(api.calls, [])


class LarkPermissionCardFlipTests(_LarkRuntimeHarness):
    def test_permission_decision_flips_card_to_result(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        session = runtime.state.sessions.get(
            runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        )
        # register a permission interaction + token as the orchestrator would
        store = runtime.orchestrator.interactions
        ctx = store.register_permission(
            session_id=session.session_id,
            generation=session.generation,
            tool_name="Bash",
            tool_input={"command": "gcloud auth ..."},
            actions=["allow", "always_allow", "deny"],
            high_risk=True,
        )
        token = store.create_callback_token(ctx.interaction_id, "always_allow", generation=session.generation)
        api.calls.clear()

        result = asyncio.run(
            runtime.process_channel_event(
                {
                    "event_id": "evt-perm",
                    "event": {
                        "message_id": "om_permcard",
                        "chat_id": "oc_chat",
                        "open_id": "ou_user",
                        "root_id": session.channel_binding.root_message_id,
                        "action": {"value": {"token": token, "action": "always_allow"}},
                    },
                }
            )
        )
        self.assertTrue(result.accepted)
        self.assertEqual(transport.permission_approval_calls[-1][1].get("action"), "always_allow")
        patches = [
            p for m, p in api.calls
            if m == "editCard" and p.get("message_id") == "om_permcard"
            and p.get("view", {}).get("type") == "decision_result"
        ]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["view"]["action"], "always_allow")


class LarkAskUserCardFlipTests(_LarkRuntimeHarness):
    def test_single_select_answer_flips_card_to_result(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        session = runtime.state.sessions.get(
            runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        )
        store = runtime.orchestrator.interactions
        ctx = store.register_ask_user_question(
            session_id=session.session_id,
            generation=session.generation,
            questions=[{"question": "部署到哪?", "header": "环境",
                        "options": [{"label": "staging"}, {"label": "production"}]}],
        )
        token = store.create_callback_token(ctx.interaction_id, "answer:0:0", generation=session.generation)
        api.calls.clear()

        result = asyncio.run(
            runtime.process_channel_event(
                {
                    "event_id": "evt-au",
                    "event": {
                        "message_id": "om_aucard",
                        "chat_id": "oc_chat",
                        "open_id": "ou_user",
                        "root_id": session.channel_binding.root_message_id,
                        "action": {"value": {"token": token, "action": "answer:0:0"}},
                    },
                }
            )
        )
        self.assertTrue(result.accepted)
        patches = [
            p for m, p in api.calls
            if m == "editCard" and p.get("message_id") == "om_aucard"
            and p.get("view", {}).get("type") == "decision_result"
        ]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["view"]["action"], "answers")
        self.assertIn("staging", patches[0]["view"]["detail"])


class LarkAttachmentAndMultiTabTests(_LarkRuntimeHarness):
    def test_file_message_extracts_attachment(self):
        from walkcode.channel_native import LarkChannelAdapter, LarkBotApi
        adapter = LarkChannelAdapter(LarkBotApi(caller=lambda *_: {}))
        ev = adapter.parse_event(
            {
                "event_id": "evt-pdf",
                "event": {
                    "message": {
                        "message_id": "om_pdf",
                        "chat_id": "oc_chat",
                        "root_id": "",
                        "message_type": "file",
                        "content": "{\"file_key\":\"file_v3_abc\",\"file_name\":\"报告.pdf\"}",
                    },
                    "sender": {"sender_id": {"open_id": "ou_user"}},
                },
            }
        )
        self.assertEqual(len(ev.attachments), 1)
        self.assertEqual(ev.attachments[0].source_id, "file_v3_abc")
        self.assertEqual(ev.attachments[0].source_message_id, "om_pdf")

    def test_claude_submit_turn_names_attachment_paths_in_prompt(self):
        from walkcode.channel_native import ClaudeHeadlessTransport, TurnInput, AttachmentRef

        captured = []

        class _Client:
            async def connect(self, prompt=None):
                return None

            async def query(self, text, session_id="default"):
                captured.append(text)

        tp = ClaudeHeadlessTransport(client_factory=lambda spec: _Client())
        handle = asyncio.run(tp.launch_session(cwd="/tmp/p", session_id="s1"))
        asyncio.run(
            tp.submit_turn(
                handle,
                TurnInput(text="", attachments=[AttachmentRef(source_id="k", mime="application/pdf", local_path="/tmp/x/报告.pdf")]),
                "k1",
            )
        )
        self.assertTrue(captured)
        self.assertIn("/tmp/x/报告.pdf", captured[0])
        self.assertIn("Read", captured[0])

    def test_multiselect_toggle_edits_card_in_place_not_spam(self):
        runtime, api, transport = self._runtime(
            env_extra={"LARK_ALLOWED_CHAT_IDS": "oc_chat", "LARK_ALLOWED_OPEN_IDS": "ou_user"},
            scripted_events=[
                AgentEvent(AgentEventType.TURN_COMPLETED, {"message": "ok", "agent_session_id": "a1"})
            ],
        )
        asyncio.run(runtime.process_channel_event(self._message_payload(text="建会话")))
        session = runtime.state.sessions.get(
            runtime.state.sessions.list_sessions(channel_kind="lark")[0].session_id
        )
        store = runtime.orchestrator.interactions
        ctx = store.register_ask_user_question(
            session_id=session.session_id, generation=session.generation,
            questions=[{"prompt": "口味?", "header": "吃啥",
                        "options": ["川湘辣", "清淡养生"], "allow_multiple": True}],
        )
        tok = store.create_callback_token(ctx.interaction_id, "toggle:0:0", generation=session.generation)
        api.calls.clear()
        asyncio.run(runtime.process_channel_event({
            "event_id": "evt-tg", "event": {
                "message_id": "om_msq", "chat_id": "oc_chat", "open_id": "ou_user",
                "root_id": session.channel_binding.root_message_id,
                "action": {"value": {"token": tok, "action": "toggle:0:0"}},
            }}))
        sends = [1 for m, p in api.calls if m == "sendCard"]
        edits = [p for m, p in api.calls if m == "editCard" and p.get("message_id") == "om_msq"]
        self.assertEqual(sends, [], "toggle must not spawn a new card")
        self.assertEqual(len(edits), 1, "toggle must edit the clicked card in place")

    def test_format_ask_answers_uses_headers_and_joins_lists(self):
        from walkcode.channel_native import InteractionStore, _format_ask_answers
        store = InteractionStore()
        ctx = store.register_ask_user_question(
            session_id="s", generation=0,
            questions=[
                {"prompt": "周末?", "header": "周末计划", "options": ["宅", "出门浪"]},
                {"prompt": "口味?", "header": "吃啥", "options": ["辣", "碳水快乐"], "allow_multiple": True},
            ],
        )
        ctx.answers = {0: "出门浪", 1: ["碳水快乐", "辣"]}
        detail = _format_ask_answers(ctx)
        self.assertIn("周末计划: 出门浪", detail)
        self.assertIn("吃啥: 碳水快乐, 辣", detail)
        self.assertNotIn("[", detail)


class RetiredTelegramStateTests(_LarkRuntimeHarness):
    """ADR 0069: state written while the Telegram channel existed must load."""

    def test_telegram_bindings_in_state_load_and_maintenance_ignores_them(self):
        from walkcode.channel_native import ActorRef, ChannelBinding

        runtime, _api, _transport = self._runtime()
        binding = ChannelBinding(
            "telegram",
            "bot",
            "123",
            "77",
            "500",
            capabilities={
                "status_card": True,
                "native_topic": True,
                "pin_status_card": True,
                "static_status_card": True,
                "origin": "telegram",
            },
        )
        session = asyncio.run(
            runtime.orchestrator.start_session(
                binding, "claude_headless", self._tmp.name, ActorRef("telegram", "456", "Ada")
            )
        )
        session.status = "stopped"
        session.lifecycle_state = "STOPPED"
        runtime.state.outbox.enqueue(
            channel_binding_key=binding.key(),
            view_model={"type": "text", "text": "queued before the upgrade"},
            idempotency_key="legacy-telegram",
        )
        runtime.save_state()

        reloaded, api, _transport = self._runtime()
        summaries = reloaded.state.sessions.list_sessions(channel_kind="telegram")
        self.assertEqual([item.session_id for item in summaries], [session.session_id])
        self.assertNotIn("telegram", reloaded.channels)

        asyncio.run(reloaded._refresh_loaded_tui_observed_bindings())
        asyncio.run(reloaded.outbox_dispatcher.flush_once())
        asyncio.run(
            reloaded.orchestrator.refresh_session_status_card(
                reloaded.state.sessions.get(session.session_id)
            )
        )
        reloaded.compact_state()

        # Nothing is delivered to the Lark bot on behalf of the old binding.
        self.assertEqual(api.calls, [])


class LarkUnauthorizedAlertTests(_LarkRuntimeHarness):
    def test_unauthorized_sender_logs_and_alerts_operator_chat_without_replying_to_sender(self):
        runtime, api, transport = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_chat",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
            },
            scripted_events=[],
        )
        runtime._now = _Clock(1_765_000_000.0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-unauth-1",
                        chat_id="oc_chat",
                        sender="ou_stranger",
                        text="secret probe",
                        message_id="om_str",
                    )
                )
            )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        self.assertEqual(transport.submitted_turns, [])
        log_output = stderr.getvalue()
        self.assertIn("walkcode degrade=unauthorized_inbound_rejected", log_output)
        self.assertIn("sender_id=ou_stranger", log_output)
        self.assertIn("chat_id=oc_chat", log_output)
        self.assertIn("at=", log_output)
        self.assertIn("reason=sender_not_allowed", log_output)

        self.assertEqual(len(api.calls), 1)
        method, payload = api.calls[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["chat_id"], "oc_alert")
        self.assertEqual(payload["root_id"], "")
        self.assertIn("ou_stranger", payload["text"])
        self.assertIn("oc_chat", payload["text"])
        self.assertIn("sender_not_allowed", payload["text"])
        self.assertNotIn("secret probe", payload["text"])

    def test_unauthorized_chat_and_sender_reports_combined_reason_without_replying_to_source(self):
        runtime, api, transport = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
            },
            scripted_events=[],
        )
        runtime._now = _Clock(1_765_000_010.0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-unauth-2",
                        chat_id="oc_stranger_dm",
                        sender="ou_stranger",
                        text="hello bot",
                        message_id="om_dm",
                    )
                )
            )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        self.assertEqual(transport.submitted_turns, [])
        log_output = stderr.getvalue()
        self.assertIn("sender_id=ou_stranger", log_output)
        self.assertIn("chat_id=oc_stranger_dm", log_output)
        self.assertIn("reason=chat_and_sender_not_allowed", log_output)

        self.assertEqual(len(api.calls), 1)
        _, payload = api.calls[0]
        self.assertEqual(payload["chat_id"], "oc_alert")
        self.assertEqual(payload["root_id"], "")
        self.assertIn("ou_stranger", payload["text"])
        self.assertIn("oc_stranger_dm", payload["text"])
        self.assertIn("chat_and_sender_not_allowed", payload["text"])

    def test_unauthorized_chat_from_allowed_sender_reports_chat_not_allowed(self):
        runtime, api, _ = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
            },
            scripted_events=[],
        )
        runtime._now = _Clock(1_765_000_020.0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-unauth-3",
                        chat_id="oc_other_group",
                        sender="ou_owner",
                        message_id="om_grp",
                    )
                )
            )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        self.assertIn("reason=chat_not_allowed", stderr.getvalue())
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][1]["chat_id"], "oc_alert")
        self.assertIn("chat_not_allowed", api.calls[0][1]["text"])

    def test_unauthorized_alert_rate_limited_per_sender_while_logging_every_rejection(self):
        clock = _Clock(1_765_000_100.0)
        runtime, api, _ = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
                "LARK_UNAUTHORIZED_ALERT_COOLDOWN_SECONDS": "60",
            },
            scripted_events=[],
        )
        runtime._now = clock

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            # 1st attempt from sender A -> alerts
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-a1", chat_id="oc_dm_a", sender="ou_a", message_id="om_a1"
                    )
                )
            )
            # 2nd attempt from sender A within cooldown -> logged, alert suppressed
            clock.now += 15.0
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-a2", chat_id="oc_dm_a", sender="ou_a", message_id="om_a2"
                    )
                )
            )
            # Different sender B -> alerts immediately
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-b1", chat_id="oc_dm_b", sender="ou_b", message_id="om_b1"
                    )
                )
            )
            # Sender A again after cooldown expires -> alerts again
            clock.now += 50.0
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-a3", chat_id="oc_dm_a", sender="ou_a", message_id="om_a3"
                    )
                )
            )

        log_lines = [
            line
            for line in stderr.getvalue().splitlines()
            if "walkcode degrade=unauthorized_inbound_rejected" in line
        ]
        self.assertEqual(len(log_lines), 4)
        self.assertEqual(len(api.calls), 3)
        self.assertIn("ou_a", api.calls[0][1]["text"])
        self.assertIn("ou_b", api.calls[1][1]["text"])
        self.assertIn("ou_a", api.calls[2][1]["text"])

    def test_unauthorized_alert_send_failure_is_logged_and_still_rejects(self):
        class _FailingAlertApi(_FakeLarkApi):
            async def _call(self, method, payload):
                raise RuntimeError("lark api unavailable")

        runtime, _, _ = self._runtime(
            api=_FailingAlertApi(),
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
            },
            scripted_events=[],
        )
        runtime._now = _Clock(1_765_000_200.0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(
                        event_id="evt-fail", chat_id="oc_other", sender="ou_stranger"
                    )
                )
            )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, BlockedReason.UNAUTHORIZED)
        log_output = stderr.getvalue()
        self.assertIn("walkcode degrade=unauthorized_inbound_rejected", log_output)
        self.assertIn("walkcode degrade=unauthorized_alert_send_failed", log_output)
        self.assertIn("lark api unavailable", log_output)

    def test_failed_alert_send_still_respects_cooldown_to_prevent_api_storm(self):
        attempts = []

        class _CountingFailingAlertApi(_FakeLarkApi):
            async def _call(self, method, payload):
                attempts.append((method, dict(payload)))
                raise RuntimeError("bot removed from alert chat")

        clock = _Clock(1_765_000_300.0)
        runtime, _, _ = self._runtime(
            api=_CountingFailingAlertApi(),
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_broken_alert",
                "LARK_UNAUTHORIZED_ALERT_COOLDOWN_SECONDS": "120",
            },
            scripted_events=[],
        )
        runtime._now = clock

        with contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(event_id="evt-f1", chat_id="oc_bad", sender="ou_x")
                )
            )
            clock.now += 10.0
            asyncio.run(
                runtime.process_channel_event(
                    self._message_payload(event_id="evt-f2", chat_id="oc_bad", sender="ou_x")
                )
            )
        self.assertEqual(len(attempts), 1)

    def test_unauthorized_alert_disabled_and_callback_and_zero_cooldown(self):
        # 1) Unset alert chat -> logs rejection with zero API calls.
        runtime_no_alert, api_no_alert, _ = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_ALLOWED_OPEN_IDS": "ou_owner",
            },
            scripted_events=[],
        )
        with contextlib.redirect_stderr(io.StringIO()) as err:
            res = asyncio.run(
                runtime_no_alert.process_channel_event(
                    self._message_payload(event_id="evt-na", chat_id="oc_bad", sender="ou_stranger")
                )
            )
        self.assertFalse(res.accepted)
        self.assertEqual(api_no_alert.calls, [])
        self.assertIn("unauthorized_inbound_rejected", err.getvalue())

        # 2) Unauthorized card callback with cooldown=0 -> alerts with callback label, does not grow cache.
        runtime_cb, api_cb, _ = self._runtime(
            env_extra={
                "LARK_ALLOWED_CHAT_IDS": "oc_allowed",
                "LARK_UNAUTHORIZED_ALERT_CHAT_ID": "oc_alert",
                "LARK_UNAUTHORIZED_ALERT_COOLDOWN_SECONDS": "0",
            },
            scripted_events=[],
        )
        cb_payload = {
            "event_id": "evt-cb-unauth",
            "event": {
                "open_id": "ou_stranger",
                "chat_id": "oc_other_chat",
                "root_id": "om_root",
                "message_id": "om_card",
                "action": {"value": {"action": "allow", "token": "tok-1"}},
            },
        }
        with contextlib.redirect_stderr(io.StringIO()):
            cb_res = asyncio.run(runtime_cb.process_channel_event(cb_payload))
        self.assertFalse(cb_res.accepted)
        self.assertEqual(len(api_cb.calls), 1)
        self.assertIn("卡片回调", api_cb.calls[0][1]["text"])
        self.assertIn("chat_not_allowed", api_cb.calls[0][1]["text"])
        self.assertEqual(runtime_cb._unauthorized_alert_last_sent, {})
