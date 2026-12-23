"""Pure renderers from V3 view models to Lark/Feishu message payloads.

This module is the Lark analogue of ``render_view_text``: it turns the plain
view dicts produced by ``ViewModelFactory`` / ``Orchestrator._event_to_view``
into Feishu ``interactive`` card JSON or ``post`` rich-text content. It does no
IO and never imports the Lark SDK, so it stays unit-testable everywhere.

The card layouts are ported from the battle-tested V2 builders
(``git show main:src/walkcode/server.py``): permission card, AskUserQuestion
card, and health card. V2's ``{"rid", "b"}`` button values are replaced by the
V3 callback-token contract: every button value carries ``{"token", "action"}``,
which is exactly what ``LarkChannelAdapter.parse_event`` extracts.
"""

from __future__ import annotations

import json
from typing import Any

# Length budgets ported from V2: plan body 800, tool input JSON 500. The
# overall post budget stays below Lark's 30000-char message ceiling.
PLAN_BODY_LIMIT = 800
TOOL_INPUT_LIMIT = 500
POST_TEXT_LIMIT = 28000

_BUTTON_PRIMARY_ACTIONS = {
    "allow",
    "allow_once",
    "accept",
    "acceptForSession",
    "accept_edits",
    "plan_auto_accept",
    "always_allow",
    "confirm_takeover",
    "takeover_and_send",
    "takeover_approve",
    "save_title",
}
_BUTTON_DANGER_ACTIONS = {"deny", "decline", "cancel", "takeover_deny"}

_HEALTH_TEMPLATE = {
    "running": "blue",
    "idle": "turquoise",
    "waiting_permission": "orange",
    "waiting_user": "orange",
    "stale": "orange",
    "stopped": "grey",
    "error": "red",
}
_HEALTH_STATUS_LABEL = {
    "running": "🟢 运行中",
    "idle": "🟦 空闲",
    "waiting_permission": "🟠 等待权限确认",
    "waiting_user": "🟠 等待你的回答",
    "stale": "🟠 长时间无进展",
    "stopped": "⚪ 已结束",
    "error": "🔴 出错",
}


def escape_lark_md(text: str) -> str:
    """Escape lark_md structural chars so untrusted text renders literally.

    Ported from V2: option labels / tool input / agent output flow into card
    bodies; a prompt-injected agent could otherwise craft links, mentions, or
    inline formatting that impersonates system UI. Buttons use plain_text and
    need no escaping — only lark_md divs do.
    """
    if not text:
        return text
    for ch in ("\\", "`", "*", "_", "~", "[", "]", "(", ")", "<", ">", "#", "|"):
        text = text.replace(ch, "\\" + ch)
    return text


def _clip(text: str, limit: int, marker: str = "\n...") -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + marker


def _inline(text: str) -> str:
    return str(text or "").replace("\r", " ").replace("\n", " ")


def _post_message(text: str) -> dict[str, Any]:
    return {
        "msg_type": "post",
        "content": {"zh_cn": {"content": [[{"tag": "md", "text": _clip(str(text), POST_TEXT_LIMIT)}]]}},
    }


def _card_message(title: str, template: str, elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "msg_type": "interactive",
        "content": {
            # update_multi makes the card "shared": required by the message
            # PATCH endpoint that flips decided prompts into result cards —
            # patching a private (default) card is rejected by Lark, which
            # left settled permission/ask cards showing live buttons.
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": _clip(_inline(title), 120, "...")},
                "template": template,
            },
            "elements": elements,
        },
    }


def _md_div(content: str) -> dict[str, Any]:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _button(action: dict[str, Any], *, btn_type: str | None = None, label: str | None = None) -> dict[str, Any]:
    name = str(action.get("action", ""))
    if btn_type is None:
        if name in _BUTTON_PRIMARY_ACTIONS:
            btn_type = "primary"
        elif name in _BUTTON_DANGER_ACTIONS:
            btn_type = "danger"
        else:
            btn_type = "default"
    value: dict[str, Any] = {"action": name}
    token = str(action.get("token", "") or "")
    if token:
        value["token"] = token
    session_id = str(action.get("session_id", "") or "")
    if session_id:
        value["session_id"] = session_id
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": _clip(_inline(label or str(action.get("label", name))), 60, "...")},
        "type": btn_type,
        "value": value,
    }


