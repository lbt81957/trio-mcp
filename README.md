<div align="center">

# trio-mcp

**用一句话打通三家本地官方 Agent Harness — 让 Claude Code、OpenAI Codex 与 Google Antigravity (`agy`) 通过标准 MCP 互相调用、无缝切换。**

[![Claude Code](https://img.shields.io/badge/Claude_Code-claude-D97757?style=flat-square)](https://docs.anthropic.com/en/docs/claude-code)
[![OpenAI Codex](https://img.shields.io/badge/OpenAI_Codex-codex-10A37F?style=flat-square)](https://developers.openai.com/codex/cli)
[![Google Antigravity](https://img.shields.io/badge/Antigravity-agy-4285F4?style=flat-square)](https://antigravity.google)
[![MCP Tools](https://img.shields.io/badge/MCP-stdio_%C2%B7_7_Tools-1F2937?style=flat-square)](#mcp-工具与-cli-速查)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

[支持的三家 CLI](#支持的三家本地官方-cli) · [核心能力](#核心能力) · [实战案例](#实战案例claude-指挥-codex-与-gemini) · [一句话安装](#一句话让-ai-帮你装) · [角色与工作流](#三端四角色) · [安全模型](#安全模型)

</div>

---

## 支持的三家本地官方 CLI

`trio-mcp` **100% 直连你本机已经登录的三家官方 CLI 与现有订阅**，不做 OAuth 反代，不碰任何账号凭证。装好之后，**三端谁当主控，都能直接调起另外两家干活或出主意**：

| 厂商 | 官方 CLI | 命令 | 背后模型体系 | 最擅长的协同分工 |
| :--- | :--- | :--- | :--- | :--- |
| **Anthropic** | **Claude Code** | `claude` | Claude 系列 | 主控编排、全局架构设计、模块边界、UX 与审美把关 |
| **OpenAI** | **Codex CLI** | `codex` | GPT / Codex 系列 | 独立 `git worktree` 写硬代码与测试、零上下文严谨代码审查 |
| **Google** | **Antigravity CLI** | `agy` | Gemini 系列 | 空目录零代码偏置军师、方案推演、产品策略、命名与文案 |

---

## 核心能力

- **一句话跨 Harness 互相调用与无缝切换**：不用在三个终端窗口之间来回复制粘贴。主控收到一句自然语言指令，就能自动路由给更适合当前子任务的另一家 CLI。
- **无损多轮续聊（`ask` / `reply`）**：底层绑定各家原生 `--resume` 与 `codex exec resume` 会话 ID，并保留原有的 `effort` 与 `model` 配置，同一条对话线来回追问不断片。
- **隔离写代码 + 后台异步不超时（`dispatch`）**：派活写代码自动新建隔离 `git worktree`（分支 `trio/<id>`），不污染当前工作区；MCP 侧默认 `background=true` 立即返回 `wrk_id`，长任务也不怕宿主超时掐断。
- **零上下文独立交叉审查（`review`）**：以全新的只读零前文视角审查当前仓库或某个 worker 分支 diff，输出明确的 `PASS` / `REVISE`；同一目标连续 2 轮 `REVISE` 会主动提醒交回人拍板，防止死循环。

```mermaid
flowchart LR
    C["Claude Code (claude) — 架构设计与审美"] <-->|"stdio MCP (7 tools)"| M["trio-mcp — 角色路由 / 会话持久化 / Worktree 隔离"]
    M <-->|"原生 --resume 与 worktree"| X["OpenAI Codex (codex) — GPT 实现 · 测试 · 审查"]
    M <-->|"原生 --resume 与空目录"| G["Antigravity (agy) — Gemini 零偏置军师"]
```

---

## 实战案例：Claude 指挥 Codex 与 Gemini

你在 **Claude Code** 里只需要说这一句话：

> 「你当主控：先问问 `agy` 里的 Gemini 这套导出接口命名和文案怎么更直白，再派 `codex` 里的 GPT 开隔离分支实现并补齐 pytest，写完让 `codex` 零上下文独立审一轮，通过后把改动总结给我合入。」

背后会自动走完一次三端接力，你全程不用切窗口：

1. **请 Gemini 当零偏置军师** — Claude 调用 `trio_ask(role="strategist", prompt="...")`
   `trio-mcp` 在空目录 `.trio/scratch_ctx/<conv_id>` 拉起只读 `agy`（看不到源码、不会被现有实现带偏），拿到干净的命名与文案建议。
2. **派 GPT 在隔离分支写硬代码** — Claude 把确定好的方案通过 `trio_dispatch(role="coder", prompt="...")` 交给 `codex`
   `trio-mcp` 自动创建 `trio/<wrk_id>` worktree 并在后台运行，主工作区保持干净；Claude 用 `trio_status(conv_id)` 取回 `diff` 与测试输出。如需微调，直接 `trio_reply(conv_id, "...")` 在同一 Codex 会话里接着改。
3. **请 GPT 零上下文独立把关** — Claude 调用 `trio_review(target_conv_id="<wrk_id>")`
   新开一条零前文上下文的只读 `codex`（`high` 档），只看真实 bug 与回归风险，返回 `PASS`（若连续 2 次 `REVISE` 会提示交回人决策）。
4. **你来确认合入并清理** — 核对 diff 无误后提交并 `git merge trio/<wrk_id>`，再由 `trio_cleanup` 收掉临时 worktree 与分支。

> 本项目自身（架构审查、核心模块加固、23 项单测以及这份 README 的终稿校对）正是通过这套「Claude 设计把关 + Codex 隔离写代码与测试 + `agy` 冒烟验证」闭环实际产出的。

---

## 一句话让 AI 帮你装

把下面这段直接复制发给你的 **Claude Code / Antigravity / Codex**（支持 Windows、macOS、Linux）：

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
   git clone https://github.com/lbt81957/trio-mcp.git
   cd trio-mcp
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -e .
   ```
   </details>
3. **体检**：`trio doctor`（确认 `git` 与三家 CLI 的登录状态）。
4. **注册 MCP**：先运行 `trio setup-mcp` 预览，确认无误后执行 `trio setup-mcp --target all --apply`（一键写入 Antigravity、Claude Code、Codex）。
5. **开聊**：重开或新建对话，即可在任意一端通过自然语言调用另外两家。

---

## 三端四角色

默认直接沿用你本地三个 CLI 各自配好的模型，不在代码里写死模型 ID。

| 角色 | 默认 CLI | 沙箱 / 工作目录 | 默认 `effort` | 适合交给它做什么 |
| :--- | :--- | :--- | :--- | :--- |
| `strategist` | `agy` | 只读 · 空目录隔离 | `medium` | 零代码偏置的方案讨论、命名、文案、产品思路 |
| `architect` | `claude` | 只读 · 仓库根目录 | `high` | 框架设计、模块边界、UX 与审美把关 |
| `reviewer` | `codex` | 只读 · 零前文上下文 | `high` | 技术核查与 diff 审查，输出 `PASS` / `REVISE` |
| `coder` | `codex` | `workspace-write` · 独立 worktree | `xhigh` | 硬核实现与测试（不污染当前工作区） |

> 提示：`strategist` 运行在空目录中、看不到你的源码，提问时请把需要讨论的背景粘贴进 `prompt`。

## 自定义角色（可选）

按优先级覆盖：`内置默认` -> `~/.trio-mcp/roles.toml` -> `<repo>/.trio/roles.toml`。用 `trio_roles` 或 `trio roles` 可随时查看当前生效的配置：

```toml
[roles.coder]
effort = "high"
timeout_sec = 600

[roles.strategist]
model = "<agy models 列出的模型名>"
```

## 更省心的口头指挥（可选）

如果想让 AI 彻底默认按这套分工运行（连「用 trio」四个字都不用提），可以把下面这段贴进项目的 `CLAUDE.md` / `AGENTS.md` / `GEMINI.md` 或用户级全局规则：

```markdown
## Trio 三端协作约定
- 架构设计与审美把关：调用 `trio_ask(role="architect", repo_path="<当前仓库绝对路径>")`（默认 `claude`）
- 零代码偏置的策略/命名/文案：调用 `trio_ask(role="strategist", repo_path="<当前仓库绝对路径>")`（默认 `agy`/Gemini 空目录；背景需贴进 prompt）
- 隔离写代码与跑测试：调用 `trio_dispatch(role="coder", repo_path="<当前仓库绝对路径>")`（默认 `codex` 独立 worktree），用 `trio_status` 收结果
- 独立代码审查：调用 `trio_review(repo_path="<当前仓库绝对路径>", target_conv_id="...")`（默认 `codex` `high` 零上下文；连续 2 次 `REVISE` 交回人拍板）
```

---

## 安全模型

- **官方通道**：仅调用本机已安装、已登录的 `claude` / `codex` / `agy` CLI，不抓取或转发凭证。
- **默认只读与零污染**：`ask` 与 `review` 均锁死只读模式；状态写入 `<repo>/.trio/`，并自动生成 `.trio/.gitignore`（`*`）避免污染 `git status`。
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
