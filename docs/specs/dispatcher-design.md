# Dispatcher 设计（FGS · Decide / Execute）

Dispatcher 只做调度、并发、租约、生命周期与恢复；业务状态（FGS 图）只在 Server。它参考 Rabbit（Cairn_Y 的一个工程实现）的调度概念，但运行的是 Beebit 自带的 native agent 子进程，不需要容器或外部 CLI。

## 1. 两层活动

```text
新项目 / 图发生变化
        │
        ▼
Decide（同一项目串行，干净上下文，graph + 写图工具）
   ├─ complete：声明一个 Goal 已完成（from = 证明它的 Facts）
   ├─ steps / step_updates / sub_goals：调整 FGS 图
   └─ noop：暂不行动（仅当已有 Open Step 时合法）
        │
        ▼
Execute（未认领 Open Step，按 priority ↓ / created_at ↑，可并行）
   ├─ 世界工具：bash / read / write / edit / grep / find / ls
   ├─ graph：只读 FGS 快照
   └─ submit_fact：提交 Fact description + 可选 Finding；或最终 JSON 同形状
        │
        ▼
Server 写回：Fact + Step 收敛 + 可选 Finding（Finding.fact_id = 新 Fact）
        │
        ▼
图变化 → 再次触发 Decide …… 直到所有顶层 Goal 完成
```

Decide 与 Execute 使用**同一个** `beebit.agent.worker` 子进程和同一个 `AgentLoop`，只是 `init.phase`、系统提示词、可用工具不同。两者都没有跨会话记忆：Decide 每次使用全新的 session 文件；Execute 的 session 只在同一个 Step 的收尾恢复里复用。

## 2. 调度循环

每 `runtime.interval` 秒：

1. `_reap_futures()`：回收已完成任务，更新 Decide checkpoint、worker 冷却 / 退避状态。
2. `_refresh_agent_settings()`：从 Server 读取最新模型配置；未配置且是 native worker → 暂停派发。
3. `list_projects()` → `_initialize_decide_checkpoints`、`_refresh_runtime_projects`、`_cancel_inactive_tasks`、`_queue_workspace_cleanups`。
4. `_dispatch_available()`：在 `max_workers` 内循环派发；优先已活跃的项目（round-robin），再考虑空闲项目，直到 `max_running_projects`。

### 项目内决策（`_try_dispatch_project`）

1. 项目非 active / 清理未完成 / 本地并发达到 `max_project_workers` → 跳过。
2. **初始项目**（仅 `origin` Fact、有 Goal、无 Step）：如本地没有正在跑的 Decide → 派发 Decide（trigger=`initial`）。
3. 没有 Decide 租约时，计算 **Decide 触发**：
   - 无 checkpoint（例如重启后没有 open step 的旧项目）→ `initial`；
   - facts / hints / goals 数量增加；Open Step 从 >0 变成 0；图签名变化 → `facts:…,hints:…,goals:…,open_steps:…,graph_state` 里的若干项。
   - 图签名包括 facts、goals（含完成字段与 from）、steps（含 from/to/goal_id/priority/abandoned/creator）、hints、findings；**不包含** worker 认领与心跳。
   - 触发 → 派发 Decide。
4. **Decide 租约屏障**：项目上存在 Decide 租约 → 不派发新的 Execute 认领。
5. 否则列出未认领 Open Step（`to=null, concluded_at=null, worker=null, abandoned=false`，且不在本地运行集合中），按 `(-priority, created_at, id)` 排序；逐个检查恢复状态，派发第一个可执行的的 Step。

### 完成一次 Decide 之后

- 结果 `success`：立即从 Server 取最新图，写入 checkpoint（计数 + 图签名），所以相同的图不会被重复 Decide。
- 结果 `continue`（完成了某个 Goal）：**删除 checkpoint**，下一轮用干净上下文主动再 Decide 一次（可能还有别的 active Goal）。
- 结果 `failed` / `rejected` / `unhealthy` / `cancelled`：不更新 checkpoint，因此下一轮（受退避限制）会重试；`stopped` / `completed` 项目从内存 checkpoint 中移除，恢复 / 重开后从 `initial` 重新评估。

### 重启后的 checkpoint 初始化

