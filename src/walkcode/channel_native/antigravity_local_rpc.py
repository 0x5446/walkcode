"""Local ConnectRPC client for co-writing live Antigravity (``agy``) TUI sessions.

Each running ``agy`` TUI (standalone or 1.6.0 Shared Server) hosts an embedded
ConnectRPC HTTP server bound to ``127.0.0.1:<httpPort>`` and protected by a
per-process ``0600`` CSRF token file under ``~/.gemini/antigravity-cli/daemon/``.
Delivering user messages to that same process preserves a single writer inside
``agy`` — no multi-process SQLite conflict, no killing the user's TUI, and live
sync back to the terminal.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CASCADE_STATUS_IDLE = "CASCADE_RUN_STATUS_IDLE"
CASCADE_STATUS_RUNNING = "CASCADE_RUN_STATUS_RUNNING"

DELIVERY_STRATEGIES: dict[str, str] = {
    "default": "MESSAGE_DELIVERY_STRATEGY_UNSPECIFIED",
    "queue": "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE",
    "immediate": "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
}

_SAFE_CASCADE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class AntigravityLocalRpcError(RuntimeError):
    """Structured failure when discovering or calling the local ``agy`` RPC."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = str(reason or "rpc_error")
        self.detail = str(detail or self.reason)
        super().__init__(f"{self.reason}: {self.detail}" if detail else self.reason)


@dataclass(frozen=True)
class AntigravityLocalRpcEndpoint:
    pid: int
    http_port: int
    csrf_token: str
    ls_version: str = ""
    discovery_path: str = ""

    def __repr__(self) -> str:
        # Never leak csrf_token into logs, tracebacks, or debug dumps.
        return (
            f"AntigravityLocalRpcEndpoint(pid={self.pid}, http_port={self.http_port}, "
            f"ls_version={self.ls_version!r}, csrf_token='***')"
        )


@dataclass(frozen=True)
class AntigravityCascadeState:
    endpoint: AntigravityLocalRpcEndpoint
    cascade_id: str
    status: str
    step_count: int
    summary: str = ""


@dataclass(frozen=True)
class AntigravityLocalRpcInjectResult:
    cascade_id: str
    pid: int
    http_port: int
    client_message_id: str
    delivery_strategy: str
    prior_status: str = ""


