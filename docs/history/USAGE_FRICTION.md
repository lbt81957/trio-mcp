> Archived historical record from Dec 2-5, 2026. Several legacy modes and parameters mentioned here (`trio_retry`, `include_diff`, `write_set`, `blocks`, and env overrides) were subsequently removed or refactored. See the current README and install runbook for supported behavior.

# trio 使用摩擦记录（待统一优化 / 重构）

每条格式：现象 → 影响 → 建议。

## 超时与恢复

1. **默认超时太短，超时后结果全部丢失。** `trio_ask`（architect → claude）默认 `timeout_sec=300`，起草约 240 行的预注册文档时超时，0 输出；`trio_dispatch` 默认 600s，Codex 实现任务压线完成。
   → 白耗 5 分钟，还得重发全文。
   → 建议：按 role/effort 设默认超时（architect/coder ≥ 1800s）；超时时保留已流出的部分输出；或者只把超时当作软警告，交给调用方决定是否 kill。
   Resolved in 2026-12-02. Role timeouts are 600/1800 seconds by default. Timeout runs preserve emitted agent messages.
2. **超时或失败的会话无法用 `trio_reply` 续接。** 报错 `Conversation ... has no remote_session_id to resume`：会话在拿到 session id 之前就被杀掉了。
   → 只能新开会话，把整个 prompt 重贴一遍。
   → 建议：`trio_retry(conv_id, timeout_sec=...)` 用原 prompt 重跑；或者在进程启动时就记下 session id。
   Resolved in 2026-12-02. trio_retry replays the saved original prompt in the same working directory and returns a new ID linked by retry_of.

## 状态查询

3. **`trio_status` 返回体巨大且噪声多。** review 模式下 `diff_stat` / `diff_excerpt` 带上了整个工作区的未提交改动，与本次审查无关（截断前约 105k 字符），每次轮询都占大量上下文。
   → 建议：默认不带 diff（`include_diff=False`），或只带 worker 本次改动的文件；另加一个只返回 `status` / `updated_at` / 一行摘要的轻量模式。
   Resolved in 2026-12-02. trio_status omits diffs by default and returns compact listing rows. Use include_diff=True for diff details.
4. **`wait_sec` 上限 90s，没有完成通知。** 长任务只能反复轮询，或在 shell 里 `sleep`。
   → 建议：允许 `wait_sec` 到 600s，或者支持 MCP progress/notification；job.json 里写入可直接读取的 `status` 字段（目前 `review_*.job.json` 的 `status` 读出来是 None）。
   Resolved in 2026-12-02. trio_status accepts wait_sec up to 600 seconds.
5. **状态语义不清。** `running` / `active` / `failed` 并存；`active` 实际表示已完成并可续聊，容易误判。
   → 建议：统一状态枚举（`queued` / `running` / `done` / `failed` / `timeout`），另用布尔字段 `resumable` 表示能否续聊。
   Resolved in 2026-12-02. Status uses queued, running, done, failed, or timeout. Single-conversation results include resumable.

## 工作区与 git

6. **worktree 模式基于 HEAD，看不到未提交和未跟踪的代码。** molt 的 `molt/memory/` 整个包都未跟踪，而且用户要求不提交，所以只能用 `worktree=False` 在主工作区原地修改，失去了隔离。
   → 建议：worktree 可以从当前工作区快照创建（`git stash create` 加复制未跟踪文件，或直接 rsync），完成后以补丁形式回传，由主控决定是否应用。
   Resolved 2026-12-02. Working snapshots record HEAD and an overlay hash. Diffs and three-way patch delivery use the snapshot commit as their base.
7. **审查看不到未跟踪文件。** `trio_review` 基于 `git diff`，新文件不在 diff 里，只能在 focus 里手写“请直接读文件，备份在某处”。
   → 建议：`trio_review(files=[...], baseline_dir=...)`，显式指定审查范围和对比基线。
   Resolved 2026-12-02. Explicit review files provide their full contents or a diff against copies in baseline_dir.
8. **原地并行时没有写入范围约束。** 同时跑 coder（stream_scale）和 reviewer（hybrid.py），只能靠 prompt 里的“只改这些文件”来约束。
   → 建议：dispatch 时声明 `write_set=[...]`，越界写入时报警或拒绝；多个 worker 的 write_set 重叠时给出提示。
   Resolved 2026-12-02. write_set violations appear in status. Worktree patch delivery requires an explicit override for outside paths.