def _action_row(buttons: list[dict[str, Any]]) -> dict[str, Any]:
    return {"tag": "action", "actions": buttons}


def _note(text: str) -> dict[str, Any]:
    return {"tag": "note", "elements": [{"tag": "plain_text", "content": text}]}


def _permission_card(view: dict[str, Any]) -> dict[str, Any]:
    tool_name = str(view.get("tool_name", "") or "")
    tool_input = view.get("tool_input", {})
    if not isinstance(tool_input, dict):
        tool_input = {"value": tool_input}

    plan = str(tool_input.get("plan", "") or "")
    if plan and tool_name in {"ExitPlanMode", "exit_plan_mode"}:
        content = escape_lark_md(_clip(plan, PLAN_BODY_LIMIT))
        title = "📋 计划待确认"
        template = "blue"
    else:
        input_str = _clip(json.dumps(tool_input, indent=2, ensure_ascii=False), TOOL_INPUT_LIMIT)
        content = f"**Tool:** `{escape_lark_md(tool_name)}`\n**Input:**\n```json\n{input_str}\n```"
        title = "🔐 权限请求（高风险）" if view.get("high_risk") else "🔐 权限请求"
        template = "red" if view.get("high_risk") else "orange"

    buttons = [_button(action) for action in view.get("actions", []) if isinstance(action, dict)]
    elements: list[dict[str, Any]] = [_md_div(content)]
    if buttons:
        elements.append(_action_row(buttons))
    return _card_message(title, template, elements)


def _ask_user_question_card(view: dict[str, Any]) -> dict[str, Any]:
    questions = view.get("questions")
    if not isinstance(questions, list):
        return _card_message("选择一个选项", "blue", [_md_div("⚠️ 无可用问题。")])
    submit = view.get("submit")
    if isinstance(submit, dict) and submit.get("token"):
        card = _ask_user_form_card(questions, submit)
    else:
        card = _ask_user_button_card(questions)
    return card


def _ask_user_button_card(questions: list[Any]) -> dict[str, Any]:
    # Immediate mode (one simple single-select question): plain buttons, one
    # click answers everything — no form round trip needed.
    elements: list[dict[str, Any]] = []
    for q_index, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        title = str(question.get("header") or question.get("prompt") or f"问题 {q_index + 1}")
        elements.append(_md_div(f"**{escape_lark_md(_inline(title))}**"))
        option_buttons = [
            _button(option)
            for option in question.get("options", [])
            if isinstance(option, dict)
        ]
        if option_buttons:
            elements.append(_action_row(option_buttons))
    return _card_message("请选择", "blue", elements)


def _ask_user_form_card(questions: list[Any], submit: dict[str, Any]) -> dict[str, Any]:
    # Batch mode uses a form container: every dropdown/input interaction stays
    # on the client, and one form_submit callback delivers all field values at
    # once (field names q{i} / q{i}_other — the server maps them back by
    # question index).
    form_elements: list[dict[str, Any]] = []
    for q_index, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        header = str(question.get("header") or "")
        prompt = str(question.get("prompt") or "")
        title = header or prompt or f"问题 {q_index + 1}"
        multi = bool(question.get("allow_multiple"))
        hint = "（多选）" if multi else "（单选）"
        rows = [f"**{escape_lark_md(_inline(title))}** {hint}"]
        if header and prompt and prompt != header:
            rows.append(escape_lark_md(_inline(prompt)))
        # Feishu silently drops the ENTIRE form element when it contains a div
        # child (live-verified 2026-07-03: div → empty card; markdown renders).
        form_elements.append({"tag": "markdown", "content": "\n".join(rows)})
        options = [
            {
                "text": {"tag": "plain_text", "content": _clip(_inline(str(option.get("label", ""))), 60, "...")},
                "value": str(o_index),
            }
            for o_index, option in enumerate(question.get("options", []))
            if isinstance(option, dict)
        ]
        if options:
            form_elements.append(
                {
                    "tag": "multi_select_static" if multi else "select_static",
                    "name": f"q{q_index}",
                    "placeholder": {"tag": "plain_text", "content": "请选择"},
                    "options": options,
                }
            )
        if question.get("other"):
            form_elements.append(
                {
                    "tag": "input",
                    "name": f"q{q_index}_other",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "✏️ 其他答案（选填，优先于上面的选择）",
                    },
                }
            )
    form_elements.append(
        {
            "tag": "button",
            "action_type": "form_submit",
            "name": "submit_all",
            "text": {"tag": "plain_text", "content": "✅ 提交全部"},
            "type": "primary",
            "value": {"action": str(submit.get("action", "submit_all")), "token": str(submit.get("token", ""))},
        }
    )
    elements: list[dict[str, Any]] = [
        {"tag": "form", "name": "ask_form", "elements": form_elements},
        _note("选择先暂存在本地，点「提交全部」才会一次性提交。"),
    ]
    return _card_message("请选择", "blue", elements)


