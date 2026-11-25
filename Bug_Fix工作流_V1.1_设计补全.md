# Bug Fix 工作流 V1.1：设计补全

> 基线：`Bug_Fix工作流_V1_需求与设计说明.md`（下称 V1），本文件不修改 V1 原文。
> 用途：把 V1 §12 的 12 项未定事项收敛为可实施的决策，并补充 V1 未覆盖的「分析 ↔ 复现循环」。
> 状态：**待用户确认**。标 `【决策】` 的是本轮建议，标 `【待定】` 的仍需你拍板。

---

## 0. 相对 V1 的偏离清单

| # | 偏离 | 原因 | 影响章节 |
|---|---|---|---|
| D1 | 节点 3（分析）与节点 4（复现）由**线性**改为**循环**，并加轮次上限 | 用户新增需求：分析 → 上机复现取结果 → 再分析，可迭代；必须防死循环 | §2 |
| D2 | 引入 `node_run.iteration`（轮次）与 `node_run.attempt`（重试）两个独立维度 | 循环与重试是两件事，混用会让状态表和日志无法区分「第 3 轮分析」和「第 2 次重试」 | §3.2 |
| D3 | 工作流定义新增 `loops` 配置块 | 循环上限与耗尽策略必须可配置，不能写死在代码里（V1 §6 要求） | §6 |
| D4 | 新增 `bugfix_claim_agent_task` / `bugfix_submit_agent_result` 两个 MCP 工具 | V1 §10 要求 Agent 节点「提交任务给 Harness 并等待结果」，但没定义方向；拉取模型是唯一能同时满足 §13-6（Harness 断开不影响引擎）的方案 | §5、§7 |

除此之外，V1 §1–§14 的全部约束原样保留，不扩大范围。

---

## 1. V1 §12 未定事项的决策

V1 §12 列了 12 项。逐条给结论，每条附理由。

### 1.1 技术栈【决策】

**Python 3.11 + FastAPI + SQLite（WAL）+ 文件系统 Artifact。**

理由（按重要性）：

1. **能力模块要操作的东西都是 Python 生态的**：Git 用 `GitPython` 或直接 `subprocess` 调 `git`、TCL 测试用 `subprocess`、SSH 用 `paramiko`/系统 `ssh`、交换机 CLI 交互是文本流。用 Node 或 Go 都要绕。
2. **MCP 官方 SDK 对 Python 支持完整**（`modelcontextprotocol/python-sdk`，24.9k⭐，MIT，2026-11-17 仍在提交；来源：GitHub API `repos/modelcontextprotocol/python-sdk`，实测于 2026-11-24）。FastAPI 挂 MCP 的 SSE/streamable-HTTP 传输有现成示例。
3. **SQLite 足够**。单机、单用户、串行执行、最多几十个并发运行的量级。WAL 模式下读写不互斥。V1 §9 明确「不应仅为模块通信引入数据库或消息队列」。
4. **FastAPI 同时解决 Web UI 的静态托管和查询 API**，不用引第二个 Web 框架。

不选 Node/TS 的理由：能力侧（SSH、串口、TCL、抓包解析）的成熟库密度不如 Python。不选 Go 的理由：开发速度，且本项目没有性能诉求。

### 1.2 引擎：自研 vs 现成【决策：自研】

**不引入 Temporal / Prefect / Airflow / LangGraph / Hatchet。**

调研数据（来源：GitHub REST API `repos/{owner}/{repo}`，实测 2026-11-24）：

| 候选 | ⭐ | 最近提交 | License | 语言 |
|---|---|---|---|---|
| apache/airflow | 47,640 | 2026-11-24 | Apache-2.0 | Python |
| langchain-ai/langgraph | 45,340 | 2026-11-24 | MIT | Python |
| openai/openai-agents-python | 30,850 | 2026-11-24 | MIT | Python |
| temporalio/temporal | 24,577 | 2026-11-24 | MIT | Go |
| PrefectHQ/prefect | 24,219 | 2026-11-24 | Apache-2.0 | Python |
| windmill-labs/windmill | 18,705 | 2026-11-24 | NOASSERTION | Rust |
| dagster-io/dagster | 16,465 | 2026-11-23 | Apache-2.0 | Python |
| hatchet-dev/hatchet | 8,337 | 2026-11-24 | MIT | Go |

这些项目都很成熟，问题不在质量，在**调度模型不匹配**：

1. **方向相反**。它们的模型是「引擎把任务派给已注册的 worker，worker 在线消费」。本项目的 Harness 是外部 Agent 进程，可能几十分钟不出现（用户去开会），也可能中途断开。V1 §13-6 要求「Harness 断开连接后，工作流不会因此丢失状态或被无故终止」。要满足这条，必须是**引擎挂起 → Harness 主动拉取 → 回传**。所有主流引擎的核心循环都要改。
2. **部署成本不划算**。Temporal 需要 Go 服务端 + Cassandra/PG；Hatchet 需要 PG；Prefect 需要 server + PG/SQLite + worker 三层。V1 §8 要求控制端放本地 Windows、不强制 Docker。为 12 个节点的工作流搭这套，运维负担远超收益。
3. **规模不匹配**。1 个工作流、12 个节点、串行 + 1 个循环。DAG 调度器的并发、backfill、资产血缘、多租户全部用不上。

**但借鉴其 durable 语义**（这几条是成熟实践，自研也要抄）：

