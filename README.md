# trio-mcp

> 让 Claude Code · Codex · Antigravity (`agy`) 通过标准 MCP 三端互通，互为顾问、工人与审稿人。

直连三家本地官方 CLI 与现有订阅，不做 OAuth 反代；支持无损多轮续聊、隔离 worktree 写代码、零上下文交叉审查与后台异步派活。

## 一句话让 AI 帮你装

把下面这段发给你的 **Claude Code / Antigravity / Codex**（或将地址换成你的本地克隆路径）：

```text
请阅读 https://github.com/lbt81957/trio-mcp/blob/main/docs/ai-install.md，严格按 Step 0 到 Step 9 为我安装、注册并自检 trio-mcp，最后按 Step 9 模板汇报结果。
```

## 三分钟手动上手

1. **前置**：Python >= 3.11、`git`，以及至少两个已登录的官方 CLI（`claude`、`codex`、`agy`）。
2. **安装**：
   ```bash
   uv tool install git+https://github.com/lbt81957/trio-mcp.git
   ```
   <details>
   <summary>不用 uv？用本地虚拟环境安装</summary>

   ```powershell
   # Windows PowerShell（macOS/Linux 用 python3 -m venv .venv && ./.venv/bin/pip install -e .）
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -e .
   ```
   </details>
3. **自检**：`trio doctor`
4. **注册 MCP**：先预览 `trio setup-mcp`，确认后执行 `trio setup-mcp --target all --apply`。
5. **试用**：重开或新建对话，在任意一端说：「用 trio 让 codex 审一下当前仓库改动」。

## 三端四角色

默认沿用本地三个 CLI 各自配好的模型，不在代码里写死模型 ID。

| 角色 | 默认 CLI | 沙箱 / 目录 | 默认 `effort` | 适合交给它做什么 |
| :--- | :--- | :--- | :--- | :--- |
| `strategist` | `agy` | 只读 · 空目录隔离 | `medium` | 零代码偏置的方案讨论、命名、文案、产品思路 |
| `architect` | `claude` | 只读 · 仓库根目录 | `high` | 框架设计、模块边界、UX 与审美把关 |
| `reviewer` | `codex` | 只读 · 零前文上下文 | `high` | 技术核查与 diff 审查，输出 `PASS` / `REVISE` |
| `coder` | `codex` | `workspace-write` · 独立 worktree | `xhigh` | 硬核实现与测试（不污染当前工作区） |

> 提示：`strategist` 在空目录运行、看不到你的代码，提问时请把所需背景粘贴进 `prompt`。

## 一条典型工作流

```text
trio_ask(role="architect")        # 1. 请 Claude 把关设计与边界
  -> trio_dispatch(role="coder")  # 2. 派 Codex 在 trio/<wrk_id> 隔离分支写代码与测试（MCP 默认后台异步）
  -> trio_status(conv_id)         # 3. 轮询直到 status="active"，查看摘要与 diff
  -> trio_review(target_conv_id)  # 4. 零上下文独立审查（PASS / REVISE；同一目标连续 2 次 REVISE 会提醒人拍板）
  -> git -C <worktree> commit -am "feat: ..." && git merge trio/<wrk_id>   # 5. 你确认无误后提交并合入
  -> trio_cleanup(conv_id)        # 6. 清理临时 worktree 与分支（未提交/未合入改动默认拒绝，需 force=true）
```

需要针对同一条会话继续追问或让 worker 补改时，直接用 `trio_reply(conv_id, message)`，底层会复用各自原生 `--resume` / `codex exec resume` 会话并保留原有的 `effort`/`model`。

## 自定义角色（可选）

按优先级合并：`内置默认` -> `~/.trio-mcp/roles.toml` -> `<repo>/.trio/roles.toml`。例如：

```toml
[roles.coder]
effort = "high"
timeout_sec = 600

[roles.strategist]
model = "<agy models 列出的模型名>"
```

用 `trio_roles` 或 `trio roles` 可随时查看当前仓库生效后的实际配置。

## 更省心的口头指挥（可选）

