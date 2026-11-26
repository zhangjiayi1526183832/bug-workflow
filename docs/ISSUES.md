# 冻结层问题登记

> 依据 `docs/TEAM_SPEC.md:53`：冻结文件里的 bug 不由发现者修改，登记在这里由 lead 决定。
> 每条包含：位置、复现方式、实际报错、建议修法、发现者的绕行方式。

---

## ISSUE-API-1：`Runtime.pending_human()` 把字符串传给 `Store.list_runs()`

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:221` |
| 严重度 | 高（`/api/pending-human` 全局查询直接 500；`recover()` 之后的待人工队列不可用） |
| 发现者 | api-ui（task-4） |
| 状态 | **已由 lead 修复**（`Store.list_runs` 现接受 `RunStatus | str | None`，`runtime.py` 调用点改传枚举） |

**代码**

```python
# bugfix/runtime.py:218-223
def pending_human(self, run_id: str | None = None) -> list[dict[str, Any]]:
    if run_id:
        return self.store.list_human_actions(run_id)
    out: list[dict[str, Any]] = []
    for run in self.store.list_runs(status=RunStatus.WAITING_FOR_HUMAN.value, limit=50):
        ...
```

**契约**

```python
# bugfix/db/store.py:349 —— 形参声明为枚举
def list_runs(self, status: RunStatus | None = None, limit: int = 20) -> list[dict[str, Any]]:
    ...
    (status.value, limit),   # ← 第 349 行，字符串没有 .value
```

**复现**

```python
from bugfix.runtime import Runtime
rt = Runtime("t.db", "./definitions", "./artifacts")
rt.pending_human()          # 无参调用
```

**实际报错**

```
File "bugfix/runtime.py", line 221, in pending_human
    for run in self.store.list_runs(status=RunStatus.WAITING_FOR_HUMAN.value, limit=50):
File "bugfix/db/store.py", line 349, in list_runs
    (status.value, limit),
AttributeError: 'str' object has no attribute 'value'
```

**建议修法**：`bugfix/runtime.py:221` 去掉 `.value`，传枚举 `RunStatus.WAITING_FOR_HUMAN`。

**lead 的修法（已落地）**：`bugfix/db/store.py` 的 `list_runs()` 改为接受
`RunStatus | str | None`，内部 `status_value = status.value if isinstance(status, RunStatus) else status`，
两条调用点同时去掉 `.value`。回归测试见 `tests/unit/test_frozen_fixes.py`。

**api-ui 的临时绕行（已随修复删除）**：曾用 `collect_pending_human()` 自己拼
`store.list_runs(...)` + `store.list_human_actions()`；现在 `bugfix/api/app.py` 直接调
`runtime.pending_human()`。

---

## ISSUE-API-2：`Runtime.tick()` 把字符串传给 `Store.list_runs()`，每次心跳必抛

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:299` |
| 严重度 | 高（Scheduler 每 5s 抛一次异常；`tick()` 的推进逻辑**完全失效**，靠它推进的 run 永远不动） |
| 发现者 | api-ui（task-4） |
| 状态 | **已由 lead 修复**（`Store.list_runs` 现接受 `RunStatus | str | None`，`runtime.py` 调用点改传枚举） |

**代码**

```python
# bugfix/runtime.py:294-304
def tick(self) -> list[RunOutcome]:
    """调度器一次心跳：推进所有 RUNNING 的 run，并清理过期租约。"""
    self.store.sweep_expired_locks()
    outcomes: list[RunOutcome] = []
    for run in self.store.list_runs(status=RunStatus.RUNNING.value, limit=50):
        try:
            outcomes.append(self.advance_run(run["id"]))
        except Exception:
            log.exception("推进 run %s 失败", run["id"])
    return outcomes
```

与 ISSUE-API-1 同源：`.value` 多传了一层。注意 `sweep_expired_locks()` 在循环
之前，所以租约清理仍然生效，只有「推进 RUNNING run」这半截失效。

**复现**：起服务跑满 5 秒（默认调度间隔），日志反复出现：

```
ERROR bugfix.api | 调度心跳失败
Traceback (most recent call last):
  File "bugfix/api/app.py", line 161, in run
    self._runtime.tick()
  File "bugfix/runtime.py", line 299, in tick
    for run in self.store.list_runs(status=RunStatus.RUNNING.value, limit=50):
  File "bugfix/db/store.py", line 349, in list_runs
    (status.value, limit),
AttributeError: 'str' object has no attribute 'value'
```

**建议修法**：`bugfix/runtime.py:299` 去掉 `.value`，传 `RunStatus.RUNNING`。

**lead 的修法（已落地）**：与 ISSUE-API-1 同一处改动，`list_runs` 兼容字符串后
`tick()` 改为传枚举。回归测试 `tests/unit/test_frozen_fixes.py`。

**api-ui 的临时绕行（已随修复删除）**：曾新增 `safe_tick(runtime)` 按原语义重做心跳。
修复后 `SchedulerThread` 已改回直接调 `runtime.tick()`，`safe_tick` 已从
`bugfix/api/app.py` 删除。

---

## ISSUE-API-3：`Runtime.pending_human(run_id)` 的语义与命名不符

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:218-219` |
| 严重度 | 中（不会崩，但「待处理队列」会混进大量已处理的历史动作） |
| 发现者 | api-ui（task-4） |
| 状态 | **已由 lead 修复**（`Runtime.pending_human()` 改为只看 WAITING_FOR_HUMAN；新增 `Runtime.list_human_actions()` 查历史） |

**问题**

```python
def pending_human(self, run_id: str | None = None) -> list[dict[str, Any]]:
    if run_id:
        return self.store.list_human_actions(run_id)   # ← 该 run 的「全部历史动作」
```

`list_human_actions()` 是 `SELECT * FROM human_action WHERE run_id = ?`
（`bugfix/db/store.py:851-857`），没有 `resolved` / `pending` 过滤条件。
所以 `pending_human("run_x")` 返回的是「这个 run 曾经提交过的所有人工动作」，
不是「当前等待处理的项」。全局分支同样如此——它把 WAITING_FOR_HUMAN 状态下
run 的全部历史动作都摊平返回。

本次实现里 `human_action` 表没有「已处理」标记，无法区分；API 层采取的语义是：

- 只有 **run 状态 == `WAITING_FOR_HUMAN`** 的动作算「待人工介入」；
- 其它状态下的历史动作默认不返回，要看得显式传 `include_history=true`。

**lead 的修法（已落地）**：`Runtime.pending_human()` 两条分支都只覆盖
`WAITING_FOR_HUMAN` 的 run；新增独立的 `Runtime.list_human_actions(run_id)` 查历史。

**api-ui 的最终实现**：`bugfix/api/app.py` 直接调 `runtime.pending_human()`；
`/api/pending-human?run_id=X&include_history=true` 走 `runtime.list_human_actions(X)`。

---

## ISSUE-API-4：`pending_human(run_id)` 不回填 `run_id`，与全局分支返回结构不一致

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:218-225` |
| 严重度 | 低（调用方需自己补字段，容易漏） |
| 发现者 | api-ui（task-4） |
| 状态 | **已由 lead 修复**（两条分支都回填 `run_id`） |

**问题**：同一个方法，两条分支返回的 dict 结构不同：

```python
if run_id:
    return self.store.list_human_actions(run_id)                     # 无 run_id 键
...
out.append({**h, "run_id": run["id"]})                               # 有 run_id 键
```

调用方若写 `item["run_id"]`，按 run_id 查询时会 `KeyError`。

**lead 的修法（已落地）**：两条分支结构统一，都带 `run_id` 键。

**api-ui 的临时绕行（已随修复删除）**：曾在 `collect_pending_human()` 里
`setdefault("run_id", run_id)` 补齐。

---

