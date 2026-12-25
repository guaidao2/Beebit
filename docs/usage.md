# Beebit 使用指南

Beebit 是一个自包含的 FGS（Fact–Goal–Step）探索引擎：Server 维护唯一的 FGS 图，Dispatcher 串行 Decide、并行 Execute，内置 agent 负责模型调用与工具执行。架构见 [README](../README.md) 与 [调度设计](specs/dispatcher-design.md)。

## 1. 环境要求

- Linux / Kali 推荐（Windows 也可运行测试与本地开发）
- Python ≥ 3.12
- [uv](https://docs.astral.sh/uv/)
- 一个可用的 OpenAI 兼容或 Anthropic `/v1/messages` 模型接口

```bash
bash scripts/check-env.sh   # 只检测，不修改
bash scripts/setup.sh       # uv sync + 从 dispatch.example.yaml 生成 dispatch.yaml
bash scripts/start.sh       # 启动 server + dispatcher
```

`scripts/start.sh` 默认监听 `0.0.0.0:8000`，无内置鉴权，仅限授权内网使用。默认端口可用 `BEEBIT_PORT` 覆盖，例如 `BEEBIT_PORT=8010 bash scripts/start.sh`；`start.sh` 会同步 `dispatch.yaml` 里的 server 端口。

```bash
bash scripts/start.sh status
bash scripts/start.sh logs server
bash scripts/start.sh logs dispatch
bash scripts/start.sh stop
bash scripts/start.sh restart
```

手动：

```bash
uv run --project beebit beebit serve --host 0.0.0.0 --port 8000 --db-path ./datas/beebit.db
uv run --project beebit beebit dispatch --config dispatch.yaml
```

## 2. 配置模型

打开 Web UI（`http://127.0.0.1:8000`），左下角 **模型未配置 → 服务器设置**：

- 协议：OpenAI 兼容 / Anthropic `/v1/messages`
- Base URL（例如 `https://api.deepseek.com/v1`）、模型名、API Key
- 上下文长度、最大输出、温度、请求超时

点 **测试连接** 再 **保存设置**。模型配置存在服务端数据库，不写进 `dispatch.yaml`，也不会出现在导出的项目文件里；`GET /settings` 只返回掩码提示，完整配置仅 loopback 可读（`GET /settings/agent`）。

`GET /settings/agent` 与 `/settings/test` 的某些操作要求请求来自本机；通过局域网地址访问 UI 时，读取完整设置会失败，但公开设置仍可读。

## 3. 使用流程

1. **新建项目**：标题、Origin（唯一初始 Fact）、Goal（唯一顶层完成条件）、可选初始 Hint。
2. Dispatcher 发现项目后，项目级 **Decide 租约** 被认领，内置 agent 以干净上下文阅读 FGS 图并直接改图。它的工具是只读的 `graph` 加上 6 个写工具：
   - `add_step`：创建 Step（`from`、`description`、可选 `goal_id`、`priority`），一次 Decide 最多 `tasks.decide.max_steps` 个；
   - `update_step`：调整未认领 Open Step 的 `priority` / `goal_id`；`abandon_step`：废弃不再相关的未认领 Step；
   - `add_subgoal` / `delete_subgoal`：按阶段推进用——随时为图上新出现的阶段创建 Sub Goal（挂在 active Goal 下），或删除不再适用的 active Sub Goal（它不能有子 Sub Goal；下面的 Step 会改挂到它的父 Goal）；Sub Goal 是动态的，不是开头的一次性规划；
   - `complete_goal`：声明某个 active Goal 已被现有 Facts 满足（给出 `goal_id`、`from`、`description`）；调用成功后本轮 Decide 立即结束，下一次是干净上下文。完成一个 Goal 会把它的 active 子孙 Sub Goal 置为 `canceled`（节点保留、显示“已作废”），并把名下未结束的 Step 置为 `abandoned`（在跑的 worker 心跳会 409 并停止）。
   每次写调用由 Server 校验并立即生效（请求带 `X-Beebit-Decide-Worker` 头；只有仍持有该项目 Decide 租约的 worker 能写，过期或被接管的旧 Decide 会得到 409），之后再调 `graph` 能看到刚写入的 Step / Goal。工具调用都成功后，模型用一句纯文本收尾；不再需要输出 JSON 计划。mock worker 和兼容路径仍支持原来的 JSON 计划（`steps` / `step_updates` / `sub_goals` / `complete`），由 dispatcher 校验后调用 API 落图。
3. 未认领的 Open Step 被按优先级认领并**并行** Execute。Execute 拥有工作区工具和只读 `graph` 工具，结果通过 **`submit_fact`** 提交：
   ```json
   {
     "description": "确认的新 Fact（简洁、可验证、增量）",
     "findings": [{
       "title": "发现标题",
       "description": "证据与影响",
       "severity": "high",
       "kind": "security_vulnerability",
       "data": {"endpoint": "/login"}
     }]
   }
   ```
   `findings` 可省略，只用于有价值的发现（漏洞、利用原语、凭据、flag、重要数据泄露等）；同一个 Fact 可以带多条独立的 Finding；常规观察、中间进展、阴性结果只写 Fact，不附 Finding。每条 `severity ∈ {critical, high, medium, low, info}`，`kind` 自由（默认 `finding`），`data` 必须是 JSON 对象。也可用最终 JSON 对象提交：`{"accepted": true, "data": {"description": "...", "findings": [{...}]}}`。旧的单条 `finding` 字段仍兼容。
4. 一旦图有变化（新 Fact / Hint / Goal / Finding、Step 状态或优先级变化、Open Step 归零），Decide 再次被触发；已有一个 Decide 在跑时不会重入。
5. 当某次 Decide 判定所有顶层 Goal 都已完成，项目状态变为 `completed`；它的 active 子孙 Sub Goal 一并 `canceled`、其未结束 Step 置 abandoned，正在认领中的 Step 被释放、Decide 租约清空。之后可在 UI 上 **重新开启**：新增一个 Fact 作为人工反馈，所有已完成的顶层 Goal 回到 active。

页面沿用 Cairn-Local 原版界面：Cytoscape 图展示 Fact / Goal / Step（顶层 Goal 玫红、不随完成变色；Sub Goal 琥珀 / 完成天蓝；Step 是圆形占位节点，已收敛的 Step 直接连到产物 Fact）。Finding 默认不投影到图谱：点工具栏 **Finding** 按钮打开列表窗口（默认折叠，点开看描述、来源 Fact、data），窗口内勾选「投影到图谱」才把 Finding 菱形节点与 fact→finding 连线画到图上。点击节点在右侧 **详情** 查看完整描述、来源 / 产物、Finding 的结构化数据；**Hints** 与 **日志** 是另外两个侧栏页签；顶部 **回放** 按时间线重放，**快照** 打开 YAML 导出（`/projects/{id}/export?format=yaml`）。

## 4. 调度与恢复

- `runtime.interval` 秒轮询一次；每次派发前刷新 agent 模型设置。
- **Decide 触发**：新项目（`initial`）；或相比上次 Decide 记录的图签名有变化（facts / hints / goals / steps / findings、open steps 归零）。图签名忽略 worker 认领与心跳，避免无意义重触发。
- **Decide 屏障**：项目上有 Decide 租约时，不派发新的 Execute 认领。
- **并发**：`max_workers` 全局、`max_project_workers` 单项目（Decide + Execute 共用），`worker.max_running` 单 worker。
- **租约**：Dispatcher 在线程里周期心跳；租约过期由 Server 清理。服务端 `step_timeout` / `decide_timeout`（秒）必须大于 `runtime.interval`。
- **Step 恢复**：dispatcher 在 `config` 同级目录的 `.runtime/step-recovery/<server-hash>/` 写恢复日志：
  - 首次执行前写 `running`；
  - 超时 / 输出无效 → `summary_pending`（同一 session 做只读收尾，仅 `graph` + `submit_fact`，带中断原因）；
  - 已通过校验的提交先写 `commit_pending` 再调 Server；调用失败（非 409）会按退避重试**同一 payload**，不重新执行原动作；
  - 成功 → `done`；被模型拒绝、尝试次数达到 `recovery_attempts`、恢复日志损坏、worker/模型身份变化 → `needs_attention`，调度器不会自动重试，等待人工检查。
  - 恢复不会跨项目实例复用：`[project.created_at, step.created_at]` 对不上时旧记录会被归档改名。
- **退避**：`unhealthy` 冷却 5s；`rejected` 冷却 5s；`failed` 指数退避（5s 起，最多 300s）。
- **严格解析**：只接受一个完整 JSON 对象（允许围栏 / 前后普通文字），重复键、`NaN`、尾部第二个对象都拒绝；收尾阶段解析失败时带语法诊断（不含证据内容）做 `format_retries` 次修复。

### 处理 `needs_attention`

Dispatcher 日志会出现 `step recovery state ... status=needs_attention` 或 `step requires manual attention`。处理办法：

1. 打开项目，查看该 Step 的状态与关联 Fact，判断它是否已经被别的方式解决；
2. 如果不再需要：可以在 UI 之外调用 `PATCH /projects/{id}/steps/{step_id}` 把它标记 `abandoned`（只有未认领的 Open Step 可以改）；
3. 或者停止项目、人工确认无副作用后，删除 `.runtime/step-recovery/<hash>/` 里对应的 `<sha256>.json` 再继续。删除恢复日志意味着允许重新执行该 Step 的原始动作，请确认副作用可控。

## 5. 配置参考（dispatch.yaml）

见 [dispatch.example.yaml](../dispatch.example.yaml) 的逐项注释。要点：

- `server`：必须让 dispatcher 通过 loopback 访问（例如 `http://127.0.0.1:8000`），否则读取模型配置会 403。
- `tasks.decide.max_steps`：一次 Decide 最多声明的 Step 数。
- `tasks.execute.timeout`：单 Step 探索超时；`conclude_timeout`：只读收尾超时。
- `runtime.completed_action=remove` 会在项目完成后删除项目工作区。
- `workers` 省略时默认一个 native worker（`task_types=[decide, execute]`）。

## 6. 工作区与日志

```
workspaces/proj_001/
  .beebit/graph.json          # 当前 FGS 快照（graph 工具读取）
  .beebit/sessions/           # decide-*.json（每次新建）；execute-<step>.json（收尾复用）
  .beebit/outputs/            # bash 完整输出
  ...                         # agent cwd
```

- Decide 的 session 每次都是新的（干净上下文），旧文件保留供审计。
- Execute 的 session 以 `execute-<step_id>` 命名，收尾恢复会追加到同一文件。
- 完整命令输出在 `.beebit/outputs/`。

## 7. 测试与开发

```bash
cd beebit
uv run --project . --group dev pytest
```

无真实模型、只验证调度 / 协议 / UI：

```bash
uv run --project beebit beebit serve --db-path ./datas/mock.db
uv run --project beebit beebit dispatch --config dispatch_mock.yaml
```

`dispatch_mock.yaml` 的 mock worker 按规则模拟 Decide / Execute；内置 prompt 组 `mock` 会把参数以 JSON 传给它。

## 8. API 速览

| 方法 | 路径 | 作用 |
|------|------|------|
| GET | `/projects` | 项目摘要（含计数、decide 租约） |
| POST | `/projects` | 新建（`title`、`origin`、`goal`、可选 `hints`） |
| GET | `/projects/{id}` | 完整 FGS：facts / goals / steps / findings / hints |
| DELETE | `/projects/{id}` | 删除项目 |
| PUT | `/projects/{id}/title`、`/status` | 改标题；`active` ↔ `stopped` |
| POST | `/projects/{id}/reopen` | 仅 completed：新增 Fact 并重开顶层 Goal |
| POST | `/projects/{id}/decide/claim`、`/heartbeat`、`/release` | Decide 租约 |
| POST/PATCH | `/projects/{id}/steps`、`/steps/{sid}` | 创建 Step；调优先级 / 改 goal / 废弃（未认领且未结束） |
| POST | `/projects/{id}/steps/{sid}/heartbeat`、`/release`、`/conclude` | Step 认领 / 释放 / 收敛（`description` + 可选 `findings` 数组） |
| POST/PATCH/DELETE | `/projects/{id}/goals`、`/goals/{gid}` | 创建子目标、修改、删除 active 子目标（顶层 Goal 不可删；被删子目标下面的 Step 改挂到它的父 Goal） |
| POST | `/projects/{id}/goals/{gid}/complete` | 用 Facts 完成一个 Goal；全部顶层 Goal 完成即项目完成 |
| POST | `/projects/{id}/hints` | 追加 Hint（paused/completed 也可写） |
| GET | `/projects/{id}/export?format=yaml\|timeline` | 导出图 / 时间线 |
| GET/PUT | `/settings`；GET `/settings/agent`；POST `/settings/test` | 设置与连接测试 |

完整字段与约束见 [server-protocol.md](specs/server-protocol.md)。

## 9. 故障排查

- **模型一直未配置 / 被清空**：打开 UI 左下角设置，或 `PUT /settings`。
- **Decide 一直不触发**：检查项目状态是否 `active`、模型是否已配置、`agent model is not configured` 日志；查看 Decide 租约是否被失联 worker 占着（租约超时后自动清理）。
- **Step 长时间 `待执行`**：看 dispatcher 日志的 worker 选择阻塞原因（busy / unhealthy / rejected / failed / unsupported task type）或该 Step 是否 `needs_attention`。
- **403 `/settings/agent`**：dispatcher 的 `server` 地址不是 loopback。
- **端口错位**：用 `BEEBIT_PORT=... bash scripts/start.sh`，它会同步 `dispatch.yaml` 的 server 端口。