`_initialize_decide_checkpoints` 对 active 且 `open_step_count > 0`、内存里没有 checkpoint 的项目，直接用摘要计数建立一个无图签名的 checkpoint（这样重启不会因为它没有旧签名就强行 Decide；有 Open Step 被继续执行）。没有 Open Step 的 active 项目没有 checkpoint → 下一轮触发 `initial` Decide（例如上次停在完成 Goal 的中间）。

## 3. Worker 选择与退避

- 每个 worker 可选任务类型 `task_types`（默认 `[decide, execute]`）、`max_running`、`priority`（**小的优先**）。
- 选择顺序：`priority`、当前运行数、随机；跳过不支持该任务类型、忙、不健康冷却中、被拒绝冷却中、失败退避中的 worker。
- Step 恢复已有记录时，优先选择记录里的原 worker；若它不可用 / 身份变化 → 等待或 `needs_attention`。
- 退避：`unhealthy` 5s；`rejected` 5s（按 project + task_type + worker）；`failed` 5s·2^(n-1)，上限 300s（成功一次即清零）。
- 只有**一个** native worker（模型配置全局一份），但 mock 模式可用多个 worker 验证调度 / 故障切换。

## 4. Decide 任务

`beebit.dispatcher.tasks.decide.run_decide_task`：

- 新建 `WorkerSession(task_type="decide")`（run_id 随机 → 新 session 文件 → 干净上下文）。
- `HeartbeatLease.for_decide(...)` 周期心跳；也挂到子进程上，心跳失败会杀进程。
- 可选任务前健康检查（`runtime.worker_healthcheck=startup_and_task`）。
- 把 FGS 快照写到 `<workspace>/.beebit/graph.json`；渲染 `prompts/<group>/decide.md`。
- `session.run(prompt, tools=True, allowed_tools=DECIDE_TOOL_NAMES)`：允许只读 `graph` 和写图工具（`add_step` / `update_step` / `abandon_step` / `add_subgoal` / `delete_subgoal` / `complete_goal`），没有任何 workspace / bash / `submit_fact` 工具。Worker 的 init 里带 `server_url` / `project_id` / `worker_name`，写工具用它们直连 Server 并带 `X-Beebit-Decide-Worker: <worker>` 头。
- **工具路径（native，主路径）**：每个写工具调用被 Server 校验后立即落库：
  - `add_step` → `POST /projects/{pid}/steps`；`update_step` → `PATCH .../steps/{sid}`（priority / goal_id）；`abandon_step` → `PATCH .../steps/{sid}` `{abandoned:true}`；
  - `add_subgoal` → `POST .../goals`；`delete_subgoal` → `DELETE .../goals/{gid}`；
  - `complete_goal` → `POST .../goals/{gid}/complete`，工具成功后 agent loop 立即停止（同 `submit_fact` 的 stop 机制），本次 Decide 返回 `continue` 以便用干净上下文再判定剩余 Goal。
  - Server 用 `check_decide_lease_holder` 校验 Decide 租约：租约过期、已被别的 worker 接管或已释放时，写调用返回 409，工具把错误文本交回模型；不会修改图。
  - 成功的调用记入 `Toolbox.decision_mutations` / `completed_goals`；worker 的 `result` 事件里带 `decision: {used_tools, mutations, completed_goals}`，经 `AgentProcessResult.decision` / `ProcessResult.decision` 传回。`decide_tool_outcome` 把 `used_tools=true` 映射为 `success`，`completed_goals` 非空映射为 `continue`。
  - 工具路径下最终文本只是收尾说明（一句纯文本），dispatcher 不再解析它。
- **JSON 路径（mock worker 与兼容回退）**：若本次 Decide 没有通过工具写入任何东西（`used_tools=false`），解析最终文本为 JSON → `validate_decide_payload(payload, open_steps_empty, max_steps)`：
  - `complete` 不能与其他 mutation 共存；
  - `steps` 最多 `max_steps` 个，每项只能有 `from/description/goal_id/priority`；`from` 非空且无重复；
  - `step_updates` 为 `{id, priority}` 或 `{id, action:"abandon"}`，同一 Step 不能出现两次；
  - `sub_goals` 为 `{action:"create", description, parent_goal_id?, priority?}` 或 `{action:"delete", id}`；
  - Open Step 为空时至少要有新 `steps`；
  - 空数据 → `noop`。