## ISSUE-API-5：`human_action.payload` 存取类型不对称（字符串 vs 对象）

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/db/store.py:838`（写）/ `bugfix/db/store.py:851-857`（读） |
| 严重度 | 低（不会崩，但 API 消费者会拿到双重编码的 JSON） |
| 发现者 | api-ui（task-4） |
| 状态 | **已由 lead 修复**（`Store.list_human_actions()` 现在 `json.loads` 反序列化 `payload`） |

`add_human_action()` 写入时 `json.dumps(payload or {}, ensure_ascii=False)` 存成
**字符串**，而 `list_human_actions()` 只是 `dict(r)`，没有反序列化。对比同一模块里
`get_run()` 会解 `bug_input_json` / `context_json` / `loop_state_json` / `error_json`，
`list_events()` 会解 `payload`——唯独 `human_action.payload` 没解。

结果：API 若直接把行返回给前端，`payload` 是一个 JSON **字符串**而不是对象，
前端要二次 `JSON.parse`。

**lead 的修法（已落地）**：`Store.list_human_actions()` 现在对 `payload` 做
`json.loads`，与 `get_run()` / `list_events()` 的处理方式对齐；脏数据落 `{"_raw": raw}`。

**api-ui 的临时绕行（已随修复删除）**：曾用 `_decode_payload()` 在 API 层解码。

---

# 状态更新（lead，2026-11-24 17:30）

**ISSUE-API-1 ~ 5 全部已修**，改动落在冻结层本身，不在调用方绕行。

| Issue | 修法 | 位置 |
| --- | --- | --- |
| API-1/2 | `list_runs()` 形参改 `RunStatus \| str \| None`，内部归一化；Runtime 两处调用点改传枚举 | `bugfix/db/store.py:341`、`bugfix/runtime.py:221,299` |
| API-3/4 | `pending_human(run_id)` 只覆盖 `WAITING_FOR_HUMAN` 的 run，两条分支都带 `run_id`；新增 `Runtime.list_human_actions()` 查历史 | `bugfix/runtime.py` 人工干预小节 |
| API-5 | `list_human_actions()` 反序列化 `payload`；非法 JSON 保留为 `{"_raw": ...}` 不静默吞掉 | `bugfix/db/store.py` 人工介入小节 |

回归测试：`tests/unit/test_frozen_fixes.py`（10 条，每条对应一个 issue 编号，修复后不删）。

调用方可以撤掉绕行代码。API 层撤回方式见给 api-ui 的说明：
`safe_tick()` / `collect_pending_human()` 里的 store 直连删掉，改回 `runtime.tick()` / `runtime.pending_human()`。


---

## ISSUE-MCP-1：`Engine._run_gate()` 固定 attempt=0，门禁节点「重试」必撞 UNIQUE 约束

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/engine.py:695-697`（修复前行号） |
| 严重度 | 高（门禁失败 → 人工选 `retry_node` → 直接 `sqlite3.IntegrityError`，run 卡死在 WAITING_FOR_HUMAN） |
| 发现者 | mcp-layer（task-3） |
| 状态 | ✅ 已由 lead 修复：attempt 改由 `_execute` 按 `len(existing)` 算出并传入 `_run_gate`（现 `bugfix/engine/engine.py:705-719`）。回归测试 `tests/unit/test_mcp.py::test_retry_node_on_gate_failure_creates_new_attempt` 覆盖门禁重入场景 |
| 关联 | 设计 §7.3 的 `retry_node` 枚举；`Runtime.submit_human_action(..., "retry")` |

**代码**

```python
# bugfix/engine/engine.py:691-698
def _run_gate(
    self, run_id: str, run: dict[str, Any], node: NodeDef, iteration: int
) -> RunOutcome | None:
    gate = self.wf.gates[node.gate or ""]  # type: ignore[index]
    nr = self.store.create_node_run(
        run_id, node.key, iteration, 0, {"gate": gate.key}
    )          #                ^ iteration, attempt 硬编码 0
    self.store.start_node(nr["id"])
```

对比同文件里其它节点类型都算了 attempt：

```python
# bugfix/engine/engine.py:379-387
existing = [
    r for r in self.store.find_node_run(run_id, node.key, iteration)
    if r["status"] != NodeStatus.SUCCEEDED.value
]
attempt = len(existing)
```

**契约**：`node_run` 唯一索引是 `(run_id, node_key, iteration, attempt)`
（`bugfix/db/schema.sql`）。`_run_gate` 不看已有记录，第二次进入同一门禁就必然
用同一个 `(run_id, node_key, iteration, 0)` 再插一行。

**复现**（门禁失败 → 人工 retry）

```python
from bugfix.runtime import Runtime
rt = Runtime("t.db", "./defs", "./art")
run = rt.create_run({"b": 1}, def_id="g")          # order: [analyze, done_gate]
rt.start_run(run["id"])
t = rt.claim_agent_task("w")
rt.submit_agent_result(t["task_id"], t["claim_token"], {"summary": "no verdict"})
# → run 停在 WAITING_FOR_HUMAN，pending_human 给出 action="gate_failed"
rt.submit_human_action(run["id"], "retry", reason="重跑")
```

**实际报错**

```
File "bugfix/runtime.py", line 267, in submit_human_action
    return self.resume_run(run_id)
File "bugfix/engine/engine.py", line 394, in _execute
    return self._run_gate(run_id, run, node, iteration)
File "bugfix/engine/engine.py", line 695, in _run_gate
    nr = self.store.create_node_run(
File "bugfix/db/store.py", line 378, in create_node_run
    cur.execute(
sqlite3.IntegrityError: UNIQUE constraint failed: node_run.run_id, node_run.node_key, node_run.iteration, node_run.attempt
```

重试过程留痕：`reset_failed_node_run()` 把 `done_gate` 的 attempt=0 置 SKIPPED，
`_rewind_to()` 把 `current_node` 退回 `analyze`；`_next_node_key()` 再取到
`done_gate`，于是 attempt=0 被复用。

**为什么其它节点类型没事**：`_execute` 用 `len(existing)` 算 attempt，
SKIPPED 属于「非 SUCCEEDED」会参与计数，所以第二次是 attempt=1，不撞索引。
只有 `_run_gate` 绕过了这段。

**建议修法**：把 `_run_gate` 的计算改成与 `_execute` 一致，例如在
`bugfix/engine/engine.py:695` 前复用同一段：

```python
existing = [
    r for r in self.store.find_node_run(run_id, node.key, iteration)
    if r["status"] != NodeStatus.SUCCEEDED.value
]
nr = self.store.create_node_run(run_id, node.key, iteration, len(existing), {"gate": gate.key})
```

**mcp-layer 的处置**：不在工具层绕过（不允许改冻结层，也不该在 MCP 层偷偷改
attempt）。`bugfix_submit_human_action` 会把 `IntegrityError` 统一转成
`INTERNAL_ERROR: IntegrityError: ...` 抛给调用方。`tests/unit/test_mcp.py` 的
`retry_node` 用例改用「能力缺失导致节点失败」的场景验证映射（`node_failed` →
`retry`），并留注释指向本条。冻结层修好后可把该用例改回门禁场景。


---

## ISSUE-MCP-2：`Runtime.heartbeat()` 把 `store` 已返回的 dict 又包了一层

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:188-192` |
| 严重度 | 中（不崩，但对外形状与设计 §7.2 的 `{lease_expires_at}` 不符，客户端拿到嵌套对象） |
| 发现者 | mcp-layer（task-3） |
| 状态 | 已在 MCP 层解嵌套，建议 lead 修冻结层 |

**代码**

```python
# bugfix/runtime.py:188-192
def heartbeat(self, task_id: str, claim_token: str) -> dict[str, Any]:
    expires = self.store.heartbeat_agent_task(
        task_id, claim_token, self._agent_lease_sec()
    )                                  # ← 返回 {"lease_expires_at": "..."}
    return {"task_id": task_id, "lease_expires_at": expires}   # ← 又包一层
```

`Store.heartbeat_agent_task()` 的返回已经是 dict：

```python
# bugfix/db/store.py:706
return {"lease_expires_at": expires}
```

**复现**

```python
raw = rt.heartbeat(task["task_id"], task["claim_token"])
print(raw)
```

**实际形状**

```json
{"task_id": "nr_...", "lease_expires_at": {"lease_expires_at": "2026-11-24T10:06:06Z"}}
```

**期望**（设计 §7.2）：`{"lease_expires_at": "2026-11-24T10:06:06Z"}`

**建议修法**：`bugfix/runtime.py:192` 改成
`return {"task_id": task_id, "lease_expires_at": expires["lease_expires_at"]}`，
或让 `store` 直接返回字符串。

**mcp-layer 的绕行**：`bugfix/mcp/tools.py:496-503` 的 `bugfix_heartbeat` 判断
`expires` 若仍是 dict 就再取一次 `lease_expires_at`，解不出字符串则抛
`INTERNAL_ERROR`（不静默吞）。回归用例
`tests/unit/test_mcp.py::test_all_14_tools_callable_and_json_serializable` 断言
`lease_expires_at` 必须是 `str`。

---

## ISSUE-GATE-1：`gates.evaluate_gate` 对 `undetermined` 报成 `fail`，丢失三值语义

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/gates.py:171-176`（修复前行号） |
| 严重度 | 中（不影响「能不能过」，影响「为什么没过」：人看到 fail 会以为是明确违规，实际是证据不足） |
| 发现者 | cap-b（task-2） |
| 状态 | ✅ 已由 lead 修复：`gates.py:186-199` 增加 upstream_undetermined 分支，上游 verdict 为 undetermined 时门禁判 undetermined 而非 fail。回归测试见 `tests/unit/test_frozen_fixes.py` |

**现象**

用真实 `evaluate_gate` 跑 `validation.evaluate` 的输出（冒烟脚本，2026-11-24 17:38）：

```
upstream=pass         -> capability.verdict=pass         capability.passed=True  gate.passed=True  gate.verdict=pass
upstream=undetermined -> capability.verdict=undetermined capability.passed=False gate.passed=False gate.verdict=fail
upstream=fail         -> capability.verdict=fail         capability.passed=False gate.passed=False gate.verdict=fail
upstream=ok           -> capability.verdict=undetermined capability.passed=False gate.passed=False gate.verdict=fail
```

`gate.passed=False` 对 `undetermined` 是**正确**的（证据不足不能过门禁），
但 `gate.verdict=fail` 把「判不了」写成了「明确违反」。

**原因**

`bugfix/engine/gates.py:167-176` 已经有 undetermined 分支，但漏了一种情况
——「上游 verdict 本身是 undetermined」：

```python
# bugfix/engine/gates.py:171-176（实际代码）
decision.passed = verdict_is_pass and integrity_ok and types_ok and expr_ok
if decision.passed:
    decision.verdict = Verdict.PASS
elif not integrity_ok or not types_ok or implied is None:
    # 证据不可信 / 缺证据 / 无 verdict → 无法判定，不是"失败"
    decision.verdict = Verdict.UNDETERMINED
else:
    decision.verdict = Verdict.FAIL   # ← implied="undetermined" 落到这里
```