def _session_ids_line(agent_session_id: str, session_id: str) -> str:
    """One row carrying both ids, agent-native first.

    Two ids, two jobs: ``Session`` is what you paste into ``codex resume`` /
    ``claude --resume``, ``WalkCode`` is what state.json and the logs are keyed
    by. Showing only the latter (the old layout) is what made /status look like
    it was reporting a session the CLI could not find.
    """
    bits = []
    if agent_session_id:
        bits.append(f"**Session**: `{agent_session_id}`")
    if session_id:
        bits.append(f"**WalkCode**: `{session_id}`")
    return "　".join(bits) if bits else "**Session**: —"


def _health_card(view: dict[str, Any]) -> dict[str, Any]:
    status = str(view.get("status", "") or "running")
    template = _HEALTH_TEMPLATE.get(status, "blue")
    status_label = _HEALTH_STATUS_LABEL.get(status, status)
    elapsed = int(float(view.get("elapsed", 0.0) or 0.0))
    minutes, seconds = divmod(elapsed, 60)
    duration = f"{minutes}分{seconds:02d}秒" if minutes else f"{seconds}秒"
    session_id = str(view.get("session_id", "") or "")
    # The agent's own session id: codex threadId / claude session uuid. This is
    # the id `codex resume` and `claude --resume` accept — session_id is the
    # WalkCode ledger key and resolves to nothing in either CLI.
    agent_session_id = _inline(str(view.get("agent_session_id", "") or "")).replace("`", "")
    # Model ids come from SDK events / config; strip backticks so a hostile
    # value cannot break out of the code span (V2 escape rationale applies).
    model = _inline(str(view.get("model", "") or "")).replace("`", "")
    context_used = int(view.get("context_used", 0) or 0)
    context_limit = int(view.get("context_limit", 0) or 0)
    if context_used and context_limit:
        percent = round(context_used * 100 / context_limit)
        context_label = f"{context_used / 1000:.1f}k / {context_limit // 1000}k（{percent}%）"
    elif context_used:
        context_label = f"{context_used / 1000:.1f}k"
    else:
        context_label = "—"
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": f"**状态**: {status_label}　**Agent**: {view.get('transport', '') or '—'}"},
        {"tag": "markdown", "content": f"**模型**: {f'`{model}`' if model else '—'}　**上下文**: {context_label}"},
        {"tag": "markdown", "content": _session_ids_line(agent_session_id, session_id)},
        {"tag": "markdown", "content": f"**时长**: {duration}　**目录**: {escape_lark_md(str(view.get('cwd', '') or '—'))}"},
    ]
    detail_bits = []
    if view.get("lifecycle_state"):
        detail_bits.append(f"**阶段**: {view['lifecycle_state']}")
    background_tasks = int(view.get("background_tasks", 0) or 0)
    if background_tasks:
        detail_bits.append(f"**后台**: {background_tasks} 个任务进行中")
    if view.get("writer_owner"):
        detail_bits.append(f"**写者**: {view['writer_owner']}")
    if view.get("last_progress_event"):
        detail_bits.append(f"**进展**: {escape_lark_md(_inline(str(view['last_progress_event'])))}")
    if detail_bits:
        elements.append({"tag": "markdown", "content": "　".join(detail_bits)})
    if view.get("cowrite_mode") == "antigravity_local_rpc":
        elements.append(
            _md_div("🔗 双端同步中：可直接回复追加消息（忙时默认排队，`/steer` 可立即插队）。")
        )
    elif view.get("readonly"):
        elements.append(_md_div("👀 只读观察中：接管后才能从这里发消息。"))
    reason = str(view.get("reason", "") or "")
    if status in {"error", "stale"} and reason:
        elements.append(_md_div(f"**原因**: {escape_lark_md(_inline(reason))}"))
    title = str(view.get("title", "") or "WalkCode 会话")
    if view.get("editing_title"):
        save_value: dict[str, Any] = {"action": "save_title"}
        cancel_action: dict[str, Any] = {"action": "cancel_edit_title", "label": "取消"}
        if session_id:
            save_value["session_id"] = session_id
            cancel_action["session_id"] = session_id
        elements.append(
            {
                "tag": "form",
                "name": "title_form",
                "elements": [
                    {
                        "tag": "input",
                        "name": "title",
                        "default_value": _clip(_inline(title), 40, ""),
                        "max_length": 40,
                        "width": "fill",
                        "placeholder": {"tag": "plain_text", "content": "输入新话题标题（最多 40 字）"},
                    },
                    {
                        "tag": "button",
                        "action_type": "form_submit",
                        "name": "save_title",
                        "text": {"tag": "plain_text", "content": "✅ 保存标题"},
                        "type": "primary",
                        "value": save_value,
                    },
                ],
            }
        )
        elements.append(
            _action_row([_button(cancel_action, btn_type="default")])
        )
    else:
        buttons = [_button(action) for action in view.get("actions", []) if isinstance(action, dict)]
        if buttons:
            elements.append(_action_row(buttons))
    return _card_message(title, template, elements)