- 状态变更**追加写事件日志**（append-only journal），不是原地改字段；
- 每个能力调用带**幂等键**（`run_id + node_key + iteration + attempt` 的哈希），重试不会重复部署；
- Agent 任务用**租约**（lease）而不是「已派发」标记，防止 Harness 崩溃后任务永久卡死；
- 崩溃恢复靠**租约过期扫描 + 重放**，不靠内存状态。

若你后续坚持要用现成引擎，我推荐 **Hatchet**（Go 单二进制、MIT、原生支持等待外部事件），而不是 Prefect/Airflow。

### 1.3 进程部署方式【决策】

**单进程，本地 Windows 启动，`uvicorn` 托管。**

```
┌─────────────────────────────────────────────────┐
│  bugfix-engine (单一 Python 进程, Windows)       │
│  ├── FastAPI  ← Web UI 静态文件 + 查询 API        │
│  ├── MCP Server (streamable-HTTP, 同端口 /mcp)   │
│  ├── Scheduler (后台 asyncio 任务)                │
│  └── Capability Executor (本地/SSH 分发)          │
└─────────────────────────────────────────────────┘
        │ SSH                    │ SSH
        ▼                        ▼
   远程 Linux (代码/编译)    实验室交换机
```

理由：V1 §8 要求控制端优先本地 Windows、不强制 WSL/Docker。一个进程 + 一个 `.db` 文件 + 一个 `artifacts/` 目录，用户双击启动脚本即可。Scheduler 和 API 共享进程内状态，避免跨进程一致性问题。

**不采用**：引擎与 API 分进程（要 IPC）、引擎常驻服务（Windows 服务注册复杂）、容器化（V1 §14 明确不强制 Docker）。

### 1.4 数据库【决策】

**SQLite 3.35+，WAL 模式，单文件 `data/bugfix.db`。**

理由：单写入者（引擎 Scheduler）、低并发、需要事务（状态机转移必须原子）。SQLite 的 `BEGIN IMMEDIATE` 足以保证「取任务」不重复派发。

迁移路径：所有表通过 `schema_version` 表管理，用编号 SQL 脚本升级，不引 Alembic（引了就要引 SQLAlchemy，为 8 张表不值得）。

### 1.5 Git：分支 vs Worktree【决策：Worktree】

**在远程 Linux 仓库上创建 git worktree，每任务一个独立目录。**

理由：

1. V1 §4 节点 2 要求「避免覆盖用户已有工作」。Worktree 让用户主工作区完全不受影响，不需要 stash，不需要切分支。
2. 用户在远程 Linux 上开发（V1 §8），主工作区可能随时有未提交改动。分支方案要么 stash（有丢改动的风险），要么切分支（用户正在编译会炸）。
3. Worktree 天然隔离：`git worktree add .worktrees/bugfix-<run_id> -b bugfix/<run_id> <base>`。

清理策略：任务结束不自动删除（V1 §4 节点 12 要求保留修改供审查）。提供 `bugfix_cleanup_workspace` 工具，由人工确认后清理。

### 1.6 执行代理方式【决策】

**每个 target 一个 profile，`local` 直连、`ssh` 走系统 `ssh` 命令（非 paramiko）。**

```yaml
targets:
  code_linux:
    kind: ssh
    host: build-host.example.internal
    user: dev
    workdir: /home/dev/repos
  control_local:
    kind: local
  lab_sw:
    kind: ssh
    host: 192.0.2.50
    user: admin
```

理由：

1. **用系统 `ssh` 而非 paramiko**：用户已有的 SSH 配置（`~/.ssh/config`、跳板机、密钥代理）可直接复用，不用在平台里再存一份凭据。V1 §9 明确「凭据不得明文写入普通 YAML」——不存凭据是最彻底的合规。
2. **`kind` 只有两种**：`local` 和 `ssh`。V1 §14 要求「不把执行能力绑定到某一台固定机器」，所以 target 是配置项而非代码常量，换机器只改 YAML。
3. **不引 Worker 注册中心**。第一版只有一个控制端、几个固定 target，配置表足够。

【待定】如果后续要支持「多台 Linux 编译机按负载分配」，需要加 target 选择策略。V1 不要求，暂不做。

### 1.7 编译命令与产物规则【决策】

**编译命令来自工作流定义的能力参数，不在代码里硬编码。**

```yaml
- key: build
  type: capability
  capability: build.run
  params:
    target: code_linux
    workdir: "{{ nodes.prepare_repo.output.workspace }}"
    command: "make -j$(nproc)"
    timeout_sec: 3600
    artifact_globs:
      - "build/*.bin"
      - "build/*.deb"
```

理由：PicOS 的编译命令随版本和平台变化，写死在代码里每次都要改代码。V1 §10 要求「工作流定义只引用能力接口，不复制能力内部实现」——命令是编排参数，属于定义层。

产物存放：`artifacts/<run_id>/<node_run_id>/`，数据库只存相对路径 + SHA256 + 字节数（V1 §9 要求）。

### 1.8 测试设备分配与占用锁【决策：悲观锁 + 租约】

**设备级独占锁，存数据库，带过期时间。**

```sql
device_lock(device_id PK, run_id, node_run_id, acquired_at, expires_at)
```

规则：

