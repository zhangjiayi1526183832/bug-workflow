# 团队实现规范（并行开发必读）

> 本文件是并行开发期间的**唯一协作契约**。设计依据是
> `Bug_Fix工作流_V1.1_设计补全.md`，但那份文档描述的是「要什么」，
> 本文件描述的是「已经有什么、你只能怎么用」。

## 0. 环境

```bash
cd D:/dsh-workspace/bug-workflow                     # Windows 侧 ops_bash 可用
.venv/Scripts/python.exe -m pytest tests/unit -q     # 跑单测
.venv/Scripts/python.exe -c "import bugfix.runtime"  # 快速语法检查
```

- 解释器固定：`.venv/Scripts/python.exe`（Python 3.12.13）
- 已装：fastapi / uvicorn / pytest / pytest-asyncio / pyyaml / httpx / mcp / jinja2
- 需要新依赖时**先问 lead**，不要自己 `uv pip install`（会和其他人的环境打架）

> **Windows 侧执行的两个坑**（2026-11-25 实测，避免再踩）：
> 1. 本机 `bash.exe`（MSYS winuxcmd 5.2.21）被 `subprocess` 以 **argv** 方式调用时，
>    多语句脚本会失真（`a=1; echo $a` 输出空、`for` 循环变量为空、glob 不展开）。
>    同样的脚本改走 **stdin** 就正常。所以不要在单测里依赖「真 bash 跑多语句脚本」，
>    执行通道一律用假 runner 替换（见 `tests/unit/test_capabilities_a.py` 的 `FakeRunner`）。
> 2. 能力节点里的 `bash` 来自 `.dsh` 自带的 winuxcmd，**没有 `make`**；
>    POSIX 路径要用 `/mnt/d/...` 形式，`D:\...` 当 cwd 不可用。

## 1. 目录职责（谁写哪里，不要越界）

| 路径 | 负责 | 说明 |
|---|---|---|
| `bugfix/contracts.py` | lead | **冻结**。所有人不得修改 |
| `bugfix/db/schema.sql` | lead | **冻结** |
| `bugfix/db/store.py` | lead | **冻结**。需要新方法先找 lead |
| `bugfix/engine/*` | lead | **冻结** |
| `bugfix/runtime.py` | lead | **冻结** |
| `bugfix/capabilities/_exec.py` | lead | **冻结**（ShellRunner 基座） |
| `bugfix/capabilities/registry.py` | lead | **冻结** |
| `bugfix/capabilities/git.py` | agent A | 新建 |
| `bugfix/capabilities/build.py` | agent A | 新建 |
| `bugfix/capabilities/deploy.py` | agent A | 新建 |
| `bugfix/capabilities/test.py` | agent A | 新建 |
| `bugfix/capabilities/artifact.py` | agent A | 新建 |
| `bugfix/capabilities/report.py` | agent A | 新建 |
| `bugfix/capabilities/intake.py` | agent A | 新建 |
| `bugfix/capabilities/net.py` | agent B | 新建 |
| `bugfix/capabilities/diag.py` | agent B | 新建 |
| `bugfix/capabilities/repro.py` | agent B | 新建 |
| `bugfix/capabilities/validation.py` | agent B | 新建 |
| `bugfix/mcp/server.py` | agent C | 新建 |
| `bugfix/mcp/tools.py` | agent C | 新建 |
| `bugfix/api/app.py` | agent D | 新建 |
| `bugfix/api/static/index.html` | agent D | 新建 |
| `bugfix/__main__.py` | agent D | 新建 |
| `definitions/bug_fix.yaml` | lead | 新建 |
| `schemas/*.json` | lead | 新建 |
| `report/bug_fix.md` | lead | 新建 |
| `tests/unit/test_<你的模块>.py` | 各自 | 命名带模块名，避免撞车 |
| `tests/integration/test_e2e.py` | agent E | 新建 |

**冲突禁令**：任何人不得编辑上表中标记为「冻结」的文件，也不得编辑别人的文件。发现冻结文件有 bug，写进 `docs/ISSUES.md` 并在报告里说明，由 lead 修。