13. **`worker.log` 永远停在 "Running in background"。** 任务已完成，`*.worker.log` 不更新，`*.job.json` 里也没有 status。主控按日志轮询，多等了约 20 分钟。
    → 建议：worker 结束时写入终态行（`DONE` / `FAILED` + 时间戳），并更新 job.json 的 `status` / `finished_at`；或者另写 `*.done` 哨兵文件。
    Resolved in 2026-12-02. Background jobs write terminal log lines and save status and finished_at in job JSON.
14. **review 的 verdict 解析错误（严重）。** `rev_ca80b97a` 的 `verdict` 字段为 **PASS**，Codex 最终消息却是 **REVISE**，列了 4 个安全问题。看起来解析器取了第一条中间消息的开头（"PASS: I'll compare…"），没有取最终消息。
    → 主控若只看 verdict，会把不安全的校验器当作通过。
    → 建议：只解析**最终** agent_message 的第一行，并做严格匹配（`^(PASS|REVISE)\b`）；解析不到就返回 `UNKNOWN`，不要默认 PASS。
    Resolved in 2026-12-02. Review verdicts come from the final agent message. Missing or unrecognized verdicts return UNKNOWN.
15. **完整回复只能从 Codex 的 JSONL 事件流里自己提取。** `trio_status` 的 `last_summary` 被截断，要从 `*.stdout.log` 里过滤 `item.type == agent_message` 并取最后一条。
    → 建议：status 返回 `response_path`（完整最终消息落盘的位置），或提供 `full=True` 选项。
    → 补充：`.trio/state.db` 的 `conversations.last_response` 列其实保存了完整回复，只是 MCP 接口没有暴露。临时办法是直接查库。
    → 补充（第 14 条）：第二轮审查在 focus 里要求“最终消息第一行必须是 PASS 或 REVISE”，verdict 解析就正确了（`rev_06bf275a` = REVISE）。说明问题出在解析器取了中间消息；可以把这条输出约定固化进 reviewer 的 prompt 模板。
    Resolved in 2026-12-02. trio_status(full=True) returns the full response. response_path points to the same saved text.
16. **多个 worker 原地并发改同一个文件，没有协调机制。** harness worker 往 `hybrid.py` 加 `trace()`，verifier worker 同时要改 `hybrid.py` 的校验调用点。只能在 prompt 里约定“逻辑放进新模块，改动前重新读文件，hunk 保持小”。
    → 建议：同上第 8 条的 write_set 声明；重叠时 trio 自动串行（排队），或者给出冲突预警。
    Resolved 2026-12-02. In-place dispatch warns about overlapping write sets and detects changed paths by comparing pre-run and post-run file fingerprints.

17. **antigravity（agy）在 Windows 上无法 dispatch。** 返回 `permission_denied: Write dispatch to 'agy' on native Windows lacks an OS write sandbox`，并提示传 `allow_unsandboxed_write=True`，但 MCP 工具的 schema 里没有这个参数。
    → 额度充足的 agy 只能用于只读的 strategist 咨询，无法承担 GPU 运行值守、长任务执行这类工作。
    → 建议：把 `allow_unsandboxed_write` 暴露到 `trio_dispatch` 的 schema 中（默认 False，仓库 TOML 可白名单放开）；或者提供只执行白名单命令的 `run` 角色（例如只允许 `python scripts/*.py`）。
    Resolved in 2026-12-02. Windows write dispatch supports explicit per-call opt-in or a repository TOML opt-in for the selected harness.

## 沙箱与环境

9. **Codex 沙箱里没有 CUDA。** CUDA 用例被 skip，它报告 `164 passed, 6 skipped`，与基线 `170 passed` 对不上，主控必须在宿主机重跑一遍。
   → 建议：在 role 配置里声明“测试命令 + 是否需要 GPU”；或者 trio 在宿主机上代跑验收命令，并把结果附在回执里。
   Resolved 2026-12-02. accept_cmd and the repository acceptance setting run in the worker directory on the host and record the exit code and final 50 output lines.
10. **沙箱留下无法删除的临时目录，其中一个路径名已被拼坏。** 仓库根目录出现 `.m3b-tests-<uuid>/` 和 `programmolt.m3b-tests-<uuid>new`，后者是 Windows 反斜杠被吞后拼出的路径。
    → 建议：给 worker 注入 `TMP/TEMP` 指向 trio 自管的临时目录，任务结束后由 trio 清理；在 prompt 前缀里统一提示“临时文件只写到 $TMP”。
    Resolved in 2026-12-02. Worker TMP, TEMP, and TMPDIR point to a per-conversation directory. Cleanup failures are logged.

## 产物交付