`undetermined` 这个 verdict 值既满足 `implied is not None`，也不触发
`integrity_ok` / `types_ok` 的缺省条件，于是落进 `else` 变成 `FAIL`。

**影响**

- 门禁判定本身没错（都不放行）；
- `store.finish_node(... output={"verdict": decision.verdict.value ...})` 记成 fail，
  人工复查时看到 `fail` 会去找「哪条规则被违反了」，而实际问题可能是「证据没采到」，
  两者的处置动作完全不同（前者改代码，后者补采集）。

**建议修法**：在 `elif` 条件里补上「上游 verdict 本身是 undetermined」，例如

```python
upstream_undetermined = (
    implied is not None and str(implied).lower() == Verdict.UNDETERMINED.value
)

decision.passed = verdict_is_pass and integrity_ok and types_ok and expr_ok
if decision.passed:
    decision.verdict = Verdict.PASS
elif (not integrity_ok or not types_ok
      or implied is None or upstream_undetermined):
    decision.verdict = Verdict.UNDETERMINED
else:
    decision.verdict = Verdict.FAIL
```

**cap-b 的绕行**：`validation.evaluate` 自己输出三值 `verdict` 并在
`undetermined_rules` / `reasons` / `decidable` 里写明「为什么判不了」，
使人工复查不必只依赖 `decision.verdict`。门禁本身的 `passed` 语义不受影响。

---

## ISSUE-CAPA-1：`git.prepare_workspace` 的输出键名设计写 `workspace`，下游全部引用 `workdir`

**状态**：✅ 已由 lead 定稿（2026-11-25，选方案 1 统一用 `workspace`）。
改动：`definitions/bug_fix.yaml`（analyze/apply_fix/build/plan_fix 四处入参）、
`report/bug_fix.md`、删除 `bugfix/capabilities/git.py` 的 `workdir` 别名输出、
`tests/unit/test_capabilities_a.py` 断言改为「不再输出 workdir」。166 单测全绿。
理由：设计 §8.1 三处引用（`Bug_Fix工作流_V1.1_设计补全.md`:149,537,555）都是
`workspace`，改仓库 5 处比改设计 3 处合理。

**发现者**：cap-a　**严重度**：中（不报错，只会让下游拿到空值）

**现象**（历史记录）

- 设计 §8.1 规定 `git.prepare_workspace` 的输出是 `{workspace, branch, base_commit, worktree}`；
- 但 `definitions/bug_fix.yaml` 里 analyze / apply_fix / build / plan_fix 四个节点的入参、
  以及 `report/bug_fix.md` 都写 `{{ nodes.prepare_repo.output.workdir }}`；
- 引擎不会因为取不到键而报错（表达式求值给 `None`），后果是下游 `workdir` 变空，
  `build.run` 退回 `ctx.workdir`（TargetDef 的默认值），可能编译到错误的目录。

~~**cap-a 的临时兜底**：`GitPrepareWorkspaceCapability` 同时输出 `workspace` 和
`workdir`（同值），两种写法都能取到。见 `bugfix/capabilities/git.py` 的
`GitPrepareWorkspaceCapability.run` 输出字典，那里有中文注释指向本 ISSUE。~~
（别名已随定稿删除。）

**定稿方案**：方案 1——`definitions/bug_fix.yaml` + `report/bug_fix.md` 统一用
`workspace`（贴合 §8.1），并删掉别名。

## ISSUE-CAPA-2：`intake.normalize` 的入参名，设计写 `input`、YAML 写 `bug`

**状态**：✅ 已由 lead 定稿（2026-11-25，设计文档已对齐仓库）。
改动：`Bug_Fix工作流_V1.1_设计补全.md` §8 的片段 `params: {input: ...}` 已改为
`params: {bug: "{{ inputs }}"}`，与 `definitions/bug_fix.yaml` 对齐。
`IntakeNormalizeCapability` 的四路兼容（bug/input/bug_input/摊平 params）按
cap-a 原实现保留，`test_intake_accepts_json_string_input` 继续覆盖 `input` 写法。

**发现者**：cap-a　**严重度**：低（已兼容两种）

**现象**（历史记录）

- 设计 §8 的 YAML 片段里是 `params: {input: "{{ inputs }}"}`；
- 仓库实际的 `definitions/bug_fix.yaml` 是 `params: {bug: "{{ inputs }}"}`。

**cap-a 的处理**：`IntakeNormalizeCapability` 依序认 `bug` / `input` / `bug_input` /
摊平的 params，两种都能跑（`tests/unit/test_capabilities_a.py::test_intake_accepts_json_string_input`
覆盖 `input` 写法）。

**定稿方案**：把设计文档 §8 的片段改成 `bug`，与仓库 YAML 对齐（改文档比改 YAML 安全，
因为 YAML 已被其它节点引用）。

## ISSUE-CAPA-3：设计 §9.3 要求 build / deploy 有门禁，`definitions/bug_fix.yaml` 里两者都没挂 `gate:`

**状态**：✅ 已由 lead 完成：`definitions/bug_fix.yaml` 的 build/deploy 节点已挂
`gate: build_result` / `gate: deploy_result`，`gates:` 段已含两份定义
（`accept_when: ["nodes.build.output.exit_code == 0"]`、
`accept_when: ["nodes.deploy.output.status == 'success'"]`，均 `require_verdict: false`）。
cap-a 标注的未验证项（expr 支持字符串字面量比较）已由 lead 验证：
`engine.expr.evaluate` 对 `== 'success'` 单/双引号均求值正确。

**发现者**：cap-a　**严重度**：高（门禁缺口，编译失败/版本没更新也能继续往下走）

**现象**

`definitions/bug_fix.yaml` 里只有 `verify_fix` 与 `regression` 两个节点写了 `gate:`。
`build` 与 `deploy` 节点只有 `type` / `capability` / `timeout_sec` / `params`，没有门禁。
而设计 §9.3 的门禁表明确要求：

- build：「`exit_code == 0` 且产物存在」；
- deploy：「部署后校验命令执行成功且版本比对一致」。

**影响**：目前 build 失败会让节点 FAILED（因为 `CapabilityResult.ok=False`），所以不会
「静默通过」；但**没有 `gate.evaluated` 事件**、**不会复算产物 sha256**，
无法回答「这个 bin 是不是真的就是刚才编译出来的那个」。deploy 的版本比对同理，
即使 `deploy.run` 内部比对了版本，也没有门禁层的独立复核记录。

**建议修法**（改 YAML 是别人的写入范围，cap-a 未动）：

```yaml
  build:
    gate: build_result        # 新增
  deploy:
    gate: deploy_result       # 新增
```

并在 `gates:` 段补：

```yaml
  build_result:
    required: true
    required_evidence_types: [build_artifact, log]
    accept_when: ["nodes.build.output.exit_code == 0"]
    on_fail: pause_for_human
  deploy_result:
    required: true
    required_evidence_types: [log]
    accept_when: ["nodes.deploy.output.status == 'success'"]
    on_fail: pause_for_human
```

**注意**：`accept_when` 首次上线前要确认 `engine.expr` 支持字符串字面量比较
（`== 'success'`）；cap-a 未验证这一点，属未验证项。
→ 已由 lead 验证通过（expr.py 白名单求值器支持字符串字面量比较，单/双引号均可）。

## ISSUE-CAPA-4：`deploy.run` 的产线命令必须来自 params，YAML 未传 `verify_cmd`

**状态**：✅ 已由 lead 完成：`definitions/bug_fix.yaml` 的 deploy 节点 params 已补
`verify_cmd` / `device_host` / `expect_version`（来自 `{{ inputs.* }}` 插值），
`schemas/bug_fix_input.json` 已把对应输入字段登记为可选字段。

**发现者**：cap-a　**严重度**：中（当前 YAML 会让 deploy 判成 `unverified`）

**现象**

设计 §8.3 要求 deploy「必须执行部署后校验命令（如 `show version`），
`deployed_version` 与预期版本比对失败 = 部署失败」。
`deploy.run` 因此把 `verify_cmd` 设为判定成功的必要条件：没有它只返回
`status="unverified"` + `MISSING_VERIFY_CMD`，不伪造成功。

但 `definitions/bug_fix.yaml` 的 deploy 节点 params 只有
`target` / `device` / `artifact` / `method`，**没有 `verify_cmd`，也没有 `device_host`**。
按当前 YAML 直接跑，deploy 会稳定失败在 `MISSING_VERIFY_CMD`。

**建议**：在 deploy 节点补 `verify_cmd: "{{ inputs.deploy_verify_cmd }}"`，
并在 `schemas/bug_fix_input.json` 里把 `deploy_verify_cmd` 登记为可选字段
（默认 `show version`）。cap-a 没有改 schema 与 YAML（不在我的写入范围）。

---