def _tool_progress_line(entry: dict[str, Any]) -> str:
    if str(entry.get("kind", "") or "") == "narration":
        # Mid-turn assistant narration (ADR 0055): what the agent said it is
        # about to do, interleaved chronologically with the tool lines.
        text = _inline(str(entry.get("text", "") or "").strip())
        if len(text) > 300:
            text = text[:299] + "…"
        return f"💬 {escape_lark_md(text)}"
    status = str(entry.get("status", "") or "running")
    icon = {"running": "⏳", "completed": "✅", "failed": "❌"}.get(status, "⏳")
    row = f"{icon} `{escape_lark_md(str(entry.get('tool_name', '') or 'tool'))}`"
    summary = str(entry.get("summary", "") or "").strip()
    if summary:
        row += f" — {escape_lark_md(_inline(summary))}"
    return row


def _tool_progress_card(view: dict[str, Any]) -> dict[str, Any]:
    # A burst of consecutive tool calls/results is coalesced into one card that
    # is patched in place (interactive cards are patchable via im.message.patch;
    # a post message is not, which is why appending was the only prior option).
    lines = view.get("lines")
    if isinstance(lines, list) and lines:
        entries = [ln for ln in lines if isinstance(ln, dict)]
    else:
        entries = [view]
    # Card color tracks TOOL outcomes only; narration lines carry no status
    # and must not hold an all-green burst on grey.
    tool_entries = [e for e in entries if str(e.get("kind", "") or "") != "narration"]
    statuses = {str(e.get("status", "") or "running") for e in tool_entries}
    if statuses == {"completed"}:
        template = "green"
    elif "failed" in statuses:
        template = "red"
    else:
        template = "grey"
    if len(entries) > 30:
        # Lark caps card sizes; a marathon burst must fold its head rather
        # than fail the patch call outright.
        folded = len(entries) - 30
        entries = entries[-30:]
        body_lines = [f"…（已折叠前 {folded} 行）"]
    else:
        body_lines = []
    body_lines.extend(_tool_progress_line(e) for e in entries)
    body = "\n".join(body_lines) or "⏳ `tool`"
    return _card_message("🔧 工具执行", template, [_md_div(body)])


