"""Cross-process PreToolUse decision channel ("gate") for Claude TUI sessions.

ADR 0046 v2 / ADR 0068. The headless transport closes the permission /
AskUserQuestion loop in-process: the SDK's ``can_use_tool`` callback floats a
card event, awaits a Future, and maps the human decision back to a
``PermissionResult``. TUI sessions run the PreToolUse hook in a *separate
process*, so the Future becomes a file rendezvous under the instance's TUI
hook spool:

    <state>.tui-hooks.d/gate/pending/<rid>.json     hook -> runtime request
    <state>.tui-hooks.d/gate/decisions/<rid>.json   runtime -> hook (write-once)
    <state>.tui-hooks.d/gate/serve.heartbeat        runtime drain liveness

The hook blocks polling decisions/<rid>.json until a decision lands or the
wait budget runs out. Pendings carry ``mode=block``. Hooks from before
ADR 0068 could also write ``mode=notify`` for Claude daemon jobs (no hook
waits on those); the runtime just deletes such files — see
``is_legacy_notify_pending``.

Decision mapping mirrors ``_ClaudePermissionBridge._result_from_decision``:

    allow / always_allow      -> {"permissionDecision": "allow"}
    deny                      -> {"permissionDecision": "deny", reason}
    answers (AskUserQuestion) -> {"permissionDecision": "allow",
                                  "updatedInput": {questions, answers}}
    pass                      -> no output (native permission flow takes over)

Fail-safe posture: no decision inside the wait budget -> the hook ABSTAINS
(returns no output) and Claude Code falls back to its native terminal prompt
— see ``timeout_decision``. Likewise when the runtime is not draining (stale
heartbeat) the hook abstains up front, so a TUI without its walkcode service
keeps the native terminal prompt flow. Nothing here denies blind.

This module must stay stdlib-only: the blocking hook path has to be
import-light, and both ``channel_native/__init__`` and
``claude_gate_transport`` import it (a dependency back into the package
would cycle).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

GATE_DIR_NAME = "gate"
PENDING_DIR_NAME = "pending"
DECISIONS_DIR_NAME = "decisions"
HEARTBEAT_FILE_NAME = "serve.heartbeat"

# Wait budget mirrors the headless bridge default (1800s). The hook entry in
# the profile settings must configure a *larger* Claude-side hook timeout
# (e.g. 1830) or Claude kills the hook first and the gate silently degrades
# to the native prompt.
DEFAULT_WAIT_TIMEOUT_SECONDS = 1800.0
DECISION_POLL_INTERVAL_SECONDS = 0.25
# Runtime drain touches the heartbeat every drain tick (~1s); anything this
# stale means no walkcode service is consuming the spool.
HEARTBEAT_FRESH_SECONDS = 45.0

ASK_USER_TOOL_NAMES = frozenset({"AskUserQuestion", "ask_user_question", "ask_question"})

# Tools that reliably trigger a native permission prompt when no allow rule
# covers them. Everything outside this set (internal tools, read-only tools)
# stays on the native flow so the gate never adds approvals that the terminal
# would not have asked for.
DEFAULT_GATE_TOOLS = frozenset({"Bash", "Edit", "Write", "MultiEdit", "NotebookEdit"})
ANTIGRAVITY_DEFAULT_GATE_TOOLS = frozenset(
    {
        "run_command",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "notebook_edit",
        "call_mcp_tool",
    }
)
_ANTIGRAVITY_EDIT_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "notebook_edit",
    }
)
_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"}) | _ANTIGRAVITY_EDIT_TOOLS

KIND_PERMISSION = "permission"
KIND_ASK_USER = "ask_user_question"

MODE_BLOCK = "block"
# Written only by hooks from before ADR 0068 (Claude daemon jobs). No hook
# waits on such a pending, so the runtime deletes it on sight.
LEGACY_MODE_NOTIFY = "notify"


def is_legacy_notify_pending(request: dict[str, Any] | None) -> bool:
    mode = str((request or {}).get("mode", "") or "").strip().lower()
    return mode == LEGACY_MODE_NOTIFY


class GateDecisionFailed(RuntimeError):
    """A card decision could not be delivered to the waiting hook.

    Lives here (stdlib module) so both ``claude_gate_transport`` (raises) and
    the orchestrator in ``channel_native/__init__`` (catches, flips the card
    to an honest result) can import it without a cycle.

    reasons: ``stale_gate`` (no hook is waiting any more: it timed out to the
    terminal, or the runtime restarted), ``already_resolved`` (another click
    decided this request first).
    """

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = str(reason or "unknown")


def gate_root(state_path: Path | str) -> Path:
    state_path = Path(state_path)
    return state_path.parent / f"{state_path.name}.tui-hooks.d" / GATE_DIR_NAME


def pending_dir(state_path: Path | str) -> Path:
    return gate_root(state_path) / PENDING_DIR_NAME


def decisions_dir(state_path: Path | str) -> Path:
    return gate_root(state_path) / DECISIONS_DIR_NAME


def heartbeat_path(state_path: Path | str) -> Path:
    return gate_root(state_path) / HEARTBEAT_FILE_NAME


def trace(event: str, **fields: Any) -> None:
    """One-line stderr trace for gate decision paths.

    The gate is a cross-process rendezvous: every degrade branch (abstain,
    timeout deny, pass) changes user-visible behavior, and without a trace the
    failure mode is undiagnosable after the fact (review finding).
    """
    parts = [f"walkcode-gate {event}"]
    parts.extend(f"{key}={value}" for key, value in fields.items())
    print(" ".join(parts), file=sys.stderr, flush=True)


def _safe_rid_filename(rid: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", str(rid or ""))[:120]
    return cleaned or "unknown"


def _ensure_private_dir(path: Path) -> None:
    """Create spool dirs owner-only: pendings carry tool inputs and answers."""
    path.mkdir(parents=True, exist_ok=True)
    for directory in (path, path.parent):
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)


def pending_path(state_path: Path | str, rid: str) -> Path:
    return pending_dir(state_path) / f"{_safe_rid_filename(rid)}.json"


def decision_path(state_path: Path | str, rid: str) -> Path:
    return decisions_dir(state_path) / f"{_safe_rid_filename(rid)}.json"


def _write_private_file(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    _write_private_file(tmp, json.dumps(payload, ensure_ascii=False, sort_keys=True))
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def touch_heartbeat(state_path: Path | str) -> None:
    path = heartbeat_path(state_path)
    _ensure_private_dir(path.parent)
    path.touch()


def heartbeat_fresh(state_path: Path | str, *, max_age: float = HEARTBEAT_FRESH_SECONDS) -> bool:
    try:
        mtime = heartbeat_path(state_path).stat().st_mtime
    except OSError:
        return False
    return (time.time() - mtime) <= max_age


def write_pending(state_path: Path | str, request: dict[str, Any]) -> Path:
    rid = str(request.get("rid", ""))
    path = pending_path(state_path, rid)
    _write_json_atomic(path, request)
    return path


def list_pending(state_path: Path | str) -> list[dict[str, Any]]:
    directory = pending_dir(state_path)
    if not directory.exists():
        return []
    requests: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        request = _read_json(path)
        if request is not None and request.get("rid"):
            requests.append(request)
    return requests


def read_pending(state_path: Path | str, rid: str) -> dict[str, Any] | None:
    data = _read_json(pending_path(state_path, rid))
    # Filename derivation is lossy (sanitize + truncate): reject a file whose
    # embedded rid differs, so colliding rids cannot share a rendezvous.
    if data is not None and str(data.get("rid", rid)) != str(rid):
        return None
    return data


def remove_pending(state_path: Path | str, rid: str) -> None:
    try:
        pending_path(state_path, rid).unlink()
    except OSError:
        pass


def write_decision(state_path: Path | str, rid: str, decision: dict[str, Any]) -> bool:
    """Write-once: only the first decision for an rid lands; later ones no-op."""
    path = decision_path(state_path, rid)
    _ensure_private_dir(path.parent)
    payload = dict(decision)
    payload.setdefault("rid", str(rid))
    payload.setdefault("decided_at", time.time())
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    _write_private_file(tmp, json.dumps(payload, ensure_ascii=False, sort_keys=True))
    try:
        os.link(tmp, path)  # atomic create-if-absent (write-once)
    except FileExistsError:
        return False
    except OSError:
        # Filesystems without hard links: degrade to exclusive create.
        try:
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(tmp.read_text(encoding="utf-8"))
        except FileExistsError:
            return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return True


def read_decision(state_path: Path | str, rid: str) -> dict[str, Any] | None:
    data = _read_json(decision_path(state_path, rid))
    if data is not None and str(data.get("rid", rid)) != str(rid):
        return None
    return data


def list_orphan_decision_paths(state_path: Path | str, *, min_age: float = 600.0) -> list[Path]:
    """Decision files with no pending counterpart (nobody will consume them).

    Left behind when a card is clicked after the hook already gave up; the
    drain loop reaps them (documented contract).
    """
    directory = decisions_dir(state_path)
    if not directory.exists():
        return []
    cutoff = time.time() - max(0.0, min_age)
    pending = pending_dir(state_path)
    orphans: list[Path] = []
    for path in directory.glob("*.json"):
        try:
            if path.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        if not (pending / path.name).exists():
            orphans.append(path)
    return orphans


def remove_decision(state_path: Path | str, rid: str) -> None:
    try:
        decision_path(state_path, rid).unlink()
    except OSError:
        pass


def wait_for_decision(
    state_path: Path | str,
    rid: str,
    *,
    timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    poll_interval: float = DECISION_POLL_INTERVAL_SECONDS,
) -> dict[str, Any] | None:
    """Blocking decision poll for the hook process.

    Returns the decision dict, ``{"action": "pass", ...}`` when the runtime
    stops draining mid-wait (stale heartbeat -> abstain to the native flow),
    or ``None`` on timeout (caller abstains to the native prompt via
    ``timeout_decision``).
    """
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        decision = read_decision(state_path, rid)
        if decision is not None:
            return decision
        if not heartbeat_fresh(state_path):
            return {"action": "pass", "reason": "walkcode_offline"}
        time.sleep(poll_interval)
    return None


@contextlib.contextmanager
def gate_lock(state_path: Path | str):
    """Cross-process lock for "is the hook still waiting?" decisions.

    The hook's timeout close (last decision read, then pending removal) and a
    card click's delivery (pending check, then decision write) must not
    interleave: a click landing between the hook's last read and its cleanup
    was written, reported as approved on the card, and then deleted while the
    terminal fell back. One lock file for the whole spool, never unlinked
    (unlinking a lock file races with its holders); critical sections are a
    few file operations.
    """
    root = gate_root(state_path)
    _ensure_private_dir(root)
    fd = os.open(root / "gate.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def cleanup_gate_files(state_path: Path | str, rid: str) -> None:
    remove_pending(state_path, rid)
    remove_decision(state_path, rid)


def ask_updated_input(tool_input: dict[str, Any], answers: dict[Any, Any]) -> dict[str, Any]:
    """AskUserQuestion answers -> ``updatedInput`` payload.

    Shared with ``_ClaudePermissionBridge._build_ask_updated_input``: answers
    are keyed by question index (int in-process, str after a JSON round trip)
    and map to the question text that Claude Code expects.
    """
    questions = tool_input.get("questions", [])
    if not isinstance(questions, list):
        questions = []
    answers_map: dict[str, str] = {}
    for index, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        question_text = str(
            question.get("question") or question.get("header") or question.get("prompt") or ""
        )
        if not question_text:
            continue
        value = answers.get(index)
        if value is None:
            value = answers.get(str(index))
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = ",".join(str(item) for item in value)
        answers_map[question_text] = str(value)
    return {"questions": questions, "answers": answers_map}


_COMPOUND_SHELL_TOKENS = ("&&", "||", ";", "|", "&", ">", "<", "`", "$(", "\n", "\r")


def _command_pattern_covers(pattern: str, command: str) -> bool:
    pattern = str(pattern or "").strip()
    cmd = str(command or "").strip()
    if not pattern or not cmd or pattern.lower().startswith("regex:"):
        # Stay conservative on regex/empty rules rather than risk over-suppressing.
        return False
    if pattern == "*":
        return True
    if pattern.endswith(":*"):
        prefix = pattern[:-2].strip()
        if not prefix:
            return False
        if any(token in cmd for token in _COMPOUND_SHELL_TOKENS):
            return False
        return cmd == prefix or cmd.startswith(prefix + " ") or cmd.startswith(prefix + "\t")
    return cmd == pattern


def _allow_rule_covers(rule: str, tool_name: str, tool_input: dict[str, Any]) -> bool:
    rule = str(rule or "").strip()
    if not rule:
        return False
    if rule == tool_name or rule == f"{tool_name}(*)":
        return True
    if tool_name == "run_command":
        if rule in {"command", "command(*)"}:
            return True
        cmd_match = re.fullmatch(r"command\((.+)\)", rule)
        if cmd_match is not None:
            command = str(tool_input.get("CommandLine") or tool_input.get("command") or "")
            return _command_pattern_covers(cmd_match.group(1), command)
    if tool_name in _ANTIGRAVITY_EDIT_TOOLS and rule in {"write_file", "write_file(*)"}:
        return True
    if (
        tool_name == "call_mcp_tool"
        or tool_name.startswith("mcp__")
        or tool_name.startswith("mcp_")
    ) and rule in {"mcp", "mcp(*)"}:
        return True
    match = re.fullmatch(rf"{re.escape(tool_name)}\((.+)\)", rule)
    if match is None:
        return False
    if tool_name == "Bash":
        command = str(tool_input.get("command", "") or "")
        return _command_pattern_covers(match.group(1), command)
    if tool_name == "run_command":
        command = str(tool_input.get("CommandLine") or tool_input.get("command") or "")
        return _command_pattern_covers(match.group(1), command)
    # Non-command argument rules (e.g. WebFetch(domain:...)) are not
    # evaluated here; treat as not covering so the gate stays safe.
    return False


def _classify_prompt_tool(
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    permission_mode: str = "",
    allow_rules: list[str] | None = None,
    ask_only: bool = False,
    gate_tools: list[str] | None = None,
) -> str:
    name = str(tool_name or "")
    if name in ASK_USER_TOOL_NAMES:
        return KIND_ASK_USER
    if ask_only:
        return ""
    permission_mode_lower = str(permission_mode or "").strip().lower()
    # bypassPermissions / always-proceed auto-allow, and plan's engine handles
    # its own gating, so abstaining is safe. dontAsk deliberately STAYS gated:
    # it means "don't prompt the terminal", and its native fallback is auto-deny
    # — exactly the case where a channel-side approval card is the only way to
    # say yes.
    if permission_mode_lower in {"bypasspermissions", "plan", "always-proceed"}:
        return ""
    gated_names = set(gate_tools) if gate_tools else set(DEFAULT_GATE_TOOLS)
    if name not in gated_names and not name.startswith("mcp__") and not name.startswith("mcp_"):
        return ""
    if permission_mode_lower in {"acceptedits", "accept-edits"} and name in _EDIT_TOOLS:
        return ""
    for rule in allow_rules or []:
        if _allow_rule_covers(rule, name, tool_input):
            return ""
    return KIND_PERMISSION


def should_gate(
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    permission_mode: str = "",
    allow_rules: list[str] | None = None,
    gate_mode: str = "auto",
    gate_tools: list[str] | None = None,
) -> str:
    """Return the blocking gate kind for this tool call, or "" for the native flow.

    In ``tui_first`` mode the PreToolUse hook NEVER blocks (the TUI pops its
    native prompt immediately with zero delay, and WalkCode sends a debounced
    notification + takeover card to the channel via ``should_notify_tui_wait``).
    """
    mode = str(gate_mode or "auto").strip().lower()
    if mode in {"off", "tui_first"}:
        return ""
    return _classify_prompt_tool(
        tool_name=tool_name,
        tool_input=tool_input,
        permission_mode=permission_mode,
        allow_rules=allow_rules,
        ask_only=(mode == "ask_only"),
        gate_tools=gate_tools,
    )


def should_notify_tui_wait(
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    permission_mode: str = "",
    allow_rules: list[str] | None = None,
    gate_mode: str = "auto",
    gate_tools: list[str] | None = None,
) -> str:
    """Return ``permission`` / ``ask_user_question`` when ``tui_first`` should
    schedule a debounced Feishu waiting+takeover notification card, else "".
    """
    mode = str(gate_mode or "auto").strip().lower()
    if mode != "tui_first":
        return ""
    return _classify_prompt_tool(
        tool_name=tool_name,
        tool_input=tool_input,
        permission_mode=permission_mode,
        allow_rules=allow_rules,
        ask_only=False,
        gate_tools=gate_tools,
    )


def profile_allow_rules(config_dir: str | Path) -> list[str]:
    """Best-effort read of ``permissions.allow`` from the profile settings."""
    if not config_dir:
        return []
    settings = _read_json(Path(config_dir).expanduser() / "settings.json")
    if not settings:
        return []
    permissions = settings.get("permissions")
    if not isinstance(permissions, dict):
        return []
    allow = permissions.get("allow")
    if not isinstance(allow, list):
        return []
    return [str(rule) for rule in allow if str(rule or "").strip()]


def antigravity_settings_permissions(settings_path: str | Path) -> tuple[str, list[str]]:
    """Best-effort read of ``toolPermission`` and ``permissions.allow`` from Antigravity settings.json."""
    if not settings_path:
        return "", []
    settings = _read_json(Path(settings_path).expanduser())
    if not settings:
        return "", []
    tool_permission = str(settings.get("toolPermission", "") or "").strip()
    permissions = settings.get("permissions")
    allow_rules: list[str] = []
    if isinstance(permissions, dict):
        allow = permissions.get("allow")
        if isinstance(allow, list):
            allow_rules = [str(rule) for rule in allow if str(rule or "").strip()]
    return tool_permission, allow_rules


def pre_tool_use_output(
    kind: str,
    decision: dict[str, Any],
    tool_input: dict[str, Any],
) -> dict[str, Any] | None:
    """Map a decision to PreToolUse ``hookSpecificOutput``; None = abstain."""
    action = str((decision or {}).get("action", "") or "deny")
    if action == "pass":
        return None
    output: dict[str, Any] = {"hookEventName": "PreToolUse"}
    if kind == KIND_ASK_USER:
        if action == "answers":
            answers = decision.get("answers", {})
            if not isinstance(answers, dict):
                answers = {}
            output["permissionDecision"] = "allow"
            output["updatedInput"] = ask_updated_input(tool_input, answers)
        else:
            output["permissionDecision"] = "deny"
            output["permissionDecisionReason"] = str(
                decision.get("reason", "") or "用户未通过 WalkCode 回答此问题"
            )
        return {"hookSpecificOutput": output}
    if action in {"allow", "allow_once", "accept", "acceptForSession", "always_allow"}:
        output["permissionDecision"] = "allow"
        return {"hookSpecificOutput": output}
    output["permissionDecision"] = "deny"
    output["permissionDecisionReason"] = str(decision.get("reason", "") or "Denied via WalkCode")
    return {"hookSpecificOutput": output}


def antigravity_pre_tool_use_output(
    kind: str,
    decision: dict[str, Any],
    tool_input: dict[str, Any],
) -> dict[str, Any]:
    """Map a gate decision to Antigravity ``PreToolUse`` hook stdout JSON.

    Antigravity ``PreToolUse`` requires a ``decision`` field (empty ``{}`` is
    treated as fail-closed deny).  Per https://antigravity.google/docs/hooks.md:

    - ``"allow"`` delegates to the next hook or default policy (abstain/pass).
    - ``"ask"`` hands an unanswered gate timeout off to the native terminal
      prompt (respecting Always Allow settings) so the TUI visibly prompts when
      the Feishu card flips to "handed off to terminal".
    - ``"auto_approve"`` approves a tool call that would otherwise prompt.
    - ``"deny"`` blocks execution with ``reason``.
    """
    action = str((decision or {}).get("action", "") or "deny")
    if action == "pass":
        if str((decision or {}).get("reason", "") or "") == "gate_timeout_fallback_to_native":
            return {
                "decision": "ask",
                "reason": "Feishu approval timed out; confirm in terminal.",
            }
        return {"decision": "allow"}
    if action in {"allow", "allow_once", "accept", "acceptForSession", "always_allow"}:
        return {"decision": "auto_approve"}
    return {
        "decision": "deny",
        "reason": str(decision.get("reason", "") or "Denied via WalkCode"),
    }


def timeout_decision(kind: str) -> dict[str, Any]:
    # Timing out ABSTAINS instead of denying: the hook returns no decision, so
    # Claude Code falls back to its native prompt and the user answers in the
    # terminal. Deny-on-timeout meant nobody could answer anywhere once the IM
    # card went unnoticed — "IM first, terminal after timeout" keeps both
    # surfaces usable (a later click on the stale card is reaped as an orphan
    # decision by the drain loop).
    return {"action": "pass", "reason": "gate_timeout_fallback_to_native"}
