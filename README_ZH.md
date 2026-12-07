<div align="center">

# WalkCode

**离开工位，但别丢下你的 Coding Agent。**

面向 **Claude Code**、**OpenAI Codex** 与 **Antigravity CLI（`agy`）** 的 channel-native 飞书 / Lark 运行时——在手机或桌面 IM 里实时观测终端会话、通过交互卡片完成权限审批与问答，并在终端与 IM 之间无缝交接控制权。

[![Release](https://img.shields.io/github/v/release/0x5446/walkcode?style=flat-square)](https://github.com/0x5446/walkcode/releases/latest)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-macOS-000000?style=flat-square&logo=apple&logoColor=white)](docs/lark-profile-deploy.md)
[![License](https://img.shields.io/github/license/0x5446/walkcode?style=flat-square)](LICENSE)

[English](README.md) | **简体中文**

</div>

---

## 为什么做 WalkCode

多数远程控制 Coding Agent 的方案依赖 `tmux` 抓屏和模拟按键注入——一遇到交互弹窗就失灵、跟本地终端抢焦点、进程重启即丢状态。

WalkCode 从底层采用 **channel-native** 设计：

- **零 `tmux` 魔改、零按键注入** —— 直接对接各 Agent 官方无头协议（`claude-agent-sdk`、`codex app-server` JSON-RPC、`agy acp --stdio`）与公开 hook 接口。
- **单主控 UI 乒乓交接** —— 终端里正常开干，飞书/Lark 话题同步直播；临时走开点一下 **接管（Takeover）** 在手机继续；回到电脑前一条 `resume` 命令夺回终端，全程留在同一个话题里。
- **无需公网服务器或内网穿透** —— 本机通过飞书/Lark 官方 WebSocket 长连接出站，同时支持国内飞书（`open.feishu.cn`）与海外 Lark（`open.larksuite.com`）。
- **面向日常重度使用的工程可靠性** —— 先落盘再回执的持久化收件箱与可重试发件箱、服务离线自动弃权兜底、严格的 `1 Runtime = 1 Profile = 1 Bot = 1 Agent` 多账号凭证隔离、以及 1,200+ 自动化单测。

---

## 支持的 Coding Agents

| 能力维度 | Claude Code | OpenAI Codex | Antigravity CLI (`agy`) |
| --- | --- | --- | --- |
| **无头传输协议** | `claude-agent-sdk` | 托管 `codex app-server` (JSON-RPC) | `agy acp --stdio` (JSON-RPC) |
| **终端 TUI 实时观测** | Hooks + transcript 旁白同步 | Hooks + rollout 回合镜像 | Hooks + transcript 旁白同步 |
| **接管与终端夺回** | `claude --resume <id>` | `codex resume <id>` | `agy --resume <id>` |
| **终端审批模式** | `tui_first` / 阻塞 `--gate` / `ask_only` | 原生 + 镜像 | `tui_first` / 阻塞 `--gate` / `ask_only` |
| **自动识别本地权限配置** | 读取 `settings.json` allow 规则 | 读取 `config.toml` 与 sandbox | 读取 `settings.json`（`toolPermission`、`permissions.allow`） |
| **飞书交互卡片** | 状态卡、工具进度、权限三按钮、`AskUserQuestion` | 状态卡、工具进度、权限审批 | 状态卡、工具进度、权限审批、`ask_question` |
| **对话内原生斜杠命令** | `/compact`, `/review`, `/effort`, `/mcp`, `/usage`, … | `/compact`, `/review`, `/init`, `/effort`, `/mcp`, `/clear` | `/goal`, `/plan`, `/boost`, `/grill-me`, `/teamwork`, `/browser`, `/schedule`, … |

---

## 工作原理

### 1. 单主控 UI 乒乓交接

同一时刻永远只有一端拥有写入权，另一端只读观察，彻底杜绝双端并发写乱上下文：

```mermaid
flowchart LR
    TUI["终端 TUI<br/>(主控)"] -- "Hooks 与 Transcript<br/>(只读实时镜像)" --> IM["飞书 / Lark 话题<br/>(健康根卡 + 实时进度)"]
    IM -- "点击接管<br/>(停止 TUI → 无头续跑)" --> HEADLESS["无头 Agent<br/>(IM 独占)"]
    HEADLESS -- "流式卡片与<br/>交互式审批" --> IM
    HEADLESS -- "claude/codex/agy --resume<br/>(释放无头进程)" --> TUI
```

- **一会话一话题**：每个会话以机器人发送的 **健康/状态卡片** 为话题根（回合结束自动用任务内容刷新标题，告别一堆看不懂的 session id）。
- **无缝交接续问**：接管时若终端恰好有悬而未决的提问，旧卡自动标为过期，默认在 IM 侧重新弹出可作答的新卡片（`WALKCODE_HANDOFF_CONTINUE=auto`）。
- **血缘跟踪**：每次接管或终端 resume 都会干净地 fork 新 session id，WalkCode 自动串起血缘，始终留在原话题内。

### 2. 分层架构

```mermaid
flowchart LR
    WS["飞书 / Lark<br/>WebSocket"] --> IN["持久化收件箱<br/>(先落盘再 ACK)"]
    IN --> ORCH["Orchestrator<br/>(鉴权 / 单写栅栏 / HITL / 血缘)"]
    ORCH --> TR["Agent Transport<br/>(Claude / Codex / Antigravity)"]
    TR --> OUT["持久化发件箱<br/>(自动重试与卡片更新)"]
    OUT --> CARDS["交互卡片与回复"]
```

每个本地运行实例严格绑定一条清晰身份线：

```text
1 Runtime = 1 Profile (work | personal) = 1 Channel (lark) = 1 Bot 身份 = 1 Coding Agent
```

每个 Profile 通过独立目录（`WALKCODE_CLAUDE_CONFIG_DIR`、`WALKCODE_CODEX_HOME`、`WALKCODE_ANTIGRAVITY_GEMINI_DIR`）、独立 state 文件和独立 `launchd` 服务完全隔离凭证与配置。完整设计见 [ARCHITECTURE.md](ARCHITECTURE.md) 与 [docs/adr/](docs/adr/)。

---

## 终端会话的人机协同审批（HITL）

通过 `WALKCODE_CLAUDE_GATE_MODE` / `WALKCODE_ANTIGRAVITY_GATE_MODE` 按习惯选择两种体验：

| 模式 | 行为 | 适用场景 |
| --- | --- | --- |
| **`tui_first`** *（推荐）* | Hook `0ms` 放行，终端原生零延迟弹窗。若工具等待超过 `WALKCODE_TUI_PROMPT_NOTIFY_DELAY`（默认 `2.5s`）且未被本地 `settings.json` 自动放行，飞书才发 **等待 + 一键接管** 卡片；在终端处理完后卡片自动翻绿为「✅ 已在终端处理」。 | 主要在电脑前写代码、偶尔起身走开的日常节奏 |
| **`auto`** *（阻塞 `--gate`）* | `PreToolUse` hook 阻塞等待，先在飞书弹出 **允许 / 本会话始终允许 / 拒绝** 或提问表单。超时（默认 `1800s`）或 WalkCode 服务离线（心跳超时）时 hook 自动**弃权**，回落终端原生弹窗。 | 习惯以手机审批为主、不希望中断本地 TUI 进程 |
| **`ask_only`** | 仅把 `AskUserQuestion` / `ask_question` 提问同步到飞书，工具权限完全交给终端。 | 长期开启 `auto` / `always-proceed` 自动放行模式的用户 |

<details>
<summary><strong>Hook 配置示例（Claude Code 与 Antigravity CLI）</strong></summary>

**Claude Code**（`<CLAUDE_CONFIG_DIR>/settings.json`）：

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "WALKCODE_ENV_FILE=$HOME/.walkcode/work-claude.env walkcode native hook PreToolUse --agent claude --gate",
            "timeout": 1830
          }
        ]
      }
    ]
  }
}
```

**Antigravity CLI**（`~/.gemini/config/hooks.json`）：

```json
{
  "walkcode": {
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "WALKCODE_ENV_FILE=$HOME/.walkcode/personal-antigravity.env walkcode native hook PreToolUse --agent antigravity --gate",
            "timeout": 1830
          }
        ]
      }
    ]
  }
}
```

> 阻塞模式（`auto`）下，hook 的 `timeout` 必须略大于 `WALKCODE_*_GATE_TIMEOUT`（例如 `1830` 对 `1800`），避免 CLI 提前杀掉等待中的 hook。包含 `SessionStart`、`PostToolUse`、`PreInvocation`、`Stop` 的完整配置见 [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md)。

</details>

---

## 快速开始

### 1. 安装

需要 **macOS** 与 **Python 3.13+**（若未安装 `uv`，脚本会自动安装）：

```bash
curl -fsSL https://raw.githubusercontent.com/0x5446/walkcode/main/install.sh | bash
```

### 2. 配置一个实例

为每组 `(profile, agent)` 创建一个 `.env` 文件，例如 `~/.walkcode/work-claude.env`：

```bash
WALKCODE_PROFILE=work
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=claude                  # claude | codex | antigravity (别名 agy)

LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn   # 海外 Lark 改为 https://open.larksuite.com
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx

WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
WALKCODE_CLAUDE_CONFIG_DIR=/Users/you/.claude-profiles/work
WALKCODE_CLAUDE_GATE_MODE=tui_first
```

<details>
<summary><strong>Codex 与 Antigravity CLI 配置示例</strong></summary>

**Codex（`~/.walkcode/work-codex.env`）**：

```bash
WALKCODE_PROFILE=work
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=codex
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx
WALKCODE_CODEX_HOME=/Users/you/.codex-profiles/work
WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
```

**Antigravity CLI（`~/.walkcode/personal-antigravity.env`）**：

```bash
WALKCODE_PROFILE=personal
WALKCODE_CHANNEL=lark
WALKCODE_AGENT=antigravity
LARK_APP_ID=cli_xxx
LARK_APP_SECRET=xxx
LARK_OPENAPI_DOMAIN=https://open.feishu.cn
LARK_ALLOWED_CHAT_IDS=oc_xxx
LARK_ALLOWED_OPEN_IDS=ou_xxx
WALKCODE_ANTIGRAVITY_CLI_PATH=/Users/you/.local/bin/agy
WALKCODE_ANTIGRAVITY_GATE_MODE=tui_first
WALKCODE_CWD=/Users/you/.walkcode/workspace
WALKCODE_WORKSPACE_ROOTS=/Users/you/workspace
```

完整变量说明见 [.env.example](.env.example)，多实例 `launchd` 矩阵部署见 [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md)。

</details>

### 3. 自检并启动

```bash
# 校验配置、飞书凭证与 Agent 可执行文件
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native doctor
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native debug lark