## 2. 你已有的接口（照抄，不要重新发明）

### 2.1 能力契约

```python
from bugfix.contracts import (
    CapabilityContext, CapabilityResult, CapabilityError, EvidenceRef, EvidenceType,
)
from bugfix.capabilities.registry import BaseCapability, register
```

`CapabilityContext` 字段（都可用）：
```
run_id, node_run_id, node_key, iteration, attempt, idempotency_key,
artifact_dir: Path, workdir: str|None, log: Callable[[str,str],None], context: dict
```
`context` 里有：`{"nodes": <上游输出>, "inputs": <bug_input>, "target": TargetDef|None}`。

`CapabilityResult`：
```python
CapabilityResult(
    ok: bool,
    summary: str,
    outputs: dict = {},
    evidence: list[EvidenceRef] = [],
    exit_code: int|None = None,
    error: CapabilityError|None = None,
)
# 失败快捷构造：
CapabilityResult.failure("CODE", "message", retryable=False, exit_code=1, **details)
```

**返回值规矩**：
- `ok=True` 且 `exit_code in (None, 0)` 才算成功。引擎会再判一次，别指望蒙过去。
- 失败必须给 `error=CapabilityError(code, message, retryable)`。`retryable` 决定引擎是否重试。
- `evidence` 里的 `EvidenceRef.artifact_id` **留空字符串**，路径信息放 `meta`（见下）。

### 2.2 保存产物

继承 `BaseCapability`，用现成方法：

```python
class MyCap(BaseCapability):
    name = "my.cap"

    def run(self, ctx, params):
        ev = self.save_text(
            ctx, "build.log", log_text,
            EvidenceType.LOG, summary="编译输出",
            meta={"node": "build"},
        )
        return CapabilityResult(ok=True, summary="编译通过",
                                outputs={"log": ev.meta["rel_path"]},
                                evidence=[ev])
```

`save_text` / `save_bytes` 会自动：写 `artifacts/<run_id>/<node_run_id>/<safe_name>`、
算 sha256、返回带 `meta={"rel_path","sha256","bytes","name"}` 的 EvidenceRef。
**不要自己写文件路径，不要自己算 sha256，不要碰数据库。**

### 2.3 执行命令

引擎会把 `ShellRunner` 注入到 `params["__runner__"]`：

```python
def run(self, ctx, params):
    runner = params["__runner__"]      # ShellRunner 实例，已绑定 target
    r = runner.run("make -j4", timeout=1800, workdir="/home/dev/repo")
    if not r.ok:
        return CapabilityResult.failure("BUILD_FAILED", r.tail(), retryable=True,
                                        exit_code=r.exit_code)
```

`ExecResult` 字段：`command, exit_code, stdout, stderr, duration_ms, timed_out, truncated, target_key`
方法：`.ok`（bool）、`.combined()`、`.tail(n=4000)`。
超时 exit_code 固定 124。

`ShellRunner` 还有：`.read_file(remote_path) -> str`、`.put_file(local, remote_path)`、
`.get_file(remote, local)`、`.check_connectivity() -> (bool, str)`。

**能力拿不到 runner 时**（比如 `params` 里没有）必须自己新建：
```python
from bugfix.capabilities._exec import ShellRunner
runner = params.get("__runner__") or ShellRunner(target, default_timeout=1800)
```

### 2.4 注册

模块末尾：
```python
register(MyCap())
```
`bugfix/capabilities/__init__.py` 会自动发现并导入所有非 `_` 开头的模块，
**不需要改任何 `__init__.py`**。

## 3. 硬性规则（违反导致拒绝合入）