def _takeover_prompt_card(view: dict[str, Any]) -> dict[str, Any]:
    summary = str(view.get("summary", "") or "").strip()
    rows = ["这个会话当前由本机 TUI 持有，从这里发消息需要先接管。"]
    if summary:
        rows.append(f"**待发送**: {escape_lark_md(_inline(summary))}")
    recoverability = str(view.get("recoverability", "") or "")
    if recoverability:
        rows.append(f"**可恢复性**: {recoverability}")
    buttons = [_button(action) for action in view.get("actions", []) if isinstance(action, dict)]
    elements: list[dict[str, Any]] = [_md_div("\n".join(rows))]
    if buttons:
        elements.append(_action_row(buttons))
    return _card_message("🔁 需要接管会话", "orange", elements)


def _takeover_confirmation_card(view: dict[str, Any]) -> dict[str, Any]:
    summary = str(view.get("summary", "") or "").strip()
    rows = ["确认接管会终止本机 TUI 进程，并把会话切到 IM 这边继续。"]
    if summary:
        rows.append(f"**待发送**: {escape_lark_md(_inline(summary))}")
    buttons = [_button(action) for action in view.get("actions", []) if isinstance(action, dict)]
    elements: list[dict[str, Any]] = [_md_div("\n".join(rows))]
    if buttons:
        elements.append(_action_row(buttons))
    return _card_message("⚠️ 确认接管", "orange", elements)


def _takeover_progress_card(view: dict[str, Any]) -> dict[str, Any]:
    phase = str(view.get("phase", "") or "")
    labels = {
        "terminating_external_tui": "正在停止 TUI 进程…",
        "resuming_structured": "正在接管会话…",
        "submitting_blocked_input": "正在发送你的消息…",
        "submitted_blocked_input": "接管完成，消息已发出，等待回复（首个回复可能需要几分钟）。",
        "completed": "接管完成，可以直接在这个话题里发消息了。",
        "failed": "接管失败",
    }
    text = labels.get(phase, "接管进行中…")
    reason = str(view.get("reason", "") or "")
    if reason and phase not in ("completed", "submitted_blocked_input"):
        text = f"{text}\n**原因**: {escape_lark_md(_inline(reason))}"
    template = (
        "green"
        if phase in ("completed", "submitted_blocked_input")
        else ("red" if phase == "failed" else "grey")
    )
    return _card_message("🔁 接管进度", template, [_md_div(text)])


def _manual_only_card(view: dict[str, Any]) -> dict[str, Any]:
    rows = [f"**原因**: {escape_lark_md(_inline(str(view.get('reason', '') or '')))}"]
    steps = view.get("suggested_steps", [])
    if isinstance(steps, list) and steps:
        rows.append("**手动步骤**:")
        rows.extend(f"{idx}. {escape_lark_md(_inline(str(step)))}" for idx, step in enumerate(steps, 1))
    return _card_message("🛑 无法自动接管", "red", [_md_div("\n".join(rows))])


def _hitl_stale_card(view: dict[str, Any]) -> dict[str, Any]:
    rows = [
        "接管前的这个人工确认请求已失效，不能再回答。",
        f"**类型**: {escape_lark_md(str(view.get('prompt_kind', '') or '—'))}",
        f"**原因**: {escape_lark_md(_inline(str(view.get('reason', '') or '—')))}",
    ]
    return _card_message("⌛ 请求已失效", "grey", [_md_div("\n".join(rows))])


_DECISION_LABELS = {
    "allow": ("✅ 已允许", "green"),
    "allow_once": ("✅ 已允许（本次）", "green"),
    "always_allow": ("✅ 已始终允许", "green"),
    "accept": ("✅ 已接受", "green"),
    "acceptForSession": ("✅ 本会话内接受", "green"),
    "deny": ("🚫 已拒绝", "grey"),
    "decline": ("🚫 已拒绝", "grey"),
    "cancel": ("🚫 已取消", "grey"),
    "takeover_approve": ("✅ 已接管并允许", "green"),
    "takeover_deny": ("🚫 已接管并拒绝", "grey"),
    "takeover_only": ("🔁 已接管会话", "green"),
}


