# Beebit Server 协议（FGS）

Server 是 Beebit 唯一的状态真相源。它把一次目标导向的搜索外化成一张只追加的 **FGS 图**：

- **Fact**（`origin`、`f001`…）：已确认的客观事实（世界状态），只增不改。
- **Goal**（`g001`…）：完成条件。创建项目时生成一个顶层 Goal（`parent_goal_id = null`）；Sub Goal 可动态创建 / 删除。
- **Step**（`s001`…）：因果过程，`from` 引用已有 Facts，完成后指向它产生的新 Fact（`to`）。
- **Finding**（`v001`…）：Execute 在提交 Fact 时一并提交的有价值发现（漏洞、凭据、flag 等）；可选，不是每个 Fact 都有（常规观察和阴性结果只写 Fact），一个 Fact 可以挂多条 Finding，必须通过 `fact_id` 挂到那个 Fact 上。
- **Hint**（`h001`…）：操作员注入的补充信息。

图之外只有两类**租约**（`Project.decide` 与 `Step.worker` / `last_heartbeat_at`），它们不是事实，不参与因果推理。

## 1. 数据模型

```text
Project  id title status(active|stopped|completed) created_at decide?
  ├─ Fact     id description
  ├─ Goal     id description parent_goal_id? status(active|completed|canceled) priority created_at
  │           completed_at? completion_description? completed_by? from:[Fact id]
  ├─ Step     id from:[Fact id] to:Fact id? description goal_id? priority creator
  │           worker? last_heartbeat_at? created_at concluded_at? abandoned
  ├─ Finding  id title description severity kind data{...} fact_id created_at
  └─ Hint     id content creator created_at
```

- ID：项目全局递增 `proj_001`；项目内 `f`（fact）/ `g`（goal）/ `s`（step）/ `v`（finding）/ `h`（hint）递增；初始 Fact 固定为 `origin`。
- 顺序：`from` 按插入顺序保存在来源表（`step_sources` / `goal_sources`）。
- `Finding.severity ∈ {critical, high, medium, low, info}`，`kind` 默认 `finding`，`data` 为 JSON 对象（默认 `{}`）。
- `Project.decide = {worker, trigger, started_at, last_heartbeat_at}` 或 `null`。

### 不变量与校验

| 操作 | 约束 |
|------|------|
| 创建 Step | 项目 `active`；`from` 非空且全部 Fact 存在；`goal_id` 若给出必须存在且 `active`；`worker` 只能为 `null` 或等于 `creator` |
| 修改 Step | 只能改未认领、未废弃、未结束的 Open Step；`goal_id` 必须 active；`abandoned` 可置 true |
| 认领 / 心跳 / 释放 / 结论 | 项目 active；Step 必须 Open 且未废弃；`worker` 为 null 或等于请求 worker，否则 409 |
| 完成 Step（conclude） | 同一个事务里插入 Fact、把 Step 指向该 Fact 并写 `concluded_at`、可选插入 0..N 条 Finding（全部 `fact_id` = 新 Fact） |
| 创建 Goal | 项目 active；`parent_goal_id` 若非空必须存在且 active |
| 完成 Goal | 项目 active；Goal 必须 active；`from` 非空且 Facts 存在；记录 `completion_description / completed_by` 与 `goal_sources`；其所有 active 子孙 Sub Goal 置为 `canceled`（保留），这些 Goal 名下未结束的 Step 置 `abandoned` 并清 `worker` |
| 删除 Goal | 只能删 `parent_goal_id != null` 的 active Goal；不能有子 Goal；顶层 Goal 永远不可删；引用它的 Step 改挂到它的父 Goal |
| 项目完成 | 当且仅当所有 `parent_goal_id IS NULL` 的 Goal 都 completed；完成时释放所有未结束 Step 的 worker 认领并清空 Decide 租约 |
| 状态变更 | `completed` 不能直接改状态（用 reopen）；`stopped` 会释放未结束 Step 的认领并清空 Decide 租约；`active` 可继续执行 |
| Reopen | 仅 `completed`：插入一个新 Fact（人工反馈），把所有 completed 的顶层 Goal 恢复为 active 并清空它们的完成字段与 `goal_sources`，清空 Decide 租约，项目回到 active |
| Finding | 仅随 conclude 提交；schema 校验失败整笔请求 422，不写入任何数据 |

所有写操作在单个 SQLite 事务中完成（失败回滚）。

## 2. 租约

- **Step 租约**：`POST .../steps/{sid}/heartbeat` 将 `worker` 设为请求者并刷新 `last_heartbeat_at`；超时（服务端设置 `step_timeout` 秒）后读取路径会把失联认领清为 `null`。
- **Decide 租约**：项目级互斥；`claim` 幂等（同一 worker 重复 claim 返回当前 meta），被别的 worker 占有返回 409；心跳只允许当前持有者；`release` 清空。
- 租约过期由读路径惰性清理（`GET /projects`、`GET /projects/{id}`、claim/heartbeat 等），没有后台定时器。
- `step_timeout` / `decide_timeout` 必须 ≥ 5；dispatcher 会校验它们大于自己的轮询周期。

### Decide 写工具授权头

步 / Goal 的写接口（`POST/PATCH /steps`、`POST/PATCH/DELETE /goals`、`POST .../goals/{gid}/complete`）接受可选请求头
`X-Beebit-Decide-Worker: <worker name>`。带上它时，Server 先清理过期租约，并要求该项目当前 Decide 租约的持有者正是这个 worker，
否则返回 409；不带这个头时行为不变（供人工调用与 dispatcher 应用 JSON 计划）。内置 agent 的 Decide 写工具
（`add_step` / `update_step` / `abandon_step` / `add_subgoal` / `delete_subgoal` / `complete_goal`）总是带这个头，
因此一个已经失去租约的旧 Decide 无法再改图。

