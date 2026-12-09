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

## 它是什么

`trio-mcp` 打通了 Codex（桌面端 / CLI）、Antigravity（IDE / CLI）与 Claude Code 三端 harness：你可以用其中任意一个做主控（比如直接在 Codex 桌面端里），调用另外两家作为 subagent 协同干活，让每个模型都留在各自最适配的原生工具链里运行。全程使用你本机已登录的官方账号——不需要 API Key，不走第三方代理。

## 为什么用它

一般而言，每家的 harness 只对自己家的模型最适配；把模型拆出原生环境硬塞进通用代理，能力往往会打折扣。市面上多端工具不少，但透明度和安全性也常常让人不放心。`trio-mcp` 代码纯本地可审计，不碰凭证、不转发流量，是我自己日常高频使用、打磨得足够轻量稳妥的一套工具：

- **御三家互通（桌面端与终端都能当主控），轻量不压上下文**：把 `codex`、`claude`、`agy` 接进同一个极简 MCP（一共 5 个工具、19 个参数）。Codex 的严谨、Claude 的审美、Gemini 的脑洞和亲切力一次凑齐。MCP 默认只回传简短摘要、把完整回复落盘为 Markdown，几乎不占用主控上下文。
  > 日常顺手的一套用法：**Gemini (`agy`) 做主控、Claude Code 出策划与把关审美、Codex 干硬活与做独立审**——同样也可以用 Codex 桌面端或 Claude Code 当主控，三端随你选。
- **支持并发跨 harness 调用，完整保留原工具能力**：支持后台并行派发多个隔离 worktree 任务；由于直接调用本地官方客户端，不会阉割对方原有工具链——比如在 Codex 桌面端或 Antigravity 里调 Claude Code 出方案时，Claude 依然能用自己的 `WebSearch` / `WebFetch` 联网检索、读本地文件，能力不打折扣。
- **支持 subagent 连续对话**：通过 `trio_reply` 复用三家原生会话继续追问或接着修改；遇到超时、限流或空回复时，省略 `message` 还能在新会话里安全重试。
- **自动清理缓存，久用不留垃圾**：默认开启 `auto_gc = true`，每次派活都会顺带清理已结束任务的临时目录，以及超过 24 小时前已应用且补丁未变的 worktree；也可手动运行 `trio gc` 清掉过期会话。
- **把链接发给 AI 就能自动装**：纯本地可审计代码，安装与三端 MCP 注册一步到位。

## 安装与上手

### 方式一：把下面这句话直接发给你的 AI（推荐）

支持 Codex（桌面端 / CLI）、Antigravity（IDE / CLI）、Claude Code（Windows / macOS / Linux）：

```text
请阅读 https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md，按其中的步骤为我安装、检测并注册 trio-mcp，完成后向我汇报结果。
```

### 方式二：自己 4 条命令装好