def _tui_conflict_notice_card(view: dict[str, Any]) -> dict[str, Any]:
    kind = str(view.get("kind", "") or "")
    pid = int(view.get("pid", 0) or 0)
    detail = str(view.get("detail", "") or "")
    extra = [_note(escape_lark_md(_clip(_inline(detail), 200, "...")))] if detail else []
    if kind == "handback":
        return _card_message(
            "🖥️ 终端已接回会话",
            "blue",
            [
                _md_div("终端 TUI 已重新接管这个会话，飞书转为**只读镜像**。"),
                _note("需要继续用飞书驱动，请对新消息重新接管。"),
                *extra,
            ],
        )
    if kind == "remnant_terminated":
        return _card_message(
            "🧹 已清理终端进程",
            "green",
            [
                _md_div(f"该会话由频道驱动，检测到终端进程 (pid {pid}) 双写，已终止以避免冲突。"),
                *extra,
            ],
        )
    return _card_message(
        "⚠️ 检测到终端进程双写",
        "orange",
        [
            _md_div(f"终端进程 (pid {pid}) 与频道同时挂在该会话上，但未能自动终止。"),
            _note("请在终端手动退出它，避免双写。"),
            *extra,
        ],
    )


def _tui_waiting_takeover_card(view: dict[str, Any]) -> dict[str, Any]:
    prompt_kind = str(view.get("prompt_kind", "") or "permission")
    if prompt_kind == "ask_user_question":
        questions = view.get("questions")
        submit = view.get("submit")
        takeover_only = view.get("takeover_only")
        if not isinstance(questions, list) or not questions:
            elements: list[dict[str, Any]] = [_md_div("终端 TUI 正在等待你的回答。")]
            if isinstance(takeover_only, dict) and takeover_only.get("token"):
                elements.append(_action_row([_button(takeover_only)]))
            return _card_message("⏳ 终端等待你的选择", "blue", elements)
        if isinstance(submit, dict) and submit.get("token"):
            form_card = _ask_user_form_card(questions, submit)
            form_elements = list(form_card["content"]["elements"])
            # Update form submit label to make takeover explicit
            for el in form_elements:
                if isinstance(el, dict) and el.get("tag") == "form":
                    for child in el.get("elements", []):
                        if isinstance(child, dict) and child.get("action_type") == "form_submit":
                            child["text"] = {"tag": "plain_text", "content": "✅ 接管并提交回答"}
            # Replace footer note and add standalone Takeover-only button
            form_elements = [el for el in form_elements if not (isinstance(el, dict) and el.get("tag") == "note")]
            if isinstance(takeover_only, dict) and takeover_only.get("token"):
                form_elements.append(_action_row([_button(takeover_only)]))
            form_elements.append(
                _note("终端已原生弹出问题；如不在电脑前，提交后将自动接管会话并继续执行。")
            )
            return _card_message("⏳ 终端等待你的选择", "blue", form_elements)
        btn_card = _ask_user_button_card(questions)
        elements = list(btn_card["content"]["elements"])
        if isinstance(takeover_only, dict) and takeover_only.get("token"):
            elements.append(_action_row([_button(takeover_only)]))
        elements.append(_note("终端已原生弹出问题；点选任意选项将自动接管会话并继续执行。"))
        return _card_message("⏳ 终端等待你的选择", "blue", elements)

    tool_name = str(view.get("tool_name", "") or "工具")
    tool_input = view.get("tool_input", {})
    if not isinstance(tool_input, dict):
        tool_input = {"value": tool_input}
    plan = str(tool_input.get("plan", "") or "")
    if plan and tool_name in {"ExitPlanMode", "exit_plan_mode"}:
        content = escape_lark_md(_clip(plan, PLAN_BODY_LIMIT))
        title = "⏳ 终端等待计划确认"
        template = "blue"
    else:
        input_str = _clip(json.dumps(tool_input, indent=2, ensure_ascii=False), TOOL_INPUT_LIMIT)
        content = f"**Tool:** `{escape_lark_md(tool_name)}`\n**Input:**\n```json\n{input_str}\n```"
        title = "⏳ 终端等待高风险确认" if view.get("high_risk") else "⏳ 终端等待权限确认"
        template = "red" if view.get("high_risk") else "orange"
    buttons = [_button(action) for action in view.get("actions", []) if isinstance(action, dict)]
    elements = [_md_div(content)]
    if buttons:
        elements.append(_action_row(buttons))
    elements.append(_note("终端已原生弹出确认；如不在电脑前，点下方按钮直接接管到飞书并继续。"))
    return _card_message(title, template, elements)