def default_antigravity_home(explicit: str | Path | None = None) -> Path:
    raw = str(explicit or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def _validate_cascade_id(cascade_id: str) -> str:
    cleaned = str(cascade_id or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_CASCADE_ID_RE.match(cleaned):
        raise AntigravityLocalRpcError("invalid_cascade_id", f"unsafe cascade_id: {cascade_id!r}")
    return cleaned


def _pid_owned_by_current_user(pid: int) -> bool:
    if pid <= 0:
        return False
    current_uid = os.getuid()
    proc_dir = Path(f"/proc/{pid}")
    if proc_dir.exists():
        try:
            return proc_dir.stat().st_uid == current_uid
        except OSError:
            return False
    try:
        out = subprocess.run(
            ["ps", "-o", "uid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    uid_text = out.stdout.strip()
    return uid_text.isdigit() and int(uid_text) == current_uid


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so x-codeium-csrf-token is never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"unexpected redirect ({code})",
            headers,
            fp,
        )


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _pids_holding_lock_via_lsof(lock_file: Path) -> set[int]:
    try:
        proc = subprocess.run(
            ["lsof", "-n", "-P", "-t", "--", str(lock_file)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return {int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()}


def _pids_holding_lock_via_proc(lock_file: Path) -> set[int]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return set()
    try:
        target_stat = lock_file.stat()
    except OSError:
        return set()
    target_key = (target_stat.st_dev, target_stat.st_ino)
    current_uid = os.getuid()
    holders: set[int] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != current_uid:
                continue
            fd_dir = entry / "fd"
            for fd in fd_dir.iterdir():
                try:
                    fd_stat = os.stat(fd)
                except OSError:
                    continue
                if (fd_stat.st_dev, fd_stat.st_ino) == target_key:
                    holders.add(int(entry.name))
                    break
        except OSError:
            continue
    return holders


def find_pids_holding_presence_lock(lock_file: Path) -> set[int]:
    """Return live PIDs owned by the current user that hold ``lock_file``.

    Prefer ``/proc`` on Linux (fast, zero subprocess spawn, already filtered to
    current UID) and fall back to ``lsof -t`` on macOS / non-proc systems.
    """
    proc_root = Path("/proc")
    if proc_root.is_dir() and os.access(proc_root, os.R_OK | os.X_OK):
        return _pids_holding_lock_via_proc(lock_file)
    pids = _pids_holding_lock_via_lsof(lock_file)
    return {pid for pid in pids if _pid_owned_by_current_user(pid)}


def discover_antigravity_rpc_endpoint(
    cascade_id: str,
    *,
    home: str | Path | None = None,
    pid_finder: Any = None,
) -> AntigravityLocalRpcEndpoint:
    """Resolve ``cascade_id`` -> lock holder PID -> ``daemon/cli_*.json``."""
    safe_id = _validate_cascade_id(cascade_id)
    base = default_antigravity_home(home)
    lock_file = base / "presence" / f"{safe_id}.lock"
    if not lock_file.exists():
        raise AntigravityLocalRpcError("lock_not_found", f"presence lock not found for {safe_id}")
    finder = pid_finder or find_pids_holding_presence_lock
    pids = {int(p) for p in finder(lock_file) if int(p) > 0}
    if not pids:
        raise AntigravityLocalRpcError("no_live_pid", f"no live process holds {lock_file.name}")
    daemon_dir = base / "daemon"
    if not daemon_dir.is_dir():
        raise AntigravityLocalRpcError("daemon_not_found", "daemon discovery directory missing")
    candidates = list(daemon_dir.glob("cli_*.json"))
    candidates.sort(key=_safe_mtime, reverse=True)
    for candidate in candidates:
        try:
            info = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(info, dict):
            continue
        try:
            pid = int(info.get("pid") or 0)
            http_port = int(info.get("httpPort") or 0)
        except (TypeError, ValueError):
            continue
        csrf_token = str(info.get("csrfToken") or "").strip()
        if pid in pids and 0 < http_port <= 65535 and csrf_token:
            return AntigravityLocalRpcEndpoint(
                pid=pid,
                http_port=http_port,
                csrf_token=csrf_token,
                ls_version=str(info.get("lsVersion") or ""),
                discovery_path=str(candidate),
            )
    raise AntigravityLocalRpcError(
        "daemon_not_found",
        f"no matching cli_*.json discovery file for PIDs {sorted(pids)}",
    )


def extract_latest_user_input_config(steps: list[Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract ``(userConfig, userAgentSpec)`` from the newest ``userInput`` step."""
    for step in reversed(steps):
        if not isinstance(step, dict):
            continue
        user_input = step.get("userInput")
        if not isinstance(user_input, dict):
            continue
        user_config = user_input.get("userConfig")
        user_agent_spec = user_input.get("userAgentSpec")
        if isinstance(user_config, dict) and isinstance(user_agent_spec, dict):
            return dict(user_config), dict(user_agent_spec)
    raise AntigravityLocalRpcError(
        "missing_user_input",
        "target conversation has no prior userInput step with userConfig and userAgentSpec",
    )


class AntigravityLocalRpcClient:
    """ConnectRPC HTTP+JSON client for a live local ``agy`` TUI process."""

    def __init__(
        self,
        *,
        home: str | Path | None = None,
        timeout: float = 10.0,
        pid_finder: Any = None,
    ):
        self.home = default_antigravity_home(home)
        self.timeout = max(1.0, float(timeout))
        self._pid_finder = pid_finder

    def discover(self, cascade_id: str) -> AntigravityLocalRpcEndpoint:
        return discover_antigravity_rpc_endpoint(
            cascade_id,
            home=self.home,
            pid_finder=self._pid_finder,
        )

    def call_rpc(
        self,
        endpoint: AntigravityLocalRpcEndpoint,
        method: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = (
            f"http://127.0.0.1:{endpoint.http_port}"
            f"/exa.language_server_pb.LanguageServerService/{method}"
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-codeium-csrf-token": endpoint.csrf_token,
            },
            method="POST",
        )
        effective_timeout = self.timeout if timeout is None else max(1.0, float(timeout))
        # Bypass ambient HTTP_PROXY/ALL_PROXY env vars and refuse 3xx redirects:
        # this endpoint is strictly local loopback (127.0.0.1) and the CSRF
        # token must never be routed through a proxy or redirect target.
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        try:
            with opener.open(req, timeout=effective_timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                if not raw.strip():
                    return {}
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise AntigravityLocalRpcError(
                        "rpc_invalid_response",
                        f"{method} expected JSON object, got {type(parsed).__name__}",
                    )
                return parsed
        except AntigravityLocalRpcError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", "replace")[:240]
            except Exception:
                err_body = ""
            # Scrub token defensively in case a server ever echoes headers.
            if endpoint.csrf_token and endpoint.csrf_token in err_body:
                err_body = err_body.replace(endpoint.csrf_token, "***")
            raise AntigravityLocalRpcError(
                "rpc_http_error",
                f"{method} HTTP {exc.code}: {err_body}".strip(),
            ) from exc
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if endpoint.csrf_token and endpoint.csrf_token in detail:
                detail = detail.replace(endpoint.csrf_token, "***")
            raise AntigravityLocalRpcError("rpc_network_error", f"{method} {detail}") from exc

    def inspect_cascade(
        self,
        cascade_id: str,
        *,
        endpoint: AntigravityLocalRpcEndpoint | None = None,
    ) -> AntigravityCascadeState:
        safe_id = _validate_cascade_id(cascade_id)
        ep = endpoint or self.discover(safe_id)
        traj = self.call_rpc(ep, "GetAllCascadeTrajectories", {})
        summaries = traj.get("trajectorySummaries")
        summary = summaries.get(safe_id, {}) if isinstance(summaries, dict) else {}
        status = str(summary.get("status") or "") if isinstance(summary, dict) else ""
        title_summary = (
            str(summary.get("summary") or "").strip() if isinstance(summary, dict) else ""
        )
        try:
            step_count = int(summary.get("stepCount") or 0) if isinstance(summary, dict) else 0
        except (TypeError, ValueError):
            step_count = 0
        return AntigravityCascadeState(
            endpoint=ep,
            cascade_id=safe_id,
            status=status,
            step_count=step_count,
            summary=title_summary,
        )

    def fetch_user_input_config(
        self,
        cascade_id: str,
        *,
        endpoint: AntigravityLocalRpcEndpoint | None = None,
    ) -> tuple[AntigravityLocalRpcEndpoint, dict[str, Any], dict[str, Any]]:
        safe_id = _validate_cascade_id(cascade_id)
        ep = endpoint or self.discover(safe_id)
        steps_resp = self.call_rpc(ep, "GetCascadeTrajectorySteps", {"cascadeId": safe_id})
        steps = steps_resp.get("steps")
        if not isinstance(steps, list):
            steps = []
        user_config, user_agent_spec = extract_latest_user_input_config(steps)
        return ep, user_config, user_agent_spec

    def inject_message(
        self,
        cascade_id: str,
        text: str,
        *,
        strategy: str = "queue",
        endpoint: AntigravityLocalRpcEndpoint | None = None,
        prior_status: str = "",
        client_message_id: str = "",
    ) -> AntigravityLocalRpcInjectResult:
        safe_id = _validate_cascade_id(cascade_id)
        delivery_strategy = DELIVERY_STRATEGIES.get(strategy)
        if not delivery_strategy:
            raise AntigravityLocalRpcError("invalid_strategy", f"unknown strategy: {strategy!r}")
        ep, user_config, user_agent_spec = self.fetch_user_input_config(safe_id, endpoint=endpoint)
        msg_id = str(client_message_id or uuid.uuid4())
        payload = {
            "cascadeId": safe_id,
            "items": [{"text": str(text)}],
            "cascadeConfig": user_config,
            "customAgentSpec": user_agent_spec,
            "blocking": False,
            "deliveryStrategy": delivery_strategy,
            "clientMessageId": msg_id,
        }
        self.call_rpc(ep, "SendUserCascadeMessage", payload)
        return AntigravityLocalRpcInjectResult(
            cascade_id=safe_id,
            pid=ep.pid,
            http_port=ep.http_port,
            client_message_id=msg_id,
            delivery_strategy=delivery_strategy,
            prior_status=prior_status,
        )

    async def ainspect_cascade(
        self,
        cascade_id: str,
        *,
        endpoint: AntigravityLocalRpcEndpoint | None = None,
    ) -> AntigravityCascadeState:
        return await asyncio.to_thread(self.inspect_cascade, cascade_id, endpoint=endpoint)

    async def afetch_user_input_config(
        self,
        cascade_id: str,
        *,
        endpoint: AntigravityLocalRpcEndpoint | None = None,
    ) -> tuple[AntigravityLocalRpcEndpoint, dict[str, Any], dict[str, Any]]:
        return await asyncio.to_thread(self.fetch_user_input_config, cascade_id, endpoint=endpoint)

    async def ainject_message(
        self,
        cascade_id: str,
        text: str,
        *,
        strategy: str = "queue",
        endpoint: AntigravityLocalRpcEndpoint | None = None,
        prior_status: str = "",
        client_message_id: str = "",
    ) -> AntigravityLocalRpcInjectResult:
        return await asyncio.to_thread(
            self.inject_message,
            cascade_id,
            text,
            strategy=strategy,
            endpoint=endpoint,
            prior_status=prior_status,
            client_message_id=client_message_id,
        )