## ISSUE-ENGINE-1：设备锁在 store 层实现完整，但引擎从不调用（设计 §1.8 未落地）

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/engine.py`（`_run_capability` / `_fail`）；对端 `bugfix/db/store.py:778-820` |
| 严重度 | 高（两个 run 用同一台交换机时互不排斥，验证结果可能失真） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（引擎接入悲观锁 + 心跳续租 + 兜底释放） |

**现象**

`store` 层的 `acquire_device` / `renew_device` / `release_device` / `release_run_devices` /
`sweep_expired_locks` 早已实现并有单测（`tests/unit/test_foundation.py:163`），
但生产代码里 `grep -rn "\.acquire_device(" --include=*.py .` 除该单测外为空。
`defaults["device_lock_ttl_sec"]` 只在 `engine.py` 的默认字典里被赋值，全仓无读取点。
`release_run_devices` 的三个调用点（`runtime.cancel_run`、`runtime.submit_human_action`
的 abort 分支、`engine._finalize`）都在释放一个从未被获取的锁。

实测探针：两个 run 声明同一 `device` 并发执行，`device_lock` 表全程为空。

**影响**

设计 §1.8 原文：「实验室交换机数量有限，必须独占，否则两个 bug 同时上机互相干扰，
验证结果不可信」。实现缺失意味着这条约束完全没生效。

**修法（已实现）**

1. `Engine._run_capability` 在构造 `CapabilityContext` 之前调
   `self._acquire_device(run, node, nr, params, log)`；从 `params["device"]` 取设备名，
   无 device 返回 `None`（不加锁）。
2. 拿不到锁时按 `params["wait_sec"]`（默认 0，即不等待）轮询，
   超时返回 `CapabilityResult.failure("DEVICE_BUSY", ..., retryable=False)`。
3. 新增 `DeviceLease`：`start()` 起 daemon 线程，每 `ttl/3` 秒 `renew_device`；
   续租失败置 `lost=True` 并写 `device.lease_lost` 事件（不中止执行中的能力）；
   `release()` 停线程 + `release_device`，幂等。
4. `_run_capability` 的 `finally` 里 `lease.release()`，成功/失败/能力崩溃三条路径都还锁。
5. `_fail()` 首行补 `release_run_devices(run_id)` 兜底：门禁失败、`when` 表达式错误、
   循环耗尽等路径不经过 `_run_capability` 的 `finally`。
6. `sweep_expired_locks` 已有调用点（`Runtime.tick()` / `recover_interrupted`），无需改。

**回归**：`tests/unit/test_device_lock.py`（7 条）覆盖持锁/还锁、无 device 不加锁、
`DEVICE_BUSY` 不重试、`wait_sec` 轮询、失败释放、心跳续租、重复释放幂等；
`tests/integration/test_e2e.py` 的 happy path 追加「跑完后 `device_lock` 必须为空」断言。

---

## ISSUE-ENGINE-2：`git.diff` 能力实现完整但从未被定义引用，报告 §6 只有 Agent 自述

| 项 | 内容 |
| --- | --- |
| 位置 | `definitions/bug_fix.yaml`（节点与 `report` 的 `bindings`）、`report/bug_fix.md` §6 |
| 严重度 | 中（V1 §11-7「代码改动由 Harness 完成，Git 管 worktree 和 diff」在报告层没落地） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（新增 `collect_diff` 节点 + 报告 §6 改为优先 Git 实算） |

**现象**

`definitions/bug_fix.yaml` 里唯一用到的 git 能力是 `git.prepare_workspace`；
`git.diff` / `git.status` / `git.list_changed` 均未接线（`git.diff` 有完整实现与单测，
`tests/unit/test_capabilities_a.py` 的 `test_git_diff_writes_patch_artifact`）。
`report/bug_fix.md` 的 §6 直接渲染 `applied.diff_summary`，即完全采信 Agent 自述；
而 `schemas/apply_fix_result.json` 只要求 `files_changed[*].path`，
模板里读的 `f.lines_added` / `f.lines_removed` 从未被 schema 要求过。

**修法（已实现）**

1. `definitions/bug_fix.yaml` 在 `apply_fix` 与 `build` 之间插入 `collect_diff`
   （`capability: git.diff`，`workspace` 取 `nodes.prepare_repo.output.workspace`，
   `since` 取 `nodes.prepare_repo.output.base_commit`），节点总数 12 → 13。
2. `report` 节点的 `bindings` 增加 `diff: "{{ nodes.collect_diff.output }}"`。
3. `report/bug_fix.md` §6 改为三态：`diff` 非空 → 声明数据来自 Git 实算，展示改动规模、
   补丁证据路径与 sha256、`git diff --stat` 原文，且不再把 Agent 自述抬成主叙述；
   `diff.empty` → 明写「无改动，若 Agent 声称改过代码需人工核查」；
   无 `diff` 绑定 → 保持旧行为（向后兼容）。
4. `README.md` 的节点图与关键设计表同步。

**回归**：`tests/unit/test_capabilities_a.py` 新增 3 条（优先 Git 实算 / git 说无改动但
Agent 说改了要告警 / 无 diff 绑定的向后兼容）；`tests/integration/test_e2e.py`
断言 `collect_diff` 成功、`files_changed`/`insertions`/`deletions` 正确、
且报告正文含「Git 实算」、`git diff --stat` 输出与 `patch_artifact` 路径。

---

## ISSUE-ENGINE-3：门禁失败时节点输出丢掉能力层的诊断字段

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/engine.py` 的 `_check_attached_gate`（门禁不通过分支） |
| 严重度 | 中（人工只能看到「没过」，看不到「为什么没过」，违反「一个结论一个出处」） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（门禁字段覆盖在能力输出之上，而不是替换它） |

**现象**

`verify_fix` 因 `fix_verification` 门禁不通过而停在 `WAITING_FOR_HUMAN` 时，
查 `get_run()` 里该节点的 `output`，只有两个键：

```text
node_run.output keys: ['gate', 'verdict']
{'verdict': 'undetermined',
 'gate': {'gate_key': 'fix_verification', 'passed': False, 'verdict': 'undetermined',
          'reasons': [...], 'checked_evidence': 2, 'missing_types': [],
          'integrity_failures': []}}
```

`test.run` 自己产出的 `reason` / `suite` / `total` / `passed` / `failed` / `exit_code`
全部不见了。这些字段恰恰是区分「测试真失败」和「测试命令根本没跑成」的唯一依据。

**原因**

`_check_attached_gate` 走的是显式 `output=` 分支，而 `bugfix/db/store.py` 的
`finish_node` 里：

```python
out_val = output if output is not None else (payload["outputs"] if payload else None)
```

显式 `output` 非 `None` 时**完全忽略** `result.to_dict()["outputs"]`。
门禁为了把结论写进节点输出，顺手把上游能力的诊断信息一起挤掉了。

**修法（已实现）**

以能力输出为底，再用门禁的两个字段覆盖：

```python
failure_output: dict[str, Any] = dict(result.outputs or {})
failure_output["verdict"] = decision.verdict.value
failure_output["gate"] = decision.to_dict()
self.store.finish_node(nr["id"], NodeStatus.FAILED, output=failure_output, result=result, error={...})
```

门禁结论仍然优先（`verdict` / `gate` 说了算），但原始证据保留下来可查。
`store.finish_node` 的语义没动——它是冻结层，且「显式 output 优先」本身是合理设计，
问题在于调用方给少了。

**回归**：`tests/integration/test_e2e.py` 的门禁用例里，对 `verify_fix` 的
`output` 逐个断言 `reason` / `suite` / `total` / `passed` / `failed` / `exit_code`
存在，并断言 `total == 0`、`failed == 0`、`reason` 含「解析不出任何测试结果」。

---

## ISSUE-LEASE-1：`agent_defaults.max_lease_expiries` 从未被消费，阈值硬编码

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/db/store.py` 的 `claim_agent_task`、`bugfix/runtime.py` 的 `claim_agent_task` |
| 严重度 | 中（设计 §5.3 明确要求「连续过期上限」可配，且超限要转人工） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（阈值改为参数，由定义驱动） |

**现象**

`definitions/bug_fix.yaml:32` 写着 `agent_defaults.max_lease_expiries: 3`，
`bugfix/engine/loader.py:204,215` 也把它读进了 `agent_defaults`，
但全仓除定义本身外**没有任何读取点**——`grep -rn max_lease_expiries` 只有这几处。
实际生效的是 `bugfix/db/store.py` 里写死的：

```python
expiries = row["lease_expiries"] + 1
if expiries > 3:  # 连续过期上限，见设计文档 §5.3
```

**影响**

定义里把这个值改成 5 或 1 都不生效。实验室里 Agent 侧出系统性故障时，
调参只能改代码；而改代码意味着冻结层变更，运维没法自助。

**修法（已实现）**

1. `bugfix/db/store.py` 增加模块常量 `DEFAULT_MAX_LEASE_EXPIRIES = 3`，
   `claim_agent_task` 改为关键字参数 `*, max_expiries: int = DEFAULT_MAX_LEASE_EXPIRIES`，
   判断改为 `if expiries > max_expiries`。默认值保持 3，老调用方（测试、脚本）不受影响。
2. `bugfix/runtime.py` 新增 `_agent_max_expiries()`：读
   `agent_defaults.max_lease_expiries`，缺失或非法（非整数、<=0）回落 3；
   `claim_agent_task` 把它传给 store。
3. `store.claim_agent_task` 的 docstring 补上参数来源说明。

**回归**：`tests/unit/test_frozen_fixes.py` 新增 4 条：
`test_claim_agent_task_honours_max_expiries`（max_expiries=1 时第 2 次过期即 FAILED）、
`test_claim_agent_task_default_expiries_is_three`（不传参仍是 3，别顺带改默认行为）、
`test_runtime_forwards_definition_max_expiries`（定义写 1 → Runtime 按 1 判）、
`test_runtime_max_expiries_falls_back_to_three`（定义没写 → 3）。
已做变异验证：把 Runtime 里的 `max_expiries=self._agent_max_expiries()` 删掉，
`test_runtime_forwards_definition_max_expiries` 立刻变红。

---

## ISSUE-GATE-SKIP-1：设计 §9.3 要求「regression 跳过用例必须有 reason」，门禁未实现

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/gates.py` 的 `evaluate_gate`、`bugfix/contracts.py` 的 `GateDef`、`bugfix/engine/loader.py` 的 `_parse_gate` |
| 严重度 | 中（设计 §9.3 门禁表明确列为 regression 的附加条件） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（新增 `require_skip_reason`，判定为 undetermined） |

