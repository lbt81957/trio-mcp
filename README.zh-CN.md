<div align="center">

# trio-mcp

**让 Claude Code、OpenAI Codex 与 Google Antigravity 通过 MCP 互相调用。**<br/>
直接使用你本机已安装、已登录的官方 CLI。不需要 API Key，也不经过任何代理。

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_5_Tools-1F2937?style=flat-square)](#mcp-工具)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

[English](README.md) · 简体中文

</div>

## 为什么用它

编码任务默认在独立 Git worktree 中执行。应用改动前，可以请新的审查会话检查 diff。

## 快速上手

需要 Python 3.11+、`git`，以及 `claude`、`codex`、`agy` 中至少两个已安装并登录。

```bash
uv tool install git+https://github.com/lbt81957/trio-mcp.git
trio doctor                            # 检查 git 和各 CLI 的登录状态
trio setup-mcp                         # 预览要写入的配置，不改动任何文件
trio setup-mcp --target all --apply    # 也可以指定 --target claude | codex | antigravity
```

加上 `--apply` 后，会在各宿主注册 `trio` stdio 服务：

| 宿主 | 注册方式 |
| :--- | :--- |
| Claude Code | `claude mcp add -s user trio -- <trio_exe> mcp` |
| Codex | `codex mcp add trio -- <trio_exe> mcp` |
| Antigravity | 在 `~/.gemini/config/mcp_config.json` 中写入 `mcpServers.trio` |

注册服务器或升级 trio 后，请重启 MCP 宿主。[AI 安装指南](docs/ai-install.md) 也介绍了如何用 venv 安装。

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

默认使用 `codex`，也可以指定 `to="claude"` 或 `to="agy"`。相对路径以 `repo_path` 为准，默认从 MCP 宿主提供的工作区根目录中选取第一个位于 Git 仓库内的目录并定位到仓库顶层，找不到时使用服务器当前目录，响应中的 `repo` 会显示仓库的绝对路径。`review` 接受单个任务 ID、文件路径，或两者组成的列表。传 `[]` 可审查整个仓库的 diff。审查返回 `PASS`、`REVISE` 或 `UNKNOWN`。同一目标连续两次收到 `REVISE` 时，trio 会提示交由人工判断。

咨询、派发和续聊默认等待最多 50 秒。任务仍在运行时，可以在后台 shell 运行返回的 `wait_cmd`，也可以调用 `trio_status` 单次等待最多 110 秒。状态默认返回简要摘要，失败或空回复会附近日志。设置 `full=True` 可查看完整回复和 diff 详情。`response_path` 指向保存的 Markdown。

派发默认从当前工作区的已跟踪改动和预算内的未忽略文件开始。快照预算默认是 200 MB，跳过文件时会有提示。设置 `worktree=False` 原地运行时，如已有其他任务在同一仓库原地运行，trio 会发出警告。验收命令直接在 worker 目录执行，优先使用原仓库的 `.venv` 或 `venv`。验收失败时返回 `acceptance_failed` 和警告，并保留 worker 的状态和补丁。

省略续聊消息时，符合条件的失败、超时或空回复任务会在新会话中重跑原始提示。Worktree 任务要求已记录的 diff 和当前 worktree 均无改动。原地任务仅在遇到 `host_limit` 且确认本轮未改动任何文件时可重试。

## 配置

在 `~/.trio-mcp/roles.toml` 或 `<repo>/.trio/roles.toml` 中设置默认值。仓库配置覆盖用户配置，可用 `trio roles` 查看生效的设置。

```toml
sync_wait_sec = 50
auto_gc = true

[ask.agy]
effort = "medium"
timeout_sec = 600
clean_context = true

[review.codex]
effort = "high"

[dispatch.codex]
effort = "xhigh"
timeout_sec = 1800
```

在 `[ask.<harness>]`、`[review.<harness>]` 或 `[dispatch.<harness>]` 中配置 `effort`、`timeout_sec` 和可选的 `model`。只读模式还支持 `clean_context`。Claude 和 Codex 咨询默认使用高推理强度。若存在 `.trio/context.md`，trio 会把它加到每条提示开头。

在 `[dispatch]` 或 `[dispatch.<harness>]` 中可设置 `write_mode = "blocks"` 以使用只读文件块、`allow_unsandboxed_write = false` 以禁用 Windows 上无沙箱的写入，或用 `extra_read_dirs` 为直接派发给 Claude 的任务提供额外的文件工具读取目录。CLI 也支持这些选项。`[dispatch] snapshot_max_mb` 可调整快照预算，`[acceptance] cmd` 可设置默认验收命令。

## 清理磁盘空间

派发任务时，trio 会短暂地在后台清理已结束任务的临时目录，以及超过 24 小时前已应用且补丁未再发生变化的 worktree 和分支。用 `auto_gc = false` 可关闭。

运行 `trio gc --repo PATH` 预览更大范围的清理，加 `--apply` 执行。加 `--external` 可纳入本仓库记录的过期外部会话。`trio cleanup` 可清理单个 worktree，`trio doctor --json` 显示磁盘用量。pytest 的基础临时目录应放在 worker worktree 之外。

## CLI

用 `trio review --file PATH --baseline-dir PATH` 与基线目录中的文件对比，用 `trio wait ID` 等待任务结束，用 `trio diff ID` 查看 worktree 的改动。需要覆盖内容不同的 Git 忽略文件时，可运行 `trio apply ID --include-ignored GLOB --overwrite-ignored`。

---

[AI 安装指南](docs/ai-install.md) · [English](README.md) · [MIT License](LICENSE)

## 开发

在仓库根目录运行 `python -m pytest -q`。如果检出目录只读，将 `TRIO_TEST_TMPDIR` 设为沙箱允许写入的目录。pytest 的默认输出捕获、测试仓库和子进程临时文件都会使用该目录。