1. **一个结论一个出处**。能力返回的 `summary` 里不能出现没证据的断言。凡是"通过/失败"的判断，必须同时给出 artifact。
2. **不写数据库**。能力层只返回 `CapabilityResult`；入库、回填 `artifact_id` 由引擎做。
3. **不 commit / push / merge**。V1 §14 明令禁止。git 能力只读。
4. **不硬编码环境**。主机、路径、命令来自 `params` 或 `TargetDef`，不写死 IP / 用户名 / 路径。
5. **不吞异常**。能力内部可捕获具体异常转成 `CapabilityResult.failure(...)`，但绝不允许 `except Exception: pass`。
6. **超时必须能生效**。所有外部命令调用都要传 `timeout=`。
7. **中文注释、英文标识符**。注释说明"为什么"，不复述代码。
8. **每个能力至少一个单测**，放在 `tests/unit/test_<模块名>.py`，用 `tmp_path` 造临时目录，**不允许连真机 / 不要求 ssh**。

## 4. 交付前自检

```bash
cd /mnt/d/dsh-workspace/bug-workflow
.venv/Scripts/python.exe -m pytest tests/unit -q                    # 必须全绿
.venv/Scripts/python.exe -c "from bugfix.capabilities import list_capabilities; print(list_capabilities())"
```
最后一条命令的输出里必须能看到你实现的能力名。
## 5. 现有的 YAML 定义（节点与能力名对应关系）

见 `definitions/bug_fix.yaml`。你的能力名必须和里面 `capability:` 字段完全一致，
否则加载时 `RegistryError`。

**当前是一份 17 节点的定义**（`definitions/bug_fix.yaml`，`nodes:` 下 17 项），
其中 14 个节点挂了 `capability:`（`test.run` 被 `verify_fix` 与 `regression` 共用，
所以是不同的 13 个能力名），另有 3 个是纯 Agent 节点（`analyze` / `plan_fix` /
`apply_fix`，靠 `instructions` 交给人或模型，没有 `capability:`）：

| # | 节点 | 能力 | 备注 |
| --- | --- | --- | --- |
| 1 | `intake` | `intake.normalize` | `input_from: normalized_inputs` 把归一结果写回 `bug_input` |
| 2 | `resolve_device` | `inventory.get` | |
| 3 | `prepare_repo` | `git.prepare_workspace` | |
| 4 | `analyze` | — | Agent 节点 |
| 5 | `reproduce` | `repro.run` | |
| 6 | `plan_fix` | — | Agent 节点 |
| 7 | `apply_fix` | — | Agent 节点 |
| 8 | `collect_diff` | `git.diff` | |
| 9 | `build_params` | `build.params` | |
| 10 | `build` | `build.run` | `background: true`，run 转 `WAITING_FOR_EXTERNAL` |
| 11 | `deploy` | `deploy.run` | |
| 12 | `capture_initial_config` | `switch.picos` | 只读抓基线；`on_exhausted: continue` |
| 13 | `verify_fix` | `test.run` | |
| 14 | `regression` | `test.run` | |
| 15 | `report` | `report.generate` | |
| 16 | `summary` | `report.summary` | |
| 17 | `handoff` | `handoff.report` | |

所以**必须实现（被当前定义实际调用）的 13 个能力**是：

```
intake.normalize
inventory.get
git.prepare_workspace
repro.run
git.diff
build.params
build.run
deploy.run
test.run
report.generate
report.summary
handoff.report
switch.picos
```

注册表里另有 17 个能力没有生产调用方，属于「能力可独立调用」（V1.1 §11-4）的
示例或留给后续节点用。以 `list_capabilities()` 的实际输出为准（当前共 30 个），
不要照抄本节快照：

```
artifact.get          artifact.put          artifact.verify
diag.collect          git.list_changed      git.status
inventory.find        inventory.for_arch    inventory.load
inventory.validate    net.capture           net.exec
net.show              switch.configure      switch.gdb
switch.snapshot       validation.evaluate
```

查当前值：

```bash
.venv/Scripts/python.exe -c "from bugfix.capabilities import list_capabilities; print(list_capabilities())"
```

注：`validation.evaluate` 目前仍无生产调用方，其判定已委托 `engine/gates.py` 的
`evaluate_gate`，不再自成一派。`git.diff` 自 V1.1 起由 `collect_diff` 节点实际
使用（见上表第 8 行），已从「可选参考」移入必需清单。