**现象**

设计文档 `Bug_Fix工作流_V1_设计补全.md` §9.3 的门禁表最后一行写的是：

| 节点 | 门禁 | 通过条件 |
| --- | --- | --- |
| regression | 有 | 三重校验 + **跳过用例必须有 reason** |

但 `grep -n "skip\|跳过" bugfix/engine/gates.py` 在原实现里**没有任何命中**——
门禁只看 verdict、证据完整性、`required_evidence_types` 和 `accept_when`，
完全不管有多少用例被跳过、跳过时有没有写原因。

**影响**

`test.run` 已经把 `skipped` / `skipped_cases` 两个字段产出到了节点输出里
（`bugfix/capabilities/test.py`），但没人消费。后果是：套件里 90% 的用例被
`skip` 掉、只有 1 条跑了且通过，`verdict` 依然是 `pass`，门禁照样放行——
报告上写着「回归通过」，实际几乎什么都没验证。

这正是三值 verdict 想防的事（举证责任在 pass 侧），但 `skip` 是 verdict 之外的
另一条漏路。

**修法（已实现）**

1. `bugfix/contracts.py`：`GateDef` 新增字段 `require_skip_reason: bool = False`
   （默认关，向后兼容；注释说明只在 regression 上有意义）。
2. `bugfix/engine/loader.py`：`_parse_gate` 解析 `require_skip_reason`，
   非 bool 抛 `DefinitionError`。
3. `bugfix/engine/gates.py`：新增 `_skip_gaps(scope)`，返回
   `(跳过的用例总数, 没写原因的名字, 只有计数没有明细的节点说明)`。
   它同时抓两种缺口：
   - 用例名抓到了但 `reason` 是空的；
   - 汇总行说跳过 N 条、却一条明细都没抓到（`skipped=N` 而 `skipped_cases=[]`），
     这时连「哪条被跳过」都不知道，更谈不上原因。
   作为第 4 段校验接入 `evaluate_gate`，`passed` 增加 `and skip_reason_ok`。
4. `definitions/bug_fix.yaml`：`regression` 门禁加 `require_skip_reason: true`。

**为什么判 undetermined 而不是 fail**：跳过了没说原因是「证据不足」，处置动作是
补原因（`skip` 或重新提供测试输出）；`fail` 意味着违反规则要去改代码。两者处置
动作相反，混在一起会让人对着「门禁失败」去翻代码，而实际该做的是补测试说明。

**回归**：`tests/unit/test_frozen_fixes.py` 新增 5 条：
`test_gate_blocks_skipped_cases_without_reason`（无 reason → undetermined，reasons 里
既要点出「跳过用例」也要点出用例名）、`test_gate_passes_when_skip_reasons_present`、
`test_gate_ignores_skip_reason_when_disabled`（默认 False，老定义不受影响）、
`test_loader_parses_require_skip_reason`、
`test_production_regression_gate_requires_skip_reason`（生产 YAML 的 regression 为真、
fix_verification 为假）。

---

## ISSUE-GATE-SHA-1：证据没有 sha256 时门禁直接放过，与 validation 的判法相反

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/gates.py` 的 `verify_artifact_integrity` |
| 严重度 | 中高（门禁的立身之本，V1 §13-9「证据不足不能判成功」） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（缺摘要 → undetermined，与 `validation.evaluate` 对齐） |

**现象**

对同一份「有 rel_path、没有 sha256」的证据，两套门禁实现给出相反结论：

```
case=no_sha             gate=pass          validation=undetermined   DIFF
```

原实现是：

```python
if expected_sha256 and actual != expected_sha256:
    return False, f"sha256 不符: ..."
return True, "ok"
```

摘要为空时 `expected_sha256` 为假，整个比对被跳过，直接返回 ok。

**影响**

设计 §9.2 把哈希校验的作用写得很直接：

> 否则「证据」只是一个字符串，Harness 写个 `{"type":"log","artifact_id":"fake"}` 就能骗过门禁。
> 哈希校验保证文件真实存在且未被篡改。

缺摘要恰恰是「摘要不可用」的场景：能力层在 `sha256sum` 不存在时会降级成
`sha256=""`（`bugfix/capabilities/build.py` 里明确注释「不编造摘要」），
这些产物一旦被当作证据，门禁在旧实现下会**当成已校验通过**。
等于把「校验不了」悄悄升级成了「校验通过」，正是 V1 §13-9 要禁止的方向。

**修法（已实现）**

`verify_artifact_integrity` 在 `rel_path` 校验之后、读文件之前加一段：

```python
if not expected_sha256:
    return False, f"证据缺少 sha256，无法确认内容未被篡改: {rel_path}"
```

docstring 同步改成「读不到文件、没有摘要、或摘要不符都算失败」，并写明依据。
函数签名不变，调用点无需改。

判 undetermined 而不是 fail 的理由与 ISSUE-GATE-SKIP-1 一致：证据不足要补采集，
不是去改代码。

**回归**：`tests/unit/test_frozen_fixes.py` 新增 3 条：
`test_gate_rejects_evidence_without_sha256`（连字段都没有 → undetermined，
`integrity_failures` 里出现 sha256 字样）、
`test_gate_rejects_evidence_with_empty_sha256`（空串，能力层降级真实会产出）、
`test_gate_and_validation_agree_on_missing_sha256`（把同一份证据同时喂给
`engine.gates.evaluate_gate` 与 `capabilities.validation.ValidationEvaluateCap`，
断言两边结论一致、都判不通过——这道测试专门守两套实现的语义分叉，
将来谁再改松或改严都会红）。

已做变异验证：把新增的两行 `if not expected_sha256: return False, ...` 删掉，
上面 3 条立刻全红（`assert (True is False)`，`GateDecision.passed=True`）。

---

## ISSUE-INPUT-SCHEMA-1：`create_run` 不校验 `inputs_schema`（V1 §11-2 未落地）

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py` 的 `create_run` |
| 严重度 | 中（V1 §11 验收第 2 条） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（入口校验，校验失败不建 run） |

**现象**

生产定义第 20 行写的是 `inputs_schema: schemas/bug_fix_input.json`，
但全仓 `grep -rn "inputs_schema" --include=*.py` 只有两处：
`bugfix/contracts.py:364`（字段声明）与 `bugfix/engine/loader.py:220`（读进 `WorkflowDef`）。
**没有任何校验点。**

原实现的入口检查只有一行：

```python
if not isinstance(bug_input, dict):
    raise RuntimeError_("bug_input 必须是对象")
```

实证：`runtime.create_run({"bug_id": "B-1"})`（缺必填的 `title`）能成功建出 run，
直到第 1 个节点 `intake.normalize` 才抛 `MISSING_REQUIRED_FIELD`。

**影响**

两处实际损失：

1. 错误报到太晚。调用方（MCP / HTTP）拿到的是一个 `run_id`，而不是
   「你少传了 title」。`bugfix_create_run` 还会紧接着 `start_run`，
   于是留下一条状态为 `WAITING_FOR_HUMAN` 的垃圾 run，需要人工清理。
2. schema 里的类型约束完全没人执行。例如 `build_artifact_globs` 契约是
   `array`，但传字符串也能建出 run——e2e 测试自己就写的 `"*.bin"`，
   这个错误在**接上校验之后才暴露**（见下方回归第 5 条）。

**修法（已实现）**

1. `bugfix/runtime.py` 新增 `InputValidationError(RuntimeError_)`。
   继承 `RuntimeError_` 是为了让 `bugfix/api/app.py` 现成的
   `except RuntimeError_ → 400` 照旧接住，不必改动 agent D 负责的文件。
2. `create_run` 在 `isinstance` 检查之后、`store.create_run` **之前**调
   `self._validate_input(wf, bug_input)`——校验不过就不落库，不产生半成品 run。
3. `_validate_input` 复用 `engine.validate_schema`（agent 结果校验用的同一份
   自研子集校验器），不引入 jsonschema。理由：仓库里已经有一份实现，
   再加一份就会像 ISSUE-GATE-SHA-1 那样慢慢分叉。已核该 schema 用到的关键字
   （`type` / `required` / `properties` / `additionalProperties` / `items` /
   `enum` / `const` / `oneOf` / `minimum` / `maximum` / `minLength` / `maxLength`）
   都在支持范围内。
4. `_load_schema_file` 依次尝试三个位置：`Path(ref)`（与 `result_schema`
   既有解析方式一致）、`definitions_dir.parent / ref`（生产布局：定义在
   `definitions/`、schema 在 `schemas/`，相对仓库根）、`definitions_dir / ref`。
   **声明的文件找不到时抛错，不静默跳过**——静默跳过等于没有校验。