需要 Python 3.11+、`git`，以及 `claude`、`codex`、`agy` 中至少两个已安装并登录。

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # 检查 git 和各 CLI 的登录状态
trio setup-mcp                         # 预览要写入的配置，不改动任何文件
trio setup-mcp --target all --apply    # 也可以指定 --target claude | codex | antigravity
```

加上 `--apply` 后，会在各宿主注册 `trio` MCP 服务：

| 宿主 | 注册方式 |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex（桌面端 / CLI） | `codex mcp add trio -- <trio_exe> mcp`（与 Codex 桌面端共用配置） |
| Antigravity（IDE / CLI） | 在 `~/.gemini/config/mcp_config.json` 中写入 `mcpServers.trio` |

注册服务器或升级 `trio` 后，请重启 MCP 宿主。[AI 安装指南](docs/ai-install.md) 也介绍了如何用 `venv` 安装。

## MCP 工具

| 工具 | 参数 | 用途 |
| :--- | :--- | :--- |
| `trio_ask` | `prompt`、`to`、`review`、`repo_path` | 发起只读咨询，或审查 worker 的改动及指定文件。 |
| `trio_dispatch` | `prompt`、`to`、`worktree`、`accept_cmd`、`repo_path` | 基于当前工作区派发修改任务，可在宿主机运行验收命令。 |
| `trio_reply` | `conv_id`、`message`、`repo_path` | 沿用原任务模式继续对话。省略消息可重试符合条件的任务。 |
| `trio_status` | `conv_id`、`wait_sec`、`full`、`repo_path` | 查看单次任务，或列出最近十次任务和可用的 agent。 |
| `trio_apply` | `conv_id`、`include_ignored`、`repo_path` | 应用 worktree 补丁，并可复制匹配的 Git 忽略文件。 |

```python
trio_ask("检查导出功能有没有回归", review="wrk_ab12cd34")
trio_dispatch("实现 CSV 导出", accept_cmd=["python", "-m", "pytest"])
trio_reply("wrk_ab12cd34", "也处理空输入")
trio_status("wrk_ab12cd34", wait_sec=30, full=True)
trio_apply("wrk_ab12cd34", include_ignored=["results/**"])
```

- **默认与路由**：默认使用 `codex`，也可指定 `to="claude"` 或 `to="agy"`。相对路径以 `repo_path` 为准——省略或传 `"."` 时，优先取 MCP 宿主工作区根目录中唯一的 Git 顶层目录（存在多个 Git 仓库时要求显式指定 `repo_path`），其次取 `TRIO_DEFAULT_REPO`，再其次取服务端当前目录所属 Git 顶层（不静默落入无关的非 Git 目录）。显式传入 Git 子目录也会统一规范化为仓库顶层，并在响应 `repo` 字段返回。
- **独立审查**：`review` 接受单个任务 ID、文件路径或两者的列表；传 `[]` 可审查整个仓库的 diff。审查返回 `PASS`、`REVISE` 或 `UNKNOWN`。
- **不阻塞与省上下文**：咨询、派发和续聊默认最多等待 50 秒。未完成时可在后台 shell 执行返回的 `wait_cmd`，用 `cancel_cmd` 停止任务，或调用 `trio_status` 单次等待最多 110 秒。`trio_status` 默认只返回简要摘要，失败或空回复会附带日志尾部；传 `full=True` 可查看完整回复和 diff，`response_path` 指向落盘的 Markdown 文件。
- **隔离快照与验收**：派发默认基于当前工作区已跟踪改动和预算内的未忽略文件创建独立 worktree（快照预算默认 200 MB，跳过文件会提示）。若设 `worktree=False` 原地运行且已有其他任务也在同一仓库原地运行，会发出并发警告。验收命令直接在 worker 目录执行，优先使用原仓库的 `.venv` 或 `venv`；验收失败时返回 `acceptance_failed` 和警告，并保留 worker 的状态与补丁。
- **安全重试**：省略 `trio_reply` 的消息时，符合条件的失败、超时或空回复任务会在新会话中重跑原始提示（worktree 任务要求已记录 diff 和当前 worktree 均无改动；原地任务仅在遇到 `host_limit` 且确认本轮未改动任何文件时可重试）。

## 配置

在 `~/.trio-mcp/roles.toml` 或 `<repo>/.trio/roles.toml` 中设置默认值。仓库配置覆盖用户配置，可用 `trio roles` 查看生效的设置。

```toml
sync_wait_sec = 50
auto_gc = true

[ask.agy]
effort = "medium"
timeout_sec = 600

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

在 `[ask.<harness>]`、`[review.<harness>]` 或 `[dispatch.<harness>]` 中配置可选的 `effort`、`timeout_sec` 和 `model`。不设置 `effort` 时，各原生 CLI 使用自己的默认推理强度。Antigravity 的只读任务会自动使用隔离的临时目录。若存在 `.trio/context.md`，`trio` 会把它加到每条提示开头。

在 `[dispatch]` 或 `[dispatch.<harness>]` 中可设置 `allow_unsandboxed_write = false` 以禁用 Windows 上无沙箱的写入，或用 `extra_read_dirs` 为派发给 Claude 的任务提供额外的文件工具读取目录。`[dispatch] snapshot_max_mb` 可调整快照预算，`[acceptance] cmd` 可设置默认验收命令。

## 清理磁盘空间

派发任务时，`trio` 会短暂地在后台清理已结束任务的临时目录，以及超过 24 小时前已应用且补丁未再发生变化的 worktree 和分支。用 `auto_gc = false` 可关闭。

运行 `trio gc --repo PATH` 预览更大范围的清理，加 `--apply` 执行。清理范围仅限本仓库的 `.trio` 状态。`trio cleanup` 可清理单个 worktree，`trio doctor --json` 显示磁盘用量。pytest 的基础临时目录应放在 worker worktree 之外。

## CLI

用 `trio cancel ID` 停止运行中的 worker；MCP 主机未提供工作区根目录时，可用 `TRIO_DEFAULT_REPO` 设置默认仓库。

用 `trio review --file PATH --baseline-dir PATH` 与基线目录中的文件对比，用 `trio wait ID` 等待任务结束，用 `trio diff ID` 查看 worktree 的改动。需要覆盖内容不同的 Git 忽略文件时，可运行 `trio apply ID --include-ignored GLOB --overwrite-ignored`。

## 开发

在仓库根目录运行 `python -m pytest -q`。如果检出目录只读，将 `TRIO_TEST_TMPDIR` 设为沙箱允许写入的目录。pytest 的默认输出捕获、测试仓库和子进程临时文件都会使用该目录。

---

实际打磨和使用下来非常顺手，如果你也在同时用这几家 CLI，欢迎体验、提 Issue 或 PR；觉得好用的话，欢迎点个 Star 支持一下。

[AI 安装指南](docs/ai-install.md) · [English](README.md) · [MIT License](LICENSE)