# 启动服务（长期常驻建议使用 launchd）
WALKCODE_ENV_FILE=~/.walkcode/work-claude.env walkcode native serve
```

升级与卸载：

```bash
./upgrade.sh      # 安装最新 GitHub Release、重启 V3 LaunchAgent 并自动执行 doctor 校验
./uninstall.sh    # 卸载 LaunchAgent、CLI 与 WalkCode hook 条目（保留 ~/.walkcode 数据）
```

---

## 飞书 / Lark 常用斜杠命令

| 命令 | 说明 |
| --- | --- |
| `/repo <目录> <任务>` | 在 `WALKCODE_WORKSPACE_ROOTS` 白名单目录内发起一个新会话 |
| `/status` | 查看当前会话状态、模型、上下文用量与原生 resume ID |
| `/sessions` | 列出当前聊天中的活跃会话 |
| `/takeover` | 从 IM 接管一个只读观测中的终端会话 |
| `/model` | 查看或切换当前会话模型（仅展示上游 provider 实际支持的模型） |
| `/diff` | 查看当前会话工作目录的未提交 `git diff` |
| `/reload` | 重启该会话的 Agent 后端以加载新 MCP / 配置，同时保留上下文 |
| `/commands` | 查看当前机器人支持的全部 WalkCode 与 Agent 原生命令 |

<details>
<summary><strong>对话内支持的 Agent 原生命令</strong></summary>

- **Claude Code**：`/clear`、`/compact`、`/context`、`/usage`、`/effort`、`/init`、`/mcp`、`/config`、`/rename`、`/review`、`/security_review`
- **OpenAI Codex**：`/clear`、`/new`、`/compact`、`/review`、`/init`、`/effort`、`/mcp`
- **Antigravity CLI**：`/clear`、`/new`、`/compact`、`/effort`、`/plan`、`/goal`、`/grill-me`、`/boost`、`/teamwork`、`/browser`、`/schedule` *（`/goal`、`/plan`、`/boost` 等可直接作为首条消息发起新话题）*

</details>

---

## 可选：本地流量观测代理（`claude-tap`）

想查看各 Claude Profile 实际发往上游的 system prompt、工具调用与 token 消耗，可接入本地 [claude-tap](https://github.com/liaohch3/claude-tap) 反向代理看板（密钥不会出现在命令行参数中）：

```bash
uv tool install claude-tap
./scripts/claude-tap-setup.sh init    # 生成 ~/.walkcode/claude-tap/taps.conf 模板
./scripts/claude-tap-setup.sh apply   # 启动 launchd 代理并写入 WALKCODE_CLAUDE_ANTHROPIC_BASE_URL
./scripts/claude-tap-setup.sh remove  # 一键关闭并恢复直连
```

详见 [docs/claude-tap-deploy.md](docs/claude-tap-deploy.md)。

---

## 文档导航

- [ARCHITECTURE.md](ARCHITECTURE.md) —— 运行时边界、持久化投递、单写栅栏与代码结构
- [docs/lark-profile-deploy.md](docs/lark-profile-deploy.md) —— 多 Profile 飞书/Lark 部署、机器人权限、Hook 配置与 `launchd` 模板
- [docs/channel-native-local-deploy.md](docs/channel-native-local-deploy.md) —— 运行时运维参考、`/reload`、模块级调试门禁与排障
- [docs/claude-tap-deploy.md](docs/claude-tap-deploy.md) —— 本地 `claude-tap` 代理看板部署指南
- [docs/adr/](docs/adr/) —— 架构决策记录（ADR）
- [.env.example](.env.example) —— 全量环境变量注释参考

---

## 本地开发与验证

```bash
# 运行全量测试套件（1,200+ 单测）
uv run python -m unittest discover -s tests -p "test_*.py"

# 对单个本地 Profile 运行模块级诊断
uv run --with claude-agent-sdk --with lark-oapi \
  python scripts/channel_native_debug.py --env-file ~/.walkcode/work-claude.env lark
```

## License

[MIT](LICENSE)