## 3. 接口

所有 JSON 请求体；错误使用 FastAPI 的 `{"detail": "..."}`（400 / 403 / 404 / 409 / 422）。

### 项目

| 方法 | 路径 | 请求 | 响应 |
|------|------|------|------|
| GET | `/projects` | — | `ProjectSummary[]`：meta + `fact_count goal_count active_goal_count step_count open_step_count working_step_count unclaimed_step_count finding_count hint_count` |
| POST | `/projects` | `{title, origin, goal, hints?: [{content, creator}]}` | 201 `ProjectDetail`（facts=[origin]，goals=[g001]） |
| GET | `/projects/{pid}` | — | `ProjectDetail {project, facts, goals, steps, findings, hints}` |
| DELETE | `/projects/{pid}` | — | 204（级联删除图数据） |
| PUT | `/projects/{pid}/title` | `{title}` | `ProjectMeta` |
| PUT | `/projects/{pid}/status` | `{status: "active"\|"stopped"}` | `ProjectMeta`；completed 返回 409 |
| POST | `/projects/{pid}/reopen` | `{description, creator}` | `{project, fact}` |

### Decide 租约

| 方法 | 路径 | 请求 | 响应 |
|------|------|------|------|
| POST | `/projects/{pid}/decide/claim` | `{worker, trigger}` | `ProjectMeta`；被其他 worker 持有 409 |
| POST | `/projects/{pid}/decide/heartbeat` | `{worker}` | `ProjectMeta`；未持有 / 非持有者 409 |
| POST | `/projects/{pid}/decide/release` | `{worker}` | `ProjectMeta`；非持有者 409 |

### Steps

| 方法 | 路径 | 请求 | 响应 |
|------|------|------|------|
| POST | `/projects/{pid}/steps` | `{from:[factId], description, creator, worker?, goal_id?, priority?}` | 201 `Step` |
| PATCH | `/projects/{pid}/steps/{sid}` | `{priority?, goal_id?, abandoned?}` | `Step`；已认领 / 已结束 / 已废弃 409 |
| POST | `/projects/{pid}/steps/{sid}/heartbeat` | `{worker}` | `Step`（认领 / 续约） |
| POST | `/projects/{pid}/steps/{sid}/release` | `{worker}` | `Step`（worker 置 null） |
| POST | `/projects/{pid}/steps/{sid}/conclude` | `{worker, description, findings?: [FindingInput], finding?: FindingInput(旧单条，兼容)}` | `{fact, step, findings, finding?(单条时回填，兼容)}` |

```json
// findings 数组里的一条（0..N 条，全部挂到新 Fact 上）
{"title": "SQL injection in /search", "description": "证据与影响", "severity": "high",
 "kind": "security_vulnerability", "data": {"endpoint": "/search"}}
```

`description`、`worker`、每条 finding 的 `title` / `description` / `kind` 均为去空白后的非空字符串。`finding` 与 `findings` 同时给出会被 422 拒绝。

### Goals

| 方法 | 路径 | 请求 | 响应 |
|------|------|------|------|
| POST | `/projects/{pid}/goals` | `{description, creator, parent_goal_id?, priority?}` | 201 `Goal` |
| PATCH | `/projects/{pid}/goals/{gid}` | `{priority?, description?}` | `Goal`；非 active 409 |
| DELETE | `/projects/{pid}/goals/{gid}` | — | 204；顶层 / 已完成 / 有子 Goal → 409；引用它的 Step 改挂到它的父 Goal |
| POST | `/projects/{pid}/goals/{gid}/complete` | `{from:[factId], description, worker}` | `Goal`（含 `from`、完成字段）；active 子孙 Sub Goal → canceled，其未结束 Step → abandoned；必要时把项目置为 completed |

### Hints / 设置 / 导出

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/projects/{pid}/hints` | `{content, creator}` → 201 `Hint`；项目 active / stopped / completed 都可写 |
| GET | `/settings` | `{step_timeout, decide_timeout, agent(api_key=""), api_key_configured, api_key_hint}` |
| GET | `/settings/agent` | 完整 Agent 设置（含 API Key）；仅 loopback / testclient |
| PUT | `/settings` | `{step_timeout, decide_timeout, agent, clear_api_key?}`；Base URL 改变时必须给新 Key 或 `clear_api_key` |
| POST | `/settings/test` | `{agent?, timeout?}` → `{ok, latency, model, detail}` |
| GET | `/projects/{pid}/export?format=yaml` | 完整 FGS 的 YAML（project / hints / facts / goals / steps / findings） |
| GET | `/projects/{pid}/export?format=timeline` | 人类可读时间线（创建、Hint、Goal 声明 / 完成、Step 声明 / 废弃 / 收敛、Finding） |

## 4. UI 使用的可视化关系

- `Fact --from--> Step --to--> Fact`（一个 Step 可引用多个来源 Fact）
- `Step --goal_id--> Goal`；`Goal --parent_goal_id--> Goal`
- `Fact --fact_id--> Finding`

## 5. 与 Cairn 第一代协议的区别

- Intent 被 **Step** 取代（强调客观因果过程，不是主观意图）；不再有 `goal` 这个 Fact：Goal 是独立实体并带 `status / parent_goal_id / completion_* / goal_sources`。
- 不再有 `bootstrap` / `complete` 的 Intent 完成路径：项目只在所有顶层 Goal completed 时完成。
- 新增 `Findings`（结构化发现，唯一来源是 Execute 的 conclude）。
- 旧 `/intents`、`/reason/*`、`/complete` 端点已移除；数据库 schema 是全新的（没有旧表迁移）。