**回归**：`tests/unit/test_frozen_fixes.py` 新增 6 条：
`test_create_run_rejects_input_missing_required_field`（缺 title → 抛错，且
`store.list_runs() == []` 证明没留半成品）、`test_create_run_rejects_wrong_field_type`、
`test_create_run_accepts_valid_input`、`test_create_run_without_inputs_schema_is_unaffected`
（向后兼容所有手写定义）、`test_missing_inputs_schema_file_is_reported_not_ignored`、
`test_production_definition_validates_input_at_entry`（生产定义缺 title 在入口就红）。

**顺带修掉的既有错误数据**：`tests/integration/test_e2e.py` 的 `BUG` 字典里
`build_artifact_globs` 写的是字符串 `"*.bin"`，与 schema 的 `array` 不符。
接上校验后 4 条 e2e 立刻红，已改成 `["*.bin"]`（`capabilities/build.py` 的
`_as_glob_list` 两种都收，但对外契约以 schema 为准；`examples/bug_input_22012.json`
本来就是 array 形式）。

已做变异验证：删掉 `create_run` 里的 `self._validate_input(wf, bug_input)`，
上面 6 条里 4 条立刻红（`DID NOT RAISE InputValidationError`）。

**MCP 侧的错误码（同一问题的下半截）**

`_translate` 是按异常类型分派的，`InputValidationError` 继承了 `RuntimeError_`，
而 `RuntimeError_` 的兜底分支只认「不存在 / 未找到」，其余一律给 `RUNTIME_ERROR`。
于是输入不合规时 MCP 层报的是 `RUNTIME_ERROR`——Harness 会理解成「平台内部故障」，
原样重试同一个错误请求，永远不成功。

已在 `bugfix/mcp/tools.py` 的 `_translate` 里把 `InputValidationError` 的判断
**放在 `RuntimeError_` 之前**（子类必须先命中），映射成 `INVALID_ARGUMENT`。
HTTP API 那边不用改：`bugfix/api/app.py` 直接 `except RuntimeError_ → 400`，
父类接住子类，恰好是对的。

回归：`test_mcp_create_run_maps_input_validation_to_invalid_argument`
（断言 code 是 `INVALID_ARGUMENT`、消息里带 `title`、失败后 `list_runs()` 为空）。
变异验证：删掉那个 `isinstance` 分支，立刻变成 `RUNTIME_ERROR`。

---

## ISSUE-GATE-DIAG-1：独立 gate 节点失败时，输出看不出「门禁看了哪些证据」

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/engine/engine.py` 的 `_run_gate`（门禁不通过分支） |
| 严重度 | 低（当前生产定义没有 `type: gate` 节点，尚未暴露） |
| 发现者 | lead |
| 状态 | **已由 lead 修复**（输出补 `checked_evidence` / `evidence`） |

**现象**

`_run_gate` 失败分支写的是 `output={"verdict":..., "gate":...}`，
人工打开 node_run 只能看到 `verdict=undetermined` 和门禁的
`reasons` / `missing_types` / `integrity_failures`，
**看不到门禁当时到底拿到了几条证据、都是什么类型**。

**影响**

`undetermined` 有两种成因，处置动作完全不同：

- 证据压根没采到（上游节点挂了 / 没落盘）→ 去补采集；
- 证据采到了但类型不对（比如只有 `log`、门禁要 `test_report`）→ 去改测试输出。

`missing_types` 只回答了「缺什么」，不回答「有什么」。缺什么和有什么都写出来，
才能一眼判断是采集漏了还是类型错了。这和 ISSUE-ENGINE-3 是同一种问题——
门禁结论覆盖掉原始信息——只是发生在另一条代码路径上。

**修法（已实现）**

失败分支的 `output` 除 `verdict` / `gate` 外补两项：

```python
"checked_evidence": len(evidence),
"evidence": [
    {"type": ev.get("type"), "rel_path": ev.get("rel_path"),
     "artifact_id": ev.get("artifact_id")}
    for ev in evidence[:20]
],
```

只留 `type` / `rel_path` / `artifact_id` 三个字段，不带 `summary` 与元数据——
node_run.output 会进每次 `get_run` 的响应，塞整份证据进去会把响应撑大。
截前 20 条：`_collect_evidence` 返回的是整个 run 的证据，长跑会累积很多。

**回归**：`tests/unit/test_frozen_fixes.py` 新增
`test_gate_node_failure_keeps_evidence_diagnostics`：造「能力节点只产 log、
门禁要 test_report」的定义，跑到 gate 节点失败，断言 node_run 输出里
`checked_evidence == 1`、`evidence[0]["type"] == "log"`、
`evidence[0]["rel_path"]` 指向那个 log 文件，且 `gate.missing_types == ["test_report"]`。

已做变异验证：删掉这两项 output 字段，该用例立刻 `KeyError: 'checked_evidence'`。

---

## ISSUE-GATE-DELEGATE-1：`validation.evaluate` 忽略 `accept_when`，与生产门禁用两套判定

| 项 | 内容 |
|---|---|
| 位置 | `bugfix/capabilities/validation.py` 的 `ValidationEvaluateCap.run` |
| 严重度 | 中（两个都「可用」的门禁实现给出不同结论） |
| 发现者 | lead（ISSUE-GATE-SHA-1 探针时顺带量的 4 处分叉） |
| 状态 | **已由 lead 修复（产品侧选择「委托」方案）** |

**现象**：`validation.evaluate` 与 `bugfix/engine/gates.py` 是两套独立实现。
证据完整性那一层已在 ISSUE-GATE-SHA-1 对齐，但**规则求值层仍然分叉**：
`validation` 只认自己的 `rules` 列表，**完全忽略** `GateDef.accept_when`；
`gates.py` 反过来只认 `accept_when`、没有 `rules` 概念。同一个门禁定义喂给两边，
`validation` 会把「附加条件不成立」判成 pass。

**原因**：两套实现各自演化，输入契约不同（validation 收
`{gate_key, result, evidence, required_evidence_types, rules}`，gate 收
`GateDef` + `scope` + `verdict_value`），于是判定逻辑复制了一份。

**修法**（属于 agent B 的文件，`bugfix/capabilities/validation.py`）：

1. **统一输入层**：新增 `_normalize_evidence()`，把每条证据复制成新 dict，
   `rel_path` 依次取 `rel_path`→`path`→`artifact_path`、`sha256` 取
   `sha256`→`sha`（并 `.lower()`），只保留 `type`/`rel_path`/`sha256` 三键。
   关键约束：**只读不写**，调用方传入的原列表/原 dict 不被改写。
2. **构造 `GateDef` 并委托**：`accept_when` / `required_evidence_types` /
   `require_verdict=True` / `require_skip_reason` 全部原样传给
   `engine.gates.evaluate_gate`；`scope` 只放 expr 白名单内的根
   （`nodes`/`inputs`/`loop`/`run`），并把本节点输出注入
   `scope["nodes"]["validation"]["output"]`，使 `accept_when` 能写
   `nodes.validation.output.failed == 0`。
3. **保留 `rules` 附加层**：`GateDef` 没有 `rules` 字段，这是本能力给外部调用方的
   独有价值；它在 gate 结论之后求值，只能在 gate 通过的前提下把结论**收紧**。
4. **删掉重复实现**：`verify_evidence_integrity` / `_evidence_field` /
   `_KNOWN_EVIDENCE_TYPES` 及 `import hashlib` 全部移除，`__all__` 只剩
   `DEFAULT_GATE_KEY` / `ValidationEvaluateCap` / `evaluate_rules` / `resolve_path`。
5. **`artifact_root` 缺失时不传 `None`**：`evaluate_gate` 要拿它拼路径读文件，
   传 `None` 会崩。这种输入直接判 undetermined，理由走 `missing_inputs`。
6. **`verdict is None` 显式前置为 UNDETERMINED**：上游结论拿不到可信值时，
   gate 可能从 scope 回退捡到非 pass 值判 fail，但那是「判不了」不是「明确违规」；
   委托前的语义就是 undetermined，不能因为换了实现就变。

**三值优先级**（保持委托前语义）：
`missing_inputs` → `verdict is None` → `decision is None` → `decision.verdict != PASS`
→ `rule_undetermined` → `violations` → 否则 PASS。`passed` 严格等于
`final == PASS`，任何路径都不许在非 pass 时置真。

**为什么模块级 import 不成环**：依赖链是
`capabilities/__init__.py` → `validation` → `engine.gates` → `contracts` +
`engine.expr`；`engine.engine` 只依赖 `capabilities.registry`，不依赖
`capabilities.validation`。实测两条导入顺序都 exit 0：
`python -c "import bugfix.capabilities"`、`python -c "import bugfix.engine.engine"`。

**回归**（`tests/unit/test_capabilities_b.py`，新增 7 条）：

- `test_validation_now_honours_accept_when` —— 核心用例。verdict=pass、证据合规，
  但 `accept_when=["nodes.validation.output.failed == 0"]` 而 `result.failed=3`
  → 必须 FAIL（委托前是 PASS）；`failed=0` 对照 → PASS。
- `test_validation_delegates_integrity_to_gate` —— 打桩
  `bugfix.engine.gates.verify_artifact_integrity` 返回 `(False, "人造失败")`，
  断言结论变 undetermined 且理由被带出来（证明真的走 gate，不是自己另有一套）。
- `test_validation_accept_when_syntax_error_is_undetermined` —— 语法错的条件
  归 undetermined（不是 fail：条件判不了 ≠ 违规）。
- `test_validation_rules_layer_still_applies_after_gate_passes` —— gate 通过后
  `rules` 仍能收紧：明确违反 → FAIL，引用不存在字段 → UNDETERMINED。
- `test_validation_alias_evidence_is_normalised_before_gate` —— `path` + 大写 `sha`
  别名归一化后 PASS，且 `gate_decision["integrity_failures"] == []`，原
  `params["evidence"]` 未被改写。
- `test_validation_non_mapping_evidence_never_passes`（4 个参数化 case：`None` /
  字符串 / 数字 / 空 dict）—— 脏证据一律 undetermined，且必须报出
  `integrity_failures`，不能被归一化层洗成一条「空但合法」的证据。
- `test_validation_one_bad_evidence_poisons_the_whole_gate` —— 一条好证据 + 一条脏，
  仍然 undetermined：不能「有几条好的就算过」。

**变异验证**：把 `accept_when` 临时改成 `[]`（模拟委托前忽略它的行为），
`test_validation_now_honours_accept_when` 立刻红
（`assert 'pass' == 'fail'`，reasons 里只有 `verdict=pass` / 证据完整性 /
必需类型齐全，说明条件当时根本没参与判定）；恢复后全绿。

**独立探针复核（本席）**：patch `validation.evaluate_gate` 计数，确认
一次判定调用 `evaluate_gate` **恰 1 次**，传入 `gate.key="fix_verification"`、
`accept_when=['nodes.validation.output.failed == 0']`、`require_verdict=True`、
`verdict_value="pass"`、`artifact_root` 是 `Path`，证据键恰为
`['rel_path','sha256','type']`。非映射证据（`None`/字符串/数字/空 dict）实测全部
落 undetermined。

**全量**：212 → 222 passed（+7 委托相关 + 4 参数化 + 1 混合证据，其中 5 条由
agent B 写、2 条由 lead 补）。

### 已核实：`artifact_root` 只有一个来源（原先怀疑的「双轨」不成立）

`validation.evaluate` 的 `artifact_root` 参数曾让人怀疑它与引擎写入证据的目录
不是同一个。核实结论是同一个：

- 写：`BaseCapability.save_bytes/save_text` 用 `ctx.artifact_dir / rel`
  （`bugfix/capabilities/registry.py:118`、`:90`）；
- 传：引擎构造 `CapabilityContext(artifact_dir=self.artifact_root)`
  （`bugfix/engine/engine.py:584`）；
- 校验：`evaluate_gate(..., artifact_root=self.artifact_root)`
  （`bugfix/engine/engine.py:820` 的 `_check_attached_gate`、
  `bugfix/engine/engine.py:900` 的 `_run_gate`）；
- 源头：`Runtime.artifact_root`（`bugfix/runtime.py:61`）交给
  `Engine(self.store, wf, self.artifact_root)`（`bugfix/runtime.py:123`）。

三处都是同一个 `Path`，生产链路上写入目录与校验目录必然一致。
测试里出现的「两个目录」只是 fixture 自己造的：`tests/unit/test_capabilities_b.py`
的 `_ctx()` 把 `artifact_dir` 设为 `tmp_path/"artifacts_root"`，而调用门禁时
显式传 `artifact_root=tmp_path`，属于用例写法，不是产品行为。

## ISSUE-BUILD-MOTD-1：真机 SSH 登录 banner 被当成编译产物收进 artifacts

| 项目 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/build.py` 的 `_collect_artifacts`（产物收集脚本与解析器） |
| 严重度 | 高（真实链路首次跑就踩到，产物列表被垃圾污染，下游 deploy 会挑错文件） |
| 发现者 | lead（2026-11-26，接 192.0.2.16 真机做 P0-1 验证时） |
| 状态 | **已由 lead 修复** |