- 调 Server 之前 `validate_mutations_against_graph`：引用的 Facts 必须存在；`goal_id` 必须 active；`step_updates` 只能针对未认领 / 未结束 / 未废弃的 Step；Sub Goal 的父必须 active；不能删顶层 / 已完成 / 有子 Goal 的 Goal（被 Step 引用的 Goal 可删，其 Step 由 Server 改挂到它的父 Goal）。任意校验失败 → 本轮不写任何变更，返回 `failed`。
- 依次调用 Server API（`create_step` / `update_step` / `create_goal` / `delete_goal` / `complete_goal`）；返回成功数量与请求数量一致才算 `success`。完成 Goal 返回 `continue`。
- `finally`：停租约、关 session、best-effort 释放 Decide 租约。

提示词里的 `{fact_ids}` / `{open_steps}` / `{max_steps}` / `{goal_ids}` 用于 mock 提示词；default 提示词依赖 `graph` 与写图工具，只需要 `{max_steps}`。

## 5. Execute 任务与 Step 恢复

入口 `run_execute_task(..., recovery_store)`。恢复日志是 dispatcher 本地的私有 JSON（不是 FGS 的事实）：

```
{project_id, step_id, status, instance:[project.created_at, step.created_at],
 worker, worker_identity, session, payload, summary_attempts, commit_attempts,
 retry_after, interruption_reason, last_outcome, reason?}
```

`status ∈ {running, summary_pending, commit_pending, needs_attention, done}`。

### 状态流转

| 进入条件 | 状态 / 动作 |
|----------|-------------|
| 首次认领 | 在任何环境动作之前写 `running` |
| dispatcher 启动时发现遗留的 `running`（上一个进程被杀） | 若有可用的 native session 文件（存在且 `messages` 非空）→ 写回 `session` 并转 `summary_pending`（只读收尾，不重放原动作）；否则 `needs_attention`（reason=`interrupted_no_session`） |
| 正常执行得到合法提交（`submit_fact` 或最终 JSON） | 写 `payload` → `commit_pending` → `conclude_step` → 成功则 `done` |
| 执行被中断（超时 / 输出无效 / 进程错误）且 session 文件存在 | `summary_pending`：下一轮只做**只读收尾**（同一 session；仅 `graph` + `submit_fact` 工具）；成功后同上 |
| 已校验的 `payload` 存在（上一轮 conclude 写失败或进程中断） | 下一轮只**重放同一 payload**：`commit_pending` → `conclude_step`；不执行原动作 |
| conclude 返回 409（Step 已被关闭） | 视为成功 → `done` |
| conclude 返回 403（项目不再 active） | 任务返回 `cancelled`，恢复日志保留 |
| 模型 `accepted:false` | `needs_attention`（reason=`rejected`），不自动重试 |
| `summary_attempts` 或 `commit_attempts` 达到 `recovery_attempts` | `needs_attention` |
| 恢复日志损坏 / 不可读 | 读为 `needs_attention`（fail closed） |
| `[project.created_at, step.created_at]` 与记录 `instance` 不同（项目重建后 ID 复用） | 旧记录改名归档为 `archived-*.json`，按新 Step 处理 |
| worker / 模型身份变化（`worker_identity`：name、type、provider、model、base_url；不含 API Key） | `needs_attention`（reason=`worker_identity_changed`） |

- `StepRecoveryStore.ready(record)`：只有 `summary_pending` / `commit_pending`、具备 `session` 或 `payload`、且 `retry_after` 已到才可派发；`running` / `needs_attention` 一律不自动继续（启动时对遗留 `running` 的恢复见上表）。
- 恢复退避：`retry_after = now + min(300, 5·2^attempts)`；`cancelled` 时立即（0s）。
- 调度器在 `_step_ready` 里做同样的判断；`running` / `needs_attention` 会以 ERROR 级别日志提示人工处理。
- `for_step` 的实例比较避免把旧项目 / 同名 Step 的恢复记录误用到新实例。

### 只读收尾（`_run_conclude_fallback`）