11. **长文本产物只能从 stdout 日志里解析出来。** 预注册文档埋在回复的 ```` ```` ```` 代码块里，要写脚本从 `.trio/logs/*.stdout.log` 里正则提取。
    → 建议：`trio_ask(..., artifact_path=...)` 让只读角色也能把指定产物写到一个白名单路径；或者在回执里提供 `response_path`。
    Resolved in 2026-12-02. Completed responses are saved as Markdown and available through response_path.
12. **派发 prompt 很长，而且需要重复写“环境与纪律”样板。** 每次都要重贴 `PYTHONNOUSERSITE`、解释器路径、不准 commit、不准动 `.delian/` 等。
    → 建议：仓库级 `.trio/context.md`（或 TOML 中的 `preamble`），自动拼到每个 worker prompt 的开头。
    Resolved in 2026-12-02. Repository .trio/context.md is prepended to agent prompts when present.

## 第二批（2026-12-02，P0 修复并 `/mcp` 重连之后）

18. **重连后客户端仍使用旧的工具 schema。** `/mcp` 重连后，新工具 `trio_retry` 已经出现，但 `trio_dispatch` 的 `allow_unsandboxed_write`、`trio_status` 的 `full` / `include_diff` 仍不可见。客户端缓存了旧的参数定义，新参数无法传入。
    → 建议：确认 Claude Code 在 reconnect 时是否会刷新已加载工具的 schema；如果不会，在 README 中注明“新增参数需要重启宿主”。同时让服务端支持关键开关的环境变量或 TOML 兜底，不完全依赖调用参数。
    Resolved 2026-12-02. Environment and repository TOML defaults support stale tool schemas. Both READMEs document the host restart required to refresh tool parameters.
19. **Windows 上 Claude 的写任务也被沙箱拦截。** 文档、文案类的写任务很适合交给 Claude（审美更好），但只能二选一：开启无沙箱写入（权限升级），或者改用只读 ask 产出全文，再由主控提取落盘。
    → 建议：增加一种“受限写”模式。worker 只能输出补丁或文件块，由 trio 在主进程中按 write_set 白名单应用；这样不需要 OS 级沙箱，也不升级权限。可以和第 8 条的 write_set 合并实现。
    Resolved 2026-12-02. Blocks mode restricts the harness to read-only tools and lets trio write returned UTF-8 file blocks within the declared write set.

## 2026-12-03 — agy ask 静默空返回被标为 done，trio_retry 拒绝重试
- 现象：同时挂起 5 个 agy strategist（background）时，conv_e1ee8e43 约 1 分钟后 status=done，但 last_response 为空、error=null。log_tail 只有 "Queued… / DONE"。
- 后果：主控必须人工发现空结果；`trio_retry` 报 "must be failed or timed out to retry"，只能整段 prompt 重新发送。
- 建议：(1) response 为空（或少于 N 字符）的 ask 判为 failed，error_code 设为 empty_response；(2) trio_retry 接受 done 但响应为空的会话；(3) 调查 agy 的并发上限，必要时排队，不要静默失败。
- 补充（同日）：同一份批次 B prompt 重发后（conv_24657c5b）在 43 s 时再次返回空，且此时**没有其他 agy 任务并行**，因此不是并发问题。结构相同的批次 A prompt 成功了。怀疑与 prompt 内容或 agy 某个工具调用失败有关，但 trio 没有暴露 agy 的 stderr，无法诊断。建议：空响应时把 agy 的原始输出和退出码写进 log_tail。最终改派 claude architect 完成。
- 补充 2：改派 claude architect（conv_f1c0a228）后失败。原因有两个：architect 会话中**没有 WebFetch 等联网工具**；且处于 don't-ask 模式，连只读的 trio_status 也被拒绝。所以需要联网的任务只能交给 agy 或 codex。建议在 trio_roles 输出中标注每个 harness 是否有 web 能力，主控可以据此路由。
- 补充 3（2026-12-03）：claude architect 以 dispatch 方式运行（worktree=false，allow_unsandboxed_write=true，wrk_96c94559）时，**读取 cwd 以外的路径**（C:/Users/.../.gemini/.../scratch）和**运行 Python** 都被权限拦截，权限请求一直无人批复。结果任务只完成了一半。需要明确：claude 在 dispatch 模式下应开放哪些工具（Bash/python，额外的可读目录如 --add-dir）；也可以在派单时用参数声明这些需求。