**现象**

用真实 `ShellRunner`（ssh target，host `192.0.2.16`）跑 `build.run`，`artifact_globs=["build/PicOS-*.bin"]`，`command` 只是 `echo` + `ls`。返回 `artifact_count=11`，其中 **10 条是登录 banner**：

```
{"name": "System information as of time:", "path": "System information as of time:", "size": null, "sha256": ""}
{"name": "System load:", "path": "System load:", "size": null, "sha256": ""}
{"name": "Processes:", "path": "Processes:", "size": 865, "sha256": ""}
{"name": "Memory used:", ...}
{"name": "Swap used:", ...}
{"name": "Users online:", "size": 46, ...}
{"name": "IP address:", ...}   # 共 4 条
```

真正产物那条在最后，内容完全正确（`path=build/PicOS-9.8.7-main-04385b2691-x86h.bin`、`size=327317797`、`sha256=548f310ac4bd...cf584`、`mtime=1795660993`）。但只要垃圾排在前面，`deploy.run` 的 `_first_source` 取第一个 `artifacts[*]["path"]` 就会拿到 `"System information as of time:"`，部署必失败。

**原因**

`bugfix/capabilities/_exec.py` 的 `ShellRunner._wrap` 在 ssh 分支用 `bash -lc`（**login shell**），远端 `/etc/profile` 把 MOTD 打到 stdout。MOTD 里这几行本身就含 tab：

```
System load:	2.29
Processes:	864
Users online:	46
IP address:	192.0.2.16
```

而 `_collect_artifacts` 的解析器是「按 tab 拆、`len(parts) >= 2` 就算一条产物」，于是 `("System load:", "2.29")` 被当成 `path=System load:`、`size=None` 的 artifact。

单测里的 `FakeRunner` 不会产 MOTD，所以这个缺陷在 222 条测试下**完全不可见**——只有真机才能暴露。

**修法**

给产物输出加一个不会出现在 MOTD 里的前缀，解析器只认带前缀的行：

1. `build.py` 顶部新增常量：
   ```python
   _ARTIFACT_MARK = "@@ART@@"
   ```
2. 产物收集脚本的 printf 改为：
   ```sh
   printf "@@ART@@%s\t%s\t%s\t%s\n" "$f" "$sz" "$sh" "$mt"
   ```
3. 解析器入口过滤：
   ```python
   for line in r.stdout.splitlines():
       if not line.startswith(_ARTIFACT_MARK):
           continue          # 登录 banner、ld 警告等噪声一律跳过
       line = line[len(_ARTIFACT_MARK):]
       parts = line.split("\t")
       ...
   ```

**为什么不改 `_exec.py`（更彻底的修法）**

`bash -lc` 是 shell 初始化语义的一部分，很多构建脚本依赖 login shell 的 PATH（`build.sh` 自己就依赖容器里 `su -` 后的环境）。改成 `bash -c` 会改变真实执行的语义，风险大于收益；而且 MOTD 只是「stdout 有噪声」，在解析端过滤是更小的改动。`_exec.py` 属冻结层，改它影响所有能力。

**回归**

`tests/unit/test_capabilities_a.py`（36 → 38）：

- `test_build_artifacts_ignores_login_banner_noise`：假 runner 返回 6 行 MOTD（含 `System load:\t2.29`）+ 1 行真产物，断言 `len(artifacts)==1`、`path=="build/PicOS-x86h.bin"`、`size==327317797`、`sha256=="548f310a"`、`artifact_count==1`。
- `test_build_artifact_script_prefixes_every_output_line`：断言产物收集命令里含 `printf "@@ART@@`，防止有人把前缀删掉而前一条用例变成空转。
- `test_build_artifacts_parse_tab_separated_output` 与 `test_build_artifact_script_uses_compgen_not_quoted_for_list` 的假输出/断言同步加上前缀。
- `tests/integration/test_e2e.py` 的 FakeShell 的 `compgen -G` 分支返回值同样加前缀（否则 e2e 4 条全红）。

**变异验证**

把解析器的 `if not line.startswith(_ARTIFACT_MARK): continue` 两行注释掉 → `test_build_artifacts_ignores_login_banner_noise` 立刻变红（`assert 7 == 1`）。恢复后全量绿。

**真机复验**

修复后重跑同一个探针（`D:/dsh-workspace/bug-workflow/_probe_real_build.py`，真 ssh target + 真 `ShellRunner`）：10 条断言全过，`artifacts` 只有 1 条，`sha256` 与独立 `sha256sum` 一致（`548f310ac4bd20bd177665646d477264632c0ac1ad288560a5e1bf09f14cf584`），能力层证据 `build.log` 落盘且 sha256 复算 `MATCH`。

---

---

## ISSUE-MCP-MOUNT-1：MCP 端点与 StaticFiles 同进程时，`POST /mcp` 恒 405

| 项目 | 内容 |
| --- | --- |
| 位置 | `bugfix/mcp/server.py` 的 `mount_mcp`；`bugfix/api/app.py` 的 `create_app`；`bugfix/__main__.py` 的 CLI |
| 严重度 | 高（MCP 是 Harness 接入的唯一主通道，405 等于平台对外完全不可用） |
| 发现者 | lead（2026-11-26，做 P0-2「真实 Harness」时） |
| 状态 | **已由 lead 修复** |

**现象**

`python -m bugfix --port 18111` 起服务后：

```
GET  /api/health   -> 200 {"status":"ok","definitions":1,...}
POST /mcp          -> 405 {"detail":"Method Not Allowed"}
```