1. 节点需要设备时先 `acquire`，拿不到就按 `wait_sec` 轮询，超时则节点失败（`DEVICE_BUSY`）。
2. 租约 `expires_at` 默认 30 分钟，执行期间需要**心跳续租**，否则长测试会被判定失效。
3. 运行实例进入 `FAILED`/`CANCELLED` 时强制释放该 run 的全部锁。
4. 引擎启动时扫描过期锁并清理（崩溃恢复）。

理由：V1 §12 把「设备分配、占用锁和并发控制」列为未定项。实验室交换机数量有限，必须独占，否则两个 bug 同时上机互相干扰，验证结果不可信。悲观锁比队列调度简单，符合第一版规模。

### 1.9 各能力的具体接口【决策：统一能力协议】

所有能力实现同一个协议，参数和返回值是 JSON 对象：

```python
class Capability(Protocol):
    name: str

    def run(self, ctx: CapabilityContext, params: dict) -> CapabilityResult: ...

@dataclass
class CapabilityContext:
    run_id: str
    node_run_id: str
    iteration: int
    attempt: int
    idempotency_key: str      # sha256(run_id|node_key|iteration|attempt)
    workdir: str | None
    log: Callable[[str, str], None]   # (level, message) -> 落 artifacts
    artifact_dir: Path

@dataclass
class CapabilityResult:
    ok: bool
    exit_code: int | None
    summary: str                       # 一行人类可读结论
    outputs: dict                      # 供下游节点 {{ }} 引用
    evidence: list[EvidenceRef]        # 必填证据
    error: CapabilityError | None      # {code, message, retryable}
```

八个能力的输入输出契约见 §8。

### 1.10 超时、重试、失败策略默认值【决策】

写进 `defaults` 块，可被节点覆盖（V1 §6：「不要擅自写死复杂策略」）。

```yaml
defaults:
  node_timeout_sec: 1800
  max_attempts: 2
  backoff_sec: [5, 30]
  on_exhausted: pause_for_human     # pause_for_human | fail | continue

agent_defaults:
  claim_lease_sec: 1800
  max_lease_expiries: 3             # 连续 3 次租约过期 → 转人工
```

按节点类型区分（这是关键，不能一刀切）：

| 节点类型 | 自动重试 | 理由 |
|---|---|---|
| 纯读能力（Git 状态、日志采集） | 2 次 | 幂等，重试无害 |
| 编译 | 2 次 | 幂等，且编译失败可能是环境抖动 |
| 部署 | **0 次（默认）** | 重复部署可能破坏现场，V1 §6 要求「避免重复部署」 |
| 测试 | 1 次，且仅当 `retryable: true` | 失败要区分「真失败」和「环境抖动」 |
| Agent 节点 | **0 次** | Agent 重跑成本高（Token），且破坏上下文连续性 |

### 1.11 Agent 交接协议【决策：拉取 + 租约】

见 §5 完整定义。核心：引擎不调用 Harness，Harness 拉任务、回传结果。

### 1.12 Web UI 技术栈【决策：服务端渲染静态页 + 原生 fetch】

**单个 HTML + 原生 JS + `fetch` 轮询，FastAPI 直接托管。**

理由：V1 §4 要求「页面刷新后应从后端重新读取真实状态」——这恰好是「无前端状态、每次拉后端」的架构，不需要 React/Vue。页面只有 3 个：任务列表、任务详情（节点时间线）、日志查看器。用框架反而要引入 npm 构建链，与「轻量」冲突。

---

## 2. 分析 ↔ 复现循环（D1）

这是 V1 没有的设计，也是你本轮新增的核心需求。

### 2.1 目标

分析 Bug 时，Harness 可能判断「需要上机复现才能确认」。此时应该：

1. 停下分析，调用上机能力采集现场（下发配置、抓包、show 输出、日志）；
2. 把复现得到的证据交回 Harness；
3. Harness 带着新证据再分析一轮；
4. 可能又发现需要新的复现 → 回到第 1 步；
5. **必须有上限**，否则 Harness 可能陷入「再复现一次」的循环。

### 2.2 循环建模

```
        ┌──────────────────────────────────────────┐
        │                                          │
        ▼                                          │
  [analyze(round=N)] ──needs_repro=false──▶ [plan_fix]
        │
        │ needs_repro=true
        ▼
  [guard: N >= max_rounds ?] ──yes──▶ on_exhausted
        │ no
        ▼
  [reproduce(round=N)] ──▶ 回到 analyze(round=N+1)
```

要点：

- **轮次从 0 开始**。`max_rounds: 3` 含义 = 最多执行 3 次分析（1 次初判 + 2 次带复现的分析）。
- 守卫在 `analyze` **进入前**检查，不在 `reproduce` 后检查——这样「最后一轮分析」一定被执行完，不会出现「复现完了但没分析」的悬空证据。
- 每次进入 `analyze` 和 `reproduce` 都生成**独立的 `node_run` 记录**（`iteration = N`），历史不覆盖。这让你能在 UI 上看到完整推理链：第 1 轮怎么判断的、复现拿到什么、第 2 轮结论怎么变的。
- `reproduce` 的 `node_run_id` 会作为证据引用写进下一轮 `analyze` 的输入，Harness 能直接读到上一轮的输出。

### 2.3 循环耗尽时的行为

`on_exhausted` 三种策略：

| 取值 | 行为 | 适用 |
|---|---|---|
| `pause_for_human`（默认） | 转 `WAITING_FOR_HUMAN`，附失败摘要 | 需要人判断「证据够不够」 |
| `continue` | 带 `loop_exhausted=true` 标记进入 `plan_fix` | 用户认为「先修再验证」也可接受 |
| `fail` | 转 `FAILED` | 严格模式 |

