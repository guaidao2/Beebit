<div align="center">

# Beebit

### 自包含的 Cairn_Y：FGS 图 · Decide / Execute · Finding

</div>

Beebit 是基于 [guaidao2/Cairn-Local](https://github.com/guaidao2/Cairn-Local) 演进的新项目：保留内置、自包含的 agent（不依赖 Claude Code / Codex / Pi 等外部 CLI，也不需要 Docker），把整体架构换成原作者 l3yx 在[《AI 自动化渗透架构 Cairn 满分登顶 TsecBench Cybench —— 众人向左，我偏向右》](https://l3yx.github.io/2026/08/30/AI-%E8%87%AA%E5%8A%A8%E5%8C%96%E6%B8%97%E9%80%8F%E6%9E%B6%E6%9E%84-Cairn-%E6%BB%A1%E5%88%86%E7%99%BB%E9%A1%B6-TsecBench-Cybench-%E2%80%94%E2%80%94-%E4%BC%97%E4%BA%BA%E5%90%91%E5%B7%A6%EF%BC%8C%E6%88%91%E5%81%8F%E5%90%91%E5%8F%B3/)里提出的**第二代架构 Cairn_Y**；调度层参考了同样基于该思想的 [Rabbit0007/Rabbit](https://github.com/Rabbit0007/Rabbit)。

一句话：**用一张只追加的 FGS 图作为唯一外部记忆，让 Decide 串行规划、Execute 并行执行，把搜索结果收敛成 Fact 与 Finding。**

## 核心模型：FGS 图

| 概念 | 含义 |
|------|------|
| **Fact** | 已经确认的客观事实，即当前世界状态。只增不改（`origin` 是项目的初始 Fact）。 |
| **Goal** | 项目的完成条件。有一个顶层 Goal，也可以动态创建 / 删除 Sub Goal。全部顶层 Goal 完成时项目完成。 |
| **Step** | 下一步要做什么：如何从已有 Facts 产生新的 Fact，是推动世界状态演化的因果过程。可调优先级、可废弃、可被 Step 认领执行。 |
| **Finding** | 有价值的结构化发现（漏洞、利用原语、凭据、flag、重要数据泄露……）。可选，不是每个 Fact 都有——常规观察、中间进展、阴性结果只写 Fact；一个 Fact 可以带多条独立的 Finding，只能由 Execute 在提交 Fact 时一并提交，并且必须挂在那个 Fact 上。 |
| **Hint** | 操作员随时注入的判断、方向或纠正。 |

## 两类活动：Decide 与 Execute

两者是**同一个 agent loop 注入不同提示词与工具**，不是固定角色的 SubAgent，也没有跨会话记忆；FGS 图是它们唯一共享的外化记忆。

- **Decide**：只在任务开始或图上有信息变化时触发，**同一项目串行**，每次触发都**从干净上下文**重新开始。工具是只读的 `graph`（overview / frontier / get / search / neighbors）加上直接改图的写工具：`add_step`、`update_step`、`abandon_step`、`add_subgoal`、`delete_subgoal`、`complete_goal`。每次写调用由 Server 校验并立即生效（带 `X-Beebit-Decide-Worker` 头，只接受仍持有该项目 Decide 租约的 worker），之后的 `graph` 查询就能看到变化。它不能执行命令、读文件或探测目标。mock worker 与兼容路径仍可用受校验的 JSON 计划（`steps` / `step_updates` / `sub_goals` / `complete`）由 dispatcher 落图。
- **Execute**：认领一个 Step 后**并行**执行。除了 `graph` 之外拥有 `read` / `bash` / `edit` / `write` / `grep` / `find` / `ls`，以及最重要的 **`submit_fact`** 工具：提交这个 Step 的新 Fact（`description`）和可选的 `findings` 列表（一个 Fact 可以带多条有价值的发现）。调用成功即结束本 Step，不再调用其他工具。也兼容以最终 JSON 提交（`submit_fact` 不可用时）。
- 一个 Step 无论成功、失败还是确认了阻塞，最终都必须收敛为一个 Fact；Decide 再依据新的图决定下一步或判定 Goal 完成。

## 调度（参考 Rabbit）

- **Server 是唯一状态真相源**：Project / Fact / Goal / Step / Finding / Hint 和来源边都持久化在 SQLite，Dispatcher 只保留临时调度状态。
- **项目级 Decide 租约是图变更屏障**：租约存在时不派发新的 Execute 认领；Decide 串行，每次新建 session。
- **图变化触发 Decide**：新增 Fact / Hint / Goal / Finding，Step 优先级 / 废弃状态变化，或 Open Step 归零都会触发；完成一个 Goal 后会立刻用干净上下文再 Decide 一次。
- **Execute 并行**：未认领的 Open Step 按 `priority` 降序、`created_at` 升序认领，受 `max_workers` / `max_project_workers` 限制。
- **Step 收敛结果**：`steps/{id}/conclude` 在同一个事务里写入 Fact、关闭 Step、可选写入 Finding（带 `fact_id`）。
- **Step 恢复状态机**：任务开始前先在 dispatcher 本地写恢复日志；超时 / 输出无效后只允许同一 session 做**只读收尾**（仅 `graph` + `submit_fact`），或重放**已经校验过的提交 payload**，绝不自动重跑原动作。状态：`running` → `summary_pending` / `commit_pending` → `done`，超过重试次数或配置变化进入 `needs_attention`。
- **严格输出解析**：外层 JSON 必须完整、无重复键、无非有限数字；解析或 schema 不合法时带着语法诊断做有限次修复重试，绝不从损坏的外层里“捞”内层对象。
- **退避与故障切换**：不健康、被拒绝、失败的 worker 会短暂冷却 / 指数退避，多个 Worker 时自动切换。

## 快速开始（Linux / Kali）

要求：Python ≥ 3.12、[uv](https://docs.astral.sh/uv/)、一个可用的 OpenAI 兼容或 Anthropic 模型接口。

```bash
git clone https://github.com/guaidao2/Beebit.git
cd Beebit

bash scripts/check-env.sh      # 环境检测（只检查）
bash scripts/setup.sh          # 安装依赖 + 生成 dispatch.yaml
bash scripts/start.sh          # 启动 server + dispatcher
```

打开 `http://<机器 IP>:8000`（本机 `http://127.0.0.1:8000`）。首次使用：

1. 左下角 **模型未配置 → 服务器设置**，填写协议、Base URL、模型名、API Key，点 **测试连接**，再点 **保存设置**。
2. **新建项目**：填写标题、Origin（已知起点）、Goal（完成条件），可选初始 Hint。
3. 项目页沿用 Cairn-Local 原版界面：图形化 FGS 图谱（Fact 靛紫、顶层 Goal 玫红、Sub Goal 琥珀 / 完成天蓝、Step 占位节点；Finding 默认不投影，点工具栏 **Finding** 打开列表窗口，勾选「投影到图谱」后显示为菱形），右侧 **详情 / Hints / 日志** 面板，顶部有 **回放**、**快照**（YAML）与导出。

其他命令：

```bash
bash scripts/start.sh status
bash scripts/start.sh logs dispatch
bash scripts/start.sh stop
bash scripts/start.sh restart
```

> **局域网暴露说明**：`scripts/start.sh` 默认监听 `0.0.0.0`。Beebit 没有内置登录/鉴权，任何能访问该端口的人都能创建项目并让 agent 在宿主机执行命令。仅限授权内网、比赛虚拟机或你完全控制的网络；不要把端口暴露到公网。

### 不接真实模型，只验证调度与 UI

```bash
uv run --project beebit beebit serve --db-path ./datas/beebit.db
uv run --project beebit beebit dispatch --config dispatch_mock.yaml
```

`dispatch_mock.yaml` 用确定性的 mock worker 模拟模型输出：Fact 少于 5 个时 Decide 创建 Step，达到后完成 Goal；Execute 总是提交 Fact。

### 手动启动

```bash
uv run --project beebit beebit serve --host 0.0.0.0 --port 8000
uv run --project beebit beebit dispatch --config dispatch.yaml
uv run --project beebit beebit dispatch --config dispatch.yaml --startup-healthcheck-only
```

## 配置

`dispatch.yaml` 由 `scripts/setup.sh` 从 `dispatch.example.yaml` 生成。模型与 API Key 只存在服务端数据库里（可在 Web UI 改），**不写进 `dispatch.yaml`**。

| 配置 | 说明 |
|------|------|
| `server` | Beebit Server 地址（dispatcher 必须通过 loopback 访问 `/settings/agent`） |
| `runtime.interval` | 调度轮询与心跳周期（秒） |
| `runtime.max_workers` | 全局并发任务上限（Decide 与 Execute 共用） |
| `runtime.max_running_projects` | 同时调度的项目数 |
| `runtime.max_project_workers` | 单项目并发上限（Execute 并行 + 至多一个 Decide） |
| `runtime.workspace_root` | 每个项目的工作目录根 |
| `runtime.completed_action` | 项目完成后 `keep` 或 `remove` 工作目录 |
| `runtime.prompt_group` | 提示词组：`default`（内置 agent）/ `mock`（mock worker） |
| `tasks.decide.timeout` / `max_steps` | Decide 超时；一次 Decide 最多声明的 Step 数 |
| `tasks.execute.timeout` / `conclude_timeout` | 单个 Step 的探索超时；只读收尾超时 |
| `tasks.execute.recovery_attempts` / `format_retries` | Step 恢复最多尝试次数；收尾 JSON 修复次数 |
| `workers` | 可省略；默认一个 `native` worker，任务类型 `[decide, execute]`，模型来自 UI |

服务端设置里的 `step_timeout` / `decide_timeout` 是**租约过期秒数**（用于清理失联 worker 的认领），与上面 `tasks.*.timeout`（任务执行超时）不是一回事。

## 工作区

```
workspaces/
└── proj_001/
    ├── .beebit/
    │   ├── sessions/    # Execute 的会话（收尾恢复时复用）；Decide 每次新建并保留供审计
    │   ├── outputs/     # bash 完整输出
    │   └── graph.json   # 当前 FGS 快照（graph 工具读取）
    └── ...              # agent 的 cwd，扫描结果、脚本、证据放这里
```

Step 恢复日志在 dispatcher 配置旁边的 `.runtime/step-recovery/<server-hash>/`，只保存临时恢复状态，不属于 FGS 图。若某个 Step 进入 `needs_attention`（例如模型拒绝、连续恢复失败、模型配置变化），dispatcher 不会自动重跑；检查该 Step 与恢复记录后，可清理对应记录或废弃该 Step 让人工处理。

## 测试

```bash
uv run --project beebit --group dev pytest
```

覆盖：FGS 服务端 API 与租约、Decide 写工具（租约头校验、`add_step` / `abandon_step` / `complete_goal` 等）、Goal 完成 / 重开、Finding 约束、严格 JSON 契约、FGS graph 工具、`submit_fact`、调度触发 / 优先级 / Decide 屏障、Step recovery（commit 重放、退避、needs_attention、实例隔离）、mock 端到端（串行 Decide + 并行 Execute + Finding + 完成）。

## 架构

```
        ┌───────────────────────────────────────────┐
        │              Beebit Server                │
        │  Facts · Goals · Steps · Findings · Hints │
        │  Decide lease · Step leases · Settings    │
        └────────────────────┬──────────────────────┘
                             │ HTTP API（唯一状态源）
        ┌────────────────────┴──────────────────────┐
        │               Dispatcher                  │
        │ 串行 Decide（图变化触发 · 干净上下文）       │
        │ 并行 Execute（优先级 · 租约 · 心跳 · 恢复）  │
        └────────────────────┬──────────────────────┘
                             │ 每个任务一个子进程（同一 agent loop）
        ┌────────────────────┴──────────────────────┐
        │          beebit.agent.worker              │
        │  Decide: graph + add_step/abandon_step/…    │
        │  Execute: bash/read/write/edit/… + submit_fact │
        └───────────────────────────────────────────┘
```

完整使用说明见 [docs/usage.md](docs/usage.md)，
Server 协议见 [docs/specs/server-protocol.md](docs/specs/server-protocol.md)，
调度设计见 [docs/specs/dispatcher-design.md](docs/specs/dispatcher-design.md)。

## 安全说明

内置 agent 的工具直接在宿主机上以当前用户身份执行，没有容器沙箱。请只在你有明确授权的环境中使用，并自行承担使用责任。不要对未授权的系统、网络或数据运行 Beebit。

## 致谢

- **Cairn / Cairn_Y** 由 **oritera / leixiao（l3yx）** 创建并维护：Fact–Intent 图、黑板架构、FGS（Fact–Goal–Step）、Decide / Execute、Finding 等核心思想都来自原作者。本仓库不是官方 Cairn_Y 实现，而是按公开文章在 Cairn-Local 的自包含 agent 上做的重写。
- **Rabbit**（[Rabbit0007/Rabbit](https://github.com/Rabbit0007/Rabbit)）提供了 Decide 租约屏障、Step recovery、严格 JSON 修复、Finding 归属等调度层参考。
- [guaidao2/Cairn-Local](https://github.com/guaidao2/Cairn-Local) 提供了内置 agent、工具集、Server / Dispatcher 骨架。

## License

Copyright (C) 2026 **guaidao2**；原始 Cairn 项目版权归 oritera / leixiao 所有。

本项目使用 **GNU AGPLv3**（许可证全文见 [LICENSE](LICENSE)，未修改原协议文本）。商业使用或希望在不承担 AGPL 开源义务的闭源环境中使用，请联系项目作者获取商业许可。

通过提交 Pull Request，即表示你同意你的贡献可以同时按 AGPL-3.0 和项目的商业许可使用。