如果不想每次口头指定角色，可以把下面这段写入项目的 `CLAUDE.md` / `AGENTS.md` / `GEMINI.md`（或用户级全局规则），之后只需说「你当主控，让 codex 写、gemini 提建议」：

```markdown
## Trio 三端协作约定
- 架构设计与审美把关：调用 `trio_ask(role="architect", repo_path="<当前仓库绝对路径>")`（默认 `claude`）
- 零代码偏置的策略/命名/文案：调用 `trio_ask(role="strategist", repo_path="<当前仓库绝对路径>")`（默认 `agy`/Gemini 空目录；背景需贴进 prompt）
- 隔离写代码与跑测试：调用 `trio_dispatch(role="coder", repo_path="<当前仓库绝对路径>")`（默认 `codex` 独立 worktree），用 `trio_status` 收结果
- 独立代码审查：调用 `trio_review(repo_path="<当前仓库绝对路径>", target_conv_id="...")`（默认 `codex` `high` 零上下文；连续 2 次 `REVISE` 交回人拍板）
```

## 安全模型（直白版）

- **官方通道**：仅调用本机已安装、已登录的 `claude` / `codex` / `agy` CLI，不抓取或转发凭证。
- **默认只读**：`ask` 与 `review` 均锁死只读模式；状态写入 `<repo>/.trio/`，并自动创建 `.trio/.gitignore`（`*`）避免污染 `git status`。
- **原生 Windows 写隔离边界**：在 Windows 上，只有 `codex`（`-s workspace-write`）拥有经过实测的 OS 级写沙箱；因此 `dispatch` 默认拒绝在原生 Windows 向 `claude` / `agy` 派发写任务（CLI 需显式传 `--allow-unsandboxed-write`，或改用 WSL2）。
- **误删保护**：`cleanup` 发现 worktree 有未提交文件或未合入当前 `HEAD` 的提交时会拒绝删除，除非显式传 `force=true` / `--force`。

## MCP 工具与 CLI 速查

| MCP 工具 | 对应 CLI | 用途 |
| :--- | :--- | :--- |
| `trio_roles` | `trio roles` | 查看当前生效的四角色预设 |
| `trio_ask` | `trio ask` | 只读咨询（默认 `strategist`，支持 `--clean` / `--to`） |
| `trio_reply` | `trio reply` | 按 `conv_id` 无损续聊或让 worker 接着改 |
| `trio_dispatch` | `trio dispatch` | 开独立 worktree 写代码（MCP 默认后台异步；CLI 加 `--bg` 后台运行） |
| `trio_review` | `trio review` | 对主仓库或 `--target <wrk_id>` 做零上下文 `PASS/REVISE` 审查 |
| `trio_status` | `trio status` | 查单个任务详情与 diff，或列出最近会话（自动检测已死后台孤儿进程） |
| `trio_cleanup` | `trio cleanup` | 清理已完成的临时 worktree 与分支 |
| — | `trio doctor [--json]` | 检查 `git` 与三家 CLI 安装、登录状态 |
| — | `trio setup-mcp [--apply]` | 预览或自动写入三端 MCP 配置 |
| — | `trio diff <wrk_id>` | 查看某个 worker worktree 的当前改动 |

## 常见问题

- **MCP 调用偶尔超时？** `trio_dispatch` 在 MCP 中默认 `background=true` 立即返回 `wrk_id`，用 `trio_status` 查结果即可；若从 Codex 调用 `trio_ask` / `trio_review`，建议在 `~/.codex/config.toml` 的 `[mcp_servers.trio]` 下加上 `tool_timeout_sec = 900`。
- **怎么把 worker 改好的代码合回来？** 先用 `trio diff <wrk_id>` 或 `trio_review(target_conv_id=...)` 核对；worker 改动通常在 worktree 中未提交，确认无误后在 worktree 提交并 `git merge trio/<wrk_id>`，合入后 `trio cleanup <wrk_id>` 即可直接清理。
- **后台任务卡在 `running` 怎么办？** 执行一次 `trio_status` / `trio status`，若底层进程已退出，状态会自动更新为 `status="failed"`，并在 `error` 中注明 `orphaned`。

## License

[MIT](LICENSE)