**默认选 `pause_for_human`**，理由：V1 §5 规定「证据不足不能判定修复成功」。如果循环耗尽说明根因尚未确认，此时自动进入修复等于基于猜测改代码，与第一原则（每个结论都要有出处）冲突。让人来判断「现有证据是否足够支撑一个假设」更安全。

### 2.4 提前收敛

Harness 可在 `analyze` 输出中给 `conclusive: true`，表示「已有足够证据，不需要再复现」。即使还有剩余轮次，也直接跳出循环进入 `plan_fix`。

这是比「轮次用尽」更常见的正常出口。

### 2.5 为什么不把循环做成通用能力

V1 §10 要求「配置驱动 + 代码扩展」。理论上可以做一个通用 `while` 节点，但：

- 只有这一个地方需要循环，通用循环引擎（子图、循环变量、break/continue 语义）的实现和测试成本远超收益；
- 硬编码这一种循环模式（分析↔复现），但把 `max_rounds`、`on_exhausted` 做成配置，既能满足需求又不会锁死未来。

【待定】若后续 Bug 类型增多需要第二种循环（如「修复↔编译」循环），再抽象通用循环。

---

## 3. 状态机与数据模型

### 3.1 运行实例状态

沿用 V1 §5 的 8 个状态，补充转移规则：

```
PENDING ──start──▶ RUNNING
RUNNING ──agent node──▶ WAITING_FOR_AGENT ──submit──▶ RUNNING
RUNNING ──human gate──▶ WAITING_FOR_HUMAN ──resume──▶ RUNNING
RUNNING ──pause──▶ PAUSED ──resume──▶ RUNNING
RUNNING ──终态节点──▶ WAITING_FOR_REVIEW
RUNNING/PAUSED/WAITING_* ──error──▶ FAILED
任意非终态 ──cancel──▶ CANCELLED
```

**终态**：`WAITING_FOR_REVIEW`、`FAILED`、`CANCELLED`。终态不可再转移（除了 `WAITING_FOR_REVIEW` 被人工打回，见 §9.4）。

`WAITING_FOR_REVIEW` 是「成功完成自动化流程」的唯一终态。V1 §5 明确它「不代表人工已经批准」。

### 3.2 节点执行记录

```sql
CREATE TABLE node_run (
  id                TEXT PRIMARY KEY,       -- uuid
  run_id            TEXT NOT NULL,
  node_key          TEXT NOT NULL,          -- analyze / reproduce / build ...
  iteration         INTEGER NOT NULL DEFAULT 0,   -- 循环轮次
  attempt           INTEGER NOT NULL DEFAULT 0,   -- 重试次数
  status            TEXT NOT NULL,          -- PENDING|RUNNING|WAITING_AGENT|SUCCEEDED|FAILED|SKIPPED
  input_json        TEXT,                   -- 节点输入快照
  output_json       TEXT,                   -- 结构化输出
  error_json        TEXT,
  started_at        TEXT,
  ended_at          TEXT,
  lease_owner       TEXT,                   -- Agent 节点：哪个 Harness
  lease_expires_at  TEXT,
  claim_token       TEXT,                   -- 提交凭据
  UNIQUE(run_id, node_key, iteration, attempt)
);
```

`iteration` 和 `attempt` 分开存是 D2 的核心。查询「第 2 轮分析」用 `iteration=1`，查询「第 2 次重试」用 `attempt=1`，互不干扰。

### 3.3 节点状态机

```
PENDING ─▶ RUNNING ─┬─▶ SUCCEEDED
                    ├─▶ FAILED ─(retry)─▶ RUNNING (attempt+1)
                    └─▶ WAITING_AGENT ─┬─▶ SUCCEEDED (submit)
                                       ├─▶ PENDING (lease 过期，重新派发)
                                       └─▶ FAILED (超 max_lease_expiries)
PENDING ─▶ SKIPPED   (可选节点被跳过，必须写 reason)
```

### 3.4 事件日志（durable 基础）

```sql
CREATE TABLE run_event (
  run_id     TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  ts         TEXT NOT NULL,
  type       TEXT NOT NULL,
  payload    TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);
```

事件类型（枚举，不是自由字符串）：

`run.created`、`run.started`、`node.entered`、`node.succeeded`、`node.failed`、`node.retried`、`node.skipped`、`agent.task_dispatched`、`agent.task_claimed`、`agent.result_submitted`、`agent.lease_expired`、`loop.iteration_started`、`loop.exhausted`、`gate.evaluated`、`human.required`、`human.action`、`artifact.created`、`run.finished`

**为什么必须有事件日志**：V1 §13-6 要求 Harness 断开后状态不丢。物化表只存「当前状态」，一旦引擎在两次写入之间崩溃，物化表可能自相矛盾。追加写的事件日志是恢复的唯一依据。

第一版**不需要**完整事件溯源（从零重放）。恢复策略是「物化表 + 租约扫描」：

1. 启动时扫描 `node_run` 中 `status='RUNNING'` 且 `lease_expires_at < now()` 的行 → 标记 `FAILED(interrupted)` → 按重试策略处理。
2. `status='WAITING_AGENT'` 且租约过期的 → 回 `PENDING`，重新可派发。

事件日志第一版用于**审计和 UI 时间线**，不做重放源。这是刻意的简化，避免第一版就陷入事件溯源的一致性复杂度。