def _tui_permission_notice_card(view: dict[str, Any]) -> dict[str, Any]:
    tool = str(view.get("tool_name", "") or "工具")
    summary = str(view.get("summary", "") or "")
    rows = [f"终端里的会话正在等你确认一个操作：**`{escape_lark_md(_inline(tool))}`**"]
    if summary:
        rows.append(escape_lark_md(_clip(_inline(summary), 300, "...")))
    return _card_message(
        "⏳ 终端在等你确认",
        "orange",
        [
            _md_div("\n".join(rows)),
            # Post-gate this card only appears for confirmations that did NOT
            # route to a Feishu approval card (tool outside the gate set, gate
            # off/ask_only, or the gate abstained) — so the terminal is the
            # only place to answer.
            _note("这个确认未走飞书审批通道，需要在终端里处理。"),
        ],
    )


def _decision_result_card(view: dict[str, Any]) -> dict[str, Any]:
    action = str(view.get("action", "") or "")
    detail = str(view.get("detail", "") or "")
    if action == "stale":
        # Decision was recorded but could not reach the worker (e.g. the
        # runtime restarted and the in-flight prompt died with it).
        body = escape_lark_md(_inline(detail)) if detail else "会话进程已重启，这张卡片已失效。"
        return _card_message("⚠️ 卡片已失效", "orange", [_md_div(body)])
    if action == "terminal":
        body = escape_lark_md(_inline(detail)) if detail else "已在终端处理。"
        return _card_message("✅ 已在终端处理", "green", [_md_div(body)])
    if str(view.get("kind", "")) == "model_choice":
        body = f"✅ {escape_lark_md(_inline(detail))}" if detail else "✅ 模型已切换"
        return _card_message("🧠 模型已切换", "green", [_md_div(body)])
    if str(view.get("kind", "")) == "ask_user_question" or action == "answers":
        body = f"✅ {escape_lark_md(_inline(detail))}" if detail else "✅ 已回答"
        return _card_message("✅ 已回答", "green", [_md_div(body)])
    label, template = _DECISION_LABELS.get(action, (f"已处理：{action}" if action else "已处理", "grey"))
    tool = str(view.get("tool_name", "") or "")
    body = f"**Tool:** `{escape_lark_md(tool)}`" if tool else label
    return _card_message(label, template, [_md_div(body)])


def _error_card(view: dict[str, Any]) -> dict[str, Any]:
    code = str(view.get("code", "") or "error")
    message = escape_lark_md(str(view.get("message", "") or ""))
    body = f"`{escape_lark_md(code)}`\n{message}" if message else f"`{escape_lark_md(code)}`"
    if view.get("retryable"):
        body += "\n可以稍后重试。"
    return _card_message("🔴 出错了", "red", [_md_div(body)])


def _session_chooser_card(view: dict[str, Any]) -> dict[str, Any]:
    rows = ["这个会话里有多个进行中的任务，请在目标任务的话题里回复，或在根会话发新任务。"]
    for item in view.get("sessions", [])[:8]:
        if not isinstance(item, dict):
            continue
        title = escape_lark_md(_inline(str(item.get("title") or item.get("session_id") or "session")))
        transport = str(item.get("transport_kind", "") or "agent")
        lifecycle = str(item.get("lifecycle_state", "") or item.get("status", ""))
        rows.append(f"- **{title}** ({transport} {lifecycle})")
    return _card_message("🧭 选择会话", "blue", [_md_div("\n".join(rows))])


