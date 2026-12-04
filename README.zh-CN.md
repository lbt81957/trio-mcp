<div align="center">

# trio-mcp

**让 Claude Code、OpenAI Codex 与 Google Antigravity 通过 MCP 互相调用。**<br/>
直接使用你本机已安装、已登录的官方 CLI。不需要 API Key，也不经过任何代理。

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_9_Tools-1F2937?style=flat-square)](#mcp-工具)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

[English](README.md) · 简体中文

</div>

## 为什么用它

- **一个主控，多个专长搭档。** 你在哪个 CLI 里工作，哪个就是主控。它可以找 `agy`（Gemini）讨论方案，请 `claude` 把关架构，把写代码的活交给 `codex`。
- **隔离写代码，放在后台跑。** 每个编码任务都有自己的 `git worktree`（分支 `trio/<id>`），调用后立即返回。之后再查进度就行，长任务不会被宿主的工具调用超时打断。
- **零上下文交叉审查。** 每次审查都开一个全新的只读会话来看 diff，第一行回复 `PASS` 或 `REVISE`。没有这一行时，结论为 `UNKNOWN`。同一目标连续两次 `REVISE`，trio 会建议交给人来决定。

```mermaid
flowchart LR
    H["主控<br/>claude · codex · agy"] -->|stdio MCP| T["trio-mcp"]
    T -->|"trio_ask · 只读"| S["strategist · agy"]
    T -->|"trio_ask · 只读"| A["architect · claude"]
    T -->|"trio_dispatch · worktree"| C["coder · codex"]
    T -->|"trio_review · 零上下文"| R["reviewer · codex"]
```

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

如果用 Codex，还要在 `~/.codex/config.toml` 的 `[mcp_servers.trio]` 下加一行 `tool_timeout_sec = 900`，否则同步的 `trio_ask` / `trio_review` 可能被 Codex 中途切断。重启或新开宿主对话后，直接用自然语言下指令：

> 先问问 strategist，导出接口怎么命名更直白；再派 coder 实现并补上 pytest；写完审一轮，最后把 diff 总结给我。

背后会依次发生：

1. `trio_ask(role="strategist")` 在空目录里以只读方式运行 `agy`。它看不到源码，所以需要的背景都要写进 prompt。
2. `trio_dispatch(role="coder")` 新建 worktree，在后台运行 `codex`，并返回 `wrk_…` ID。
3. 用 `trio_status(conv_id=..., wait_sec=110)` 轮询到任务结束，再用 `trio_review(target_conv_id=...)` 审查这个 worktree 的 diff。
4. 核对 diff 后，用 `trio_apply(conv_id=...)` 把 worker 的改动带回当前工作区。确认改动已保留后，用 `trio_cleanup(force=True)` 清理 worker 的副本。

也可以交给 AI 来装，把这句话发给它：`请阅读 https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md，按 Step 0 到 Step 9 安装、注册并自检 trio-mcp。` 不用 `uv` 时如何用 venv 安装，同一份指南里也有。

## MCP 工具

| 工具 | 用途 |
| :--- | :--- |
| `trio_ask` | 向搭档发起只读咨询（默认角色 `strategist`）。 |
| `trio_reply` | 按 `conv_id` 接着聊，也可以让 worker 继续修改。 |
| `trio_dispatch` | 默认在独立 worktree 后台运行，支持 `snapshot`、`write_set`、`write_mode` 和 `accept_cmd`。 |
| `trio_review` | 审查仓库 diff、`target_conv_id` 对应的 worktree，或用 `files` 和可选的 `baseline_dir` 指定范围。 |
| `trio_status` | 查看任务与越界路径、宿主机验收结果，支持 `wait_sec`（单次最长 110 秒）、`tail_lines`、`full` 和 `include_diff`。 |
| `trio_apply` | 在临时索引中做三方合并，再逐个安装文件。失败时回滚，保留调用方原有的索引。 |
| `trio_retry` | 用保存的原始 prompt 重跑符合条件的失败、超时或无产出任务。新 ID 通过 `retry_of` 关联原任务。 |
| `trio_cleanup` | 清理已完成 worker 的 worktree 和分支。 |
| `trio_roles` | 查看合并 TOML 覆盖后生效的角色配置，以及各 harness 的联网能力。 |

任务状态有 `queued`、`running`、`done`、`failed`、`timeout` 五种。查看单个任务时，还会返回 `resumable`（能否续聊）和 `response_path`（完整回复保存成的 Markdown 文件）。任务超时后，agent 已经输出的内容仍会保留。除 `trio_retry` 外，每个工具都有对应的 CLI 命令（`trio ask`、`trio dispatch --bg`、`trio status` 等）。CLI 另外提供 `trio doctor`、`trio setup-mcp` 和 `trio diff <wrk_id>`。

- CLI 成功结束但正文为空时，ask 和已确认 diff 为空的 worktree 派发会报 `empty_response`。原地派发（`worktree=false`）记为 `done`，并在 `warnings` 中记录 `empty_response_unverified`、退出码和输出尾部。
- 派发重试要求保存的 diff 已确认无改动，且当前 worktree 相对保存的基线仍然干净。核查包含 Git 索引和未被忽略的未跟踪文件。原地派发需手动检查工作区，再为剩余工作发起新任务。
- `snapshot="working"` 带入已跟踪的改动和未被忽略的新文件。未跟踪文件默认预算为 200 MB，跳过的文件列在 `snapshot_skipped_paths`，diff 从快照提交开始算。用 `[dispatch] snapshot_max_mb` 或 `TRIO_SNAPSHOT_MAX_MB` 修改预算。
- `write_set` 用相对于仓库的 glob 指定建议写入范围，`**` 匹配多层目录。状态会列出越界路径，原地任务会提示范围重叠。
- `accept_cmd` 或 `[acceptance] cmd` 接收参数数组（如 `["python", "-m", "pytest"]`）或按 shell 引号规则解析的字符串。trio 会在 worker 目录之外查找可执行文件，使用清理后的环境直接运行。对 worktree 任务，trio 会在原仓库根目录依次检查 `.venv` 和 `venv`。找到含有 `Scripts/python.exe`（Windows）或 `bin/python`（POSIX）的环境后，设置 `VIRTUAL_ENV`，并把该环境的可执行文件目录放到 `PATH` 最前面。
- 验收结束后，状态会记录退出码及最后 50 行输出。验收退出码非零或超时时，trio 会设置 `error_code=acceptance_failed`，添加警告和摘要前缀，并保留 worker 状态。`trio_apply` 仍可交付补丁，并返回验收警告。
- 宿主用量达到上限时，本轮任务会以 `error_code=host_limit` 失败，错误信息会保留可用的额度重置时间。额度恢复后可用 `trio_retry` 开启新会话。如果 trio 确认受限的一轮没有改动文件，也可以重试原地派发（`worktree=False`）。
- 用 `trio_apply(include_ignored=["results/**"])` 或 `trio apply WRK_ID --include-ignored 'results/**'` 在补丁成功后复制匹配的 Git 忽略文件。CLI 参数可多次传入。结果会列出已复制、内容相同和拒绝复制的文件。覆盖内容不同的文件需传 `overwrite_ignored=True` 或 `--overwrite-ignored`，写入范围限制同样适用。
- 后台派发或续聊会返回 `wait_cmd`。在 Bash 中后台运行它，即可在进程退出时收到结果。也可以运行 `trio wait <conv_id> [--repo PATH] [--timeout SEC] [--interval SEC] [--json]`。默认使用当前目录，最多等待 3600 秒，每 3 秒检查一次。退出码 0 表示成功，1 表示 worker 或验收失败，2 表示等待超时，3 表示找不到会话或仓库。
- 升级 trio 后需重启 MCP 宿主以刷新工具参数。服务端可从 `.trio/roles.toml` 的 `[dispatch] allow_unsandboxed_write`、`[status] include_diff` / `full`，或环境变量 `TRIO_ALLOW_UNSANDBOXED_WRITE`、`TRIO_INCLUDE_DIFF`、`TRIO_FULL` 取默认值。优先级从高到低为显式参数、环境变量、TOML。

## 清理磁盘空间

- 运行 `trio gc --repo PATH` 或 `trio_gc(repo_path=PATH)` 预览可回收的 worktree、日志、回复和临时目录。加 `--apply` 或 `apply=True` 才会删除。默认时间阈值为七天，可用 `--older-than-days` / `older_than_days` 调整。运行中的任务会保留，回收含未应用改动的 worktree 需加 `--include-unapplied` / `include_unapplied=True`。加 `--prune-db` / `prune_db=True` 可在产物清理完后删除过期记录。
- 加 `--external` 或 `external=True` 可纳入与本仓库过期任务的会话 ID 匹配的 Codex、Claude 和 agy 会话文件。实际回收后，这些会话无法通过 `trio_reply` 恢复。如果同时使用 `--prune-db`，GC 会先回收会话文件，再移除相应记录。
- 应用成功会记录补丁信息，worktree 可留待 GC 或手动清理。运行 `trio doctor --repo PATH --json` 查看 `.trio` 各子目录的大小。GC 预览会显示文件大小，数据库回收空间在压缩后统计。
- worker worktree 通过仓库本地的 Git 排除规则忽略常见 Python 和 pytest 产物。请把 pytest 的 base temp 目录放在 worktree 外，worker 已为临时文件提供独立目录。

## 角色

| 角色 | 默认 CLI | 运行方式 | 默认 effort | 默认超时 |
| :--- | :--- | :--- | :--- | :--- |
| `strategist` | `agy` | 只读，空目录 | `medium` | 600 秒 |
| `architect` | `claude` | 只读，仓库根目录 | `high` | 1800 秒 |
| `reviewer` | `codex` | 只读，每次开新会话 | `high` | 1800 秒 |
| `coder` | `codex` | `workspace-write`，独立 worktree | `xhigh` | 1800 秒 |

trio 不在代码里写死模型 ID，各 CLI 使用你本地已经配置好的模型。每次调用都可以单独传 `to`、`effort`、`timeout_sec` 覆盖默认值。

- **覆盖配置：** 先读 `~/.trio-mcp/roles.toml`，再读 `<repo>/.trio/roles.toml`，后者优先。合并结果可以用 `trio_roles` 查看。
- **公共背景：** 仓库里有 `.trio/context.md` 时，trio 会把它放在每个 agent prompt 的开头，空目录里的 strategist 也会收到。

## 安全模型

- Windows 默认允许 Claude 和 Antigravity 直接写入，并提示缺少系统写沙箱。可设 `allow_unsandboxed_write=False` 或 `[harnesses.<name>] allow_unsandboxed_write = false` 关闭。直接派发保留 harness 的 hooks 和设置。
- Claude 直接派发预批准 Bash，并自动接受工作目录内的编辑。用 `extra_read_dirs`（CLI 可重复传 `--extra-read-dir`）为文件工具授权指定的本地绝对目录，编辑工具会拒绝修改这些目录。Bash 仍使用 worker 的操作系统权限。
- `write_mode="blocks"` 以只读方式运行，禁用工作区的 hooks 和插件，再写入返回的 UTF-8 文件。被 Git 忽略的文件块也会纳入结果并提示，发现调用方并发编辑时会停止整批写入。
- 派发任务越界时会提示。应用越界补丁需传 `allow_outside=True`，保留的 `.git`、`.trio` 路径和不安全链接仍会被拦截，应用失败时会回滚。
- 宿主机直接执行验收命令。超时后，Windows 终止 Job Object 中的进程树，POSIX 终止原进程组。另起会话的 POSIX 子进程可能仍在运行。
- 派发默认使用独立 worktree。trio 将状态和每个 worker 的临时文件存放在 `.trio/`。确认改动已保存后，可用 `force=True` 清理 worktree。
- agy 的 clean-context ask 可以在该会话的 scratch 目录内创建临时文件。失败时会报告可用的拒绝动作，并给出 `.trio/logs/` 下的 CLI 日志路径。

---

[AI 安装指南](docs/ai-install.md) · [English](README.md) · [MIT License](LICENSE)

## 开发

在仓库根目录运行 `python -m pytest -q`。如果检出目录只读，将 `TRIO_TEST_TMPDIR` 设为沙箱允许写入的目录。pytest 的默认输出捕获、测试仓库和子进程临时文件都会使用该目录。