---

## 4. 数据库表总览

```sql
workflow_def   (id, version, yaml_sha256, yaml_text, loaded_at)
workflow_run   (id, def_id, def_version, status, bug_input_json, context_json,
                loop_state_json, created_at, started_at, ended_at, error_json)
node_run       (见 §3.2)
run_event      (见 §3.4)
artifact       (id, run_id, node_run_id, name, rel_path, sha256, bytes, mime, created_at)
device_lock    (device_id PK, run_id, node_run_id, acquired_at, expires_at)
human_action   (id, run_id, node_run_id, action, reason, actor, created_at)
```

`loop_state_json` 存当前循环的计数器，例：`{"analysis_repro": {"round": 2, "consecutive_stalls": 0}}`。

---

## 5. Agent 节点交接协议

### 5.1 为什么是拉取模型

三条硬约束共同决定：

- V1 §13-6：Harness 断连后工作流不丢失、不终止。
- V1 §10：Agent 节点「不能假设所有节点都同步立即返回」。
- V1 §2：Harness 是外部 Agent，不是引擎的子进程。

如果是引擎主动调用 Harness（HTTP 回调 / RPC），Harness 不在线时调用就失败，工作流只能阻塞或失败——违反第一条。所以只能是：引擎把任务**挂起**在库里，Harness **主动来拉**。

### 5.2 时序

```
Harness                          Engine
   │                               │
   │                               ├─ 到达 analyze 节点
   │                               ├─ node_run: PENDING → WAITING_AGENT
   │                               ├─ event: agent.task_dispatched
   │                               │
   │── bugfix_claim_agent_task ───▶│
   │◀── {task_id, claim_token,     │
   │     lease_expires_at,         │
   │     input, instructions}      │
   │                               ├─ lease_owner=harness-1
   │                               ├─ event: agent.task_claimed
   │                               │
   │   (Harness 干活：读代码、分析) │
   │                               │
   │── bugfix_submit_agent_result ─▶│
   │   {task_id, claim_token,      │
   │    result}                    ├─ 校验 token 与租约
   │                               ├─ 校验 result 符合 schema
   │                               ├─ node_run → SUCCEEDED
   │                               ├─ 推进到下一节点
   │◀── {accepted: true,          │
   │     next_task? }             │
```

### 5.3 租约规则

| 规则 | 值 | 理由 |
|---|---|---|
| 默认租约时长 | 1800 秒 | Agent 分析一个 bug 通常 5–20 分钟 |
| 续租 | `bugfix_heartbeat(task_id, claim_token)` | 长分析（读大量代码）需要续 |
| 过期后 | 任务回 `PENDING`，可被任意 Harness 重新拉取 | 防止 Harness 崩溃导致永久卡死 |
| 连续过期次数上限 | 3 | 超过说明 Agent 侧有系统性问题，转 `WAITING_FOR_HUMAN` |
| 过期后的迟到提交 | **拒绝**，返回 `STALE_CLAIM` | 防止两个 Harness 同时改同一工作区 |

迟到提交必须拒绝，否则可能出现「Harness A 超时后 Harness B 接手并改了代码，A 又回传旧结果」的数据污染。这是分布式系统的基本约束，不是可选项。

### 5.4 结果校验

`bugfix_submit_agent_result` 必须校验：

1. `claim_token` 匹配且租约未过期；
2. `result` 符合该 Agent 任务的 JSON Schema（每个 Agent 任务节点定义自己的 schema）；
3. 必填字段齐全（`analyze` 必须有 `summary`、`needs_repro`；`plan_fix` 必须有 `root_cause`、`files`、`approach`）。

校验失败返回 `400 INVALID_RESULT` 并附字段级错误，**不消耗租约**（Harness 可以立即修正重提）。

### 5.5 多 Harness 并发

第一版允许多个 Harness 同时拉任务（不同 run 的任务），但**同一 run 同时只有一个活跃 Agent 任务**——因为 Agent 节点是串行的（V1 §4 的流程本身是线性的）。

同 run 的串行性由引擎保证：进入下一个 Agent 节点前，上一个必须已 `SUCCEEDED`。

---

## 6. 工作流定义格式（YAML）

### 6.1 完整示例