## 2026-12-03 — /mcp 重连杀掉正在运行的 worker
- 现象：用户执行 `/mcp` 重连 trio（为了启用 35a08d2）后，后台 dispatch worker wrk_3b327805（codex，turn 3）被标为 "Worker process exited unexpectedly (orphaned)"，任务中断，worktree 中留下半完成的改动。
- 原因推测：worker 是 MCP server 进程的子进程，server 退出时连同子进程一起被结束（Windows 的 job object 或进程树）。
- 建议：(1) worker 以 detached 方式启动（Windows 上使用 CREATE_NEW_PROCESS_GROUP 加 DETACHED_PROCESS 或 CREATE_BREAKAWAY_FROM_JOB），让它的生命周期独立于 server；(2) server 启动时重新接管仍在运行的 worker；(3) 至少在 README 中提醒"重连前确认没有运行中的任务"。

## 2026-12-03 — worker 继承 trio-mcp 的 PYTHONPATH，遮蔽目标仓库的 tests 包
- 现象：codex coder（wrk_5c417ff4）在 molt worktree 里跑 pytest，`tests/test_backend.py` 收集失败，报错无法导入 `tests.test_core`。原因是 worker 继承了 trio-mcp server 的 `PYTHONPATH`，trio-mcp 自己的 `tests` 包先被导入。另外，Windows codex 沙箱访问 `%TEMP%\pytest-of-<user>` 被拒（WinError 5），95 项 tmp_path 测试报 error；改用 `--basetemp`（指向仓库内目录）加进程内权限调整后才全部跑通（wrk_4b30ccf9）。
- 建议：(1) 启动 worker 前从环境变量中剔除 server 自身的 `PYTHONPATH`，或提供 env 白名单；(2) codex 沙箱为 worker 准备一个可写的 TEMP/TMP，指向 worktree 内的目录；(3) 在 `.trio/context.md` 模板中加入 pytest 的 `--basetemp` 提示。

## 2026-12-03 — worktree=false 时 write-set 违规误报
- 现象：对 worktree=false 的 claude blocks 会话（wrk_b14f8209）调用 trio_reply 时，返回 "Write-set violations"，列出的却是主控自己或 GPU 任务同时写入的文件（results/m3d/extraction.json、selection*.json、其他 worker 写的文档）。worker 本身并没有写这些文件。
- 原因推测：违规检测对比的是主仓库前后两次的整体 diff，没有区分写入来源。
- 建议：blocks 模式下，只用 worker 实际返回的文件块判定违规；或者在检测时排除会话开始后由其他会话写入的路径。

## 2026-12-04 — 本会话新增摩擦（汇总）
- **trio_retry 不支持 in-place dispatch**（worktree=false 的 blocks 会话）：wrk_6a2e7b1a 因宿主用量上限只写出 65 字节的"session limit"文本，被当成 done；retry 报 invalid_argument，只能整段重派。建议：识别宿主限额文本为失败，并支持 in-place 重试（无改动时）。
- **并行 apply + dispatch(snapshot=working) 的竞态**：同一轮并行调用时，新 worker 的快照可能早于 apply 完成。本次经检查未发生，但无保证。建议：dispatch 在快照前等待同仓库的进行中 apply，或文档提示串行。
- **worktree=false 的 write_set 误报**（前已记录）在本会话持续出现。
- **results/ 被 gitignore 时，trio_apply 只带代码不带产物**：每次都需主控手动从 worktree 复制 results，易遗漏。建议：apply 支持 `include_ignored=[glob]`。