def _model_choice_card(view: dict[str, Any]) -> dict[str, Any]:
    current = str(view.get("current", "") or "")
    buttons = [
        _button(action, btn_type="primary" if str(action.get("action", "")) == current else "default")
        for action in view.get("actions", [])
        if isinstance(action, dict) and action.get("token")
    ]
    elements: list[dict[str, Any]] = [_md_div("选择要切换到的模型：")]
    if buttons:
        elements.append(_action_row(buttons))
    else:
        elements = [_md_div("当前没有可切换的模型。")]
    return _card_message("🧠 切换模型", "blue", elements)


def _tui_rpc_queued_card(view: dict[str, Any]) -> dict[str, Any]:
    state = str(view.get("state", "queued") or "queued")
    preview = _clip(str(view.get("preview", "") or "").strip(), 200)
    detail = str(view.get("detail", "") or "").strip()
    meta = {
        "queued": ("⏳ 已加入排队（终端执行中）", "indigo", "当前终端正在执行本轮任务，本轮结束后将自动发送。"),
        "escalated": ("⚡ 已立即插队提交", "green", "已以插队模式注入正在运行的终端会话（当前步骤完成后立即生效）。"),
        "sent": ("✅ 已自动发送至终端", "green", "终端本轮已结束，消息已自动投递。"),
        "cancelled": ("已取消排队", "grey", "已取消这条排队消息，不会发送到终端。"),
        "failed": ("⚠️ 排队消息发送失败", "red", "无法送达原终端，请重新发送或使用 /takeover 接管。"),
    }
    title, template, default_detail = meta.get(state, ("排队状态", "blue", ""))
    elements: list[dict[str, Any]] = []
    if preview:
        elements.append(_md_div(f"> {escape_lark_md(_inline(preview))}"))
    body = detail or default_detail
    if body:
        elements.append(_md_div(escape_lark_md(body)))
    if state == "queued":
        buttons: list[dict[str, Any]] = []
        for action in view.get("actions", []):
            if not isinstance(action, dict):
                continue
            name = str(action.get("action", "") or "")
            btn_type = "primary" if name == "tui_rpc_escalate" else "default"
            buttons.append(_button(action, btn_type=btn_type))
        if buttons:
            elements.append(_action_row(buttons))
    return _card_message(title, template, elements)


_CARD_RENDERERS = {
    "permission_prompt": _permission_card,
    "ask_user_question": _ask_user_question_card,
    "health": _health_card,
    "takeover_prompt": _takeover_prompt_card,
    "takeover_confirmation": _takeover_confirmation_card,
    "takeover_progress": _takeover_progress_card,
    "manual_only": _manual_only_card,
    "hitl_stale": _hitl_stale_card,
    "error": _error_card,
    "session_chooser": _session_chooser_card,
    "model_choice": _model_choice_card,
    "decision_result": _decision_result_card,
    "tui_conflict_notice": _tui_conflict_notice_card,
    "tui_permission_notice": _tui_permission_notice_card,
    "tui_waiting_takeover": _tui_waiting_takeover_card,
    "tui_rpc_queued": _tui_rpc_queued_card,
}


def render_lark_message(view: dict[str, Any], *, fallback_text: str = "") -> dict[str, Any]:
    """Render one V3 view model into ``{"msg_type", "content"}``.

    ``fallback_text`` is the pre-rendered ``render_view_text`` output the
    adapter already puts in the payload; it backs every view type that has no
    dedicated card layout, so new view types degrade to readable text instead
    of failing delivery.
    """
    if isinstance(view, dict):
        renderer = _CARD_RENDERERS.get(str(view.get("type", "")))
        if renderer is not None:
            return renderer(view)
        if view.get("type") == "tool_progress":
            return _tool_progress_card(view)
        for key in ("text", "message"):
            if key in view:
                return _post_message(str(view[key]))
    return _post_message(fallback_text or str(view))