两处独立原因叠加：

1. **CLI 根本没挂 MCP**：`create_app()` 里没有任何 `mount_mcp` 调用（`grep -n "mcp" bugfix/api/app.py` 零命中），`--mcp` 参数也不存在。`mount_mcp` 只在 `tests/unit/test_mcp.py` 里被单独调用过，所以 14 个工具的端到端测试一直绿，真实进程却从未有过 `/mcp`。
2. **即使挂上，`app.mount(path, sub_app)` 也接不到不带尾斜杠的 `/mcp`**。

**原因（第二条是真正的坑）**

Starlette 1.10.0 的 `Mount.__init__` 用 `self.path_regex = compile_path(self.path + "/{path:path}")`，`Mount.matches` 拿 `path_regex.match(route_path)` 判断。`/mcp/{path:path}` **匹配不到** `/mcp` 本身，只匹配 `/mcp/` 与 `/mcp/x`。

没有 StaticFiles 时看不出问题：`Router.app` 的 `redirect_slashes` 逻辑会把 `/mcp` 补成 `/mcp/` 再匹配，返回 307 跳转，客户端跟随后就通了——这是**掩盖**，不是修复。一旦 `StaticFiles` 挂在 `""`（它的路由是 `/{path:path}`），它先拿到 `Match.FULL` 把 `POST /mcp` 吃掉，而 StaticFiles 不允许 POST，于是 405。

隔离实验（决定性）：同一份 `create_app(..., mcp_path="/mcp")`

```
static_dir 指向不存在目录 -> POST /mcp = 200
static_dir 指向生产目录   -> POST /mcp = 405
```

⇒ 与「挂载顺序」无关（顺序本来就在 StaticFiles 之前），纯粹是 Mount 的匹配缺陷。

**修法**

三处，全部只改平台侧：

1. `bugfix/__main__.py`：`build_parser` 增加 `--mcp`，`nargs="?"`、`const=DEFAULT_MOUNT_PATH`、`default=None`（不给值用 `/mcp`，整个参数缺省则不挂载），并把 `mcp_path=args.mcp` 传给 `create_app`。
2. `bugfix/api/app.py`：`create_app(..., mcp_path: str | None = None)`，在挂 `StaticFiles` **之前** `if mcp_path: from ..mcp.server import mount_mcp; mount_mcp(app, runtime, path=mcp_path)`（延迟导入避免循环依赖）。
3. `bugfix/mcp/server.py`：新增 `_ExactMCPMount`（纯 ASGI 类，把 `scope["root_path"]` 拼上挂载前缀、`scope["path"]` 置 `"/"` 后转交子应用），`mount_mcp` 尾部从 `app.mount(path, sub_app)` 改为：

   ```python
   router.routes.append(
       Route(path, endpoint=_ExactMCPMount(sub_app, path), methods=None)
   )
   ```

   `methods=None` 让 `Route` 把它当 ASGI 类（`self.methods = None`，不限方法），因此**精确匹配 `/mcp`**、不再依赖 `/mcp/{path:path}`。

**回归**

- `tests/unit/test_mcp.py`（24 → 29）：`test_mount_mcp_uses_exact_route_not_mount`（路由表里没有 `/mcp` 的 Mount、只有精确 Route）、`test_mcp_post_works_with_static_files_at_root`（StaticFiles 挂 `/` 时 `POST /mcp` 仍 200 且有 `mcp-session-id`）、`test_create_app_mounts_mcp_before_static`、`test_create_app_without_mcp_path_has_no_mcp_route`、`test_cli_exposes_mcp_flag`。
- `tests/integration/test_mcp_harness.py`（新增，3 条）：真 uvicorn 起在回环端口，用**官方 mcp 客户端 SDK**（`Client(url)` + streamable-HTTP）跑完 `create → claim → submit → WAITING_FOR_REVIEW`；同端口 `/api/health`、`/`、`POST /mcp` 三者都通；`result_schema` 不合规时返回 `accepted=false / lease_consumed=false` 而非抛异常。

**变异验证（两次）**

- 把 `Route(...)` 换回 `app.mount(path, sub_app)` → `tests/unit/test_mcp.py` 3 条红（`assert 405 == 200`）、`tests/integration/test_mcp_harness.py` **3 条全红**；恢复后全绿。
- 把 `bugfix_claim_agent_task` 返回值里的 `result_schema` 置成 `None` → harness 集成测试报 `TypeError: 'NoneType' object is not subscriptable`（说明「schema 真的下发给 Harness」这条断言不是空转）。

**真进程复验**

```
python -m bugfix --port 18114 --scheduler-interval 0 --mcp
GET  /api/health -> 200
GET  /            -> 200       # Web UI 没被 MCP 抢走
POST /mcp initialize -> 200, mcp-session-id: eb2758f87c6644b4b8be03e3484fd456
```

外部 Harness 脚本（只走 MCP、不 import `bugfix.*`）跑出的实际轨迹：

```
[harness] 工具数=14
[harness] create_run -> run_a3ac4d7d1262495f status=WAITING_FOR_AGENT
[harness] claim -> analyze iteration=0 schema=有
[harness] submit analyze -> accepted=True status=WAITING_FOR_AGENT current_node=plan
[harness] claim -> plan iteration=0 schema=有
[harness] submit plan -> accepted=True status=WAITING_FOR_REVIEW current_node=wrap_up
[harness] 节点: [(intake, SUCCEEDED), (analyze, SUCCEEDED), (plan, SUCCEEDED), (wrap_up, SUCCEEDED)]
[harness] OK
```

---

## ISSUE-MCP-CLIENT-SHAPE-1：MCP 客户端的 `CallToolResult` 字段是 snake_case，按 camelCase 取会静默失败

| 项目 | 内容 |
| --- | --- |
| 位置 | 文档 `docs/HARNESS_INTEGRATION.md`；测试 `tests/integration/test_mcp_harness.py` 的 `_payload` |
| 严重度 | 中（不产出错误数据，但会让 Harness 侧的错误检测静默失效） |
| 发现者 | lead（2026-11-26，写真实 Harness 联调脚本时） |
| 状态 | **已由 lead 修正文档与回归** |

**现象**

按官方 SDK（`mcp` 2.3.0）写 Harness：

```python
if result.isError:                       # AttributeError: 'CallToolResult' object has no attribute 'isError'
    raise RuntimeError(result.content[0].text)
structured = getattr(result, "structuredContent", None)   # 永远是 None
```

`CallToolResult` 的 pydantic 字段实测是：

```
['meta', 'content', 'structured_content', 'is_error', 'result_type']
```

即 **snake_case**。协议线上是 camelCase（`isError` / `structuredContent`），但 SDK 在
Python 侧用的是 snake_case —— 文档里照协议写就会踩到。

**为什么严重度不低**

`getattr(result, "isError", False)` **不报错**，永远拿默认 `False`。也就是说工具抛了
业务错误（`RUN_NOT_FOUND`、`STALE_CLAIM`…），Harness 仍然当成成功继续往下走，
最终报出来的是别处的 `KeyError`（实测就是这样：先在 `claimed["node_key"]` 上炸，
完全看不出真实原因是「上一个工具返回了错误」）。

**另一处形状差异**

工具返回 `null`（比如没有待办任务）时，SDK 给的是**空 `content` 列表**，
不是内容为 `"null"` 的文本。按 `json.loads(result.content[0].text)` 取会 `IndexError`。
本平台所有工具走文本通道，`structured_content` 恒为 `None`，因此正确写法是：

```python
def payload(result):
    if result.is_error:
        raise RuntimeError(result.content[0].text)
    return json.loads(result.content[0].text) if result.content else None
```

**修法**

只改文档与测试辅助，不改 SDK、不改平台代码：

1. `docs/HARNESS_INTEGRATION.md` 新增「0. 先把服务起来」（`python -m bugfix --mcp`、
   `Client(url)` 用法、不要自己 `app.mount` 的理由），并在「2. 领任务」补上
   null 返回值与 snake_case 两个坑，给出可直接抄的 `payload()`。
2. 「3. 回传结果」补 `accepted=false / lease_consumed=false` 的实际返回形状，
   并说明 `submit` 的返回**没有**顶层 `status`，要从 `next.status` 读。
3. `tests/integration/test_mcp_harness.py` 的 `_payload` 用 `is_error` /
   `structured_content`，两个坑的依据写进 docstring。

**回归**

`tests/integration/test_mcp_harness.py`：

- `test_real_mcp_client_drives_workflow_to_final_state`（顺带断言 14 个工具、
  `result_schema` 与 `instructions` 真的下发给 Harness）；
- `test_result_schema_rejection_is_reported_not_raised`（`accepted=false`、
  `lease_consumed=false`、错误码 `INVALID_RESULT`，且同一 `claim_token` 可重提成功；
  末尾还断言 `bugfix_get_run` 的错误走 `is_error=True` + 文本含 `RUN_NOT_FOUND`）。

**变异验证**

把 `bugfix_claim_agent_task` 的「没有待办返回 `None`」改成返回 `{"dummy": True}` →
`test_real_mcp_client_drives_workflow_to_final_state` 立刻红（`KeyError: 'node_key'`），
说明 null 分支的断言真的在生效。恢复后全量 232 passed。

---

## 仍未处理（记录在案，未纳入本轮）

无。本轮清单已全部收口。
