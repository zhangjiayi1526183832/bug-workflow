# Bug Fix 工作流平台

把「接到 Bug → 分析 → 复现 → 定方案 → 改代码 → 编译 → 部署 → 验证 → 回归 → 出报告 → 交付」这条固定流程做成可配置、可观测、断了能续的执行引擎。

Agent（Codex / DSH / 任何支持 MCP 的客户端）通过 MCP 领任务：平台负责状态机、门禁、设备锁、证据链；Agent 只负责三件真正需要智力的事——分析根因、定方案、改代码。

- 需求来源：[Bug_Fix工作流_V1_需求与设计说明.md](Bug_Fix工作流_V1_需求与设计说明.md)
- 设计决策：[Bug_Fix工作流_V1.1_设计补全.md](Bug_Fix工作流_V1.1_设计补全.md)
- 运维参数逐项说明：[docs/CONFIG.md](docs/CONFIG.md)
- 接 Harness / MCP 的细节：[docs/HARNESS_INTEGRATION.md](docs/HARNESS_INTEGRATION.md)

## 这个平台不做什么

- 不接 Bugzilla。Bug 信息由 Agent 用 `picos-bug-analyzer` skill 取到后，规范成 `schemas/bug_fix_input.json` 的结构提交进来。
- 不管研发任务分配、不管代码模块划分。
- **不改你的 git 历史**：只建 worktree，绝不 commit / push / merge。改动留在工作区，`handoff` 节点把 worktree 路径摆给你，你自己决定怎么提交。

## 目录

```
bugfix/
  contracts.py       数据契约（冻结层，见 docs/TEAM_SPEC.md）
  runtime.py         对外的统一门面
  envfile.py         38 个 BUGFIX_* 运维参数的定义与解析
  db/                schema.sql + store.py
  engine/            engine.py 状态机 / loader.py 定义加载 / gates.py 门禁 / expr.py 表达式 / redact.py 脱敏
  capabilities/      30 个能力实现 + _exec.py ShellRunner + registry.py 注册表
  mcp/               MCP 工具层（15 个工具，给 Agent 用）
  api/               FastAPI + 单页控制台
definitions/         工作流 YAML 定义（bug_fix.yaml 是生产定义）
schemas/             输入与 Agent 结果的 JSON Schema
skills/              工作流会用到的 4 个 picos-* skill（见下文）
pyproject.toml       打包与依赖（pip install -e ".[dev]" 之后任意目录可跑）
dsh-bundle/          把 MCP 接进 DSH 的 bundle
examples/            拓扑示例与输入样例
bug-reports/         产出的修复总结报告
tools/               环境变量文档生成器、提交守卫、实验室脚本
```

## 工作流长什么样

17 个节点，其中 3 个是 Agent 节点（交给 Agent 处理），4 个挂了强制门禁：

```
intake → resolve_device → prepare_repo → ┌─ analyze ─┐ → plan_fix → apply_fix → collect_diff
                                         │ reproduce │                                ↓
                                         └─ 循环 ────┘            build_params → build → deploy
                                                                                  ↓
                                                                    capture_initial_config
                                                                                  ↓
                                                                    verify_fix → regression → report
                                                                                  ↓
                                                          summary → handoff
```

| 节点 | 谁干 | 说明 |
|---|---|---|
| `intake` | 平台 | 归一化 `bug_input`，把补出来的默认值写回 run 的输入（`input_from`） |
| `resolve_device` | 平台 | 用 `inventory.get` 把 `device`（如 `dut3`）换成管理地址与架构；没给 `topology` 就跳过 |
| `prepare_repo` | 平台 | 在编译机上建 `git worktree` + 分支 `bugfix-<run_id>`，并初始化子模块 |
| `analyze` / `reproduce` | **Agent** / 平台 | 分析判「得先上机看一眼」就置 `needs_repro`，平台去跑复现再把结果交回；有轮次上限 |
| `plan_fix` / `apply_fix` | **Agent** | 定方案、改代码。两个节点都会拿到各自的 `result_schema` 与 `instructions` |
| `collect_diff` | 平台 | `git diff` 实算改动（代码由 Agent 改，Diff 由 Git 算） |
| `build_params` | 平台 | 查 `picos-build-params` skill，型号 → `./build.sh s5860` 与产物名 |
| `build` | 平台 | 在编译机上跑 `build_command`；换平台时清跨平台缓存 |
| `deploy` | 平台 | 默认 `pull`（设备自己拉包）；给了 `upgrade_cmd` 就走刷机 + 等重启 |
| `capture_initial_config` | 平台 | 抓自测开始前的设备配置（只读 `show \| display set`），进两份报告；失败不拦 run |
| `verify_fix` / `regression` | 平台 | 跑测试命令，结果必须匹配 pytest 汇总行格式 |
| `report` | 平台 | 过程报告（复现/门禁/未验证项） |
| `summary` | 平台 | 交付报告，按 `picos-bug-summary` 的四段式 |
| `handoff` | 平台 | 报 worktree / 分支 / base_commit / 变更文件，照着就能提交 |