```yaml
id: bug_fix
version: 1

inputs_schema: schemas/bug_fix_input.json

defaults:
  node_timeout_sec: 1800
  max_attempts: 2
  backoff_sec: [5, 30]
  on_exhausted: pause_for_human

agent_defaults:
  claim_lease_sec: 1800
  max_lease_expiries: 3

targets:
  code_linux:   {kind: ssh, host: build-host.example.internal, user: dev, workdir: /home/dev/repos}
  control_local:{kind: local}
  lab_sw:       {kind: ssh, host: 192.0.2.50, user: admin}

loops:
  analysis_repro:
    entry: analyze
    max_rounds: 3
    on_exhausted: pause_for_human

nodes:
  - key: intake
    type: capability
    capability: intake.normalize
    params: {bug: "{{ inputs }}"}

  - key: prepare_repo
    type: capability
    capability: git.prepare_workspace
    params:
      target: code_linux
      repo: "{{ inputs.repo }}"
      base_ref: "{{ inputs.base_ref }}"

  - key: analyze
    type: agent
    task: bug.analyze
    loop: analysis_repro
    result_schema: schemas/analyze_result.json
    inputs:
      bug: "{{ inputs }}"
      workspace: "{{ nodes.prepare_repo.output.workspace }}"
      repro_evidence: "{{ nodes.reproduce.output | default(null) }}"

  - key: reproduce
    type: capability
    capability: repro.run
    when: "nodes.analyze.output.needs_repro == true"
    params:
      device: "{{ inputs.device }}"
      steps: "{{ nodes.analyze.output.repro_steps }}"
      login_count: "{{ nodes.analyze.output.login_count }}"
      capture: [log, packet, cli]

  - key: build
    type: capability
    capability: build.run
    params:
      target: code_linux
      workdir: "{{ nodes.prepare_repo.output.workspace }}"
      command: "make -j$(nproc)"
      timeout_sec: 3600
      artifact_globs: ["build/*.bin"]

  - key: deploy
    type: capability
    capability: deploy.run
    params:
      device: "{{ inputs.device }}"
      artifact: "{{ nodes.build.output.artifacts[0] }}"
      method: tftp

  - key: verify_fix
    type: capability
    capability: test.run
    gate: fix_verification
    params:
      device: "{{ inputs.device }}"
      suite: "{{ inputs.verify_suite }}"
      expect: "{{ nodes.analyze.output.expected_behavior }}"

  - key: regression
    type: capability
    capability: test.run
    gate: regression
    params:
      device: "{{ inputs.device }}"
      suite: "{{ inputs.regression_suite | default('smoke') }}"

  - key: report
    type: capability
    capability: report.generate
    params:
      template: report/bug_fix.md
      bindings: "{{ context }}"

end: report
final_status: WAITING_FOR_REVIEW

gates:
  fix_verification:
    required: true
    accept_when:
      - "result.verdict == 'pass'"
      - "result.evidence | length > 0"
      - "all_artifacts_verified(result.evidence)"
  regression:
    required: true
    accept_when:
      - "result.verdict in ['pass','pass_with_skips']"
      - "all(result.skipped_cases | map(.reason))"
      - "all_artifacts_verified(result.evidence)"
```

### 6.2 表达式求值

`{{ }}` 里是受限表达式，只允许：

- 变量引用：`inputs.*`、`nodes.<key>.output.*`、`context.*`；
- 比较运算符、`and`/`or`/`not`、`in`、`default()`、`length`、`map`、`all`、`any`。

**不执行任意 Python**。用 `simpleeval` 或自研白名单求值器。理由：工作流 YAML 可能来自非受信来源（比如从 bug 文档自动生成），任意代码执行是安全问题。

需要复杂逻辑时用 V1 §10 允许的「Python 扩展」——在 `bugfix/extensions/` 下写一个注册了 `@capability("my.custom")` 的函数，YAML 里引用它。这样扩展点是显式的、可审计的。

### 6.3 变量解析时机

节点执行**前**解析 `params`，解析后的快照写入 `node_run.input_json`。这样：

- 事后能查到「这个节点当时到底收到了什么」；
- 上游节点重跑不会影响已完成的节点。

---

## 7. MCP 工具接口

全部以 `bugfix_` 前缀，避免与用户已有 skill 的工具冲突。

### 7.1 运行管理

```
bugfix_create_run(bug_input, workflow_id="bug_fix", version="latest")
  -> {run_id, status, current_node}

bugfix_get_run(run_id)
  -> {run_id, status, current_node, loop_state, nodes: [...], created_at, ended_at}

bugfix_get_logs(run_id, node_run_id=None, since_seq=0, limit=200)
  -> {events: [...], next_seq}

bugfix_pause_run(run_id, reason)
bugfix_resume_run(run_id, reason)
bugfix_cancel_run(run_id, reason)

bugfix_list_runs(status=None, limit=20)
```

### 7.2 Agent 任务

```
bugfix_claim_agent_task(worker_id, run_id=None)
  -> {task_id, claim_token, lease_expires_at,
      node_key, iteration, inputs, instructions, result_schema}
  | null   # 无待办

bugfix_heartbeat(task_id, claim_token)
  -> {lease_expires_at}

bugfix_submit_agent_result(task_id, claim_token, result)
  -> {accepted: true, next: {...}} | {accepted: false, errors: [...]}
```

`instructions` 字段是关键：引擎把该 Agent 节点的完整提示（要分析什么、输出什么格式、有哪些证据可用）一并返回，Harness 不需要理解工作流结构，只需要按指令干活。这符合 V1 §2「Harness 负责 AI 理解、分析、推理」的定位。

### 7.3 人工介入

```
bugfix_get_pending_human(run_id=None) -> [...]
bugfix_submit_human_action(run_id, node_run_id, action, reason, payload)
```

`action` 枚举：`approve`、`reject`、`provide_info`、`skip_node`、`retry_node`。

### 7.4 产物

```
bugfix_list_artifacts(run_id, node_run_id=None)
bugfix_read_artifact(artifact_id, max_bytes=65536) -> {content, truncated, sha256}
```

大文件不通过 MCP 传输，只返回路径和摘要；需要内容时按需读取，带截断。

---

## 8. 能力模块契约

### 8.1 Git Capability

```
git.prepare_workspace
  in:  {target, repo, base_ref}
  out: {workspace, branch, base_commit, worktree: bool}
  前置: 检查 workdir 是否干净；worktree 已存在则复用并校验 base_commit 一致

git.status      in: {workspace}  out: {dirty, files: [...]}
git.diff        in: {workspace, since}  out: {patch_artifact_id, stat}
git.list_changed in: {workspace, since} out: {files: [{path, status}]}
```

