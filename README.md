# Bug Fix 工作流平台

把「接到 Bug → 分析 → 复现 → 定方案 → 改代码 → 编译 → 部署 → 验证 → 回归 → 出报告」这条固定流程做成可配置、可观测、断了能续的执行引擎。

- 需求来源：[Bug_Fix工作流_V1_需求与设计说明.md](Bug_Fix工作流_V1_需求与设计说明.md)
- 设计决策：[Bug_Fix工作流_V1.1_设计补全.md](Bug_Fix工作流_V1.1_设计补全.md)
- 并行开发协作契约：[docs/TEAM_SPEC.md](docs/TEAM_SPEC.md)

## 这个平台不做什么

- 不接 Bugzilla。Bug 信息由 Harness 用已有 Skill 取到后，规范成 `schemas/bug_fix_input.json` 的结构提交进来。
- 不管研发任务分配、不管代码模块划分。
- **不改你的 git 历史**：只建 worktree，绝不 commit / push / merge。改动留在工作区等你审查。

## 快速开始

```bash
# 依赖（只需一次）
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe fastapi uvicorn pyyaml jinja2 httpx mcp pytest pytest-asyncio

# 启动（Windows 本地）
# --mcp 把 MCP Server 挂到 /mcp（Harness 走这个口），不给值默认 /mcp；
# 整个参数缺省就只起 HTTP API + Web UI，不挂 MCP。
.venv/Scripts/python.exe -m bugfix --port 8080 --mcp
```

打开 <http://127.0.0.1:8080> 就是控制台，MCP 端点是
<http://127.0.0.1:8080/mcp>（三者同端口，见设计 §1.3）。

```bash
# 跑测试
.venv/Scripts/python.exe -m pytest tests/ -q
```

## 工作流长什么样

13 个节点，其中 3 个是 Agent 节点（交给 Harness 处理），4 个挂了强制门禁：

```
intake → prepare_repo → ┌─ analyze ─┐ → plan_fix → apply_fix → collect_diff → build → deploy
                        │ repro     │                                          ↓       ↓
                        └─ 循环 ────┘                                    verify_fix  regression
                                                                             ↓          ↓
                                                                          report → handoff
```

`collect_diff` 用 `git.diff` 实算改动（V1 §11-7：代码由 Harness 改，Diff 由 Git 算），报告 §6 优先展示这份确定性证据，Agent 自述只作补充。

**分析 ↔ 复现循环**是这一版的核心：Agent 分析后如果判断「得先上机看一眼」，就把 `needs_repro` 置真并给出复现步骤；引擎去执行复现，把观察结果交回给 Agent 再分析一轮。有轮次上限（默认 3），防止死循环。跑满上限说明根因还没确认，此时**停下来等人**，因为自动猜着改代码违反「每个结论都要有出处」。

## 关键设计

| 问题 | 选择 | 为什么 |
|---|---|---|
| 调度模型 | 引擎挂起 → Harness 主动拉任务 | Agent 可能一整天不在线，主流 workflow 引擎「引擎推给在线 worker」的模型对不上 |
| 状态存储 | SQLite（WAL）+ 追加写事件日志 | 单人单机够用，不引 Kafka/PG；事件日志让断连后可恢复 |
| 拿任务的方式 | 拉取 + 租约 + claim_token | Harness 断线重连能接着说；迟到的提交用 token 挡住 |
| 代码隔离 | `git worktree`，不用切分支 | 不打扰你当前工作区，多个 bug 可并行 |
| 设备独占 | 节点声明 `device` 就抢悲观锁，执行期心跳续租 | 实验室交换机有限，两个 bug 同时上机互相干扰，验证结果不可信（设计 §1.8） |
| 执行代理 | 系统 `ssh`，kind 只有 local / ssh | 复用 `~/.ssh/config`，平台不存任何凭据 |
| Agent 结果 | 必须过 JSON Schema | 「看起来修好了」不算结果 |
| 通过判定 | verdict==pass + 证据 sha256 校验一致 + 必需证据类型齐全 | 缺一即 undetermined，不放行 |
| 表达式 | 自研白名单求值器 | 定义文件可能来自非受信来源，不能有任意代码执行 |

## 目录

```
bugfix/
  contracts.py       数据契约（冻结）
  runtime.py         对外的统一门面（冻结）
  db/                schema.sql + store.py（冻结）
  engine/            engine.py 状态机 / loader.py 定义加载 / gates.py 门禁 / expr.py 表达式
  capabilities/      各类能力实现 + _exec.py ShellRunner + registry.py 注册表
  mcp/               MCP 工具层（给 Harness 用）
  api/               FastAPI + 单页控制台
definitions/         工作流 YAML 定义
schemas/             输入与 Agent 结果的 JSON Schema
report/              报告模板
```

## 接 Harness

平台通过 MCP 暴露工具，Harness 侧只需要三步：

```
bugfix_create_run(bug_input)          → run_id
bugfix_claim_agent_task(worker_id)    → task（含 result_schema 和 instructions）
bugfix_submit_agent_result(task_id, claim_token, result)
```

拿不到任务说明当前没有待办；拿到之后断了也没关系，租约到期后任务会回到队列，另一个 worker 可以接着领。早先那个 worker 手里的 token 就失效了，它再提交会被拒（`STALE_CLAIM`）。

`bug_input` 会在入口按 `schemas/bug_fix_input.json` 校验：缺 `bug_id` / `title`、
或字段类型不对（例如 `build_artifact_globs` 必须是数组）会直接报
`InputValidationError`，不会建出一个跑不动的 run。schema 由定义里的
`inputs_schema` 指定，改 schema 就改了入口契约，不用改代码。

## 配置

所有环境相关的东西都在 `definitions/bug_fix.yaml`：

- `targets`：代码在哪台机器（ssh）、控制端是本机，命令在哪跑
- `command`：编译命令来自输入或定义，代码里没有任何硬编码的构建命令
- `defaults`：超时、重试次数、退避间隔、耗尽后的行为、设备锁租约（`device_lock_ttl_sec`）

节点声明了 `device`（`reproduce` / `deploy` / `verify_fix` / `regression`）就会在执行前抢该设备的
独占锁，执行期间后台线程每 `ttl/3` 秒续租，结束（含异常）立即释放。拿不到锁默认**不等待**、
直接判 `DEVICE_BUSY` 交人工；要改成排队等一会儿，给节点加 `wait_sec: 60`。注意能力节点是
在调度线程里同步执行的，`wait_sec` 调大会拖住整个调度循环。

凭据不进 YAML，也不进日志 —— ssh 走密钥，需要在报告里出现的敏感值由调用方决定是否提供。
