<div align="center">

# trio-mcp

**让 Codex、Antigravity (`agy`) 与 Claude Code 互为 subagent 的轻量工具。**

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-5_Tools-1F2937?style=flat-square)](#mcp-工具)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

[English](README.md) · 简体中文

</div>

Trio 让 Codex、Claude Code 和 Antigravity 使用本机已登录的官方客户端协作，无需额外的 API 密钥。你可以从任一端发起任务，继续自己的工作，等需要时再取回结果。

## 默认分工

安装 [Trio Skill](trio_mcp/skills/trio/SKILL.md) 后，可以像下面这样描述任务。

> 用 Trio 检查实验设计，跑一下测试，再独立复核关键结论。

主模型在首次委派前运行 `trio preferences`，按任务和以下偏好选择执行者。临时点名优先。

| 名称 | 执行入口 | 适合的任务 |
|---|---|---|
| `claude` | Claude Code | 优先处理质量敏感的任务，如架构设计、实验设计、审美与质量评价 |
| `codex` | Codex | 细节多、工作量大的任务，如写代码、跑测试、整理文献综述 |
| `gemini` | Antigravity 中的 Gemini | 常规工作、资料整理、综述和交叉审核，可与 Codex 分担任务 |
| `agy-claude` | Antigravity 中的 Claude | 与 Claude Code 同类的质量敏感任务，使用 Antigravity 的额度 |

两个 Claude 入口各自维护会话，Trio 不会自动切换。用 `trio reply ID "继续检查空输入"` 在原会话追问。

如需调整，在 `~/.trio-mcp/preferences.md` 写几句自己的偏好即可覆盖内置分工。偏好只供主模型选择执行者，不会附加到子任务里。直接调用 CLI 或 MCP 时，省略执行者就使用已配置的默认值，Trio 不会另调模型分析提示词。

## 分配任务

在目标仓库运行以下命令。咨询只读，修改默认在独立的 Git worktree 中进行。

```bash
trio ask "检查 CSV 导出有哪些边界情况" --file src/export.py
trio dispatch codex "修复 CSV 引号转义" --snapshot working
```

每次提交都会返回一个任务编号，例如 `{"conv_id":"wrk_90abcdef","status":"running"}`。记下实际编号，稍后可以一次查询多个任务。

```bash
trio result conv_12345678 wrk_90abcdef
```

修改完成后，用 `trio review claude --target wrk_90abcdef` 发起独立审查。查看审查结果和 `trio diff wrk_90abcdef` 后，再决定是否用 `trio apply wrk_90abcdef` 应用补丁。CLI 派发默认从 HEAD 开始，`--snapshot working` 会带上当前工作区改动。

**CLI 升级说明**　`ask`、`dispatch`、`review`、`reply` 默认启动后台任务并返回精简 JSON。旧命令中的 `--bg` 仍有效。`--json` 只控制输出详略。仅当脚本需要同步等待任务完成时，才使用 `--sync --json`。

## 安装与上手

### 请 AI 安装

可以直接把下面这句话发给 Codex、Antigravity 或 Claude Code。支持 Windows、macOS 和 Linux。

```text
请阅读 https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md，按其中的步骤为我安装并检测 Trio Skill，仅在我要求时注册 MCP。完成后向我汇报结果。
```

### 手动安装

需要 Python 3.11+、`git`，以及 `claude`、`codex`、`agy` 中至少两个已安装并登录。

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # 检查 git 和各 CLI 的登录状态
trio setup-skill                       # 预览安装位置
trio setup-skill --target all --apply   # 也可只选 claude、codex 或 antigravity
```

确保宿主能从 PATH 找到 `trio`，安装后重新打开会话。若需要完成通知，仅在支持通知的宿主后台运行 `trio wait ID --compact`。在 Claude Code 的 Bash 工具中使用 `run_in_background=true`。否则继续手头的工作，按需用 `trio result ID` 取回结果，避免轮询或在前台执行 `sleep`。

## 可选的 MCP 接入

运行 `trio setup-mcp` 预览，运行 `trio setup-mcp --target all --apply` 注册。Skill 与 MCP 可以分别使用。

| 宿主 | 注册方式 |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex（桌面端 / CLI） | `codex mcp add trio -- <trio_exe> mcp` |
| Antigravity（IDE / CLI） | 在 `~/.gemini/config/mcp_config.json` 中写入 `mcpServers.trio` |

注册时保留宿主的超时设置，后台任务的运行时限单独配置。注册服务器或升级 `trio` 后，请重启 MCP 宿主。[AI 安装指南](docs/ai-install.md) 也介绍了如何用 `venv` 安装。

## MCP 工具

| 工具 | 参数 | 用途 |
| :--- | :--- | :--- |
| `trio_ask` | `prompt`、`to`、`task`、`targets`、`repo_path` | 发起只读咨询，或审查 worker 的改动及指定文件。 |
| `trio_dispatch` | `prompt`、`to`、`worktree`、`accept_cmd`、`design_doc`、`repo_path` | 派发修改任务或生成设计文档，可在宿主机运行验收命令。 |
| `trio_reply` | `conv_id`、`message`、`repo_path` | 沿用原任务模式继续对话。省略消息可重试符合条件的任务。 |
| `trio_status` | `conv_id`、`full`、`response_only`、`repo_path` | 读取一个或多个任务的当前状态，省略编号可查看角色和最近任务。 |
| `trio_apply` | `conv_id`、`include_ignored`、`repo_path` | 应用 worktree 补丁，并可复制匹配的 Git 忽略文件。 |

`trio_ask` 只需提供 `prompt`。用 `to` 点名执行者，用 `task="review"` 发起独立审查。以下示例可分别调用，请替换为实际任务编号。

```python
trio_ask(prompt="引号应该怎么处理？")
trio_ask(to="agy-claude", prompt="检查导出方案", targets=["src/export.py", "README.md"])
trio_dispatch(to="codex", prompt="实现 CSV 导出", accept_cmd=["python", "-m", "pytest"])
trio_status(conv_id=["conv_12345678", "wrk_ab12cd34"])
trio_ask(task="review", to="gemini", prompt="检查回归风险", targets="wrk_ab12cd34")
trio_reply(conv_id="wrk_ab12cd34", message="也处理空输入")
trio_apply(conv_id="wrk_ab12cd34", include_ignored=["results/**"])
```

- **提供上下文**。在 `targets` 指定仓库文件，最多提供 64,000 个字符。Antigravity 的只读任务在隔离目录中运行，请明确传入所需文件。
- **独立审查**。`targets` 接受任务编号、文件路径或两者组成的列表。省略或传 `[]` 时审查仓库的 diff。结果为 `PASS`、`REVISE` 或 `UNKNOWN`。
- **指定仓库**。`repo_path="."` 时依次查找宿主工作区唯一的 Git 根目录、`TRIO_DEFAULT_REPO`、服务端当前目录所属的 Git 根目录。多个仓库需要显式指定路径。显式传入路径或出错时，精简结果会包含 `repo`。
- **后台任务**。MCP 提交任务后不会等待它完成，也不会把等待时间当作进度上报。本地 Git 操作、文件读取和补丁应用仍需时间，宿主也可能显示自己的计时器。
- **取回结果**。`trio_status` 每次只读取当前状态。传入编号列表会按顺序返回 `results`。点名派发的任务会在列表和详情里显示 `peer`。运行中的任务可用 `full=True` 查看 `cancel_cmd`。遇到 `error_code="busy"` 时，稍后按编号查询或查看最近任务，避免自动重复提交。
- **读取长回复**。单项回复超过 4,000 字符（设计任务为 6,000）或批量查询中某条回复超过 600 字符时，CLI 和 MCP 会返回前 300 字符和总长度 `response_chars`。若 Markdown 副本与回复一致，还会附上 `response_path`，可搜索文件或只读相关段落。确需全文时，对单个编号使用 `response_only=True`。`full=True` 会同时返回全文和诊断信息。
- **隔离快照与验收**。派发默认基于当前工作区已跟踪改动和预算内的未忽略文件创建独立 worktree（快照预算默认 200 MB，跳过文件会提示）。若设 `worktree=False` 原地运行且已有其他任务也在同一仓库原地运行，会发出并发警告。验收命令直接在 worker 目录执行，优先使用原仓库的 `.venv` 或 `venv`。验收失败时返回 `acceptance_failed` 和警告，并保留 worker 的状态与补丁。
- **安全重试**。省略 `trio_reply` 的消息时，符合条件的失败、超时或空回复任务会在新会话中重跑原始提示。使用 worktree 的任务要求已记录的 diff 和当前 worktree 均无改动。原地任务仅在遇到 `host_limit` 且确认本轮未改动任何文件时可重试。

## 配置

CLI 的位置参数和 MCP 的 `to` 可选 `claude`、`codex`、`gemini`、`agy-claude`。旧的 CLI 选项 `--to` 直接指定客户端，可选 `claude`、`codex` 或 `agy`。同一条命令只选一种指定方式。

用 `trio roles` 查看默认配置。旧的 CLI `--role` 和 MCP 的 `task` 仍可选用。`design` 默认使用 Antigravity 中的 Claude，不再附加架构设计提示。`[roles.design]` 和 `[roles.second_opinion]` 的 `enabled` 分别控制 `agy-claude` 和 `gemini`。两者默认开启，升级后已有的 `enabled = false` 仍生效。

角色的 `backend`、`enabled` 和 `allow_design_doc` 只能写在用户配置 `~/.trio-mcp/roles.toml` 中。仓库配置 `<repo>/.trio/roles.toml` 可以覆盖模型、推理强度和后台任务的运行时限。

**MCP 升级说明**　请从 `trio_status` 调用中移除 `wait_sec`，即使传入零也会触发参数校验错误。旧配置中的 `sync_wait_sec` 和 `dispatch_wait_sec` 会被忽略。服务器不再返回 `wait_cmd`。

```toml
auto_gc = true

[roles.design]
backend = "agy"
model = "claude-opus-5-5-high"
timeout_sec = 900
allow_design_doc = false

[roles.second_opinion]
model = "gemini-4-neon-high"
timeout_sec = 900
enabled = true

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

设置 `allow_design_doc = true` 后，可调用 `trio_dispatch(prompt="起草设计方案", design_doc="docs/plan.md")`。设计后端以只读方式运行，由 Trio 把最终回复写入独立 worktree。检查后可用 `trio_apply` 应用。

角色未设置的选项继承自 `[ask.<backend>]`、`[review.<backend>]` 或 `[dispatch.<backend>]`。若 Antigravity 模型名带有 `-high` 等推理强度后缀，只有在角色中显式配置 `effort` 才会额外传入推理强度。若存在 `.trio/context.md`，Trio 会把它加入每条提示。

在 `[dispatch]` 或 `[dispatch.<harness>]` 中可设置 `allow_unsandboxed_write = false` 以禁用 Windows 上无沙箱的写入，或用 `extra_read_dirs` 为派发给 Claude 的任务提供额外的文件工具读取目录。`[dispatch] snapshot_max_mb` 可调整快照预算，`[acceptance] cmd` 可设置默认验收命令。

## 清理磁盘空间

派发任务时，`trio` 会短暂地在后台清理已结束任务的临时目录，以及超过 24 小时前已应用且补丁未再发生变化的 worktree 和分支。用 `auto_gc = false` 可关闭。

运行 `trio gc --repo PATH` 预览更大范围的清理，加 `--apply` 执行。清理范围仅限本仓库的 `.trio` 状态。`trio cleanup` 可清理单个 worktree，`trio doctor --json` 显示磁盘用量。pytest 的基础临时目录应放在 worker worktree 之外。

## CLI

用 `trio status` 找回最近的任务编号，`trio result ID...` 查询回复，`trio cancel ID` 停止运行中的任务。Markdown 副本不可用时，可用 `trio result ID --response-only` 从 SQLite 取回全文。

用 `trio review --file PATH --baseline-dir PATH` 与基线目录中的文件对比，用 `trio diff ID` 查看 worktree 的改动。需要覆盖内容不同的 Git 忽略文件时，可运行 `trio apply ID --include-ignored GLOB --overwrite-ignored`。仅在明确需要阻塞等待时使用 `trio wait ID`，加 `--compact` 输出精简结果，加 `--json` 输出完整记录。

## 开发

在仓库根目录运行 `python -m pytest -q`。如果检出目录只读，将 `TRIO_TEST_TMPDIR` 设为沙箱允许写入的目录。pytest 的默认输出捕获、测试仓库和子进程临时文件都会使用该目录。

---

实际打磨和使用下来非常顺手，如果你也在同时用这几家 CLI，欢迎体验、提 Issue 或 PR；觉得好用的话，欢迎点个 Star 支持一下。

[AI 安装指南](docs/ai-install.md) · [English](README.md) · [MIT License](LICENSE)