**只提供读操作 + worktree 创建**。不提供 `commit`/`push`/`merge`——V1 §14 明确禁止。

### 8.2 Build Capability

```
build.run
  in:  {target, workdir, command, timeout_sec, artifact_globs, env}
  out: {status, exit_code, log_artifact_id, artifacts: [{name, artifact_id, sha256}],
        duration_sec}
```

失败判定：`exit_code != 0` 或 `status != "success"`。编译失败**不能**进入成功路径（V1 §4 节点 7）。

### 8.3 Deploy Capability

```
deploy.run
  in:  {device, artifact, method: tftp|scp|usb, verify_cmd}
  out: {status, device, deployed_version, log_artifact_id, verify_output}
```

必须执行部署后校验命令（如 `show version`），`deployed_version` 与预期版本比对失败 = 部署失败。

### 8.4 Test Capability

```
test.run
  in:  {device, suite, params, timeout_sec}
  out: {verdict: pass|fail|undetermined, total, passed, failed, skipped,
        failed_cases: [...], skipped_cases: [{case, reason}],
        log_artifact_id, report_artifact_id}
```

`verdict` 必须是三值，不能是 bool。`undetermined` 是合法结果（环境不可用、用例无法执行），且**等同于失败**用于门禁判定。

### 8.5 Network Capability

```
net.exec       in: {device, commands, timeout_sec}  out: {outputs, exit_code}
net.capture    in: {device, iface, filter, duration_sec}
               out: {pcap_artifact_id, packet_count}
net.show       in: {device, cmd}  out: {text}
```

设备会话管理：每个 `net.*` 调用独立建连、执行、断开。不做长连接缓存（第一版），避免状态泄漏。

### 8.6 Diagnostic Capability

```
diag.collect
  in:  {device, items: [show_tech, logs, core_dump, counters]}
  out: {artifacts: [...], summary}
```

### 8.7 Repro Capability（D1 新增）

```
repro.run
  in:  {device, steps, login_count, capture: [log, packet, cli]}
  out: {executed, steps_done, matched_expected_symptom: bool,
        evidence: [...], log_artifact_id, pcap_artifact_id}
```

`steps` 由 `analyze` 节点输出提供——Harness 决定怎么复现，能力只负责执行。这符合 V1 §2「Harness 负责判断是否需要复现」。

### 8.8 Validation Capability（门禁）

```
validation.evaluate
  in:  {gate_key, result, required_evidence_types}
  out: {passed: bool, failed_rules: [{rule, actual}]}
```

见 §9。

### 8.9 Artifact Capability

```
artifact.put    in: {run_id, node_run_id, name, content|path}  out: {artifact_id, sha256, bytes}
artifact.get    in: {artifact_id}  out: {path, sha256, mime, bytes}
artifact.verify in: {artifact_id}  out: {ok, actual_sha256}
```

### 8.10 Report Capability

```
report.generate
  in:  {template, bindings}
  out: {markdown_artifact_id, summary}
```

模板用 Jinja2，绑定的是整个 `context`（所有节点输出 + 证据引用）。

---

## 9. 门禁与成功判定

V1 §5 和 §13-9 要求「验证或回归未通过、未执行或证据不足时，工作流不能判定修复成功」。这条必须由代码强制，不能靠提示词。

### 9.1 三重校验

门禁节点 `validation.evaluate` 对每个必过节点检查三项，**全部满足**才 `passed`：

```python
def evaluate(gate, node_output, artifacts):
    failures = []

    # 1. 结构化结论
    if node_output.get("verdict") != "pass":
        failures.append({"rule": "verdict==pass",
                         "actual": node_output.get("verdict")})

    # 2. 证据存在且可验证
    evidence = node_output.get("evidence", [])
    if not evidence:
        failures.append({"rule": "evidence 非空", "actual": 0})
    for ev in evidence:
        art = artifacts.get(ev.get("artifact_id"))
        if not art:
            failures.append({"rule": "证据产物存在", "actual": ev.get("artifact_id")})
            continue
        if sha256_file(art.path) != art.sha256:
            failures.append({"rule": "证据哈希一致", "actual": art.sha256})

    # 3. 必需证据类型齐全
    missing = set(gate.required_evidence_types) - {e["type"] for e in evidence}
    if missing:
        failures.append({"rule": "证据类型齐全", "actual": sorted(missing)})

    return {"passed": not failures, "failed_rules": failures}
```

### 9.2 为什么证据要哈希校验

否则「证据」只是一个字符串，Harness 写个 `{"type":"log","artifact_id":"fake"}` 就能骗过门禁。哈希校验保证文件真实存在且未被篡改。

### 9.3 哪些节点必须过门禁

| 节点 | 门禁 | V1 依据 |
|---|---|---|
| analyze | 无（首轮允许信息不足） | §4 节点 3 |
| reproduce | 无（可选） | §4 节点 4 |
| build | 有：`exit_code == 0` 且产物存在 | §4 节点 7 |
| deploy | 有：版本比对一致 | §4 节点 8 |
| verify_fix | 有：三重校验 | §4 节点 9「必须执行」 |
| regression | 有：三重校验 + 跳过用例必须有 reason | §4 节点 10「必须执行」 |

### 9.4 `WAITING_FOR_REVIEW` 的语义