- 仅当同一 session 存在；重新从 Server 取最新图并重写 `graph.json`。
- 提示词 `execute_conclude.md` + 中断原因说明（`execution_timeout` / `invalid_response` / `resuming_pending_summary` / 其它）+ 语法诊断（如有）。
- 原生 worker 的可用工具**硬限制**为 `graph` + `submit_fact`（不是只靠提示词约束）。
- 结果同样走 `validate_submission` / `validate_execute_payload`；解析失败带语法诊断做 `format_retries` 次修复；仍失败则 `failed`（上层会把它记入 `summary_pending`，受 `recovery_attempts` 限制）。
- `payload` 一旦通过校验，**先落盘再写 Server**，之后只重放这个 payload。

### 提交路径

1. `submit_fact` 工具成功：`AgentLoop` 在工具结果里看到 `stop=True`，把 `submission` 写进 worker 的 `result` 事件；`AgentProcess` → `WorkerSession` → `ProcessResult.submission` 一路带回；dispatcher 用 `validate_submission` 走与 JSON 相同的校验。
2. 最终文本 JSON：`extract_json_object` 严格解析 → `validate_execute_payload`。

`submit_fact` schema（工具端与 dispatcher 端双重校验）：

```json
{"description": "非空字符串", "findings": [{"title": "非空", "description": "非空",
 "severity": "critical|high|medium|low|info", "kind": "非空", "data": {}}]}
```

## 6. 严格 JSON 解析

`beebit.dispatcher.output_parser.extract_json_object`：

- 接受：整个文本是一个对象；或被**恰好一个** JSON 围栏包住的对象；或前后有普通文字（从第一个 `{` 起 `raw_decode`，剩余部分只允许不含 `{}[]\`` 的普通文字）。
- 拒绝：空输出、没有对象、多个围栏、围栏外还有别的 `{`/`[`、重复键、`NaN` / `Infinity`、解码后不是对象、JSON 后还有第二个对象或围栏残渣。
- 不做“缺括号自动补齐”或“从损坏外层里捞内层对象”的抢救；失败交给上层用 `serialization_diagnostic`（只报语法/括号/引号状态，不回显证据）做有限次修复。

## 7. 提示词

`beebit/src/beebit/dispatcher/prompts/`：

- `default/decide.md`：FGS 概念、`graph` 读法、写图工具（`add_step` / `update_step` / `abandon_step` / `add_subgoal` / `delete_subgoal` / `complete_goal`）与决策规则；模型用工具改图，最后回复一句纯文本收尾（不再输出 JSON 计划）。
- `default/execute.md`：当前 Step、可用工具、`submit_fact`、结果必须收敛为 Fact、Finding 何时使用。
- `default/execute_conclude.md`：只读收尾，只总结已确认结果，不编造、不把中断当领域事实。
- `mock/*.md`：把参数序列化成 JSON 交给 mock worker 脚本（`phase`、`fact_ids`、`goal_ids`、`open_steps`、`max_steps`、`step_id`）。

`runtime.prompt_group="mock"` 时必须包含这些占位符（由 `validate_prompt_resources` 校验）。

## 8. 运行环境

- 每个任务一个 `beebit.agent.worker` 子进程（`python -u -P -m beebit.agent.worker`），JSON Lines 协议；不占 dispatcher 的 GIL；超时 / 取消时杀进程组（Windows 用 `taskkill /T`）。
- Worker 的 cwd 是 `<workspace_root>/<project_id>`（提前把 workspace 放进 `sys.path` 的入口去掉，避免项目里的 `json.py` 之类覆盖标准库）。
- 每个项目独立目录；`runtime.completed_action=remove` 时完成后清理。
- 模型、Base URL、API Key 来自 Server 设置，dispatcher 每轮刷新；启动时可做一次连接检查（`--startup-healthcheck-only` 只做这个）。

## 9. 主要配置项

见 [dispatch.example.yaml](../../dispatch.example.yaml) 与 [usage.md](../usage.md)。关键项：`runtime.*`（并发、周期、workspace）、`tasks.decide.*`、`tasks.execute.*`（timeout、conclude_timeout、recovery_attempts、format_retries）、`workers`（native 或 mock）。

服务端设置 `step_timeout` / `decide_timeout` 是租约过期秒数，不是任务超时。
