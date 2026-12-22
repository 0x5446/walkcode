"""Antigravity CLI (``agy``) ACP stdio client and channel-native transport."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import re
import shutil
import time
import uuid

from pathlib import Path
from typing import Any, Callable

from .claude_headless import _compose_turn_text
from .models import (
    agent_session_id,
    AgentEvent,
    AgentEventType,
    attachment_download_dir,
    CapabilityUnsupported,
    _compact_tool_summary,
    ControlResult,
    LaunchSpec,
    _log_degrade,
    ResumeSpec,
    TransportCapabilities,
    TransportHandle,
    TransportUnavailable,
    TurnInput,
)


UNSAFE_ANTIGRAVITY_PERMISSIONS_MESSAGE = (
    "refusing to run Antigravity with WALKCODE_ANTIGRAVITY_DANGEROUSLY_SKIP_PERMISSIONS=1 "
    "on a channel with no sender allowlist: anyone who can message this bot would get "
    "auto-approved command execution on this host. Set the channel's allowlist "
    "(LARK_ALLOWED_CHAT_IDS / LARK_ALLOWED_OPEN_IDS), unset "
    "WALKCODE_ANTIGRAVITY_DANGEROUSLY_SKIP_PERMISSIONS, or opt in explicitly with "
    "WALKCODE_ANTIGRAVITY_ALLOW_UNRESTRICTED_WITHOUT_ALLOWLIST=1"
)

ANTIGRAVITY_ALLOWED_MODES = frozenset({"default", "accept-edits", "auto", "plan"})
_ANTIGRAVITY_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Tools that only read or observe are low-risk: any authorized collaborator may
# approve them. Everything else (writes, shell execution, browser control, MCP,
# unknown tools) is treated as high-risk so approval stays gated to owner/admin.
_ANTIGRAVITY_LOW_RISK_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "search_web",
        "read_url_content",
        "list_resources",
        "read_resource",
        "list_permissions",
        "command_status",
    }
)


def _antigravity_tool_is_high_risk(tool_name: str, kind: str = "") -> bool:
    name = str(tool_name or "").strip()
    if name in _ANTIGRAVITY_LOW_RISK_TOOLS:
        return False
    if not name and str(kind or "").strip().lower() in {"read", "search", "fetch"}:
        return False
    return True


def resolve_antigravity_cli_path(explicit: str | None = None) -> str:
    """Resolve the ``agy`` executable path, or ``""`` when unavailable.

    Checks an explicit override first, then ``PATH`` (``shutil.which("agy")``),
    then ``~/.local/bin/agy`` (where the official installer puts ``agy`` and
    which launchd's default PATH often omits).
    """
    raw = str(explicit or "").strip()
    if raw:
        expanded = Path(raw).expanduser()
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return str(expanded)
        found = shutil.which(raw)
        return str(found) if found else ""
    found = shutil.which("agy")
    if found:
        return str(found)
    default_local = Path.home() / ".local" / "bin" / "agy"
    if default_local.is_file() and os.access(default_local, os.X_OK):
        return str(default_local)
    return ""


_UNSOLICITED_WAKEUP_UPDATES = frozenset(
    {
        "agent_message_chunk",
        "agent_thought_chunk",
        "tool_call",
        "tool_call_update",
    }
)


def _consume_superseded_future(future: asyncio.Future[Any]) -> None:
    """Retrieve any exception on a superseded prompt future so asyncio stays silent."""
    if not future.cancelled():
        with contextlib.suppress(BaseException):
            future.exception()


def _is_actionable_unsolicited_message(message: dict[str, Any]) -> bool:
    """True when an idle-session server message warrants attaching a background drain."""
    method = str(message.get("method", "") or "")
    if method == "session/request_permission" and "id" in message:
        return True
    if method != "session/update":
        return False
    params = message.get("params")
    if not isinstance(params, dict):
        return False
    update = params.get("update")
    if not isinstance(update, dict):
        return False
    return str(update.get("sessionUpdate", "") or "") in _UNSOLICITED_WAKEUP_UPDATES


class _AcpStreamFailure:
    """Queued marker that the ACP stdio wire died at this point in the stream."""

    __slots__ = ("error", "generation")

    def __init__(self, error: BaseException, generation: int):
        self.error = error
        self.generation = generation


def _as_acp_unavailable(error: BaseException) -> TransportUnavailable:
    if isinstance(error, TransportUnavailable):
        return error
    return TransportUnavailable(str(error) or "Antigravity ACP stream failed")


def _extract_acp_error(payload: dict[str, Any], default: str = "Antigravity ACP request failed") -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        message = str(err.get("message", "") or "").strip()
        code = err.get("code")
        data = err.get("data")
        if message and code is not None:
            detail = f" ({data})" if data else ""
            return f"{message} [code={code}]{detail}"
        if message:
            return message
    elif isinstance(err, str) and err.strip():
        return err.strip()
    return default


def _build_acp_command(
    cli_path: str,
    *,
    sandbox: bool = False,
    dangerously_skip_permissions: bool = False,
    app_data_dir: str = "",
    gemini_dir: str = "",
    agent: str = "",
) -> tuple[str, ...]:
    argv = [cli_path, "acp", "--stdio"]
    if sandbox:
        argv.append("--sandbox")
    if dangerously_skip_permissions:
        argv.append("--dangerously-skip-permissions")
    if app_data_dir:
        argv.extend(["--app-data-dir", app_data_dir])
    if gemini_dir:
        argv.extend(["--gemini-dir", gemini_dir])
    if agent:
        argv.extend(["--agent", agent])
    return tuple(argv)


class AntigravityAcpClient:
    """Async JSON-RPC 2.0 stdio client for ``agy acp --stdio``."""

    _STDOUT_LIMIT = 64 * 1024 * 1024
    _TERMINATE_GRACE_SECONDS = 5.0
    _KILL_GRACE_SECONDS = 2.0

    def __init__(
        self,
        *,
        command: tuple[str, ...] = ("agy", "acp", "--stdio"),
        request_timeout: float = 30.0,
        client_name: str = "walkcode",
        client_version: str = "0.14",
    ):
        self.command = tuple(command)
        self.request_timeout = request_timeout
        self.client_name = client_name
        self.client_version = client_version
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._initialized = False
        self._connection_generation = 0
        self._agent_capabilities: dict[str, Any] = {}
        self._pending_responses: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._session_queues: dict[str, asyncio.Queue[Any]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        self._stream_error: BaseException | None = None
        self._session_message_callback: Callable[[str, dict[str, Any]], None] | None = None

    def set_session_message_callback(
        self,
        callback: Callable[[str, dict[str, Any]], None] | None,
    ) -> None:
        self._session_message_callback = callback

    @property
    def connection_generation(self) -> int:
        return self._connection_generation

    @property
    def agent_capabilities(self) -> dict[str, Any]:
        return dict(self._agent_capabilities)

    def is_alive(self) -> bool:
        proc = self._process
        return proc is not None and proc.returncode is None and self._initialized

    def queue_for(self, session_id: str) -> asyncio.Queue[Any]:
        queue = self._session_queues.get(session_id)
        if queue is None:
            queue = asyncio.Queue()
            self._session_queues[session_id] = queue
        return queue

    def drop_session_queue(self, session_id: str) -> None:
        self._session_queues.pop(session_id, None)

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        request_id, future = await self.start_request(method, params)
        wait_timeout = self.request_timeout if timeout is None else timeout
        try:
            response = await asyncio.wait_for(future, timeout=wait_timeout)
        except asyncio.TimeoutError as exc:
            self._pending_responses.pop(request_id, None)
            raise TransportUnavailable(f"Antigravity ACP {method} timed out") from exc
        finally:
            self._pending_responses.pop(request_id, None)
        return self._unwrap_response(response, method=method)

    async def start_request(
        self,
        method: str,
        params: dict[str, Any],
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        async with self._lock:
            await self._ensure_started()
            return await self._send_request_locked(method, params)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        async with self._lock:
            if not self.is_alive():
                return
            await self._write_json({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(
        self,
        request_id: Any,
        *,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        async with self._lock:
            if not self.is_alive():
                raise TransportUnavailable("Antigravity ACP process is not running")
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
            if error is not None:
                payload["error"] = error
            else:
                payload["result"] = {} if result is None else result
            await self._write_json(payload)

    async def close(self) -> None:
        async with self._lock:
            await self._discard_process()

    async def restart(self) -> None:
        await self.close()

    @staticmethod
    def _unwrap_response(response: dict[str, Any], *, method: str) -> dict[str, Any]:
        if "error" in response and response["error"] is not None:
            raise TransportUnavailable(_extract_acp_error(response, f"Antigravity ACP {method} failed"))
        result = response.get("result", {})
        return result if isinstance(result, dict) else {"value": result}

    async def _ensure_started(self) -> None:
        if self._process is not None and self._process.returncode is None and self._initialized:
            return
        await self._discard_process()
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=self._STDOUT_LIMIT,
            )
        except OSError as exc:
            raise TransportUnavailable(f"failed to start Antigravity ACP ({self.command[0]}): {exc}") from exc
        self._process = proc
        self._stream_error = None
        self._connection_generation += 1
        generation = self._connection_generation
        self._reader_task = asyncio.create_task(self._reader_loop(proc, generation))
        self._stderr_task = asyncio.create_task(self._stderr_loop(proc))
        try:
            req_id, future = await self._send_request_locked(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {
                        "name": self.client_name,
                        "version": self.client_version,
                    },
                },
            )
            try:
                response = await asyncio.wait_for(future, timeout=self.request_timeout)
            finally:
                self._pending_responses.pop(req_id, None)
            result = self._unwrap_response(response, method="initialize")
            caps = result.get("agentCapabilities")
            self._agent_capabilities = dict(caps) if isinstance(caps, dict) else {}
            self._initialized = True
        except BaseException:
            await self._discard_process()
            raise

    async def _send_request_locked(
        self,
        method: str,
        params: dict[str, Any],
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_responses[request_id] = future
        try:
            await self._write_json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        except BaseException:
            self._pending_responses.pop(request_id, None)
            raise
        return request_id, future

    async def _write_json(self, payload: dict[str, Any]) -> None:
        proc = self._process
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise TransportUnavailable("Antigravity ACP process is not running")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            proc.stdin.write(line)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise TransportUnavailable(f"Antigravity ACP stdin write failed: {exc}") from exc

    async def _reader_loop(self, proc: asyncio.subprocess.Process, generation: int) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    _log_degrade("antigravity_acp_invalid_json", preview=text[:120])
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface wire failure to waiters
            self._fail_stream(exc, generation)
            return
        tail = " | ".join(list(self._stderr_tail)[-3:])
        reason = f"Antigravity ACP stdout closed (rc={proc.returncode})"
        if tail:
            reason = f"{reason}: {tail}"
        self._fail_stream(TransportUnavailable(reason), generation)

    async def _stderr_loop(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                raw_line = await proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_tail.append(line[:400])
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def _dispatch(self, message: dict[str, Any]) -> None:
        has_method = "method" in message and bool(message.get("method"))
        if not has_method and "id" in message:
            req_id = message.get("id")
            future = self._pending_responses.pop(req_id, None)
            if future is None and isinstance(req_id, str) and req_id.isdigit():
                future = self._pending_responses.pop(int(req_id), None)
            if future is not None and not future.done():
                future.set_result(message)
            return
        params = message.get("params")
        session_id = str(params.get("sessionId", "") or "") if isinstance(params, dict) else ""
        if session_id:
            self.queue_for(session_id).put_nowait(message)
            callback = self._session_message_callback
            if callback is not None:
                try:
                    callback(session_id, message)
                except Exception as exc:  # noqa: BLE001 - callback must never break reader loop
                    _log_degrade(
                        "antigravity_session_activity_callback_failed",
                        session_id=session_id,
                        error=exc,
                    )

    def _fail_stream(self, error: BaseException, generation: int) -> None:
        if generation != self._connection_generation:
            return
        self._initialized = False
        wrapped = _as_acp_unavailable(error)
        self._stream_error = wrapped
        for req_id, future in list(self._pending_responses.items()):
            self._pending_responses.pop(req_id, None)
            if not future.done():
                future.set_exception(wrapped)
        sentinel = _AcpStreamFailure(wrapped, generation)
        for queue in list(self._session_queues.values()):
            queue.put_nowait(sentinel)

    async def _discard_process(self) -> None:
        self._initialized = False
        proc = self._process
        self._process = None
        reader = self._reader_task
        self._reader_task = None
        stderr_task = self._stderr_task
        self._stderr_task = None
        if proc is not None and proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        for task in (reader, stderr_task):
            if task is not None and not task.done():
                task.cancel()
        if reader is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if stderr_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stderr_task
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=self._TERMINATE_GRACE_SECONDS)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(proc.wait(), timeout=self._KILL_GRACE_SECONDS)
        err = TransportUnavailable("Antigravity ACP process closed")
        for req_id, future in list(self._pending_responses.items()):
            self._pending_responses.pop(req_id, None)
            if not future.done():
                future.set_exception(err)


_ANTIGRAVITY_GOAL_MARKER_RE = re.compile(r"[ \t]*<!--\s*GOAL_[A-Z_]+\s*-->[ \t]*")


def _clean_antigravity_text(text: str) -> str:
    """Strip internal Antigravity /goal control comments from visible chat text."""
    if "<!--" not in text:
        return text
    return _ANTIGRAVITY_GOAL_MARKER_RE.sub("", text)


def _format_acp_tool_summary(tool_name: str, title: str, raw_input: Any) -> str:
    if isinstance(raw_input, dict):
        for key in ("CommandLine", "command", "Path", "TargetFile", "path", "Query", "query", "Url", "url"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return _compact_tool_summary(val.strip())
    if title and title.strip() and title.strip() != tool_name:
        return _compact_tool_summary(title.strip())
    if raw_input:
        return _compact_tool_summary(raw_input)
    return _compact_tool_summary(tool_name or "tool")


def _acp_usage_to_walkcode(
    prompt_usage: dict[str, Any] | None,
    usage_update: dict[str, Any] | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(prompt_usage, dict):
        mapping = {
            "inputTokens": "input_tokens",
            "outputTokens": "output_tokens",
            "cachedReadTokens": "cache_read_input_tokens",
            "cachedWriteTokens": "cache_creation_input_tokens",
            "thoughtTokens": "thought_tokens",
            "totalTokens": "total_tokens",
        }
        for src, dst in mapping.items():
            val = prompt_usage.get(src)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                out[dst] = int(val)
    if isinstance(usage_update, dict):
        size = usage_update.get("size")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and int(size) > 0:
            out["model_context_window"] = int(size)
        used = usage_update.get("used")
        if isinstance(used, (int, float)) and not isinstance(used, bool) and "input_tokens" not in out:
            out["input_tokens"] = int(used)
    return out


class AntigravityAcpTransport:
    """Channel-native AgentTransport backed by ``agy acp --stdio``."""

    kind = "antigravity_acp"
    model_list_source = "antigravity acp"

    def __init__(
        self,
        *,
        client: Any | None = None,
        cli_path: str | None = None,
        mode: str = "",
        default_model: str = "",
        sandbox: bool = False,
        dangerously_skip_permissions: bool = False,
        app_data_dir: str = "",
        gemini_dir: str = "",
        agent: str = "",
        environment_context: str = "",
        event_silence_ceiling: float = 3600.0,
        unsolicited_settle_grace: float = 2.0,
        unsolicited_thinking_grace: float = 15.0,
        background_text_flush_grace: float = 1.5,
    ):
        self.cli_path = resolve_antigravity_cli_path(cli_path) if client is None else (cli_path or "agy")
        self.mode = str(mode or "").strip()
        self.default_model = str(default_model or "").strip()
        self.sandbox = bool(sandbox)
        self.dangerously_skip_permissions = bool(dangerously_skip_permissions)
        self.app_data_dir = str(app_data_dir or "").strip()
        self.gemini_dir = str(gemini_dir or "").strip()
        self.agent = str(agent or "").strip()
        self.environment_context = environment_context
        self.event_silence_ceiling = float(event_silence_ceiling)
        self.unsolicited_settle_grace = float(unsolicited_settle_grace)
        self.unsolicited_thinking_grace = float(unsolicited_thinking_grace)
        self.background_text_flush_grace = float(background_text_flush_grace)
        if client is not None:
            self.client = client
        elif self.cli_path:
            self.client = AntigravityAcpClient(
                command=_build_acp_command(
                    self.cli_path,
                    sandbox=self.sandbox,
                    dangerously_skip_permissions=self.dangerously_skip_permissions,
                    app_data_dir=self.app_data_dir,
                    gemini_dir=self.gemini_dir,
                    agent=self.agent,
                )
            )
        else:
            self.client = None
        # handle_id -> conversation_id (ACP sessionId)
        self._handles: dict[str, str] = {}
        # conversation_id -> active handle_id (reverse lookup for unsolicited wakeups)
        self._conv_to_handle: dict[str, str] = {}
        # handle_id -> cwd
        self._handle_cwds: dict[str, str] = {}
        # handle_id -> (request_id, prompt_future) for the latest in-flight session/prompt
        self._active_prompts: dict[str, tuple[int, asyncio.Future[dict[str, Any]]]] = {}
        # handle_id -> wakeup event signaled whenever a new prompt starts or handle shuts down
        self._prompt_wakeups: dict[str, asyncio.Event] = {}
        # handle_id -> count of submit_turn calls currently awaiting stdin/start_request
        self._submitting_prompts: dict[str, int] = {}
        # handle_ids currently inside _turn_event_stream
        self._active_streams: set[str] = set()
        # handle_ids that received actionable unsolicited messages while no
        # active prompt owned them (survives wind-down / status-card refresh races)
        self._pending_unsolicited: set[str] = set()
        self._activity_callback: Callable[[str], None] | None = None
        # conversation_id -> current model id
        self._session_models: dict[str, str] = {}
        # conversation_id -> {"effort": ...}
        self._session_overrides: dict[str, dict[str, str]] = {}
        # conversation_id -> last usage_update {"used": ..., "size": ...}
        self._session_usage_updates: dict[str, dict[str, Any]] = {}
        # rid -> {"rpc_id": ..., "session_id": ..., "options": [...], "tool_name": ...}
        self._pending_permissions: dict[str, dict[str, Any]] = {}
        # Cached model catalog & effort options from ACP session/new or session/resume
        self._available_models: list[dict[str, Any]] = []
        self._available_efforts: list[str] = list(_ANTIGRAVITY_EFFORTS)
        self._logged_unhandled_updates: set[str] = set()
        if self.client is not None:
            register_msg_cb = getattr(self.client, "set_session_message_callback", None)
            if callable(register_msg_cb):
                register_msg_cb(self._on_client_session_message)

    def set_activity_callback(self, callback: Callable[[str], None] | None) -> None:
        self._activity_callback = callback

    def has_pending_turn(self, handle: TransportHandle) -> bool:
        if not self.handle_is_live(handle.handle_id):
            return False
        if (
            handle.handle_id in self._active_prompts
            or self._submitting_prompts.get(handle.handle_id, 0) > 0
        ):
            return True
        if handle.handle_id in self._pending_unsolicited:
            conv_id = self._handles.get(handle.handle_id, "")
            if conv_id and self.client is not None and not self.client.queue_for(conv_id).empty():
                return True
            self._pending_unsolicited.discard(handle.handle_id)
        return False

    def _prompt_wakeup(self, handle_id: str) -> asyncio.Event:
        evt = self._prompt_wakeups.get(handle_id)
        if evt is None:
            evt = asyncio.Event()
            self._prompt_wakeups[handle_id] = evt
        return evt

    def _signal_prompt_wakeup(self, handle_id: str) -> None:
        evt = self._prompt_wakeups.get(handle_id)
        if evt is not None:
            evt.set()

    def _register_handle(self, handle_id: str, conv_id: str, cwd: str) -> None:
        self._handles[handle_id] = conv_id
        self._conv_to_handle[conv_id] = handle_id
        self._handle_cwds[handle_id] = cwd

    def _unregister_handle(self, handle_id: str) -> str:
        conv_id = self._handles.pop(handle_id, "")
        if conv_id and self._conv_to_handle.get(conv_id) == handle_id:
            self._conv_to_handle.pop(conv_id, None)
        self._handle_cwds.pop(handle_id, None)
        active = self._active_prompts.pop(handle_id, None)
        if active is not None:
            active[1].add_done_callback(_consume_superseded_future)
        self._submitting_prompts.pop(handle_id, None)
        self._pending_unsolicited.discard(handle_id)
        self._signal_prompt_wakeup(handle_id)
        self._prompt_wakeups.pop(handle_id, None)
        return conv_id

    def _on_client_session_message(self, conv_id: str, message: dict[str, Any]) -> None:
        if not _is_actionable_unsolicited_message(message):
            return
        handle_id = self._conv_to_handle.get(conv_id, "")
        if not handle_id or not self.handle_is_live(handle_id):
            return
        if (
            handle_id in self._active_prompts
            or self._submitting_prompts.get(handle_id, 0) > 0
        ):
            return
        # Mark pending unsolicited work even if a stream is winding down (e.g.
        # suspended inside terminal yield or Orchestrator's status-card refresh)
        # so runner()'s has_pending_turn() re-check always picks it up.
        self._pending_unsolicited.add(handle_id)
        if handle_id in self._active_streams:
            return
        callback = self._activity_callback
        if callback is not None:
            callback(handle_id)

    def _available(self) -> bool:
        return self.client is not None

    def capabilities(self) -> TransportCapabilities:
        available = self._available()
        return TransportCapabilities(
            structured_input=available,
            structured_output=available,
            permission_callback=available,
            ask_user_question=False,
            set_model=available,
            resume_after_complete=available,
            external_tui_takeover=available,
        )

    def handle_is_live(self, handle_id: str) -> bool:
        if not handle_id or handle_id not in self._handles:
            return False
        if self.client is None:
            return False
        is_alive = getattr(self.client, "is_alive", None)
        return bool(is_alive()) if callable(is_alive) else True

    def handle_supports_reuse(self, handle_id: str) -> bool:
        return self.handle_is_live(handle_id)

    def thread_overrides(self, session_id: str) -> dict[str, str]:
        return dict(self._session_overrides.get(str(session_id or ""), {}))

    def _session_params(self, cwd: str, *, include_meta: bool = True) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": cwd,
            "mcpServers": [],
            "additionalDirectories": [str(attachment_download_dir())],
        }
        if include_meta and self.environment_context:
            params["_meta"] = {
                "antigravity": {
                    "systemPrompt": {"append": self.environment_context},
                }
            }
        return params

    def _ingest_session_metadata(self, session_id: str, result: dict[str, Any]) -> str:
        models_block = result.get("models")
        current_model = ""
        if isinstance(models_block, dict):
            current_model = str(models_block.get("currentModelId", "") or "").strip()
            raw_models = models_block.get("availableModels")
            if isinstance(raw_models, list) and raw_models:
                parsed: list[dict[str, Any]] = []
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    slug = str(item.get("modelId") or item.get("id") or "").strip()
                    if not slug:
                        continue
                    name = str(item.get("name") or slug).strip()
                    parsed.append({"slug": slug, "display_name": name})
                if parsed:
                    self._available_models = parsed
        config_options = result.get("configOptions")
        if isinstance(config_options, list):
            self._ingest_config_options(session_id, config_options)
        if current_model:
            self._session_models[session_id] = current_model
        return self._session_models.get(session_id, current_model)

    def _ingest_config_options(self, session_id: str, config_options: list[Any]) -> None:
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            opt_id = str(opt.get("id", "") or "").strip()
            if opt_id == "thought_level":
                val = str(opt.get("currentValue", "") or "").strip().lower()
                if val:
                    self._session_overrides.setdefault(session_id, {})["effort"] = val
                raw_opts = opt.get("options")
                if isinstance(raw_opts, list) and raw_opts:
                    efforts = [
                        str(item.get("value", "") or "").strip().lower()
                        for item in raw_opts
                        if isinstance(item, dict) and str(item.get("value", "") or "").strip()
                    ]
                    if efforts:
                        self._available_efforts = efforts

    async def _apply_post_open_settings(
        self,
        session_id: str,
        *,
        desired_model: str,
        current_model: str,
        current_mode: str,
    ) -> str:
        active_model = current_model
        if desired_model and desired_model != active_model:
            try:
                await self.client.request(
                    "session/set_model",
                    {"sessionId": session_id, "modelId": desired_model},
                )
                active_model = desired_model
                self._session_models[session_id] = desired_model
            except Exception as exc:  # noqa: BLE001 - keep session usable on default model
                _log_degrade(
                    "antigravity_set_model_on_open_failed",
                    session_id=session_id,
                    model=desired_model,
                    error=exc,
                )
        if self.mode and self.mode != current_mode:
            try:
                await self.client.request(
                    "session/set_mode",
                    {"sessionId": session_id, "modeId": self.mode},
                )
            except Exception as exc:  # noqa: BLE001
                _log_degrade(
                    "antigravity_set_mode_on_open_failed",
                    session_id=session_id,
                    mode=self.mode,
                    error=exc,
                )
        return active_model

    async def launch(self, spec: LaunchSpec) -> TransportHandle:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        result = await self.client.request("session/new", self._session_params(spec.cwd))
        conv_id = str(result.get("sessionId", "") or "").strip()
        if not conv_id:
            raise TransportUnavailable("Antigravity ACP session/new returned no sessionId")
        current_model = self._ingest_session_metadata(conv_id, result)
        modes = result.get("modes") if isinstance(result.get("modes"), dict) else {}
        current_mode = str(modes.get("currentModeId", "") or "").strip()
        current_model = await self._apply_post_open_settings(
            conv_id,
            desired_model=self.default_model,
            current_model=current_model,
            current_mode=current_mode,
        )
        handle_id = f"agy-{uuid.uuid4().hex}"
        self._register_handle(handle_id, conv_id, spec.cwd)
        return TransportHandle(
            handle_id=handle_id,
            transport_kind=self.kind,
            ref={
                "conversation_id": conv_id,
                "session_id": conv_id,
                "walkcode_session_id": spec.session_id,
                "cwd": spec.cwd,
            },
            model=current_model,
        )

    async def resume(self, spec: ResumeSpec) -> TransportHandle:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        conv_id = agent_session_id("antigravity_acp", spec.resume_ref)
        if not conv_id:
            raise CapabilityUnsupported("Antigravity ACP resume requires a conversation id")
        params = {"sessionId": conv_id, **self._session_params(spec.cwd)}
        result = await self.client.request("session/resume", params)
        resumed_id = str(result.get("sessionId", "") or conv_id).strip()
        current_model = self._ingest_session_metadata(resumed_id, result)
        modes = result.get("modes") if isinstance(result.get("modes"), dict) else {}
        current_mode = str(modes.get("currentModeId", "") or "").strip()
        desired_model = str(spec.model or "").strip() or self.default_model
        current_model = await self._apply_post_open_settings(
            resumed_id,
            desired_model=desired_model,
            current_model=current_model,
            current_mode=current_mode,
        )
        handle_id = f"agy-{uuid.uuid4().hex}"
        self._register_handle(handle_id, resumed_id, spec.cwd)
        return TransportHandle(
            handle_id=handle_id,
            transport_kind=self.kind,
            ref={
                "conversation_id": resumed_id,
                "session_id": resumed_id,
                "walkcode_session_id": spec.session_id,
                "cwd": spec.cwd,
            },
            model=current_model,
        )

    async def start_new_thread(self, handle: TransportHandle, *, model: str = "") -> TransportHandle:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        cwd = self._handle_cwds.get(handle.handle_id) or str(handle.ref.get("cwd", "") or os.getcwd())
        walkcode_sid = str(handle.ref.get("walkcode_session_id", "") or handle.handle_id)
        fresh = await self.launch(LaunchSpec(cwd=cwd, session_id=walkcode_sid))
        desired_model = str(model or "").strip()
        if desired_model and desired_model != fresh.model:
            res = await self.set_model(fresh, desired_model)
            if res.accepted:
                fresh = TransportHandle(
                    handle_id=fresh.handle_id,
                    transport_kind=fresh.transport_kind,
                    ref=dict(fresh.ref),
                    model=desired_model,
                )
        return fresh

    def _conv_id_for_handle(self, handle: TransportHandle) -> str:
        conv_id = self._handles.get(handle.handle_id, "")
        if conv_id:
            return conv_id
        return agent_session_id("antigravity_acp", handle.ref)

    async def submit_turn(
        self,
        handle: TransportHandle,
        turn: TurnInput,
        idempotency_key: str,
    ) -> None:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        conv_id = self._handles.get(handle.handle_id)
        if not conv_id:
            raise TransportUnavailable("Antigravity ACP handle is not active; resume required")
        prompt_text = _compose_turn_text(turn)
        self._submitting_prompts[handle.handle_id] = self._submitting_prompts.get(handle.handle_id, 0) + 1
        try:
            req_id, future = await self.client.start_request(
                "session/prompt",
                {
                    "sessionId": conv_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
            )
            if handle.handle_id not in self._handles:
                future.add_done_callback(_consume_superseded_future)
                raise TransportUnavailable("Antigravity ACP handle was closed during submit")
            previous = self._active_prompts.get(handle.handle_id)
            if previous is not None and previous[0] != req_id:
                previous[1].add_done_callback(_consume_superseded_future)
            self._active_prompts[handle.handle_id] = (req_id, future)
            self._pending_unsolicited.discard(handle.handle_id)
        finally:
            remaining = self._submitting_prompts.get(handle.handle_id, 1) - 1
            if remaining > 0:
                self._submitting_prompts[handle.handle_id] = remaining
            else:
                self._submitting_prompts.pop(handle.handle_id, None)
            self._signal_prompt_wakeup(handle.handle_id)

    async def events(self, handle: TransportHandle):
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        conv_id = self._handles.get(handle.handle_id)
        if not conv_id:
            raise TransportUnavailable("Antigravity ACP handle has no active turn")
        has_prompt = (
            handle.handle_id in self._active_prompts
            or self._submitting_prompts.get(handle.handle_id, 0) > 0
        )
        has_queued = not self.client.queue_for(conv_id).empty()
        if not has_prompt and not has_queued:
            raise TransportUnavailable("Antigravity ACP handle has no active turn")
        return self._turn_event_stream(handle, conv_id)

    async def _turn_event_stream(
        self,
        handle: TransportHandle,
        conv_id: str,
    ):
        queue = self.client.queue_for(conv_id)
        wakeup = self._prompt_wakeup(handle.handle_id)
        text_buf: list[str] = []
        saw_usage_after_text = False
        saw_usage_after_activity = False
        last_flushed_narration = ""
        tool_meta: dict[str, dict[str, Any]] = {}
        started_tools: set[str] = set()
        open_tools: set[str] = set()
        emitted_any = False
        quiet_since = time.monotonic()

        def _has_pending_permissions() -> bool:
            return any(
                entry.get("session_id") == conv_id
                for entry in self._pending_permissions.values()
            )

        def _flush_narration() -> AgentEvent | None:
            nonlocal saw_usage_after_text, last_flushed_narration
            saw_usage_after_text = False
            if not text_buf:
                return None
            combined = _clean_antigravity_text("".join(text_buf)).strip()
            text_buf.clear()
            if not combined:
                return None
            last_flushed_narration = combined
            return AgentEvent(
                AgentEventType.TURN_NARRATION,
                {"text": combined, "conversation_id": conv_id},
            )

        def _translate_message(message: dict[str, Any]) -> list[AgentEvent]:
            nonlocal saw_usage_after_text, saw_usage_after_activity
            method = str(message.get("method", "") or "")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            out: list[AgentEvent] = []
            if method == "session/request_permission" and "id" in message:
                saw_usage_after_activity = False
                narration = _flush_narration()
                if narration is not None:
                    out.append(narration)
                out.append(self._register_permission_request(conv_id, message["id"], params))
                return out
            if method != "session/update":
                if method:
                    self._log_unhandled(f"method:{method}")
                return out
            update = params.get("update")
            if not isinstance(update, dict):
                return out
            update_type = str(update.get("sessionUpdate", "") or "")
            if update_type == "agent_message_chunk":
                content = update.get("content")
                if isinstance(content, dict) and content.get("type") == "text":
                    chunk = str(content.get("text", "") or "")
                    if chunk:
                        saw_usage_after_activity = False
                        if saw_usage_after_text:
                            narration = _flush_narration()
                            if narration is not None:
                                out.append(narration)
                        text_buf.append(chunk)
                return out
            if update_type == "agent_thought_chunk":
                saw_usage_after_activity = False
                # A thought chunk after a usage_update marks a new internal
                # iteration (e.g. /goal continuation), so flush the prior
                # iteration's narration immediately instead of holding it.
                if saw_usage_after_text:
                    narration = _flush_narration()
                    if narration is not None:
                        out.append(narration)
                # Keep silence timer alive without spamming internal thoughts into chat.
                return out
            if update_type == "usage_update":
                self._session_usage_updates[conv_id] = dict(update)
                saw_usage_after_activity = True
                if text_buf:
                    saw_usage_after_text = True
                return out
            if update_type == "config_option_update":
                opts = update.get("configOptions")
                if isinstance(opts, list):
                    self._ingest_config_options(conv_id, opts)
                return out
            if update_type == "session_info_update":
                native_title = str(
                    update.get("title") or update.get("summary") or ""
                ).strip()
                if native_title:
                    out.append(
                        AgentEvent(
                            AgentEventType.SESSION_TITLE,
                            {"title": native_title},
                        )
                    )
                return out
            if update_type in {"available_commands_update", "current_mode_update"}:
                return out
            if update_type in {"tool_call", "tool_call_update"}:
                saw_usage_after_activity = False
                tool_id = str(update.get("toolCallId", "") or "")
                prev = tool_meta.get(tool_id, {})
                tool_name = str(update.get("name", "") or prev.get("name", "") or "tool")
                title = str(update.get("title", "") or prev.get("title", "") or "")
                raw_input = update.get("rawInput") or update.get("args") or prev.get("raw_input")
                summary = _format_acp_tool_summary(tool_name, title, raw_input)
                tool_meta[tool_id] = {
                    "name": tool_name,
                    "title": title,
                    "raw_input": raw_input,
                    "summary": summary,
                }
                status = str(update.get("status", "") or "").lower()
                if update_type == "tool_call" or (status == "in_progress" and tool_id not in started_tools):
                    narration = _flush_narration()
                    if narration is not None:
                        out.append(narration)
                    started_tools.add(tool_id)
                    if tool_id and status not in {"completed", "failed", "error", "cancelled", "rejected"}:
                        open_tools.add(tool_id)
                    out.append(
                        AgentEvent(
                            AgentEventType.TOOL_STARTED,
                            {
                                "tool_id": tool_id,
                                "name": tool_name,
                                "summary": summary,
                                "status": "running",
                                "input": raw_input if isinstance(raw_input, dict) else {},
                            },
                        )
                    )
                elif status == "completed":
                    open_tools.discard(tool_id)
                    out.append(
                        AgentEvent(
                            AgentEventType.TOOL_COMPLETED,
                            {
                                "tool_id": tool_id,
                                "name": tool_name,
                                "summary": summary,
                                "status": "completed",
                            },
                        )
                    )
                elif status in {"failed", "error", "cancelled", "rejected"}:
                    open_tools.discard(tool_id)
                    out.append(
                        AgentEvent(
                            AgentEventType.TOOL_FAILED,
                            {
                                "tool_id": tool_id,
                                "name": tool_name,
                                "summary": summary,
                                "status": "failed",
                                "error": str(update.get("error", "") or status),
                            },
                        )
                    )
                return out
            if update_type:
                self._log_unhandled(update_type)
            return out

        def _build_final_text() -> str:
            raw_final = "".join(text_buf)
            text_buf.clear()
            final_text = _clean_antigravity_text(raw_final).strip()
            if not final_text and _ANTIGRAVITY_GOAL_MARKER_RE.search(raw_final):
                # Final /goal iteration emitted only a control marker
                # (e.g. <!-- GOAL_COMPLETE -->): preserve the last full
                # narration as the reliable final bubble instead of
                # leaving only a 600-char progress card or EMPTY_TURN_NOTICE.
                if last_flushed_narration:
                    final_text = last_flushed_narration
                elif "GOAL_CANCELLED" in raw_final:
                    final_text = "已取消 /goal。"
                else:
                    final_text = "✅ /goal 已完成。"
            return final_text

        self._active_streams.add(handle.handle_id)
        get_task: asyncio.Task[Any] | None = None
        wakeup_task: asyncio.Task[Any] | None = None
        was_waiting_permission = False

        async def _stop_get_task() -> Any | None:
            """Cancel any pending queue.get() before terminal yields/exits so it
            cannot pop and discard newly arriving messages while we yield. If it
            already popped an item, return that item for delivery.
            """
            nonlocal get_task
            task = get_task
            get_task = None
            if task is None:
                return None
            if task.done():
                if not task.cancelled():
                    with contextlib.suppress(BaseException):
                        return task.result()
                return None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            return None

        try:
            while True:
                if handle.handle_id not in self._handles:
                    return
                waiting_permission = _has_pending_permissions()
                if was_waiting_permission and not waiting_permission:
                    # Permission was just answered: reset quiet clock so an
                    # unsolicited wakeup doesn't immediately time out before
                    # agy starts the approved tool.
                    quiet_since = time.monotonic()
                was_waiting_permission = waiting_permission

                if get_task is None:
                    get_task = asyncio.create_task(queue.get())
                if wakeup_task is None:
                    wakeup_task = asyncio.create_task(wakeup.wait())
                active = self._active_prompts.get(handle.handle_id)
                submitting = self._submitting_prompts.get(handle.handle_id, 0) > 0
                wait_set: set[asyncio.Future[Any]] = {get_task, wakeup_task}
                # Only race against active[1] when no concurrent submit_turn is
                # mid-stdin.drain(): agy resolves the old RPC immediately on
                # receiving an overlapping session/prompt, before start_request
                # returns the new (req_id, future).
                if active is not None and not submitting:
                    wait_set.add(active[1])

                wait_timeout: float | None = None
                ceiling_remaining: float | None = None
                if self.event_silence_ceiling > 0:
                    ceiling_remaining = self.event_silence_ceiling - (time.monotonic() - quiet_since)
                    if ceiling_remaining <= 0:
                        await _stop_get_task()
                        timed_out = self._active_prompts.pop(handle.handle_id, None)
                        if timed_out is not None:
                            timed_out[1].add_done_callback(_consume_superseded_future)
                        self._pending_unsolicited.discard(handle.handle_id)
                        self._clear_pending_permissions(conv_id)
                        yield AgentEvent(
                            AgentEventType.SESSION_ERROR,
                            {
                                "error": f"Antigravity turn timed out after {int(self.event_silence_ceiling)}s of silence",
                                "conversation_id": conv_id,
                            },
                        )
                        return
                    wait_timeout = min(60.0, ceiling_remaining)

                if active is None and not submitting and not open_tools and not waiting_permission:
                    # Unsolicited background wakeup (e.g. IsDaemon schedule cron):
                    # settle once quiet for the grace window after model activity.
                    grace = (
                        self.unsolicited_settle_grace
                        if saw_usage_after_activity
                        else self.unsolicited_thinking_grace
                    )
                    idle_remaining = grace - (time.monotonic() - quiet_since)
                    if idle_remaining <= 0:
                        popped = await _stop_get_task()
                        saw_fresh_item = False
                        if popped is not None:
                            saw_fresh_item = True
                            if isinstance(popped, _AcpStreamFailure):
                                self._unregister_handle(handle.handle_id)
                                self._clear_pending_permissions(conv_id)
                                yield AgentEvent(
                                    AgentEventType.SESSION_ERROR,
                                    {"error": str(popped.error), "conversation_id": conv_id},
                                )
                                return
                            if isinstance(popped, dict):
                                for event in _translate_message(popped):
                                    if event.type != AgentEventType.SESSION_TITLE:
                                        emitted_any = True
                                    yield event
                        while not queue.empty():
                            buffered = queue.get_nowait()
                            saw_fresh_item = True
                            if isinstance(buffered, _AcpStreamFailure):
                                self._unregister_handle(handle.handle_id)
                                self._clear_pending_permissions(conv_id)
                                yield AgentEvent(
                                    AgentEventType.SESSION_ERROR,
                                    {"error": str(buffered.error), "conversation_id": conv_id},
                                )
                                return
                            if isinstance(buffered, dict):
                                for event in _translate_message(buffered):
                                    if event.type != AgentEventType.SESSION_TITLE:
                                        emitted_any = True
                                    yield event
                        if saw_fresh_item:
                            quiet_since = time.monotonic()
                            continue
                        if (
                            handle.handle_id in self._active_prompts
                            or self._submitting_prompts.get(handle.handle_id, 0) > 0
                            or open_tools
                            or _has_pending_permissions()
                        ):
                            continue
                        # Clear pending-unsolicited BEFORE terminal yields: any
                        # new message arriving while we yield will re-set it and
                        # sit safely in queue (get_task is stopped) for runner().
                        self._pending_unsolicited.discard(handle.handle_id)
                        final_text = _build_final_text()
                        if final_text:
                            yield AgentEvent(
                                AgentEventType.TURN_DELTA,
                                {
                                    "text": final_text,
                                    "conversation_id": conv_id,
                                    "model": self._session_models.get(conv_id, ""),
                                },
                            )
                            emitted_any = True
                        if emitted_any:
                            usage = _acp_usage_to_walkcode(
                                None,
                                self._session_usage_updates.get(conv_id),
                            )
                            payload: dict[str, Any] = {
                                "message": "",
                                "conversation_id": conv_id,
                                "stop_reason": "background_wakeup",
                                "model": self._session_models.get(conv_id, ""),
                            }
                            if usage:
                                payload["usage"] = usage
                            yield AgentEvent(AgentEventType.TURN_COMPLETED, payload)
                        return
                    wait_timeout = (
                        min(idle_remaining, wait_timeout)
                        if wait_timeout is not None
                        else idle_remaining
                    )
                elif (
                    active is not None
                    and not submitting
                    and saw_usage_after_text
                    and text_buf
                    and self.background_text_flush_grace >= 0
                    and not _ANTIGRAVITY_GOAL_MARKER_RE.search("".join(text_buf))
                ):
                    # While a non-daemon background task (e.g. interactive login
                    # command, schedule timer, subagent) keeps session/prompt open,
                    # agy emits the model's reply + usage_update and then stays
                    # quiet waiting for the task. Flush text_buf as a real bubble
                    # instead of hoarding it until prompt_future eventually resolves.
                    flush_remaining = self.background_text_flush_grace - (time.monotonic() - quiet_since)
                    if flush_remaining <= 0:
                        saw_usage_after_text = False
                        flushed_text = _build_final_text()
                        if flushed_text:
                            last_flushed_narration = ""
                            emitted_any = True
                            yield AgentEvent(
                                AgentEventType.TURN_DELTA,
                                {
                                    "text": flushed_text,
                                    "conversation_id": conv_id,
                                    "model": self._session_models.get(conv_id, ""),
                                },
                            )
                        continue
                    wait_timeout = (
                        min(flush_remaining, wait_timeout)
                        if wait_timeout is not None
                        else flush_remaining
                    )

                done, _pending = await asyncio.wait(
                    wait_set,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    continue
                if wakeup_task in done:
                    wakeup.clear()
                    wakeup_task = None
                if get_task in done:
                    item = get_task.result()
                    get_task = None
                    quiet_since = time.monotonic()
                    if isinstance(item, _AcpStreamFailure):
                        self._unregister_handle(handle.handle_id)
                        self._clear_pending_permissions(conv_id)
                        yield AgentEvent(
                            AgentEventType.SESSION_ERROR,
                            {
                                "error": str(item.error),
                                "conversation_id": conv_id,
                            },
                        )
                        return
                    if isinstance(item, dict):
                        for event in _translate_message(item):
                            if event.type != AgentEventType.SESSION_TITLE:
                                emitted_any = True
                            yield event
                if active is not None and active[1] in done:
                    if self._submitting_prompts.get(handle.handle_id, 0) > 0:
                        # A concurrent submit_turn is in flight; wait for wakeup
                        # to see whether it superseded active[0].
                        continue
                    latest = self._active_prompts.get(handle.handle_id)
                    if latest is None:
                        return
                    if latest[0] != active[0]:
                        # Mid-turn follow-up superseded active[0]: agy resolves
                        # the old RPC with an empty end_turn and transfers
                        # completion to latest[0]. Stay on the stream!
                        _consume_superseded_future(active[1])
                        continue
                    # Stop get_task BEFORE draining/yielding so newly arriving
                    # follow-up or unsolicited messages stay in queue instead of
                    # being popped into a discarded get_task during terminal yields.
                    popped = await _stop_get_task()
                    if popped is not None and not isinstance(popped, _AcpStreamFailure) and isinstance(popped, dict):
                        for event in _translate_message(popped):
                            if event.type != AgentEventType.SESSION_TITLE:
                                emitted_any = True
                            yield event
                    # Drain any notifications already buffered ahead of the prompt response.
                    while not queue.empty():
                        buffered = queue.get_nowait()
                        if isinstance(buffered, _AcpStreamFailure):
                            break
                        if isinstance(buffered, dict):
                            for event in _translate_message(buffered):
                                if event.type != AgentEventType.SESSION_TITLE:
                                    emitted_any = True
                                yield event
                    # Re-check after any yields during queue drain: a follow-up
                    # submit_turn or shutdown may have happened while suspended.
                    if self._submitting_prompts.get(handle.handle_id, 0) > 0:
                        continue
                    latest = self._active_prompts.get(handle.handle_id)
                    if latest is None:
                        return
                    if latest[0] != active[0]:
                        _consume_superseded_future(active[1])
                        continue
                    try:
                        response = active[1].result()
                        result = self.client._unwrap_response(response, method="session/prompt")
                    except Exception as exc:  # noqa: BLE001
                        is_alive = getattr(self.client, "is_alive", None)
                        if callable(is_alive) and not is_alive():
                            self._unregister_handle(handle.handle_id)
                        if self._active_prompts.get(handle.handle_id) == active:
                            self._active_prompts.pop(handle.handle_id, None)
                        self._pending_unsolicited.discard(handle.handle_id)
                        self._clear_pending_permissions(conv_id)
                        yield AgentEvent(
                            AgentEventType.SESSION_ERROR,
                            {
                                "error": str(exc),
                                "conversation_id": conv_id,
                            },
                        )
                        return
                    final_text = _build_final_text()
                    if self._active_prompts.get(handle.handle_id) == active:
                        self._active_prompts.pop(handle.handle_id, None)
                    self._pending_unsolicited.discard(handle.handle_id)
                    if final_text:
                        yield AgentEvent(
                            AgentEventType.TURN_DELTA,
                            {
                                "text": final_text,
                                "conversation_id": conv_id,
                                "model": self._session_models.get(conv_id, ""),
                            },
                        )
                    usage = _acp_usage_to_walkcode(
                        result.get("usage") if isinstance(result.get("usage"), dict) else None,
                        self._session_usage_updates.get(conv_id),
                    )
                    payload = {
                        "message": "",
                        "conversation_id": conv_id,
                        "stop_reason": str(result.get("stopReason", "") or "end_turn"),
                        "model": self._session_models.get(conv_id, ""),
                    }
                    if usage:
                        payload["usage"] = usage
                    yield AgentEvent(AgentEventType.TURN_COMPLETED, payload)
                    return
        finally:
            self._active_streams.discard(handle.handle_id)
            for task in (get_task, wakeup_task):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    def _register_permission_request(
        self,
        conv_id: str,
        rpc_id: Any,
        params: dict[str, Any],
    ) -> AgentEvent:
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        tool_call_id = str(tool_call.get("toolCallId", "") or "")
        tool_name = str(tool_call.get("name", "") or tool_call.get("title", "") or "tool")
        tool_kind = str(tool_call.get("kind", "") or "")
        tool_input = tool_call.get("rawInput") or tool_call.get("args") or {}
        if not isinstance(tool_input, dict):
            tool_input = {"value": tool_input}
        raw_options = params.get("options") if isinstance(params.get("options"), list) else []
        options = [dict(opt) for opt in raw_options if isinstance(opt, dict)]
        rid = f"agy-perm-{tool_call_id or rpc_id}-{uuid.uuid4().hex[:8]}"
        self._pending_permissions[rid] = {
            "rpc_id": rpc_id,
            "session_id": conv_id,
            "options": options,
            "tool_name": tool_name,
        }
        kinds = {str(opt.get("kind", "") or "").lower() for opt in options}
        actions = ["allow", "deny"]
        if "allow_always" in kinds:
            actions = ["allow", "always_allow", "deny"]
        return AgentEvent(
            AgentEventType.PERMISSION_REQUESTED,
            {
                "rid": rid,
                "tool_name": tool_name,
                "tool_input": dict(tool_input),
                "actions": actions,
                "high_risk": _antigravity_tool_is_high_risk(tool_name, tool_kind),
                "native_method": "session/request_permission",
                "title": str(tool_call.get("title", "") or ""),
            },
        )

    def _clear_pending_permissions(self, conv_id: str) -> None:
        for rid, entry in list(self._pending_permissions.items()):
            if entry.get("session_id") == conv_id:
                self._pending_permissions.pop(rid, None)

    def _log_unhandled(self, key: str) -> None:
        if key in self._logged_unhandled_updates:
            return
        self._logged_unhandled_updates.add(key)
        _log_degrade("antigravity_event_type_unhandled", event_type=key)

    async def approve_permission(
        self,
        handle: TransportHandle,
        rid: str,
        decision: dict[str, Any],
    ) -> None:
        entry = self._pending_permissions.pop(rid, None)
        if entry is None:
            raise TransportUnavailable(f"Antigravity permission request not found or already decided: {rid}")
        if not self._available():
            raise TransportUnavailable("Antigravity ACP client is unavailable")
        action = str(decision.get("action", "deny") or "deny").strip().lower()
        options: list[dict[str, Any]] = entry.get("options", [])
        option_id = self._pick_permission_option(action, options)
        if option_id:
            result: dict[str, Any] = {
                "outcome": {"outcome": "selected", "optionId": option_id}
            }
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        await self.client.respond(entry["rpc_id"], result=result)
        self._signal_prompt_wakeup(handle.handle_id)

    @staticmethod
    def _pick_permission_option(action: str, options: list[dict[str, Any]]) -> str:
        by_kind: dict[str, str] = {}
        for opt in options:
            kind = str(opt.get("kind", "") or "").lower()
            opt_id = str(opt.get("optionId", "") or "").strip()
            if kind and opt_id and kind not in by_kind:
                by_kind[kind] = opt_id
        if action == "always_allow":
            return by_kind.get("allow_always") or by_kind.get("allow_once") or ""
        if action in {"allow", "allow_once", "accept", "acceptforsession"}:
            return by_kind.get("allow_once") or by_kind.get("allow_always") or ""
        if action in {"deny", "reject", "reject_once", "decline"}:
            return by_kind.get("reject_once") or by_kind.get("reject_always") or ""
        return ""

    async def answer_user_question(
        self,
        handle: TransportHandle,
        rid: str,
        answers: dict[str, Any],
    ) -> None:
        raise CapabilityUnsupported(
            "Antigravity ACP renders questions directly in chat; reply with a normal message."
        )

    async def set_model(self, handle: TransportHandle, model: str) -> ControlResult:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        conv_id = self._conv_id_for_handle(handle)
        if not conv_id:
            return ControlResult(False, "missing_conversation_id")
        target = str(model or "").strip()
        if not target:
            return ControlResult(False, "empty_model")
        await self.client.request(
            "session/set_model",
            {"sessionId": conv_id, "modelId": target},
        )
        self._session_models[conv_id] = target
        return ControlResult(True, state="model_set")

    async def set_effort(
        self,
        handle: TransportHandle,
        effort: str,
        *,
        model: str = "",
    ) -> ControlResult:
        if not self._available():
            raise TransportUnavailable("Antigravity CLI (agy) is not installed or unavailable")
        conv_id = self._conv_id_for_handle(handle)
        if not conv_id:
            return ControlResult(False, "missing_conversation_id")
        target = str(effort or "").strip().lower()
        if target not in set(self._available_efforts or _ANTIGRAVITY_EFFORTS):
            supported = ", ".join(self._available_efforts or _ANTIGRAVITY_EFFORTS)
            return ControlResult(False, f"invalid effort {target!r}; supported: {supported}")
        result = await self.client.request(
            "session/set_config_option",
            {
                "sessionId": conv_id,
                "configId": "thought_level",
                "value": target,
            },
        )
        opts = result.get("configOptions")
        if isinstance(opts, list):
            self._ingest_config_options(conv_id, opts)
        self._session_overrides.setdefault(conv_id, {})["effort"] = target
        return ControlResult(True, state="effort_set")

    async def list_models(self) -> list[dict[str, Any]]:
        efforts = list(self._available_efforts or _ANTIGRAVITY_EFFORTS)
        return [
            {
                "slug": item["slug"],
                "display_name": item.get("display_name", item["slug"]),
                "efforts": efforts,
            }
            for item in self._available_models
        ]

    async def shutdown(self, handle: TransportHandle, mode: str) -> ControlResult:
        had_active = handle.handle_id in self._active_prompts
        conv_id = self._unregister_handle(handle.handle_id)
        if conv_id and self.client is not None:
            for rid, entry in list(self._pending_permissions.items()):
                if entry.get("session_id") == conv_id:
                    self._pending_permissions.pop(rid, None)
                    with contextlib.suppress(Exception):
                        await self.client.respond(
                            entry["rpc_id"],
                            result={"outcome": {"outcome": "cancelled"}},
                        )
            if had_active:
                with contextlib.suppress(Exception):
                    await self.client.notify("session/cancel", {"sessionId": conv_id})
            with contextlib.suppress(Exception):
                await self.client.request("session/close", {"sessionId": conv_id}, timeout=5.0)
            drop = getattr(self.client, "drop_session_queue", None)
            if callable(drop):
                drop(conv_id)
        return ControlResult(True, state="stopped")

    async def restart_backend(self) -> None:
        self._handles.clear()
        self._conv_to_handle.clear()
        self._handle_cwds.clear()
        for _req_id, fut in self._active_prompts.values():
            fut.add_done_callback(_consume_superseded_future)
        self._active_prompts.clear()
        self._submitting_prompts.clear()
        self._pending_unsolicited.clear()
        for evt in self._prompt_wakeups.values():
            evt.set()
        self._prompt_wakeups.clear()
        self._pending_permissions.clear()
        if self.client is not None:
            restart = getattr(self.client, "restart", None)
            if callable(restart):
                await restart()
            else:
                close = getattr(self.client, "close", None)
                if callable(close):
                    await close()