进入条件：所有门禁通过 + 报告已生成。

**不等于**人工批准（V1 §4 节点 12、§5）。UI 上必须显著区分：

- `WAITING_FOR_REVIEW` = 自动化跑完了，等人看
- 人工点「批准」后 → 额外记录 `human_action(action='approve')`，但**不改状态名**（V1 没有定义「已批准」状态，不擅自新增）

【待定】是否需要「已审查通过」这个状态？V1 没提。我倾向于不加，因为平台边界是「交付待审查的修改」，审查结论属于用户的工作流程，不是平台职责。

---

## 10. 端到端时序（含断连重连）

```
T+0:00  Harness ──bugfix_create_run──▶ Engine
        Engine: run=PENDING → RUNNING, node=intake
        ...intake, prepare_repo 自动跑完...
        node=analyze → WAITING_AGENT

T+0:05  Harness ──claim_agent_task──▶ 拿到 analyze 任务
        (Harness 开始读代码)

T+0:30  【Harness 断开 / 用户关电脑】
        Engine 不受影响：
        - analyze 的租约仍在有效期内
        - 若此时是 Capability 节点（如 build），Scheduler 继续跑

T+1:00  Harness 重连 ──bugfix_get_run──▶
        拿到: {status: WAITING_FOR_AGENT, current_node: analyze,
               node_run_id: ..., lease 已过期 → 任务回 PENDING}

T+1:01  Harness 重新 ──claim_agent_task──▶ 拿到新 claim_token
        (旧的 token 已失效，迟到提交会被拒绝)

T+1:20  Harness ──submit_agent_result──▶ needs_repro=true
        Engine: analyze(iter=0) SUCCEEDED
        → reproduce(iter=0) [Capability，自动执行]
        → analyze(iter=1) → WAITING_AGENT, 输入含 repro evidence

T+1:45  Harness ──claim + submit──▶ conclusive=true, needs_repro=false
        Engine: 跳出循环 → build → deploy → verify_fix → regression
        ...全部自动执行（Harness 不在也可以）...

T+2:30  Engine: report 生成 → run 状态 = WAITING_FOR_REVIEW
```

关键点：`build`→`deploy`→`test` 这几个节点是 Capability，Harness 不在也照跑——这正是 V1 §13-6 的验收点。

---

## 11. 与 V1 验收标准的对照

V1 §13 的 12 条，逐条说明本设计如何满足：

| # | V1 验收标准 | 本设计的实现 |
|---|---|---|
| 1 | MCP 创建并启动工作流 | `bugfix_create_run`（§7.1） |
| 2 | 提交整理后 Bug 信息，不依赖特定平台 | `inputs_schema` 校验，无平台耦合（§6.1） |
| 3 | 引擎独立维护运行实例和节点状态 | SQLite + `workflow_run`/`node_run`（§4） |
| 4 | Capability 可独立调用 | 统一 `Capability.run(ctx, params)` 协议（§8） |
| 5 | Agent 节点交接与结构化结果 | 拉取+租约+JSON Schema 校验（§5） |
| 6 | Harness 断开不丢状态 | 事件日志 + 租约扫描恢复（§3.4） |
| 7 | 代码改动由 Harness 完成，Git 管 worktree 和 diff | worktree（§1.5）+ `git.diff`（§8.1） |
| 8 | 编译/部署/验证/回归均有记录 | 每个能力必须返回 `evidence`（§8） |
| 9 | 未通过/未执行/证据不足不能判定成功 | 三重校验门禁（§9.1） |
| 10 | 保留修改，不自动 commit/push/merge | Git 能力不提供写操作（§8.1） |
| 11 | 终态明确表示等待人工审查 | `WAITING_FOR_REVIEW`（§9.4） |
| 12 | Web UI 查看真实状态 | 无前端状态，每次拉后端（§1.12） |

---

## 12. 仍需你确认的事项

以下 5 项我给了默认值，但影响面较大，建议你过一眼：

| # | 事项 | 我的默认 | 需要你知道的取舍 |
|---|---|---|---|
| Q1 | 循环耗尽后的行为 | `pause_for_human` | 更安全但会中断自动化；选 `continue` 能跑完但可能基于猜测改代码 |
| Q2 | 循环轮次上限 | 3 轮（1 初判 + 2 复现后） | 轮次多 = Token 消耗大；轮次少 = 可能证据不足 |
| Q3 | 是否新增「已审查通过」状态 | 不新增 | 新增会更贴合主观感受，但超出 V1 定义的状态集 |
| Q4 | 部署失败是否自动重试 | 默认 0 次 | 自动重试可能导致重复刷机；0 次则需要人工介入 |
| Q5 | 设备锁的租约时长 | 30 分钟 + 心跳续租 | 太短会被长测试打断；太长会让设备被占死 |

---

## 13. 下一步

若本文件通过确认，实施顺序按 V1 §11，但调整为：

1. 数据模型 + 状态机骨架（含 `node_run.iteration`）
2. Scheduler + 事件日志 + 崩溃恢复
3. MCP 工具（含 claim/submit）
4. Git Capability（worktree）
5. Agent 节点端到端验证（含断开重连）
6. 分析↔复现循环（D1）
7. Build / Deploy / Test / Validation
8. Report + Artifact
9. Web UI
10. 端到端验收

第 5 步是关键里程碑——「Harness 断开后工作流仍继续」验证通过，整个架构才成立。