## 2026-12-04 — 每次调用都弹黑色控制台窗口（Windows）
- 现象：trio 的后台任务运行时，会反复闪出黑色 cmd 窗口。
- 原因：relay.py 为了修复"/mcp 重连杀 worker"，以 `DETACHED_PROCESS` 启动 worker。worker 没有控制台，它再启动 git、cmd、claude、codex 等控制台子进程时，Windows 会给每个子进程新建一个可见控制台。各启动点也都没有加 `CREATE_NO_WINDOW`。
- 修复：worker 改用 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`（隐藏控制台，子进程继承）；同时在所有子进程启动点补上 `CREATE_NO_WINDOW`（wrk_0d773428）。生效需要 /mcp 重连，重连前先确认没有运行中的 worker。

## 2026-12-04 — 验收失败被静默：status=done、warnings 为空
- 现象：wrk_0d773428 的 accept_cmd（`python -m pytest`）以 exit 2 失败，但 status=done、error=null、warnings=[]。last_summary 是 worker 自己写的"147 passed"，只有翻到嵌套的 acceptance.exit_code 才能看到失败。另外 `python` 解析到了宿主 PATH 上的 miniconda，不是仓库的 .venv，导致缺少依赖。
- 后果：主控只看摘要就会误判为成功；worker 自述和宿主验收互相矛盾，trio 不提示。
- 建议：(1) 验收失败时设置 error_code=acceptance_failed，在 warnings 和 last_summary 开头写明"ACCEPTANCE FAILED (exit N)"，并附 tail；(2) 验收环境自动把 repo 的 `.venv/Scripts`（或 `.venv/bin`）加到 PATH 前面，或在 trio_roles/README 中推荐用仓库 settings 的 acceptance.cmd 写死解释器；(3) 可选：验收失败时自动 reply worker 修一轮（有上限）。

## 2026-12-04 — 后台任务完成没有通知，只能轮询
- 现象：dispatch 结束后宿主收不到任何信号；主控只能反复调用 trio_status（每次最多等 110 s），否则任务"静默完成"。
- 建议：提供 `trio wait <conv_id>` CLI，阻塞到终态后打印精简结果。主控可以用后台 Bash 运行它，Claude Code 会在进程退出时自动唤醒主控，不需要轮询。
- Resolved 2026-12-04（413801f）：acceptance_failed 会显式标出；验收自动使用 repo 的 .venv；新增 `trio wait` 和 wait_cmd。

## 2026-12-04 — 磁盘占用审计：多处只增不减
- worktree 和 trio/* 分支从不自动清理。molt 有 21 个 worktree，共约 381 MB，每次 dispatch 约 54 MB，线性增长。trio_cleanup 只能逐个调用，而且 worker 不 commit，worktree 总是"dirty"，即使已经 trio_apply 过，也要 force 才能删。
- worker 临时目录泄漏：`_remove_worker_temp` 的 rmtree 没有处理只读文件，遇到测试生成的 git objects 报 WinError 5（日志里有记录）。trio-mcp/.trio/tmp 残留 3 个目录，共 111 MB。workspace.py 里已有 remove_read_only 处理函数，可以直接复用。
- logs 不轮转：molt 有 511 个文件、70 MB，单个 codex stdout 最大 7.5 MB。scratch_ctx 每次 ask 留下一个空目录。state.db 只增不减（目前 3 MB，问题不大）。
- 外部：trio 发起的 codex 会话在 ~/.codex/sessions 中占约 30 个文件、44 MB（总共 5.5 GB 主要是用户本人的使用）。
- 进程：没有孤儿 worker。3 个宿主（Codex app、Antigravity、Claude Code）各常驻一个 trio MCP server，每个是 3 层进程链，约 45 MB。Codex app 的那个从 12-03 起一直运行旧代码，要重启宿主才会更新。
- 建议：新增 `trio gc`（CLI + MCP），默认 dry-run，列出可回收项和大小。规则：已 apply 或已终结且超过 N 天（默认 7 天）的 worktree+分支、所有已终结会话的 tmp 目录、超过 N 天的 logs/responses/scratch_ctx。apply 成功后可选自动清理 worktree。`trio doctor` 显示 .trio 占用。

## 2026-12-04 — worktree 内的测试产物污染 diff，status 输出无上限
- 现象：accept_cmd 用了 `--basetemp=.pytest_tmp`（在 worktree 内），产生几百个 changed_paths 和 write_set 违规，单次 trio_status 返回几十 KB，直接 apply 还会把这些垃圾带进主仓库。
- 建议：(1) status 的 changed_paths、warnings、write_set_violations 截断，例如前 30 条加总数；(2) worktree 的 info/exclude 默认加入 `.pytest_tmp/`、`.pytest_cache/`、`__pycache__/`；(3) 文档提示不要把 basetemp 放进 worktree（worker 的 TEMP 已经隔离）。

## 2026-12-04 — 复核："/mcp 重连杀 worker"已不再发生
- 13:0x 意外执行 /mcp 重连：旧 server（PID 500）退出，wrk_cce225dd 的 worker（PID 17756）和它的 codex/验收子进程继续运行，状态保持 running。worker 以 CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP 启动后，生命周期已经独立于 server（2b68c47）。该条目可视为 resolved。
- Resolved 2026-12-04（4fc6858、7ce8e62）：trio gc / doctor / 输出截断；worker 的 PYTHONPATH 泄漏；host_limit 检测加 in-place retry；gc --external；apply include_ignored；不再改写 info/exclude。
- Resolved 2026-12-04（3654ce9）：MCP 精简为 5 个工具、19 个参数，工具说明 12102→3357 字符，有测试守住预算。
- Resolved 2026-12-05（951bf9e）：repo_path 默认取宿主 MCP roots，返回带 repo；wait_cmd 改为与 shell 无关的写法。trio-mcp 配置了默认 [acceptance] cmd；molt 不设（全量测试 9 分钟，且有 6 个已知失败，其中 5 个确认是 ouro 环境的 torchvision 问题）。