**分析 ↔ 复现循环**是这一版的核心：Agent 分析后如果判断「得先上机看一眼」，就把 `needs_repro` 置真并给出复现步骤；引擎去执行复现，把观察结果交回给 Agent 再分析一轮。有轮次上限（默认 3），防止死循环。跑满上限说明根因还没确认，此时**停下来等人**，因为自动猜着改代码违反「每个结论都要有出处」。

## 快速开始

### 1. 装依赖

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
```

不用 `uv` 的话，`python -m venv .venv` 之后 `.venv/Scripts/pip install -e ".[dev]"` 一样。
依赖与入口都写在 [pyproject.toml](pyproject.toml) 里。

> `uv venv` 造的 venv **不带 pip**（本仓库的 `.venv` 就是），那种情况只能用 `uv pip install`；
> 用 `python -m venv` 造的才有 `.venv/Scripts/pip.exe`。

`-e`（editable，可编辑安装）不能省。省了会得到这一串报错：

```
PS C:\Users\you> python -m bugfix
C:\...\Python315\python.exe: No module named bugfix
```

原因有两个，都会导致同一个报错：

1. **没装包**。`bugfix` 不是标准库，`python -m bugfix` 得能 import 到它。要么 `pip install -e .`，要么 `cd` 到仓库根再执行（当前目录在 `sys.path` 里）。
2. **`python` 不是 venv 里的那个**。上面那行 `Python315\python.exe` 是系统 Python，它不知道 `.venv` 里装了什么。要么用 `.venv/Scripts/python.exe`，要么先 `.venv\Scripts\activate`。

装好之后这三种写法等价，在**任意目录**都能跑：

```powershell
# PowerShell（Windows）
.venv\Scripts\activate                   # 之后 python 就是 venv 里那个
python -m bugfix --help

# 不 activate，直接用全路径
.venv/Scripts/python.exe -m bugfix --help
.venv/Scripts/bugfix.exe --help            # 同一个入口，装包时生成
```

`activate` 是最省事的：不激活的话，`python` 仍然是系统那个，还会报同一个错。

### 2. 装 skill

`build_params` 节点会去 `~/.agents/skills/picos-build-params/scripts/lookup_model.py` 查编译参数，查不到就**失败而不是猜**。仓库里带了一份：

```bash
# Linux / macOS
mkdir -p ~/.agents/skills
cp -r skills/picos-* ~/.agents/skills/

# Windows（PowerShell）
New-Item -ItemType Directory -Force "$HOME\.agents\skills"
Copy-Item skills\picos-* "$HOME\.agents\skills\" -Recurse -Force
```

装到别处也行，用环境变量指过去：`BUGFIX_SKILLS_DIR=/opt/skills`。

四个 skill 各管一段，都是**可以被 Agent 直接调用**的：

| skill | 干什么 | 谁用 |
|---|---|---|
| `picos-bug-analyzer` | 从 Bugzilla 取 bug、分析根因、提修复假设 | Agent（拿 `bug_input`） |
| `picos-bug-summary` | 按四段式出修复总结报告 | `summary` 节点的模板 |
| `picos-build-params` | 型号/平台名 → `run.sh`/`build.sh` 参数与镜像名 | `build_params` 节点 |
| `picos-env-configurer` | 下发 PicOS 配置、复现环境 | Agent（复现环节） |

> `picos-bug-analyzer` 的 Bugzilla 账号密码**不写死在仓库里**，从 `BUGZILLA_USER` / `BUGZILLA_PASS` 环境变量读。第一次用之前 export 一次。

### 3. 配环境参数

```bash
cp .env.example .env
```

`.env` 已被 `.gitignore` 排除。38 个键分七组：部署形态、编译机、被测设备、资产库、超时、重试等待、上限。逐项说明见 [docs/CONFIG.md](docs/CONFIG.md)。

**最少要改的是这几项**（编译机与设备的地址/账号）：

```bash
# 填你自己的机器，下面这些是占位符
BUGFIX_BUILD_HOST=build-host.example.internal
BUGFIX_BUILD_USER=builder
BUGFIX_BUILD_WORKDIR=/home/builder/repos/your-repo
BUGFIX_DEVICE_HOST=192.0.2.10
BUGFIX_DEVICE_USER=admin
BUGFIX_DEVICE_PASSWORD=
```

`definitions/bug_fix.yaml` 里的 `targets` **只有占位符**，真实地址不要写进仓库。两种放法：

```bash
cp definitions/targets.local.example.yaml definitions/targets.local.yaml   # 写地址/账号/密码
$EDITOR definitions/targets.local.yaml
```

或者用 `.env` 的 `BUGFIX_BUILD_*` / `BUGFIX_DEVICE_*`。优先级：`targets.local.yaml` / `$BUGFIX_TARGETS_OVERLAY` > `.env` > 定义里的占位符。

> 这两个文件都在 `.gitignore` 里。`git status` 看不到它们，`git add -A` 也不会带上——
> 这不是疏漏，是**故意的**：仓库要能被别人 clone 走，凭据一进去就得删库重建。

### 4. 起服务

```bash
# 只要 HTTP API + Web UI
.venv/Scripts/python.exe -m bugfix

# HTTP API + Web UI + MCP（MCP 挂在 /mcp，与 API 同端口）
.venv/Scripts/python.exe -m bugfix --mcp
```

打开 <http://127.0.0.1:8080> 就是控制台，MCP 端点是 <http://127.0.0.1:8080/mcp>。

起服务的位置不重要 —— 定义目录、库、产物目录的相对默认值都会**落到仓库根**，不会在 `C:\Users\xxx` 下新建一个空库：

```
INFO bugfix | 启动 bugfix: db=D:\\...\\bugfix.db definitions=D:\\...\\definitions ...
```

显式传 `--definitions` / `--db` 就按你给的算，不做猜测。

```bash
# 跑测试
.venv/Scripts/python.exe -m pytest tests/ -q
```

## 接入 Codex

平台对外只有 MCP，所以任何支持 stdio MCP 的客户端都能接。Codex 的接法是在 `~/.codex/config.toml` 里加一段：

```toml
[mcp_servers.bugfix]
# 用 venv 里的解释器绝对路径，不要靠 PATH —— GUI 进程解析 npx/shim 是最常见的失败原因
command = "D:\\dsh-workspace\\bug-workflow\\.venv\\Scripts\\python.exe"
args = ["-m", "bugfix.mcp.server", "--transport", "stdio"]
# cwd 必须是仓库根：`-m bugfix.mcp.server` 要能 import 到包，
# 而 .env（38 个运维参数）也是按 cwd 找的
cwd = "D:\\dsh-workspace\\bug-workflow"
# 一次 create_run / resume_run 会同步把工作流往前推进，包含连编译机跑 git、
# 连设备拉包。默认 60 秒不够。
tool_timeout_sec = 1800
```

Linux / macOS 上把 `command` 换成 `<repo>/.venv/bin/python`、路径分隔符换成正斜杠即可。

重启 Codex 后 `codex mcp list` 里能看到 `bugfix`，15 个工具可用：

| 工具 | 用途 |
|---|---|
| `bugfix_create_run` | 建 run（校验 `bug_input`），返回 `run_id` 与状态 |
| `bugfix_claim_agent_task` | 领待办任务，**返回体里带真的 `result_schema` 与 `instructions`** |
| `bugfix_submit_agent_result` | 交结果（按 schema 校验；不过返回 `accepted:false` 且**不消耗租约**） |
| `bugfix_heartbeat` | 长任务续租（默认租约 1800 秒） |
| `bugfix_get_run` | 看状态、节点执行记录、产物 |
| `bugfix_list_runs` | 列 run |
| `bugfix_pause_run` / `bugfix_resume_run` / `bugfix_cancel_run` | 暂停 / 恢复 / 取消 |
| `bugfix_get_logs` | 增量拉事件日志（带 `since_seq`） |
| `bugfix_list_artifacts` / `bugfix_read_artifact` | 列 / 读证据文件 |
| `bugfix_get_pending_human` / `bugfix_submit_human_action` | 看待办 / 处置（`approve` `reject` `provide_info` `skip_node` `retry_node`） |
| `bugfix_reload_definitions` | 重载 `definitions/*.yaml`（改完定义不必重启进程） |

用 DSH 的话更省事：`dsh-bundle/` 是一个现成的 bundle，`plugin_manager install_bundle` 装上即可，不用手写上面那段 TOML。详见 [dsh-bundle/README.md](dsh-bundle/README.md)。

### 一次典型的调用顺序

```
bugfix_create_run({bug_id, title, repo, device, topology, model})
  → status=WAITING_FOR_AGENT
bugfix_claim_agent_task("my-worker")
  → {task_id, claim_token, node_key: "analyze", result_schema: {...}, instructions: "..."}
  按 result_schema 写结果
bugfix_submit_agent_result(task_id, claim_token, result)
  → {accepted: true, next: {...}}      再领下一个（plan_fix → apply_fix）
  → 三个 agent 节点都交完后，平台自己跑 build → deploy → verify → regression → summary → handoff
  → 走到 build 时返回 status=WAITING_FOR_EXTERNAL：编译已提交到编译机后台，这次调用立刻返回
  → 之后每次 bugfix_advance_run / 调度心跳都会回探一次，编完了自动往下走；
    进程重启也没关系，任务还在编译机上跑，句柄存在 node_run.external_json 里
    隔几分钟 bugfix_get_run(run_id) 看一次，回到 RUNNING 就说明编完了
bugfix_get_run(run_id)                  → WAITING_FOR_REVIEW
bugfix_list_artifacts(run_id)           → 报告、补丁、构建产物、拓扑快照
```

### 完整走一遍：修一个 bug，用 dut3 验证

装上 MCP、把上一节的项目级提示词放进 `AGENTS.md` 之后，你只需要说这一句：

> 用 bug-workflow 修一下 bug 123456，仓库 `/home/builder/repos/your-repo`，用 dut3 验证。

底下发生的事（也是 Agent 会做的事）：

**第 1 步 · 补齐输入。** 从这句话里能拿到三个值，其余 Agent 会自己问或自己查：

| 你说了 | 落到哪里 |
|---|---|
| bug 123456 | `bug_id="123456"` |
| `/home/builder/repos/your-repo` | `repo`、`base_ref="main"` |
| 用 dut3 验证 | `device="dut3"` |

还需要 `topology`（dut3 的管理地址从这张表里查）与 `model`（查编译参数用）。前者的值是你自己那份拓扑文件的路径：仓库里的 `examples/lab_topology.example.yaml` 只是教数据结构的脱敏示例，**真实拓扑放仓库外**（`.gitignore` 里有 `examples/*.lab.yaml`，但更稳妥的是干脆别放进仓库目录）。后者是设备型号，交给 `picos-build-params` skill 查：

```markdown
本组的默认值：`topology` 用仓库外的 `/path/to/your/topology.yaml`；设备型号用
`model` 字段传（如 dut3 是 `S5860-48XMG-U`），平台会自己去 skill 查编译参数。
```

**第 2 步 · 建运行。**

```json
{
  "bug_id": "123456",
  "title": "<Bugzilla 上的标题>",
  "repo": "/home/builder/repos/your-repo",
  "base_ref": "main",
  "device": "dut3",
  "topology": "/path/to/your/topology.yaml",
  "model": "S5860-48XMG-U",
  "build_artifact_globs": ["build/*.bin"],
  "deploy_method": "pull",
  "deploy_dest": "/data/PicOS.bin",
  "deploy_verify_cmd": "cli -c 'show version'"
}
```

`build_command` 不用给 —— `build_params` 节点会查 skill 得到 `./build.sh s5860`。给了也可以，会跳过查表。

**第 3 步 · 三个 Agent 节点。** 平台把任务挂出来，Agent 依次领走：

```
analyze    → {root_cause, confidence, needs_repro, suspected_files, ...}
plan_fix   → {changes: [{file, intent, before, after}], risk, alternatives_rejected, side_effects}
apply_fix  → {applied, files_changed, committed: false}
```

每个节点的 `instructions` 和 `result_schema` 随 `claim` 一起下发，所以 Agent 不需要背格式。`analyze` 里如果把 `needs_repro` 置真，平台会先去跑复现、把观察结果交回来再分析一轮（最多 3 轮）。

`apply_fix` 改的是 worktree 里的代码，**不 commit**。

**第 4 步 · 平台自己往下跑。**

```
collect_diff → build_params → build → deploy → verify_fix → regression → report → summary → handoff
```

- `build` 在编译机上跑 `./build.sh s5860`。**全量约 3.5 小时**，会超过节点的 `timeout_sec`，见下文「已知限制」。
- `deploy` 让设备自己从 `source_url` 拉包；要真刷机就把 `upgrade_cmd` 也给了（`sudo upgrade /data/PicOS.bin`），平台会等设备重启回来再回读版本。
- `verify_fix` / `regression` 跑你给的测试命令，结果要能解析出 `=== N passed in Xs ===` 这样的汇总行。

**第 5 步 · 拿结果。**

```
bugfix_get_run(run_id)          → status=WAITING_FOR_REVIEW
bugfix_list_artifacts(run_id)   → 报告 / 补丁 / 构建产物 / 拓扑快照
```

`handoff` 节点的输出直接告诉你去哪儿提交：

```
workspace:     <repo>/.worktrees/bugfix-run_xxx
branch:        bugfix-run_xxx
base_commit:   191f32c84254c0c91c977b4852f4f0890f73caa3
patch_sha256:  3218a711...
```

进去 `git diff` 看一眼、跑一下测试、自己决定怎么提交。平台不碰你的 git 历史。

**第一次跑会慢在 `prepare_repo`。** 建 worktree 之后要把 `linux` 子模块克隆进来，
约 2.8 GB、五六分钟；之后再跑同一仓库就快了。这是 `git worktree` 不共享子模块导致的，
见 `docs/ISSUES.md` 的 ISSUE-WORKTREE-SUBMODULE-1。

> 这一遍真跑过两次：
>
> - `run_bdc53b5655f145ce`（旧）：前 7 节点全 SUCCEEDED，`apply_fix` 真改了
>   `pica/sif/mlag/mlag_mgr.cc`，`collect_diff` 算出 `+7/-1`；卡在 `build`（平台缺陷，已修）。
> - `run_ef83f7e8a318449f`（上面这份输入）：`intake` → `resolve_device`（查到 dut3
>   `192.0.2.23`、`arch=arm`、`S5860-48XMG-U`）→ `prepare_repo`（worktree
>   `bugfix-run_ef83f7e8a318449f`、子模块 `linux` 初始化成功）全通过，停在
>   `analyze` 等 Agent —— 输入校验通过、设备解析对、仓库能建，是这条链路目前能验证到的边界。

## 给 Agent 的提示词，以及怎么看进度

两件事常被问：怎么让 Codex / DSH 里的 Agent「知道有这个工作流、并且按它的规矩干活」；跑起来之后怎么知道卡在哪一步。

### 指令分三层，不要重复写

平台不是靠一段提示词驱动的。指令拆成三层，各管一件事：

| 层 | 谁给的 | 什么时候到 Agent 手上 | 内容 |
|---|---|---|---|
| **服务级** | 平台 | MCP `initialize` 握手时自动下发 | 「用 `bugfix_create_run` 建运行、用 `bugfix_claim_agent_task` 领任务、按 `instructions` 干活、按 `result_schema` 回传、长任务续租、不要 commit/push」 |
| **节点级** | `definitions/bug_fix.yaml` | `claim` 的返回体里，每个任务不同 | 这个节点具体要交什么（`analyze` 要根因和置信度，`apply_fix` 要改哪些文件、不许 commit） |
| **项目级** | 你写的 `AGENTS.md` | Agent 每次会话开始 | 本项目的额外约束：走哪个仓库、用哪几台设备、改之前先看什么 |

服务级原文在 `bugfix/mcp/server.py:158` 的 `server_instructions()`，Agent 一连上就有，**不必在提示词里复述**。节点级原文在 YAML 里，`claim` 时随任务一起给，**也不必写**。

你要写的只有项目级那一层 —— 也就是「这个组的规矩」。

### 项目级提示词（粘进 `AGENTS.md` 或 System Prompt）

下面是可直接用的最小版本。它只补充平台不知道的事：

```markdown
## 修 bug：用 bug-workflow 的 MCP

`bugfix` 这个 MCP server 是本项目的 bug 修复流水线。接到修 bug 的任务时：

1. **先确认输入齐了**：bug 号、代码仓库路径、要验证哪台设备（必须是拓扑里的名字，如 `dut3`）。
   缺哪个就问人，不要自己猜 —— 猜错仓库会改到别的分支，猜错设备会刷错机器。
2. **拉 bug 详情**用 `picos-bug-analyzer` skill，不要自己拼 Bugzilla URL。
3. **建运行**：`bugfix_create_run({bug_id, title, repo, device, topology, model, ...})`，
   字段清单见 `schemas/bug_fix_input.json`。
4. **循环**：`bugfix_claim_agent_task("codex")` → 按返回的 `instructions` 干活 →
   `bugfix_submit_agent_result(task_id, claim_token, result)`。
   领到 `null` 说明暂时没任务，等几秒再来；`submit` 返回 `accepted: false` 时
   按 `errors` 改结果重交（**不消耗租约**，不用重新领）。
5. **一直循环到** `bugfix_get_run(run_id)["status"]` 不再是 `WAITING_FOR_AGENT`。

硬性约束：

- 不要 commit / push / merge。改动留在 worktree 里，人来看。
- 不要绕过引擎去连设备。要上机就走工作流里的节点（`reproduce` / `verify_fix`），
  直接连会绕开设备锁，两个 bug 撞同一台机器时结果不可信。
- 一个节点的活超过 25 分钟，中途调一次 `bugfix_heartbeat`，否则租约（1800 秒）过期，
  任务会被别的 worker 领走，你的提交会返回 `STALE_CLAIM`。
- `result_schema` 里的字段和类型照抄，别自己加同义字段。校验不过时错误信息会指出
  具体是 `$.confidence` 还是 `$.changes`。
- 报告里的「未验证」要如实写。没有复现证据不要说「已修复」。
```

DSH 用户放项目根的 `AGENTS.md`；Codex 用户放 `<repo>/AGENTS.md` 或 `~/.codex/AGENTS.md`。

装好之后，日常只需要说一句：

> 用 bug-workflow 修一下 bug 123456，仓库 `/home/builder/repos/your-repo`，用 dut3 验证。

Agent 会自己走完建运行 → 领任务 → 改代码 → 等平台编译部署 → 交结果。它不需要你教流程，流程在平台上。

### 怎么看工作到哪一步了

三个入口看的是同一份状态。

**1. Web 控制台（最直观）**

```bash
.venv/Scripts/python.exe -m bugfix          # 默认 127.0.0.1:8080
.venv/Scripts/python.exe -m bugfix --port 8090
```

选中一个 run，中间那排方块就是节点进度，按执行顺序排开：

```
[intake SUCCEEDED] [resolve_device SUCCEEDED] [prepare_repo SUCCEEDED]
[analyze SUCCEEDED] [reproduce SKIPPED] [plan_fix SUCCEEDED]
[apply_fix WAITING_AGENT] ...
```

绿=SUCCEEDED，蓝=RUNNING，红=FAILED，灰=SKIPPED，黄=WAITING_AGENT。同一个节点出现多次时方块上带 `r1`（第几轮循环）和 `a1`（第几次重试）—— `analyze` 同时出现 `r0` 和 `r1` 说明分析↔复现循环跑了第二轮；`build` 出现 `a0` 和 `a1` 说明第一次编译失败后重试过。

下方同时有事件日志（增量拉取）和产物列表（报告、补丁、构建产物）。控制台是纯静态页 + 原生 fetch，刷新页面等于重新拉一次真实状态，不会显示陈旧数据。

**2. 命令行（脚本里用）**

```bash
curl -s http://127.0.0.1:8080/api/runs | jq '.runs[] | {id, status, current_node}'
curl -s http://127.0.0.1:8080/api/runs/<run_id> | jq '{status, current_node, nodes: [.node_runs[] | {node_key, status, iteration, attempt}]}'
```

`node_runs` 是**完整**执行记录，含跳过与重试的每一轮，判断进度以它为准。

**3. Agent 侧（MCP）**

```python
bugfix_get_run(run_id)
# → {status, current_node, nodes: [{node_key, status, iteration, attempt,
#     started_at, ended_at, duration_ms, output, error}], artifacts: [...]}

bugfix_get_logs(run_id, since_seq=0)   # 增量拉事件；用返回的 next_seq 接着拉
bugfix_list_runs()                     # 忘了 run_id 时先列出来
```

### `current_node` 不能单独当进度用

这条容易误解，单独说：**`current_node` 在不同状态下含义不一样**。

| run 状态 | `current_node` 指什么 |
|---|---|
| `PENDING` | `null`，还没开始 |
| `RUNNING` | **刚执行完**的那个节点（正在跑的是它的下一个） |
| `WAITING_FOR_AGENT` | **正在等 Agent 处理**的那个节点，也就是你要领的任务 |
| `WAITING_FOR_EXTERNAL` | **在目标机后台跑**的那个节点（目前只有 `build`）；任务与平台进程解耦，重启后按句柄回探接着等 |
| `WAITING_FOR_HUMAN` | **卡住**的那个节点（门禁失败 / 等人判断） |
| `WAITING_FOR_REVIEW` | 最后执行完的节点 |
| `FAILED` | 失败的节点 |

根因在实现上：节点成功后 `_advance_pc()` 把指针设成「已执行完的节点」；而派发 Agent 任务、以及失败时，又把指针设成「当前那个节点」。所以除了 `RUNNING`，其余状态它都指「你该看的那个节点」，唯独 `RUNNING` 时它指向**上一个**。

**要看准确进度就看 `node_runs` / `nodes` 列表**：最后一条 `SUCCEEDED` 之后的那个就是正在跑的；最后一条是 `FAILED` 且 run 也 `FAILED`，那就是卡住的地方。

### 卡住时先看这三处

1. `status == WAITING_FOR_HUMAN` → `bugfix_get_pending_human()` 看要你做什么，用 `bugfix_submit_human_action` 处置（`approve` / `reject` / `provide_info` / `skip_node` / `retry_node`）。
2. 最后一条 node_run 的 `error.message` —— 通常是能力层的具体原因（设备连不上、命令被拒、产物 glob 没匹配到）。
3. `bugfix_get_logs` 里该节点的事件，比 `error.message` 多一层上下文。

三种常见卡点：

| 现象 | 原因 | 怎么办 |
|---|---|---|
| `build` 长时间停在 `WAITING_FOR_EXTERNAL` | 编译本身要 2~5 小时，这是正常等待 | 看该节点 `output.log_path` 指向的日志是否还在增长；超过节点 `timeout_sec`（6 小时）才会判 `BUILD_TIMEOUT` |
| `WAITING_FOR_HUMAN` + `VERSION_MISMATCH` | 设备回读版本与 `expect_version` 不符 | 看 `output.version_candidates` 里设备实际跑的是什么；刷错平台就是这样暴露的 |
| `DEVICE_BUSY` | 另一个 run 占着同一台机器 | 等它结束，或确认那个 run 是不是卡死了；同一时间只跑一个 bug |

## 需要填哪些参数

### 每次运行都要给的（`bug_input`）

入口只强制 `bug_id` 与 `title`，其余按需。要跑完整链路，通常要给全这些：

| 字段 | 必填 | 说明 | 示例 |
|---|---|---|---|
| `bug_id` | ✅ | Bugzilla 缺陷号 | `"123456"` |
| `title` | ✅ | 缺陷标题 | `"<Bugzilla 上的标题>"` |
| `description` | | 缺陷正文 | |
| `component` | | Bugzilla Component，影响分析路由 | `"MLAG"` |
| `version` | | 发现版本 | `"main"` |
| `repo` | | 代码仓库路径（编译机上的绝对路径） | `"/home/builder/repos/your-repo"` |
| `base_ref` | | 从哪个 ref 建 worktree | `"main"` |
| `device` | | 要验证哪台设备，**必须与拓扑里 `devices[].name` 完全一致** | `"dut3"` |
| `topology` | | 拓扑文件路径（YAML/JSON），**真实拓扑别放进仓库** | `"examples/lab_topology.example.yaml"` |
| `model` | | 设备型号，查构建参数用 | `"S5860-48XMG-U"` |
| `platform` | | 直接给 `build.sh` 平台名（与 `model` 二选一，`platform` 优先） | `"s5860"` |
| `build_command` | | 编译命令。给了就不查 skill | `"./build.sh s5860"` |
| `build_artifact_globs` | | 产物 glob | `["build/*.bin"]` |
| `deploy_method` | | `pull`（默认）/ `tftp` / `scp` / `usb` / `local` / `manual` | `"pull"` |
| `source_url` | | `pull` 时设备下载的地址 | `"sftp://user@build-host.example.internal/home/user/pkgs/PicOS.bin"` |
| `deploy_dest` | | 落点（除 tftp 外必填），含义随 method 变 | `"/data/PicOS.bin"` |
| `upgrade_cmd` | | 给了才真刷机 | `"sudo upgrade /data/PicOS.bin"` |
| `deploy_verify_cmd` | | 回读版本的命令 | `"cli -c 'show version'"` |
| `expect_version` | | 期望版本，按 `Software Version :` 后的值**按段比较** | `"9.8.7-bugfix-run_xxx-EC1/191f32c842"` |
| `verify_suite` | | 验证命令，**必须是能直接执行的命令** | `"pytest tests/ -q"` |
| `regression_suite` | | 回归命令，同上（写 `smoke` 会报 `MISSING_SUITE`） | `"pytest tests/ -q"` |
| `device_host` | | 手填设备 IP，不用 `topology` 时给 | `"192.0.2.23"` |
| `platform_cache` | | `auto`（默认）/ `always` / `never`，换平台时清 `build/` 缓存 | `"always"` |
| `preflight_busy` | | `auto`（默认）/ `off`，起编译前是否检查本工作区已有编译在跑 | `"off"` |
| `extra` | | 透传给能力的附加字段 | |

完整定义见 [schemas/bug_fix_input.json](schemas/bug_fix_input.json)，样例见 [examples/bug_input_22012.json](examples/bug_input_22012.json)。

### 一次性配好的（`.env` / `targets`）

| 项 | 在哪 | 说明 |
|---|---|---|
| 编译机地址/账号/仓库根 | `.env` 的 `BUGFIX_BUILD_*` 或 `definitions/bug_fix.yaml` 的 `targets.code_linux` | 已写入本实验室实际值 |
| 设备地址/账号/登录方式 | `.env` 的 `BUGFIX_DEVICE_*` 或 `targets.device_picos` | `login_shell` 必须 `plain` |
| 每台设备各自的密码 | `targets.device_picos.extra.device_credentials` | 6 台同型号但密码不同 |
| 各类超时与重试 | `.env` 的 `BUGFIX_*_TIMEOUT_SEC` / `_MAX_ATTEMPTS` / `_BACKOFF_SEC` | |
| 资产库路径 | `.env` 的 `BUGFIX_TOPOLOGY` | 指向拓扑文件 |
| 技能目录 | `BUGFIX_SKILLS_DIR` | 默认 `~/.agents/skills` |

## 关键设计

| 问题 | 选择 | 为什么 |
|---|---|---|
| 调度模型 | 引擎挂起 → Agent 主动拉任务 | Agent 可能一整天不在线，主流 workflow 引擎「引擎推给在线 worker」的模型对不上 |
| 状态存储 | SQLite（WAL）+ 追加写事件日志 | 单人单机够用，不引 Kafka/PG；事件日志让断连后可恢复 |
| 拿任务的方式 | 拉取 + 租约 + claim_token | Agent 断线重连能接着说；迟到的提交用 token 挡住 |
| 代码隔离 | `git worktree`，不用切分支 | 不打扰当前工作区，多个 bug 可并行 |
| 设备独占 | 节点声明 `device` 就抢悲观锁，执行期心跳续租 | 实验室交换机有限，两个 bug 同时上机互相干扰，验证结果不可信（设计 §1.8） |
| 执行代理 | 系统 `ssh`，kind 只有 local / ssh | 复用 `~/.ssh/config`，平台不把凭据写进日志 |
| Agent 结果 | 必须过 JSON Schema，且**交付时把 schema 一起给 Agent** | 「看起来修好了」不算结果；schema 只在校验方手里是最难自查的失败 |
| 通过判定 | verdict==pass + 证据 sha256 校验一致 + 必需证据类型齐全 | 缺一即 undetermined，不放行 |
| 表达式 | 自研白名单求值器 | 定义文件可能来自非受信来源，不能有任意代码执行 |
| 凭据 | `.env` / `targets.local.yaml`，日志与库里的参数按 key 名脱敏 | 同组共用设备，但密码不该进 git 历史 |

## 已知限制

- **真编译很慢**：全量 `./build.sh s5860` 实测 2~5 小时。`build` 节点已经是异步的（`definitions/bug_fix.yaml:280` 声明 `background: true`）：能力在目标机后台起，句柄落库，run 转 `WAITING_FOR_EXTERNAL`，调度心跳按句柄里的 `next_poll_at` 回探（间隔 5s 起、逐次翻倍到 300s），编完自动接着往下走，不需要人守着，也不再需要人工 `skip_node` 越过它。节点 `timeout_sec` 已放到 21600（6 小时，`definitions/bug_fix.yaml:283`）。**仍未根治的是上限本身**：清掉缓存后重编全部平台之类的场景可能超过 6 小时，那时仍会判 `BUILD_TIMEOUT`——见 `docs/ISSUES.md` 的 `ISSUE-BUILD-LONG-TASK-1` 方向 2/3（共享构建缓存 / 只编子树）。
- **一次只跑一个 bug**：设备锁是全局的，同一条设备不能被两个 run 同时占。
- **不自动刷机**：`deploy` 默认只把包落到设备上；给了 `upgrade_cmd` 才会刷，刷机会重启设备、断开 ssh，平台最多等 `reconnect_attempts × reconnect_wait_sec`（默认 30 分钟）。
- **刷机不会清配置**：`/pica/config` 在 ubi 分区上，`upgrade` 只换 rootfs。

## 开发

```bash
.venv/Scripts/python.exe -m pytest tests/ -q          # 1174 个用例
.venv/Scripts/python.exe tools/gen_env_docs.py        # 改了 PARAM_SPECS 后重新生成 .env.example / docs/CONFIG.md
.venv/Scripts/python.exe tools/gen_env_docs.py --check  # 只检查是否漂移
python tools/check_no_internal_ids.py                 # 提交前扫凭据
```

`tools/check_no_internal_ids.py` 只拦**凭据**（GitLab/GitHub 令牌、私钥、AWS key），**不拦内网 IP** —— 本仓库只在内网用，地址按实际写是刻意的。要启用 pre-commit 钩子：

```bash
git config core.hooksPath .githooks
```

改代码的约定：注释写一行说清「为什么」，不复述代码在做什么。冻结层（`docs/TEAM_SPEC.md:44-53`）改动前先看那份文档。
