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

## ISSUE-LOCK-VIEW-1：能力层无法感知设备占用（缺只读注入点）

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/db/store.py`（缺只读方法）、`bugfix/engine/engine.py:577`（构造 `CapabilityContext` 处） |
| 严重度 | 中（不构成数据损坏，但让「换个空闲机器」无法自动化，只能靠调用方手填 `exclude_devices`） |
| 发现者 | agent-g（拓扑资产库），本席复核确认 |
| 状态 | **已由 lead 修复** |

**问题**

`TEAM_SPEC §3` 硬规则 2 规定能力层不得读数据库（读也不行），而
`CapabilityContext.context` 原先只注入 `{nodes, inputs, target}`，没有任何
设备占用视图。后果：

- `inventory.for_arch` 只能在「架构匹配」里挑，挑到一台正被别的 run 跑回归
  的机器也不知道，只能靠调用方手工传 `exclude_devices`；
- `switch.snapshot` / `switch.configure` 绕不过这一点——它们在**引擎外**被直接
  调用时（例如 agent 手写脚本）根本没有 `device` 参数，锁压根不会被执行。

`store` 侧原本只有 `acquire_device` / `renew_device` / `release_device` /
`release_run_devices` / `sweep_expired_locks`，**没有「列出当前所有有效锁」
的只读方法**，所以引擎连「查一次」都做不到。

**修法**

1. `bugfix/db/store.py:833` 新增
   `list_device_locks(now: str | None = None) -> dict[str, dict[str, Any]]`：
   只读（走 `self.read()`，不开写事务、不清理），返回
   `{device_id: {run_id, node_run_id, acquired_at, expires_at}}`；
   查询条件 `expires_at > now`，**过期条目直接排除**。空表返回 `{}` 而非 `None`。
2. `bugfix/engine/engine.py:585` 在 `CapabilityContext(...)` 的 `context` 里加
   `"device_locks": self.store.list_device_locks()`。

**为什么过期锁必须排除**

过期的条目是进程崩溃残留，`sweep_expired_locks()` 迟早会删。能力层若把过期锁
当占用，一条死锁会让一台机器被永久挡在候选集之外——而真正的互斥由
`acquire_device` 的 UPSERT（`WHERE expires_at <= now` 时覆盖）保证。
**快照是「提前告知」，不是安全边界**，这个区分写进了方法 docstring。

**为什么在 `_acquire_device` 之后取**

注入发生在抢锁之后，所以本节点自己刚拿到的锁也在快照里。能力靠
`entry["run_id"] == ctx.run_id` 区分「是我自己」还是「别人占着」；如果提前取，
能力就看不出「这次执行其实已经持锁」，会误判成冲突。

**测试**

`tests/unit/test_device_lock.py` 新增 5 例：自己持锁可见（`test_context_carries_own_lock_snapshot`）、
他人锁可见（`test_context_also_sees_other_runs_locks`）、无 device 时为空 dict
（`test_context_locks_empty_without_device`）、`list_device_locks` 字段完整
（`test_list_device_locks_returns_all_fields`）、过期条目被排除
（`test_list_device_locks_excludes_expired`）。

**变异验证**

把 `engine.py` 的 `"device_locks": self.store.list_device_locks()` 改成
`"device_locks": {}` → `test_context_carries_own_lock_snapshot` 与
`test_context_also_sees_other_runs_locks` 立刻红（`KeyError: 'SW1'`）。
恢复后 12 passed。全量 396 → **401 passed**。

---

## ISSUE-PICOS-STOPMSG-1：`stop_on_error=false` 继续执行却仍报「失败即停」

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/switch.py:2149-2155`（失败文案）、`:2010-2018`（失败处理循环）、`:1925`（`failed_notes` 初始化）——行号按 2026-11-26 17:39 的 2731 行版本复核 |
| 严重度 | 中（不损坏数据，但让操作者照错的设备状态做后续判断） |
| 发现者 | 本席（读 `agent-f` 交付时按「参数被读但未覆盖」逐条核对） |
| 状态 | **已由 lead 修复** |

**问题**

`switch.picos` 支持 `stop_on_error` 参数（默认 `true`）。为 `false` 时第 N 块失败
不 `break`、继续下发后续块；但失败摘要里那句话是硬编码的：

```python
f"（失败即停、未回滚；逐块输出见 {audit_ev.meta['rel_path']}）"
```

于是一份「第 1 块被拒、第 2/3 块照跑、最后一个 commit 生效」的结果，报告却说
「失败即停」。操作者读到「失败即停」会以为设备停在失败点之前，实际设备上已经有了
后续块的配置。**这是让操作者按错误前提做决定的话术缺陷，不是措辞问题。**

`switch.configure` 走的是同一句话，但它的循环是**无条件 `break`**（`switch.py:892`），
文案与实际行为一致，不需要改。

**修法**

1. 循环里收集 `failed_notes: list[str]`；`stop_note` 只保留**第一处**失败原文
   （后续块失败往往是前一块把设备留在半截状态导致的连带结果，把最后一条当根因
   会把排查方向带偏）。
2. 失败摘要按 `stop_on_error` 分两种说法：`true` 仍为「失败即停、未回滚」；
   `false` 为「失败后未停（stop_on_error=false），后续块继续下发，本次共 N 块失败、未回滚」。
3. `outputs` 增加机器可读的 `failed_blocks` 与 `stop_on_error` 两个字段——两者
   合起来才能区分「说停就真停了」和「跳过后继续跑」，光看 `state=partial` 分不出。
4. 审计 JSON 增加 `stop_on_error` / `failed_blocks` / `failed_notes`（摘要只留第一条
   是为了摘要干净，审计里必须留全，否则等于毁灭证据）。

**测试**

`tests/unit/test_capabilities_switch.py` 新增 3 例、补强 1 例：

- `test_picos_stop_on_error_false_continues_and_says_so`：失败块后续块确实被发出，
  摘要**不含**「失败即停」、含 `stop_on_error=false` 与「1 块失败」。
- `test_picos_stop_on_error_false_reports_first_failure_not_last`：两块都失败时
  摘要只留第 1 块原因，审计 `failed_notes` 两条齐备且顺序正确。
- `test_picos_stop_on_error_true_skips_remaining_blocks`：默认路径下第 3 块一次都
  没发出去，且未执行的第 3 块不被算成「失败」。
- 原 `test_picos_partial_apply_never_retries` 补 3 条断言（`stop_on_error`、
  `failed_blocks`、文案含「失败即停」）。

**变异验证（3 次，各自精准触发）**

| 变异 | 结果 |
| --- | --- |
| 文案改回硬编码「失败即停」 | `test_picos_stop_on_error_false_continues_and_says_so` 红 |
| `outputs["failed_blocks"]` 改成 `0` | 4 条红（partial / true-skips / false-continues / first-failure） |
| `stop_note` 条件赋值改回无条件覆盖 | `test_picos_stop_on_error_false_reports_first_failure_not_last` 红 |

恢复后 96 passed，全量 426 → **429 passed**（当时的基线）。

> 后续 `agent-f` 又迭代了 `switch.py`（+53 行：`login_shell`、`library_path`、
> `_gdb_env_prefix`、摘除幂等），用例 96 → 109，全量 429 → **442 passed**。
> 2026-11-26 17:40 复验：本条的修复完好，`failed_notes`/`failed_blocks`/两条文案
> 判定全部在，重跑对照仍为
> `true → COMMAND_REJECTED / rejected / 0-3 / commands_sent=2` 与
> `false → PARTIAL_APPLY / partial / 2-3 / committed=True / commands_sent=5`。

**仍未覆盖（记录，不在本轮）**

`stop_on_error=false` 时第 N 块失败、设备可能停在「进了 configure 但既没 commit
也没 exit discard」的状态，第 N+1 块另起 `cli -c` 时会不会继承残留、失败块半截
配置会不会被后续块的 `commit` 顺带提交 —— **无任何证据**，要真机验证。这决定了
`stop_on_error=false` 是否该继续保留这个开关。

---

## ISSUE-EXEC-LOGIN-1：`ShellRunner` 固定用 `bash -lc`，在 PicOS 设备上命令被 profile 吞掉且仍返回 0

**位置**：`bugfix/capabilities/_exec.py:112-134`（`ShellRunner._wrap`）
**发现者**：lead（真机 `192.0.2.22` 复现）

### 现象

在实验室 PicOS 交换机（`admin@192.0.2.22`，登录 shell 是 bash）上执行：

```
bash -lc 'echo MARK; command -v nc'
```

**只输出登录 banner 和 `admin@PICOS>` 提示符，`MARK` 与 `/usr/bin/nc` 一个字都没有，
而退出码仍然是 0。**

对照组（同一台设备、同一条命令）：

| 下发的命令 | 是否执行 | 退出码 |
| --- | --- | --- |
| `bash -lc '<cmd>'` | **否**（只剩 banner） | 0 |
| `bash --noprofile -lc '<cmd>'` | **否** | 0 |
| `bash -c '<cmd>'` | 是 | 0 |
| `bash --noprofile --norc -c '<cmd>'` | 是 | 0 |
| `sh -c '<cmd>'` | 是 | 0 |

### 根因

登录 shell（`-l`）会读 `/etc/profile`，进而遍历 `/etc/profile.d/*.sh`。PicOS 在这条
链路上装了 `/etc/profile.d/picos.sh`，它在三个条件同时成立时**直接 exec
`/pica/bin/pica_sh` 然后 `exit`**，后续命令永不执行：

1. `/etc/nos-start-mode` 里 `xorp_defaultcli=true`（真机实测就是 `true`）
2. `pgrep -f xorp_rtrmgr` 有命中（真机实测 PID 5078、27646）
3. `/pica/bin/pica_sh` 存在

关键是它 `exit` 之后 ssh 仍拿到 0 —— 所以**失败被伪装成成功**。

### 影响面

`ShellRunner._wrap` 对 local **和** ssh 两种 target 都固定 `bash -lc`
（`inner = f"set -o pipefail; {command}"`，ssh 端 `remote = f"bash -lc {shlex.quote(inner)}"`）。
因此**所有走设备的能力**在 PicOS 上都会拿到「exit=0 + 只有登录 banner」：
`build.run` / `deploy.run` / `diag.collect` / `net.capture,exec,show` /
`repro.run` / `test.run` / `switch.*`。

用真实代码路径复现的后果（比空输出更糟，是**假装成功**）：

| 调用 | 应有结果 | 实际结果 |
| --- | --- | --- |
| `switch.gdb {action: check, binary: /data/gdbcap/gdb, library_path: ...}` | 返回版本号 | `ok=True`，`text` 只有 `Synchronizing configuration...OK.\nWelcome to PICOS\nadmin@PICOS>` |
| `switch.gdb {action: check, binary: /nonexistent/gdb}` | `GDB_MISSING`（不可重试） | **`ok=True`**，没有任何错误 |

第二行是最危险的形态：一个「检查 gdb 存不存在」的能力，在设备上检查不存在时也报
`ok=True`。

### 为什么不能直接把默认改成 `bash -c`

编译服务器依赖 `-l` 加载的扩展 PATH。实测 `192.0.2.16`：

| | `bash -lc` | `bash -c` |
| --- | --- | --- |
| PATH 长度 | 含 `/srv/.../.local/bin`、`/opt/eldk4.2/usr/bin`、`/opt/eldk-5.3/...` 等一串交叉编译链 | 常规 9 段 + jdk + snap |
| MOTD | 打（`* Code Repo: ...`、磁盘行） | 不打 |
| `arm-linux-gnueabi-gcc` | `/usr/bin/arm-linux-gnueabi-gcc` | 同左（也在） |
| `git` / `docker` / `make` | `/usr/bin/*` | 同左 |
| `powerpc-linux-gcc` | MISSING | MISSING |

即：P0-1 用到的工具两种方式都能找到，但 `/etc/profile.d/pica8.sh` 在那台机器上**也存在**
（只是没装 `xorp_rtrmgr`/`pica_sh` 所以没触发）——说明「靠改全局默认来修」是在拿一个
不确定的构建环境去换一个确定的设备故障。

### 修法（本轮已实现）

给 `TargetDef.extra` 加 `login_shell` 开关，**默认保持 `bash -lc` 完全不变**：

| `extra.login_shell` | 实际 argv（ssh 端） | 用途 |
| --- | --- | --- |
| `"login"`（默认） | `bash -lc '<cmd>'` | 编译服务器等需要 profile 环境的目标 |
| `"plain"` | `bash -c '<cmd>'` | PicOS 设备：登录 shell 是 bash，但 profile 会 exec `pica_sh` |
| `"none"` | 原样下发 `<cmd>` | 登录 shell 本身就是 `pica_sh` 的账号（如 `guest`），不需要也不该再套 bash |

非法值在 `ShellRunner.__init__` 就抛 `ExecError`（**不在运行时静默回落**——猜错方向
等于把命令喂给错误解析器）。

### 回归用例

`tests/unit/test_exec_wrap.py` 新增 11 例，覆盖三种模式的 argv 形状、ssh/local 两侧、
非法值报错、`none` + `local` 在构造期就被拒、`workdir` 前缀在有/无 shell 两种模式下的
差异，以及「`login_shell` 未配置时 argv 与本条修复前逐字相同」的兼容性断言。

### 变异验证

| 变异 | 结果 |
| --- | --- |
| `_wrap` 里 `plain` 分支改回 `bash -lc` | 2 红 |
| `none` 分支改回 `bash -c '<cmd>'` 包装 | 1 红 |
| 默认值从 `"login"` 改成 `"plain"` | 2 红（两个兼容性断言） |

### 真机验证（2026-11-26 18:02，已做）

用**真 `ShellRunner`** 在 `admin@192.0.2.22`（真 PicOS，`uname -m` = `armv7l`）上
对比两种模式，命令 `echo MARK_<MODE>; uname -m`。为了让密码认证能过，测试时用了一个
只去掉 `BatchMode=yes` 的 ssh shim（其余 argv 原样透传，所以远端命令字符串与生产一致）：

| `login_shell` | 远端 argv | exit_code | stdout | MARK 存在 |
| --- | --- | --- | --- | --- |
| `login`（修复前的默认） | `bash -lc 'set -o pipefail; echo MARK_LOGIN; uname -m'` | **0** | `Synchronizing configuration...OK.\nWelcome to PICOS\nadmin@PICOS> ` | **否** |
| `plain`（本次新增） | `bash -c 'set -o pipefail; echo MARK_PLAIN; uname -m'` | 0 | `MARK_PLAIN\narmv7l\n` | **是** |

**两种模式都返回 0** —— 这就是本条最要命的地方：失败不是报错，是伪装成成功。

证据文件：`D:/dsh-workspace/_probe/exec_login_evidence.txt`（仓库外）。

### 配套改动

`definitions/bug_fix.yaml` 新增 `targets.device_picos`，显式 `extra.login_shell: plain`，
并在注释里写明「若账号登录 shell 本身是 `pica_sh`（例如 `guest`），改成 `none`」。
此前 YAML 里只有 `code_linux`（编译机）和 `control_local`，**没有任何 Picos 设备
target**——也就是说在这条修复之前，工作流根本没法正确地连设备。

### 后续真机验证（2026-11-26 18:11，已做）

用修好的通道（`login_shell: plain`）在 `admin@192.0.2.22` 上跑真实代码路径
（`SwitchGdbCap` / `SwitchPicosCap` 直接实例化 + 真 `ShellRunner`），共 16 项断言：

| 验证项 | 结果 |
| --- | --- |
| `switch.gdb action=check binary=/nonexistent/gdb` | `ok=False` `GDB_MISSING` `retryable=False` |
| `switch.gdb action=check binary=/data/gdbcap/gdb` + `library_path` | `ok=True`，`text` = `GNU gdb (Debian 8.2.1-2+b3) 8.2.1` |
| `switch.picos ["show version"]` | `mode=native` `exit=0`，回显含 `Execute command: show version` + `Model S3410-48TS-P` + `Software Version 9.8.7-main-EC2/6c61212b63` |
| `switch.picos ["show | display set"]` | `mode=config`，脚本 `cli -c 'configure; show | display set; exit discard'`，回显含 `Entering configuration mode.` |
| `switch.picos ["run show vlans"]` | `mode=config`，回显含 VLAN 端口清单 |
| `switch.picos ["uname -m"]` | `mode=linux`，`tail = armv7l` |
| 写操作：有 `device` + `dry_run` 默认 | `ok=True` `applied_blocks=0/1`，只出 `picos_plan.txt` |
| 写操作：`dry_run=False` 无 `confirm` | `CONFIRM_REQUIRED`（不可重试） |
| 写操作：`confirm` 值错 | `CONFIRM_REQUIRED` |
| 写操作：别的 run 持有未过期锁 | `DEVICE_BUSY`（不可重试） |
| 写操作：别的 run 的锁已过期 | 放行到 `CONFIRM_REQUIRED`（不是 `DEVICE_BUSY`） |
| 写操作：锁的 `run_id` 是自己 | 放行到 `CONFIRM_REQUIRED`（不算冲突） |
| 写操作：无 `device` | `INVALID_PARAMS` |
| 命令含 `&&` | `UNSAFE_COMMAND` |

⇒ 门禁顺序实测为 `UNSAFE_COMMAND → device 必填 → 设备锁 → CONFIRM_REQUIRED`，
与设计一致；修复后「检查不存在的二进制」不再假装成功。

证据文件：`D:/dsh-workspace/_probe/exec_login_verify.txt`（仓库外）。

### 仍未覆盖

`login_shell: "none"` 分支只有单元测试覆盖，未在真机验证——它需要账号的登录 shell
本身就是 `/pica/bin/pica_sh`（如 `guest`），该账号当前未开通（`Permission denied`）。
另：`stop_on_error=false` 时设备侧是否真会提交失败块的半截配置，仍未在真机制造该场景。

---

## ISSUE-PICOS-BATCH-1：分批补 commit 只补最后一个 config 块，前面的块被 `exit discard` 静默丢弃

**位置**：`bugfix/capabilities/switch.py:1674-1708`（`_plan_picos_batches`）
**发现者**：lead（复核 `agent-f` 把「超 200 条直接拒绝」改成自动分批的新逻辑时发现）

### 现象

`switch.picos` 一次最多下发 `MAX_PICOS_COMMANDS`（200）条命令。改成自动分批后，
`_plan_picos_batches` 把命令切成多批、每批再交给 `_plan_picos_blocks` 按**模式**切块。
原实现补 commit 时只看「整批里有没有 commit」，然后只追加到 `config_blocks[-1]`：

```python
config_blocks = [b for b in batch_blocks if b["mode"] == PICOS_MODE_CONFIG]
...
if config_blocks and has_write and not has_commit:
    config_blocks[-1]["commands"].append(_PICOS_BATCH_COMMIT)
```

一个 batch 内部可能切出**多个 config 块**（中间夹一条 native 命令就会切）。这时只有
最后一个 config 块拿到 commit，前面那些没有 commit，而 `build_picos_script` 对没有
commit 的 config 块会在收尾补 `exit discard`（`switch.py:1547-1549`）。

### 实测（直接调 `_plan_picos_batches`）

200 条 `set`，第 101 条位置插一条 `show version`，末尾再加 1 条 → 2 批 4 块：

| batch | mode | 命令数 | auto_commit | 块内有 commit | 修复前 |
| --- | --- | --- | --- | --- | --- |
| 1 | config | 100 | **False** | **False** | 收尾 `exit discard`，**100 条 set 一条都不留** |
| 1 | native | 1 | False | False | 正常 |
| 1 | config | 100 | True | True | 正常 |
| 2 | config | 3 | True | True | 正常 |

而 outputs 会按 `applied_commands` 报这 100 条「已下发」——**报文说成功，设备上什么都没有**。

### 修法

逐块判断、逐块补，三条守卫缺一不可：

1. **只处理 config 块**，native/linux 块不补。
2. **只给含写命令的块补**：纯读的 config 块（例如只有 `show | display set`）补 commit
   等于把「看一眼」变成「提交一次」，是能力自己制造写操作。
3. **判据不是「块里出现过 commit」，而是「最后一条 commit 之后还有没有写命令」**：
   反例 `set A; commit; set B; set C`——块里有 commit，但只覆盖了 A，B/C 仍未提交，
   收尾 `exit discard` 一样丢掉。

### 回归用例

`tests/unit/test_capabilities_switch.py` 新增/改写 5 例：

| 用例 | 守住什么 |
| --- | --- |
| `test_picos_splits_long_plan_into_batches_that_each_commit` | 201 条 → 2 批，每批都 commit（原 `test_picos_rejects_too_many_commands` 断言旧行为，已删除） |
| `test_plan_picos_batches_commits_every_write_block_not_just_the_last` | 批内多 config 块都补 |
| `test_plan_picos_batches_leaves_readonly_blocks_uncommitted` | 250 条 `show \| display set` 一个 commit 都不加 |
| `test_plan_picos_batches_commits_again_when_commit_is_not_at_tail` | `commit` 不在末尾时再补一条 |
| `test_plan_picos_batches_does_not_append_duplicate_commit` | 末尾已是 commit 不重复追加 |

### 变异验证

| 变异 | 结果 |
| --- | --- |
| `for block in batch_blocks` → `for block in batch_blocks[-1:]`（退化成只补最后一块） | `test_plan_picos_batches_commits_every_write_block_not_just_the_last` 1 红 |
| 「末尾 commit 之后有无写命令」退回成「块里有没有 commit」 | `test_plan_picos_batches_commits_again_when_commit_is_not_at_tail` 1 红 |
| 同时废掉两条「纯读块不补」守卫 | `test_plan_picos_batches_leaves_readonly_blocks_uncommitted` + `test_plan_picos_batches_does_not_append_duplicate_commit` 2 红 |

### 仍未覆盖

「一个 batch 内部切出 3 个以上 config 块」只有单元测试覆盖逻辑形状，未在真机验证
设备侧是否真按块提交（真机验证需要一次下发 ≥200 条写命令，会真改设备配置，本轮未做）。

---

## ISSUE-CRED-LEAK-1：凭据明文落库，并经无鉴权的 `GET /api/runs/{id}` 明文返回

- 发现者：lead
- 位置：`bugfix/engine/engine.py:499-503`（`create_node_run`）、`bugfix/db/store.py:377-402`（`json.dumps` 写 `input_json`）、`bugfix/runtime.py:417`（`list_node_runs`）、`bugfix/api/app.py:190`（`_require_run`）
- 状态：已由 lead 修复

### 现象

`switch.gdb action=install` 新增的 `scp_password` 参数会以明文写进
`node_run.input_json`。这份数据经 `Runtime.get_run` 出现在
`GET /api/runs/{run_id}` 的响应里，而**该 API 完全没有鉴权**
（`grep 'auth|token|APIKey|Depends|middleware' bugfix/api/app.py` 零命中）。

实测（`/tmp/probe_leak6.py`，真 uvicorn + TestClient）：

```
POST /api/runs          -> 201
GET  /api/runs/{id}     -> 200（未带任何鉴权头）
node_runs[0].input      = {"scp_password": "SUPERSECRET123"}
PLAINTEXT IN HTTP RESPONSE: True
```

### 为什么这比「写进 YAML」更糟

`Bug_Fix工作流_V1_需求与设计说明.md:311-312` 写明「凭据不得明文写入普通
YAML、任务日志或报告」。写进 SQLite 后：库文件可以备份、可以复制、可以
直连 sqlite 查，泄漏面比一个 YAML 文件大得多；再加上 API 无鉴权，同网段
任何人都能读。

### 修法（本轮已实现）

新建 `bugfix/engine/redact.py`：

- `SENSITIVE_KEY_PATTERN = re.compile(r"(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)", re.IGNORECASE)`
  —— 故意宽一点：多抹一个 `timeout_token` 只让排查少看到个无关值，
  漏抹一个密码是真泄漏，代价不对称。
- `redact_params(value)` 返回**副本**（不修改入参，入参是能力要用的那份），
  递归 dict/list，深度上限 32，命中键整体替换 `***` 不再下探。
- `redacted_keys(value)` 返回被抹的**键路径**（不含值），供日志说明。

引擎侧（`bugfix/engine/engine.py`）：

```python
raw_params = self._interpolated_params(run, node)          # 只算一次
nr = self.store.create_node_run(
    run_id, node.key, iteration, attempt, redact_params(raw_params)
)
self.store.start_node(nr["id"])
sensitive_paths = redacted_keys(raw_params)
if sensitive_paths:
    self.store.append_event(run_id, "node.params_redacted",
                            {"paths": sensitive_paths},
                            node_key=node.key, iteration=iteration)
```

`_dispatch_agent` 同样改为 `create_node_run(..., redact_params(merged_inputs))`。

### 关键取舍：脱敏的是「落库副本」，不是「执行用的那份」

`_run_capability` 内部会重新插值出另一份 `params` 交给能力，所以能力
仍拿到真密码。**如果把执行那份也抹掉，就变成「为了安全把功能改坏」**。
实测确认：能力收到 `{"scp_password": "SUPERSECRET123", ...}`，落库
`{"scp_password": "***", ...}`。

### 回归用例（`tests/unit/test_cred_leak.py`，25 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_secret_is_redacted_in_persisted_node_input` | 库里 `input["scp_password"] == "***"`，非凭据键原样保留，整行序列化不含明文 |
| `test_secret_still_reaches_the_capability` | 执行那份必须是真密码 |
| `test_redaction_is_recorded_as_paths_without_values` | 事件 payload 只有 `["scp_password"]`，无值 |
| `test_no_redaction_event_when_nothing_sensitive` | 无凭据时不凭空多事件 |
| `test_api_run_detail_never_returns_plaintext_secret` | `GET /api/runs/{id}` 响应体查不到明文（第二条出口） |
| `test_redact_params_reaches_nested_structures` | 深层 `steps[1].Password`/`nested.deep.token` 同样抹 |
| `test_redacted_keys_reports_paths_but_never_values` | 路径形如 `steps[1].Password` |
| 11 个敏感键 + 6 个普通键的参数化 | 正则既不漏也不滥杀 |

单测**直接读 DB**而不是只断言 API：API 层加过滤也能让响应变干净，但库里
还是明文——备份、复制 DB、直连 sqlite 都能读到，所以两条出口各断一次。

### 变异验证

| 变异 | 结果 |
| --- | --- |
| 引擎侧 `create_node_run(..., redact_params(raw_params))` → `(..., raw_params)` | 2 红（`..._persisted_node_input`、`..._api_run_detail_never_returns_plaintext_secret`） |
| `redact_params` 遇到嵌套不再递归（`out[k] = v`） | 1 红（`test_redact_params_reaches_nested_structures`） |
| 引擎侧不再算 `redacted_keys`（`sensitive_paths = []`） | 1 红（`test_redaction_is_recorded_as_paths_without_values`） |

### 仍未覆盖

- 只按键名判断，**不扫值内容**：`commands: ["user admin password hunter2"]`
  这种把密码写在命令字符串里的形态看不出来。要覆盖得靠能力层自己声明
  「哪几个参数是凭据」或对值做形态匹配，本轮未做。
- 未处理 `workflow_run.bug_input_json`（run 级输入）。那里若放凭据，
  能力既读不到、又会明文入库；正确做法是凭据走节点参数或环境变量。
- `switch.gdb` 的 `scp_password` 仍走参数（靠本轮脱敏兜住）。更彻底的做法
  是改从环境变量读（`ShellRunner.run` 已支持 `env=`，`_exec.py:199-201`
  在 `dict(os.environ)` 上 merge），做到「库里、API、证据」三处都不留明文。

---

## ISSUE-TOPO-ACCESS-1：`inventory.for_arch` 认不出「只能串口」的设备

- 发现者：agent-g（报告），lead 复核并修复
- 位置：`bugfix/capabilities/inventory.py` 的 `for_arch` 过滤链（`no_mgmt_ip` 判据之后）与新增的 `_access_mode()`
- 状态：已由 lead 修复

### 现象

lab 的 dut1 有 `mgmt_ip`（管理地址已配），但**只能过 console server**，ssh 连不上
（`extra.mgmt_reachable: false`、`extra.access: console`）。`for_arch` 只看
`mgmt_ip` 是否为空：

```
默认 for_arch arm --dut1 有 mgmt_ip--> 仍选中 dut1
显式 exclude_devices: [dut1]        --> 选中 dut2
```

也就是说唯一的规避手段是调用方每次手写 `exclude_devices`。忘了就在 `deploy` /
`switch` 阶段才超时——比一开始就不选它贵得多。

### 修法

`inventory.py` 新增模块级 `_access_mode(device)`：

- 读 `device["extra"]["access"]`，`strip().lower()` 归一；`extra` 不是 dict 或缺键时返回 `"ssh"`。
- **缺省值是 `ssh` 而不是「未知就排除」**：`access` 是本轮新加的字段，既有拓扑一台都没有，
  把缺省设成不可用会让所有老拓扑一夜之间挑不到机器——那是把「补字段」变成「必须立刻全量补」。
- 未知值（如 `weird`）按原样返回且**不当成 ssh**，调用方在 `filtered_out` 里能看到它。

`for_arch` 过滤链在 `no_mgmt_ip` 之后加一条：

```python
elif require_ip and _access_mode(device) != "ssh":
    # 「有 mgmt_ip」不等于「能 ssh 上去」。真机里存在地址配了但只有
    # console 通的情况（当前 lab 的 dut1 就是），只看 mgmt_ip 会把它
    # 当 ssh 目标选出来，然后在 deploy 阶段超时。
    reason = "no_ssh"
```

`require_mgmt_ip: false` 时两条判据都不生效（它们是一组的：都在回答「能不能当
远程目标」），保留「只需要 console」的语义。

### 回归用例（`tests/unit/test_capabilities_inventory.py`，+5 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_for_arch_skips_console_only_even_with_mgmt_ip` | 有地址但 `access=console` 被排除，`filtered_out == {"no_ssh": 1}` |
| `test_for_arch_all_console_only_reports_no_ssh` | 全是 console 时仍报 `ARCH_NOT_AVAILABLE`，但原因写明 `no_ssh`（不是「没有这架构的机器」） |
| `test_for_arch_missing_access_defaults_to_ssh` | 没有 `access` 的老拓扑照旧可选 |
| `test_for_arch_access_is_case_and_space_insensitive` | `" SSH "` 与 `ssh` 等价 |
| `test_for_arch_require_mgmt_ip_false_ignores_access` | `require_mgmt_ip: false` 时两条判据一并失效 |

### 变异验证

| 变异 | 结果 |
| --- | --- |
| `elif require_ip and _access_mode(device) != "ssh":` → `elif False:` | 2 红（`..._skips_console_only_even_with_mgmt_ip`、`..._all_console_only_reports_no_ssh`） |
| `_access_mode` 去掉 `.strip().lower()` | 1 红（`..._access_is_case_and_space_insensitive`） |

### 真机复核（2026-11-27 09:39）

拿真实拓扑（仓库外 `lab_topo_full.yaml`，6 设备 / 9 链路）跑：

```
默认 for_arch arm  -> ok=True 选中=dut2 filtered_out={'no_ssh': 1}
```

修前是选中 dut1。全量 `490 passed`（原 485 + 新增 5）。

### 仍未覆盖

`access: none`（ssh 和 console 都不通）只有过滤逻辑覆盖，未在真实环境造过这种机器；
`access` 的取值域没有强校验（写错成 `consle` 会被当成「不是 ssh」而排除，
行为偏安全但不会有明确报错提示拼写错误）。

---

## ISSUE-PORTS-UP-1：「配前先验口 up」闸的三处缺口（边界用例 / 区间逗号 / 括号别名）

- 发现者：lead（复核 agent-f 09:39 之后的新增代码时）
- 位置：`bugfix/capabilities/switch.py` 的 `extract_physical_ports` /
  `unsupported_port_tokens` / `parse_interface_status` / `SwitchPicosCap._check_ports_up` /
  `run` 第 4 阶段闸；用例在 `tests/unit/test_capabilities_switch_picos.py`
- 状态：已由 lead 修复（补强既有用例，行为代码未改）

### 背景

用户要求「配物理口之前必须先保证口是 up」。实现的边界是**只从写命令里抽端口**：
只读命令（`show interface ge-1/1/1`）里也带端口名，但它不改任何东西，没有理由
因为那个口 down 就拒绝「看一眼」。

### 缺陷：这条边界其实没被用例锁住

原用例 `test_picos_readonly_command_naming_a_port_does_not_trigger_check` 只断言了
「没有下发 `show interface brief`」。但只读命令本来就 `has_write=False`，整个端口
检查阶段都进不去，所以那半句在「从所有命令抽端口」与「只从写命令抽端口」两种实现下
**都成立**——区分不出对错。

变异验证证明了这一点：把 `for command in writes` 改成 `for command in plan`（即只读
命令也参与抽端口），**129 passed，一条都没红**。

### 修法

用例加一条断言 `assert result.outputs["ports"] == []`，并在 docstring 里写清为什么
第二个断言不可省。`ports` 这个输出记录「本次认为需要校验哪些口」，从只读命令里抽
就会多出来——这才是能区分两种实现的观测点。

行为代码未改。

### 变异验证（补强后重跑）

| 变异 | 结果 |
| --- | --- |
| `down = [p for p in ports if statuses.get(p) != "up"]` → `down = []` | 1 红（`..._refuses_config_when_any_target_port_is_down`） |
| `for command in writes:` → `for command in plan:` | **补强前 0 红，补强后 1 红**（`..._readonly_command_naming_a_port_does_not_trigger_check`） |

### 追加缺口一：区间与逗号写法会静默跳过整道闸（lead 修）

`extract_physical_ports` 原本只做整词匹配 `xx-N/N-N`，实测：

```
set interface ... ge-1/1/1-4 ...        -> []
set interface ... ge-1/1/1,ge-1/1/2 ... -> []
```

两个都返回空列表，于是端口闸认为「这条命令不涉及物理口」而整段跳过。这比没有这道
闸更危险：调用方以为保护在，实际在一个子集上完全失效。

修法（lead 初版）：拆逗号列表 + 展开区间（新增 `_PHYSICAL_PORT_RANGE_RE`），
并加 `unsupported_port_tokens()`：写命令里出现「像端口但认不出」的写法（如 `Gi1/1/1`）
时报 `INVALID_PARAMS` 拒绝下发，而不是当成「不涉及端口」放过去。

> **注释纠正（agent-f 真机实测）**：我最初在注释里写「PicOS 的 `set interface` 确实
> 接受区间写法」，**这是错的**。真机 S3410 / PicOS 9.8.7：
> `set interface gigabit-ethernet ge-1/1/1-4 mtu 9000` → `ERROR: argument "ge-1/1/1-4"
> is not valid ... rc=1`，逗号写法同样被拒。

**最终实现（agent-f 改，lead 复核通过）——与上面「lead 初版」不同，以此为准：**

`_PHYSICAL_PORT_RANGE_RE` 已**整个删除**，全文件无引用。现在分两个函数：

- `extract_physical_ports`（`switch.py:1495`）只认单个口 `xx-N/N/N`，区间与逗号列表
  **故意不认、也不展开**，返回 `[]`。
- `unsupported_port_tokens`（`switch.py:1523`）把区间、逗号列表、末尾逗号（`ge-1/1/1,`）
  都算「像端口但不认」，挑出来后 `switch.picos`（`switch.py:2106`/`:2125`）返回
  `INVALID_PARAMS`，文案写明「这类型号本身不认区间和逗号列表，请改成每个口一条命令后重试」，
  并给出逃生口 `require_ports_up: false`。实测 `runner.calls=[]`——一条命令都没发。

为什么改成拒绝而不是展开：展开改变不了结局（设备不认就是不认，只是把一条注定失败的
命令包装得看起来被认真处理过），且正常输入里根本不会有这种写法。**代价是少一次设备往返，
收益是不留一条没人走的猜测分支。**

实现细节：`_PORT_ITEM = r"[A-Za-z]{2,4}-?\d*(?:/\d+){1,3}(?:-\d+)?"`、
`_PORT_LIKE_RE = re.compile(rf"^{_PORT_ITEM}(?:,{_PORT_ITEM})*,?$")`（`switch.py:1430-1432`）。

用例（最终态，`tests/unit/test_capabilities_switch_picos.py`）：
`test_extract_physical_ports_does_not_expand_range_notation`（`:1088`）、
`..._does_not_expand_comma_list`（`:1102`）、
`test_unsupported_port_tokens_flags_unparsable_port_like_arguments`（`:1110`）、
`test_picos_rejects_unrecognised_port_notation_instead_of_silently_skipping`（`:1135`）、
`test_picos_rejects_range_notation_instead_of_expanding_it`（`:1167`）。

lead 在最终实现上重做的 2 次变异（均精准触发）：
`_PORT_LIKE_RE` 退回只认单口 ⇒ **2 红**（`..._does_not_expand_comma_list`、
`..._flags_unparsable_port_like_arguments`）；
把 `if suspicious:` 改成 `if False:`（拒绝分支失效）⇒ **2 红**
（`..._rejects_unrecognised_port_notation...`、`..._rejects_range_notation...`）。

### 追加缺口二：括号别名端口解析不出来，导致 up 的口永远配不上去（agent-f 修）

真机 `show interface brief` 里 40G/100G 口带内部编号后缀：

```
te-1/1/1(49)    Enabled     Down    Disabled      Full    Auto
```

旧代码拿 `words[0]` 整个匹配端口正则，`te-1/1/1(49)` 必然失败 → 整行跳过 →
调用方查不到该口状态 → 当成「未知」→ `PORT_NOT_UP`，**即使口是 up 也配不上去**。
修法：先 `words[0].split("(", 1)[0].strip()` 剥括号后缀再识别。

新增 2 个用例（`test_parse_interface_status_strips_bracketed_port_alias`、
`test_picos_allows_config_on_bracketed_te_port_that_is_up`），变异验证（去掉 `.split("(")`
→ 2 红）。

### 测试文件已拆分（agent-f，按用户 m02463 #7）

`tests/unit/test_capabilities_switch.py`（3076 行 / 136 例）拆成 4 个能力文件 + 1 个共享
夹具文件，**用例总数不变**：

| 文件 | 行数 | 用例 |
| --- | --- | --- |
| `tests/unit/test_capabilities_switch.py` | 690 | 32（纯函数门禁 + snapshot + configure） |
| `tests/unit/test_capabilities_switch_picos.py` | 1559 | 70（picos 全部，含端口闸） |
| `tests/unit/test_capabilities_switch_gdb.py` | 505 | 21（gdb check/install/run） |
| `tests/unit/test_capabilities_switch_locks.py` | 266 | 13（四能力设备锁互斥） |
| `tests/unit/switch_test_helpers.py` | 238 | —（16 个共享夹具，不以 `test_` 开头） |

共享夹具单独成文件而不是各抄一份：`FakeRunner` 抄两份后改一处忘另一处，两个文件
就会用不同方式解释同一个假设备，这种不一致比少几个用例更难发现。

拆分后本席复核：全量 **510 passed**；本条的 7 个相关用例（5 个端口写法 + 2 个括号别名）
都在 `test_capabilities_switch_picos.py` 里且全过；3 次变异重跑仍精准触发
（关掉区间展开 3 红 / 关掉可疑写法拒绝 1 红 / 关掉括号剥离 2 红）。

### 仍未覆盖

`parse_interface_status` 的列宽/描述文字歧义只用固定表格样本覆盖，没在多种 PicOS
版本的 `show interface brief` 实际输出上跑过；`*down`（非管理性 down）与
`err-disabled` 的解析只有单测。

---

## ISSUE-TOPO-AVAIL-1：`available: false` 是个无效字段，写 `access` 里会留假事实

**位置**：`bugfix/capabilities/inventory.py:1412`（`_is_available`）、`:2097`（`for_arch` 过滤链）
**发现者**：lead
**状态**：已修复

### 现象

`agent-g` 为响应「dut1 连接太不稳定，标为不可用」的决定，在拓扑里写了三件事：
`access: console`、`mgmt_reachable: false`、新增 `available: false`。

实测（lead）：

```
topo 里 dut1 同时有 access: ssh + available: false  →  for_arch arm 仍选中 dut1
```

`available` 这个键在 `inventory.py` 里**根本没有读取点**（`grep available` 只命中无关的
`available_arches`）。也就是说它是个装饰字段：写进去没有任何效果，而真正让 dut1 被排除的
是 `access: console`。

### 为什么这是缺陷而不只是「字段名没对上」

把一台 **ssh 确实可达** 的机器写成 `access: console`，是在资产库里记一条**假事实**：

- `notes` 里同时写着「11:12 用户实测 ssh 登录成功」和 `access: console`，自相矛盾；
- 下一个人按 `access: console` 去找串口线，会发现串口 server 上的会话其实是同一台机器的 ssh；
- 将来有人想恢复使用时，`notes` 第 11 条教他「把 access 改回 ssh、available 改回 true」——
  而 `available` 改不改都没用，只有 `access` 起作用。这条指引会把人引到错的地方。

根因是把**两个不同问题**塞进了一个字段：
- `extra.access` 回答「**能不能**连上、用什么连」（`ssh`/`console`/`none`）——是**事实**；
- 「**要不要**拿它跑自动化」——是**策略**，随人的决定变，与设备能力无关。

### 修法

1. 新增 `_is_available(device) -> bool`（`inventory.py:1412`）：读 `extra.available`，
   缺省 `True`。`False`/`false`/`no`/`0`/`off`/`disabled` 都算停用；**其余值（含 `None`、
   无法解析的字符串）按可用**——宁可多选一台，也不要因为写错一个值让整批机器消失。
2. `for_arch` 过滤链在 `no_ssh` 之后插入（`inventory.py:2097`）：
   ```python
   elif not _is_available(device):
       reason = "unavailable"
   ```
   **刻意不受 `require_mgmt_ip` 控制**：`require_mgmt_ip=false` 说的是「串口也行」（可达方式
   的偏好），而 `available=false` 说的是「这台不许跑自动化」，两者无关。把停用的机器选给
   调用方，等于让它在几十秒后才因为超时失败——比直接报错更糟。
3. 拓扑文件：dut1 恢复 `access: ssh` + `mgmt_reachable: true`（事实），保留
   `available: false`（策略）；`max_concurrent_ssh` 由 `1` 改为 `3`（与 notes 第 10 条查到的
   iptables `connlimit --connlimit-above 3 --connlimit-mask 0` 一致，原值 1 与根因矛盾）。

### 用例（`tests/unit/test_capabilities_inventory.py`，+5）

| 用例 | 守住什么 |
| --- | --- |
| `test_for_arch_skips_device_marked_unavailable` | `available: false` 会被排除，`filtered_out={'unavailable': 1}` |
| `test_for_arch_unavailable_is_not_skipped_by_relaxing_ip_requirement` | 放宽 `require_mgmt_ip` **不会**让停用机器复活 |
| `test_for_arch_available_defaults_to_true` | 老拓扑没写 `available` 仍可选 |
| `test_for_arch_available_accepts_common_false_spellings` | 6 种假值算停用，6 种真值/异常值按可用 |
| `test_available_does_not_change_access_fact` | `available: false` 不改写 `access` |

### 变异验证（lead 亲自做，3 次全部精准触发）

| 变异 | 结果 |
| --- | --- |
| `elif not _is_available(device):` → `elif False and not _is_available(device):` | **2 红**（`..._skips_device_marked_unavailable`、`..._is_not_skipped_by_relaxing_ip_requirement`） |
| `raw is None: return True` → `return False`（缺省改 false） | **17 红**（所有没写 `available` 的老用例一起红） |
| `elif not _is_available(device):` → `elif require_ip and not _is_available(device):`（受 `require_mgmt_ip` 控制，即修法前的错误版本） | **2 红**（同上两个） |

第三条最值得记：它证明「不受 `require_ip` 控制」这个取舍是被用例锁住的，不是随手写的。

### 仍未覆盖

- `available` 的语义只在 `for_arch` 里生效，`inventory.find` 仍会返回停用设备——这是**刻意**的
  （`find` 是查询「库里有什么」，不是「能拿哪台跑」），但意味着调用方若用 `find` 选机就会
  绕过这道过滤。当前只有 `for_arch` 承担选机职责，故未处理。
- 拓扑里 `available: false` 与 `unavailable_reason` 是自由文本，没有 schema 校验拼写。

## ISSUE-EXEC-ARGV-1：本机 `local` 执行通道的命令被 Windows WSL 启动器预先展开，变量/循环全失真且退出码仍是 0

- 位置：`bugfix/capabilities/_exec.py`（`_resolve_local_shell()` 与 `_wrap` 的 `local` 分支）
- 发现者：lead（按用户 m07193「按阻塞程度一个个修复吧」逐条修阻塞清单第 1 条时定位）
- 状态：已由 lead 修复

### 现象

用真 `ShellRunner`（`TargetDef(key="control", kind="local")`）在本机跑：

| 命令 | 期望 | 修复前实际 |
| --- | --- | --- |
| `X=HELLO; echo "MARK:$X"` | `MARK:HELLO` | `MARK:`，**exit=0** |
| `for i in 1 2 3; do echo "n=$i"; done` | `n=1` / `n=2` / `n=3` | `n=` / `n=` / `n=`（只跑一轮） |
| `echo "E=$BUGFIX_T"`（`env={"BUGFIX_T":"XYZ"}`） | `E=XYZ` | `E=`（`env=` 完全失效） |
| `false \| true; echo "r=$?"` | `r=1`（pipefail） | 时好时坏 |
| `echo "home=$HOME"` | `home=/home/<user>` | 正常（父进程环境里有的变量不受影响） |
| `echo "now=$(echo INNER)"` | `now=INNER` | 正常 |

`set -x` 的追踪输出给出了决定性证据：

```
+ X=HELLO
+ echo MARK:
```

⇒ **bash 收到的脚本里 `$X` 已经被替换成空串了**。不是 bash 的展开问题，是脚本文本在到达 bash 之前就被外层展开过一次。

### 根因

Windows `CreateProcess` 在 argv[0] 不是绝对路径时，按 **「app 目录 → 当前目录 → `System32` → Windows → PATH」** 的顺序搜索可执行文件。`C:\Windows\System32` 排在 PATH 前面，所以裸 `"bash"` 命中的不是 PATH 里那个 MSYS bash，而是 **WSL 启动器 `C:\Windows\System32\bash.exe`**。

那个启动器在把参数转交给 WSL 内的 bash 之前，会按**父进程环境**把 argv 里的 `$NAME` 预先展开一遍。于是脚本内部自己赋的变量、循环变量、`env=` 传进去的变量全部变成空串。

实测对照（脚本 `X=HELLO; echo "MARK:$X"`，`env={"BUGFIX_T":"XYZ"}`）：

| argv[0] | `$X` | `$BUGFIX_T` |
| --- | --- | --- |
| 裸 `"bash"`（实际命中 System32 启动器） | `MARK:`（吞） | `E=`（吞） |
| `C:\Windows\System32\bash.exe` | `MARK:`（吞） | `E=`（吞） |
| `shutil.which("bash")`（winuxcmd MSYS bash） | **`MARK:HELLO`** | **`E=XYZ`** |
| `C:\Program Files\Git\bin\bash.exe` | **`MARK:HELLO`** | **`E=XYZ`** |

`\$X` 转义挡不住；把 `$PATH` 展开成带括号的文本后还会报 `bash: -c: line 1: syntax error near unexpected token '('`。

**最危险的一点：退出码仍然是 0。** 「命令没跑对」被当成成功，调用方（尤其是 `build.run` 这类按 `exit_code == 0` 判门禁的）永远不会知道脚本其实什么都没干。

### 影响面

- 只影响 `TargetDef.kind == "local"`（本机执行）。`ssh` 分支的 argv[0] 是 `C:\Windows\System32\OpenSSH\ssh.EXE`（`shutil.which("ssh")` 实测），不受搜索顺序影响；远端命令是当作**普通 argv 元素**传过去的，没有二次展开。编译机上的真机 build 已验证过（ISSUE-BUILD-MOTD-1 修复后 10/10 断言通过）。
- 影响所有走本机 `local` 的节点：`reproduce` / `deploy` / `verify_fix` / `regression`（`definitions/bug_fix.yaml` 里这四台的 `target` 都是 `control_local`），以及任何在 `local` target 上跑测试套件的场景。

### 修法

解析出**绝对路径**再启动，绕开 `CreateProcess` 的搜索顺序：

```python
_LOCAL_SHELL: str | None = None

def _resolve_local_shell() -> str:
    global _LOCAL_SHELL
    if _LOCAL_SHELL is None:
        _LOCAL_SHELL = shutil.which("bash") or "bash"
    return _LOCAL_SHELL
```

`_wrap` 的 `local` 分支改为先取 `shell = _resolve_local_shell()`，再拼 `[shell, "-c"/"-lc", inner]`。

### 考虑过但没采用的方案

| 方案 | 为什么不采用 |
| --- | --- |
| 把脚本写临时文件、`cwd=<tempdir>`、`argv=["bash", "run.sh"]` | 能保住变量（实测 `read` 也能用），但本机那两个真 bash（winuxcmd / Git bash）**读不到**任何形式的脚本路径——`D:\...`、`D:/...`、`/d/...`、`/mnt/c/...` 全部 `No such file`；唯一能读到 `/mnt/c/...` 的是 WSL 启动器，而它正是吞变量的那个。 |
| `bash -s` + 脚本走 stdin | 变量保住了，但脚本自己的 `read -r L` 会抢走 stdin（实测 `rc=2`、语法错），对需要交互的脚本不可用。 |
| 全局把 `bash` 换成 `sh` | 本机 `sh` 也是 winuxcmd 包装器（`-c` 路径碰巧正常），但丢掉 bash 语义（`pipefail`、数组），不值得为规避一个环境问题降级语言。 |
| 只在 `os.name == "nt"` 时启用 | 没必要——`shutil.which("bash")` 在 Linux/macOS 上返回的也是正确的绝对路径，统一处理更简单。 |

### 回归用例（`tests/unit/test_exec_wrap.py`，共 15 例）

断言 argv 形状（纯函数，不起进程）：

| 用例 | 断言 |
| --- | --- |
| `test_default_local_still_uses_bash_login_shell` | `argv[0] == _resolve_local_shell()`、`argv[1:] == ["-lc", "set -o pipefail; echo MARK"]` |
| `test_plain_local_uses_non_login_bash` | `argv[0] == _resolve_local_shell()`、`argv[1:] == ["-c", "set -o pipefail; echo MARK"]` |

真起进程跑真脚本（**这才是真锁住本缺陷的那组**——形状对也可能选错可执行文件）：

| 用例 | 断言 |
| --- | --- |
| `test_local_runner_keeps_shell_variables` | `X=HELLO; echo "MARK:$X"` → stdout 含 `MARK:HELLO` |
| `test_local_runner_keeps_loops_intact` | `for i in 1 2 3` → `stdout.split() == ["n=1","n=2","n=3"]` |
| `test_local_runner_honours_env_argument` | `run(env={"BUGFIX_PROBE_T":"XYZ"})` → stdout 含 `E=XYZ` |
| `test_local_runner_propagates_exit_code` | `exit 42` → `exit_code == 42` |

### 变异验证

把 `_wrap` 的 `local` 分支里 `shell = _resolve_local_shell()` 改回 `shell = "bash"`：

```
FAILED test_exec_wrap.py::test_default_local_still_uses_bash_login_shell
FAILED test_exec_wrap.py::test_plain_local_uses_non_login_bash
FAILED test_exec_wrap.py::test_local_runner_keeps_shell_variables
FAILED test_exec_wrap.py::test_local_runner_keeps_loops_intact
FAILED test_exec_wrap.py::test_local_runner_honours_env_argument
5 failed, 10 passed
```

恢复后 15 passed，全量 **519 passed**（修复前基线 515）。

`test_local_runner_propagates_exit_code` 不红是预期的：它的脚本里只用了 `X=1`（赋值后没用 `$X`），退出码透传本身与变量展开无关；保留它是为了确认脚本没有因为外层拆散而变得「跑不完就退出」。

### 仍未覆盖

- 只在 Windows + 本机 MSYS bash（`GNU bash, version 5.3.20(1)-release (x86_64-pc-msys)`）上验证过。Linux/macOS 上 `shutil.which("bash")` 恒返回绝对路径，按代码路径应该无差异，但未实跑。
- 没有覆盖「PATH 上唯一能找到的 bash 就是 WSL 启动器」这种环境。此时 `_resolve_local_shell()` 会返回启动器路径，症状照旧——这是刻意的取舍（见 `_resolve_local_shell` docstring：换回裸名只会让行为更难预测，真正的解法是让 PATH 上有真 bash），但平台目前不会因此报错或告警。

## ISSUE-DEPLOY-VERIFY-TARGET-1：`deploy.run` 把设备版本回读发到控制机上执行

### 现象

`deploy.run` 一次要做两件发生在**两台不同机器**上的事：

1. 把固件推出去（`scp` 或 `curl --tftp`）——必须从控制机发起，因为产物在编译机上、控制机才有到设备的通路；
2. 回读设备版本（`show version` 之类）——只能由设备自己回答。

但旧实现两条命令都走**同一个 runner**（`params["__runner__"]`，即节点的 `target`）。`definitions/bug_fix.yaml` 里 `deploy` 的 `target` 是 `control_local`（`kind: local`），于是 `show version` 被发到控制机的 bash 上。

实测（探针给 `target: control_local` + SpyRunner）：

```
-> scp -o BatchMode=yes -o StrictHostKeyChecking=no /tmp/x.bin 192.0.2.21:/data/x.bin
-> show version
```

两条命令都到了同一个 runner。后果有两种，后者更糟：

- 控制机上没有 `show` → `command not found` → `VERIFY_FAILED`，红得莫名其妙（部署其实成功了）；
- 控制机上碰巧有同名命令 → 返回一个看起来正常、其实与设备无关的输出 → 被当成「部署后版本校验通过」，**这是假阳性**。

### 为什么这是缺陷而不只是「配置没写对」

`deploy.run` 的契约里 `verify_cmd` 是**必填**（缺了报 `MISSING_VERIFY_CMD`，见 `test_deploy_without_verify_cmd_is_not_success`），设计 §8.3 也明确要求「部署后回读版本并比对」。也就是说平台承诺「我确认过设备在跑新版本」，而实际确认的是控制机。承诺与行为不一致，属于缺陷。

设计文档 `Bug_Fix工作流_V1.1_设计补全.md` §1.6 把 `targets` 定位成配置项（`code_linux`/`control_local`/`lab_sw`），§8.3 要求 `verify_cmd` + 版本比对，但**没有**规定 verify 该走哪条通道——这一条是本 ISSUE 补的。

### 修法

引擎侧多注入一条通道，能力侧按用途分别取用：

1. `bugfix/engine/engine.py`（`params.setdefault("__runner__", ...)` 之后）：读 `params.verify_target`，非空时校验它在 `self.wf.targets` 里，否则 `raise EngineError(f"verify_target {verify_key!r} 未在定义中声明")`；通过后 `params.setdefault("__verify_runner__", ShellRunner(verify_target, default_timeout=default_timeout))`。同时把 `default_timeout = int(node.timeout_sec or self._defaults["node_timeout_sec"])` 提成局部变量，两条通道共用同一个超时来源。
2. `bugfix/capabilities/deploy.py` 新增 `_resolve_verify_runner(ctx, params, fallback, default_timeout) -> tuple[Any, str | None]`：优先 `params["__verify_runner__"]`；否则回落 `fallback`（= 部署通道，保持旧行为）并在第二返回值里说明「verify_cmd 将走部署通道，若该通道不是设备自身，回读到的版本与设备实际版本无关」。
3. `run()` 里 `verify_runner, verify_note = _resolve_verify_runner(...)`；`verify_note` 非空时 `ctx.log_warn` 并写进日志首部；`verify_cmd` 改用 `verify_runner.run(...)`。
4. `verify_cmd` 调用**不传 workdir**：`workdir` 属于部署通道（`ctx.workdir` 来自部署 target），设备上没有这个目录，带过去会撞 `ShellRunner` 的 `exit 97`，让「校验命令本身没问题」被判成基础设施失败。
5. `definitions/bug_fix.yaml` 的 `deploy` 节点 params 加 `verify_target: device_picos`，带注释说明为什么这一行不能省。

不给 `verify_target` 时行为完全不变（向后兼容），只在日志里点明回落到哪条通道。

### 回归用例

`tests/unit/test_capabilities_a.py`（+3，本席写）：`test_deploy_verify_cmd_uses_verify_runner_not_deploy_runner`（`scp` 落部署通道、`show version` 落设备通道）、`test_deploy_verify_runner_gets_no_workdir`（verify 的 `workdir is None`，而部署通道仍带 workdir）、`test_deploy_without_verify_runner_warns_but_still_works`（回落仍成功，但日志里必须出现「verify_cmd 将走部署通道」）。

`tests/unit/test_target_injection.py`（+4，本席写，新建文件）：`test_verify_target_injects_a_second_runner`、`test_undeclared_verify_target_fails_loudly`（断言节点 `FAILED` + 错误文本含 `no_such_target` + 能力没被调用）、`test_without_verify_target_only_one_runner`、`test_blank_verify_target_is_treated_as_absent`。

写测试踩的坑：① 日志不在 `result.outputs["logs"]` 里，`logs` 是 `_save_log` 写进 artifact 的正文，得读 `result.outputs["log_artifact_id"]` 对应的文件；② 第二版把「未声明 target」写成 `pytest.raises(EngineError)` 失败——`_run_capability` 会把未捕获异常包成 `CAPABILITY_CRASH` 记到 `node_run.error`，所以断言要落在节点状态与错误文本上。

### 变异验证（lead 亲自做，3 次全部精准触发）

| 变异 | 结果 |
| --- | --- |
| `_resolve_verify_runner` 里 `if injected is not None` → `if False` | **2 红**（`..._uses_verify_runner_not_deploy_runner`、`..._gets_no_workdir`） |
| `verify_runner.run(...)` 加回 `workdir=...` | **1 红**（`..._gets_no_workdir`） |
| 引擎侧 `if isinstance(verify_target_key, str) and ...` → `if False` | **2 红**（`test_verify_target_injects_a_second_runner`、`test_undeclared_verify_target_fails_loudly`） |

恢复后 526 passed（本条修复前基线 519）。

### 仍未覆盖

- `reproduce`/`verify_fix`/`regression` 三个节点的 target 仍是 `control_local`。它们整条链路都在设备上跑才合理（`repro.run` 是「在设备上跑复现命令序列」、`test.run` 是「在设备上跑测试套件」），但设备上到底有没有可用的测试套件形态（PicOS 未必有 pytest）未确认，所以本轮只修 `deploy` 这一处**语义上一半在控制机、一半在设备**的混合链路。
- 真机未验证：`verify_target` 指向真实设备、经真 ssh 跑 `show version` 的端到端未做（本轮只在假 runner 层验证通道分流）。

## ISSUE-INPUT-DEFAULTS-1：schema 里的 `default` 从未生效，12 处 `{{ inputs.* }}` 全插值成 None

- **发现者**：lead
- **状态**：已由 lead 修复
- **位置**：`bugfix/runtime.py` 的 `create_run` / 新增 `_apply_schema_defaults` / `_schema_of`
- **发现时间**：2026-11-27

### 现象

用最小合法输入建 run：

```python
run = Runtime(...).create_run({"bug_id": "22012", "title": "t"})
run["bug_input"]   # -> {'bug_id': '22012', 'title': 't'}
```

`schemas/bug_fix_input.json` 明明给 `deploy_method` 声明了 `default: "tftp"`、
给 `regression_suite` 声明了 `default: "smoke"`，但两者都不在 `bug_input` 里。

把生产的节点参数拿出来插值（`interpolate(dict(node.params), scope)`）：

```
[deploy]     target='control_local' device=None device_host=None artifact=None
             method=None verify_cmd=None expect_version=None verify_target='device_picos'
[verify_fix] target='control_local' device=None suite=None expect=None
[regression] target='control_local' device=None suite=None
```

⇒ `definitions/bug_fix.yaml` 里 12 处 `{{ inputs.* }}` 全部插值成 `None`。

### 根因

`Runtime.create_run` 只做校验、不做补齐：

- `bugfix/engine/engine.py:159` 的 `validate_schema` 支持 type / properties /
  required / additionalProperties / items / enum / const / oneOf / minimum /
  maximum / minLength / maxLength，**没有任何一处读 `default`**。
- `bugfix/runtime.py` 的 `_validate_input` 只调 `validate_schema`。

**而 `intake.normalize` 确实补了默认值——补在了没人读的地方**：

- `bugfix/capabilities/intake.py:218-222` 补 `deploy_method`（`_DEFAULT_DEPLOY_METHOD = "tftp"`，`intake.py:59`）、`:227` 补 `regression_suite="smoke"`，记进 `outputs["defaults_applied"]`。
- 这些值写进 `context.intake.output.normalized`。
- 但 `run["bug_input"]` 在 `create_run` 之后**永不更新**（`store.py` 里没有更新 `bug_input` 的方法，只有 `update_run_context`），而 `_scope()`（`engine.py:1094-1106`）的 `inputs` 就是 `run["bug_input"]`。
- 更关键：`grep -n "nodes\.intake" definitions/bug_fix.yaml report/bug_fix.md` → **零命中**。`report` 节点的 `bindings` 只有 `inputs` 与各能力输出，**不读 `nodes.intake.output`**。

⇒ `intake.normalize` 的归一结果没有任何消费者，是纯死胡同节点。默认值算了、存了、没人看。

### 为什么这是「严重」而不只是「默认值没用上」

默认值失效的直接后果不是「少一个便利功能」，而是**下游节点拿着 `None` 去执行**：

- `deploy` 节点 `method=None` → `deploy.py:220` 的 `params.get("method") or "scp"` 兜到 `"scp"`，与 schema 声明的 `tftp` 不一致；随后因为缺 `dest` 直接 `MISSING_DEPLOY_PARAM`。
- `regression` 节点 `suite=None` → `test.run` 的 `_as_command(None)` → `[]` → `MISSING_SUITE` 不可重试失败。

即：**工作流在「用户已经按 schema 期望填写」的情况下依然必失败，而失败信息指向的是「你没给 suite」，不是「平台的默认值没生效」**。这种错位会让人反复去补输入，而真正的 bug 在平台侧。

### 修法

`bugfix/runtime.py`：

1. `create_run` 在 `_validate_input` **之前**插入 `bug_input = self._apply_schema_defaults(wf, bug_input)`。
   顺序不能反：有默认值的必填字段应当在补齐之后满足 `required`。
2. 新增 `_apply_schema_defaults(wf, bug_input) -> dict`：
   - 取 `schemas` 的 `properties`，对 `key not in bug_input` 且 `spec` 带 `default` 的键补 `copy.deepcopy(spec["default"])`；
   - **只补缺失的键**：显式传 `None` 不覆盖（`None` 在本套定义里有「没配」的语义，替调用方改写等于替他做决定）；
   - **只补第一层**：本仓 schema 目前没有任何嵌套 `default`，不预先写一套没人验证过的深层合并规则；
   - **返回新 dict**，不改入参。
3. 抽出 `_schema_of(wf)` 供 `_apply_schema_defaults` 与 `_validate_input` 共用，避免两处各写一份「内联 dict 还是文件引用」的解析逻辑（就是 ISSUE-GATE-SHA-1 那样的分叉起点）。

补齐后写进 `bug_input_json` 的是**下游真正读到的那一份**，与调用方传的原文不再相同——这是有意的，注释里写明了理由。

### 回归用例（`tests/unit/test_input_defaults.py`，6 条）

| 用例 | 锁什么 |
| --- | --- |
| `test_defaults_land_in_bug_input` | 默认值必须落在 `run["bug_input"]`（而不是某个节点输出） |
| `test_defaults_are_visible_through_interpolation` | 直接跑生产 `deploy`/`regression` 节点参数，断言插值出 `tftp`/`smoke` |
| `test_explicit_value_is_not_overwritten` | 显式传 `scp` 就保持 `scp` |
| `test_explicit_none_is_not_overwritten` | 显式传 `None` 抛 `InputValidationError`，不被悄悄替换 |
| `test_callers_dict_is_not_mutated` | 补齐返回新 dict，不改入参 |
| `test_no_schema_means_no_defaults` | 定义没声明 `inputs_schema` 时不能凭空造默认值 |

### 变异验证

把 `create_run` 里的 `bug_input = self._apply_schema_defaults(wf, bug_input)` 整行删掉：

```
FAILED tests/unit/test_input_defaults.py::test_defaults_land_in_bug_input
FAILED tests/unit/test_input_defaults.py::test_defaults_are_visible_through_interpolation
2 failed, 4 passed
```

报错原文：`AssertionError: assert None == 'tftp'` / `where None = interpolate('{{ inputs.deploy_method }}', ...)`。恢复后 6 passed，全量 **526 → 532 passed**。

### 仍未覆盖

- ~~**`intake.normalize` 的 `normalized` 仍无消费者**~~ → **已解决**：`ISSUE-INTAKE-DEAD-1` 用 `NodeDef.input_from` 把它接上了，`definitions/bug_fix.yaml:109` 声明 `input_from: normalized_inputs`，引擎在 `bugfix/engine/engine.py` 的 `_apply_input_from` 里写回 `run["bug_input"]`。
- ~~**`{{ x | default(...) }}` 过滤器仍未实现**~~ → **已解决**：`ISSUE-EXPR-FILTER-1` 重写了 `bugfix/engine/expr.py`，grammar 现在有管道（`pipe_expr := atom ("|" filter)*`，见 `bugfix/engine/expr.py:14`），`default`/`length`/`map`/`all`/`any` 均已实现。
- ~~**`deploy` 节点仍缺 `dest`**~~ → **已解决**：`ISSUE-DEPLOY-DEST-1` 补齐了 schema（`deploy_method.enum` 加入 `usb`/`local`、`deploy_dest` 描述改成不限于 pull），`definitions/bug_fix.yaml:329` 现在有 `dest: "{{ inputs.deploy_dest }}"`。
- 只有 `deploy_method`、`regression_suite`、`platform_cache`、`preflight_busy` 四处用到 `default(...)`；其余 `{{ inputs.* }}`（`device`/`repo`/`base_ref`/`build_command`/`build_artifact_globs`/`device_host`/`deploy_verify_cmd`/`expect_version`/`verify_suite`/`source_url`/`deploy_dest`/`topology` 等）本就没有默认值，仍靠调用方给。

## ISSUE-TARGETS-OVERLAY-1 部署地址只能手改 YAML，改完就会跟着 commit 推出去

- **位置**：`bugfix/engine/loader.py`（`merge_targets_overlay` / `load_targets_overlay`）、`bugfix/runtime.py`（`_load_targets_overlay` / `_OVERLAY_FILENAMES`）、`definitions/targets.local.yaml.example`
- **严重度**：中（阻塞第 4 条「占位符改真实地址」）
- **状态**：已修复（本会话，lead）

### 现象

`definitions/bug_fix.yaml` 里三个 target 的地址全是 RFC 2606 占位符：

```yaml
targets:
  code_linux:   { kind: ssh, host: build-host.example.internal, user: dev }
  device_picos: { kind: ssh, host: dut.example.internal,       user: admin }
  control_local: { kind: local }
```

要真跑就必须改成真实地址。而这份 YAML 是要进公开仓库的，于是形成死结：

- 不改 → `ssh build-host.example.internal` 必然 DNS 失败，13 个节点一个都跑不起来；
- 改了 → `git status` 里出现 `M definitions/bug_fix.yaml`，不知道的人一个 `git commit -a` 就把内网拓扑推出去；
- 每次都改、改完再改回来 → 无法复现上一次跑的是什么地址，出事没得回溯。

这不是「谁不小心」的问题，是**没有地方放环境相关配置**。

### 修法

引入本地覆盖文件，仓库里永远是占位符：

1. `bugfix/engine/loader.py` 新增 `merge_targets_overlay(raw, overlay, *, where)`：
   - 只允许覆盖 `targets`。写 `nodes`/`gates`/`loops` 直接 `DefinitionError`——那些是工作流逻辑，不该因环境而变（否则同一份 bug 换台机器跑的流程都不一样）。
   - **按 target key 逐字段覆盖**，不是整段替换：覆盖文件只写 `host` 时，`kind`/`user` 保留定义里的值。这样覆盖文件通常只有两行。
   - `extra` 做**浅合并**：只改 `login_shell` 不会把同 target 的其他 extra 键丢掉。
   - 覆盖文件里出现未声明的 target key → 报错并列出可选项。理由：拼错 key（`code_linx`）若静默忽略，人以为配好了、实际还在用占位符，这类「配置写了却没作用」最难查。
2. `load_targets_overlay(path)` 读文件；不存在返回 `{}`（覆盖是可选的）。
3. `load_workflow_def(_text)` 加 `overlay=` 参数。**返回的原文仍是合并前那份**——原文入库用于版本追踪，本地覆盖不该改变它的身份，否则两台机器跑同一个 commit 会有不同 sha。
4. `bugfix/runtime.py` 新增 `_load_targets_overlay()`：先看 `$BUGFIX_TARGETS_OVERLAY`，再看 `definitions/targets.local.yaml`；都不存在返回 `None`；**读失败抛 `RuntimeError_`**——配了却读不懂时静默回落，等于拿占位符去连设备。
5. `_OVERLAY_FILENAMES = frozenset({"targets.local.yaml", "targets.local.yml"})`：`_load_definitions` 用 `glob("*.y*ml")` 扫目录，覆盖文件也在里面，必须跳过，否则每次启动都打一条「定义加载失败 targets.local.yaml 缺少必填字段 id」的假错误。
6. `definitions/targets.local.yaml.example` 提供模板（含 `BUGFIX_TARGETS_OVERLAY` 用法、支持字段表、三条注意事项）；`.gitignore` 排除 `definitions/targets.local.y*ml`。

### 用例（`tests/unit/test_targets_overlay.py`，15 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_overlay_replaces_host_but_keeps_other_fields` | 只写 host 时 kind/user 保留 |
| `test_overlay_merges_extra_instead_of_replacing_it` | extra 浅合并 |
| `test_overlay_does_not_touch_unlisted_targets` | 未提及的 target 不动 |
| `test_overlay_with_unknown_target_key_fails_loudly` | 拼错 key 报错并列出可选项 |
| `test_overlay_rejects_non_target_keys` | nodes 等键被拒 |
| `test_overlay_with_non_mapping_target_patch_fails` | 值必须是映射 |
| `test_empty_overlay_leaves_definition_untouched` | 空覆盖无副作用 |
| `test_merge_returns_new_dict_and_does_not_mutate_input` | 不改入参 |
| `test_load_targets_overlay_missing_file_is_empty` | 文件不存在返回 `{}` |
| `test_load_targets_overlay_rejects_broken_yaml` | 坏 YAML 抛错 |
| `test_runtime_picks_up_local_overlay` | Runtime 真的应用了覆盖 |
| `test_runtime_skips_overlay_file_as_definition` | 覆盖文件没被当定义（连日志一起断言） |
| `test_runtime_env_var_overlay_wins` | 环境变量优先于同目录文件 |
| `test_runtime_raises_on_broken_overlay` | 坏覆盖抛错而非静默回落 |
| `test_runtime_without_overlay_behaves_as_before` | 无覆盖时行为不变 |

### 变异验证

| 变异 | 结果 |
| --- | --- |
| extra 改成整段替换（去掉浅合并分支） | **1 红**（`..._merges_extra_instead_of_replacing_it`） |
| 未声明 target key 改成 `continue` 静默跳过 | **1 红**（`..._with_unknown_target_key_fails_loudly`） |
| 去掉 `if p.name in _OVERLAY_FILENAMES: continue` | **1 红**（`..._skips_overlay_file_as_definition`） |

第三条第一次跑 **15 passed 一条没红**——因为该用例当时只断言 `ids == {"overlay_demo"}`，而覆盖文件加载失败会被 `log.error` 吞掉并 `continue`，「没跳过」和「跳过了」结果一样。补上 `caplog.at_level("ERROR")` + 断言「没有『定义加载失败』日志」之后才真正红。**记录这一点**：只断言最终状态会被兜底逻辑吃掉，得连副作用（日志）一起锁。

### 仍未覆盖

- `targets.local.yaml` 只做了 key 层面校验，字段值（host 拼错、port 非法）不校验——`ShellRunner` 会在 `ssh` 时报错，但报错点离配置很远。
- 覆盖文件目前只覆盖 `targets`；`defaults`（`node_timeout_sec` 等）同样是环境相关，但改动涉及冻结层契约，未扩大范围。

## ISSUE-DEVICE-RESOLVE-1：设备地址靠人手填，工作流不查资产库

| 项 | 内容 |
| --- | --- |
| 位置 | `definitions/bug_fix.yaml`（新增 `resolve_device` 节点）、`bugfix/capabilities/inventory.py:1804-1812`、`schemas/bug_fix_input.json`（新增 `topology`） |
| 严重度 | 高（用户问「我给你 bug 号、仓库路径、用哪些机器去验证，工作流能跑吗」时，第三个输入根本没法自动接上） |
| 发现者 | lead（自查七条阻塞清单第 3 条） |
| 状态 | **已由 lead 修复** |

**现象**

`definitions/bug_fix.yaml` 里 `grep -c inventory` = **0**：拓扑资产库（`inventory.*` 五个能力）写完了，但工作流一个都没用。设备地址靠 `bug_input.device_host` 由人填，`device` 只是个标签。

后果不是「少了点便利」：
- `deploy` 会把固件推到 `device_host` 指的那台机器。人抄错一位 = 刷到别的机器上，这是不可逆的。
- `verify_fix` / `regression` 在控制机跑测试脚本，脚本要自己连设备——地址从哪来？只能硬写进命令里。设备换代或换 IP，命令就得跟着改，而命令是跟 bug 一起存的。

**修法（四处）**

1. `inventory.get` 的 `outputs` 补 6 个顶层稳定字段：`name` / `mgmt_ip` / `arch` / `model` / `access` / `available`。理由写进代码注释：下游要写 `{{ nodes.resolve_device.output.mgmt_ip }}`，如果只在 `device.mgmt_ip` 或 `selected` 里，每个引用点都得记嵌套层级，而 `selected` 的键取决于调用方传了什么 `fields`（不稳定）。

2. `definitions/bug_fix.yaml` 新增 `resolve_device` 节点（`intake` 与 `prepare_repo` 之间，`order` 同步）：

   ```yaml
   resolve_device:
     type: capability
     capability: inventory.get
     when: "inputs.device != null and inputs.topology != null"
     params:
       topology_path: "{{ inputs.topology }}"
       name: "{{ inputs.device }}"
       fields: [device.mgmt_ip, device.arch, device.model, device.extra]
   ```

   `when` **两个条件缺一不可**：只给 `device` 不给 `topology` 时去查库必然 `BAD_PARAMS`，那是把「这次没打算用资产库」误报成「拓扑缺失」——两者处置动作相反（继续跑 vs 停下来补文件）。

3. `deploy` 节点改 `device_host: "{{ nodes.resolve_device.output.mgmt_ip }}"`，并**新增** `host: "{{ inputs.device_host }}"` 作为回落。`deploy.run` 的 `_build_command` 读 `device_host or host`，null 会被跳过，两条不互相覆盖——所以「走资产库」和「老的手填路径」能同时存在。

4. `verify_fix` / `regression` 各加 `env: {BUGFIX_DEVICE, BUGFIX_DEVICE_HOST}`（后者来自 `resolve_device.output.mgmt_ip`）。测试脚本在控制机跑、自己连设备，地址用环境变量现查现给，不写进命令。`test.run` 会丢掉值为 `None` 的 env 项，所以 `resolve_device` 被跳过时这两个变量不出现，不会变成字符串 `"None"`。

5. `schemas/bug_fix_input.json` 新增 `topology` 字段；`device` 的 description 写明「必须与拓扑库 `devices[].name` 完全一致」；`device_host` 标明「仅在没有 topology 可查时手填」。

**回归用例**（`tests/integration/test_device_resolve.py`，5 条）

| 用例 | 锁住的行为 |
| --- | --- |
| `test_device_and_topology_resolve_to_mgmt_ip` | 两个输入都给 → 真查库，`mgmt_ip` / `name` / `arch` / `model` 进顶层 outputs |
| `test_device_without_topology_is_skipped_not_failed` | 只给 device → **SKIPPED**（不是 FAILED），run 照常推进到 analyze |
| `test_no_device_no_topology_is_skipped` | 都不给 → 同样 SKIPPED（兼容老的 `device_host` 手填路径） |
| `test_unknown_device_fails_loudly_and_does_not_advance` | device 名写错 → `DEVICE_NOT_FOUND` + `retryable=False`，run 停在 `resolve_device` / `WAITING_FOR_HUMAN` |
| `test_verify_env_carries_resolved_address` | `verify_fix`/`regression` 的 env 用解析地址；跳过时两项都是 `None`（`test.run` 会丢掉） |

第 4 条是重点：如果把「查不到这台设备」也按跳过处理，工作流会带着空地址跑到 deploy，那时的报错（连不上 / 刷错机器）离根因已经很远。

**变异验证**

| 变异 | 结果 |
| --- | --- |
| `when` 去掉 `and inputs.topology != null` | **1 红**（`..._without_topology_is_skipped_not_failed`：SKIPPED → FAILED） |
| 顶层 `outputs["mgmt_ip"]` 恒 None | **1 红**（`..._resolve_to_mgmt_ip`） |
| `fields:` 清空 | **5 全绿**（预期：顶层稳定字段不依赖 `fields`，这正是加它的理由） |

第三条特意保留为「不红」并记在这里——它不是漏了用例，而是证明「顶层字段与 `fields` 解耦」这个设计成立。

**仍未覆盖**

- 只验证了「`device` 名不存在」这一种失败。拓扑文件本身坏了（`TOPO_MALFORMED` / `TOPO_INVALID`）走的是 `_prepare_or_failure`，与本次改动无关，由 `test_capabilities_inventory.py` 覆盖。
- `topology` 内联整个拓扑对象的路径没写用例（`_resolve_source` 支持 dict，但 `schemas` 里 `topology` 声明成 `string`；要用内联得放宽 schema）。
- 真机未跑：`resolve_device` 查到的地址还没实际用于一次部署（第 6 条的 tftp 部署只在 `test_target_injection` 里用假通道验证过命令形状）。

## ISSUE-EXEC-PASSWORD-1：`BatchMode=yes` 把密码登录彻底关掉，只配密码的机器永远连不上

**位置**：`bugfix/capabilities/_exec.py` 的 `ShellRunner.__init__` / `_ensure_askpass` / `_password_env` / `_wrap`

**现象**

平台的 ssh 调用原先写死 `-o BatchMode=yes`。这个选项的含义是「**禁止一切交互式认证**」，
它连 `SSH_ASKPASS` 一起关掉，于是：

```
$ ssh -o BatchMode=yes your-user@build-host "echo ok"
Permission denied (publickey,password).

$ ssh -o BatchMode=yes admin@192.0.2.22 "uname -m"
Permission denied (publickey,password,keyboard-interactive).
```

用户已经提供了编译机与设备的账号密码，但平台一次都用不上——它只会试公钥。
本机（Windows 控制机）又没有 `sshpass` / `paramiko` / `pexpect`（实测三个都 MISSING），
所以「让用户装个 sshpass」也不是零成本方案。

**为什么这不是「设计如此」**

`Bug_Fix工作流_V1.1_设计补全.md` §1.6 只规定了 target 的 `kind`（local / ssh）与
「用系统 ssh 而不是 paramiko」，理由是复用 `~/.ssh/config` 与密钥代理。
它**没有**要求「必须公钥免密」——那是我把「优先复用已配置的凭据」当成了「只能用凭据」。
于是把一条运维上常见的路径（只有密码）彻底堵死了。

**修法**

密码走 `SSH_ASKPASS`，而不是 `sshpass` 或 `plink`：

1. `ShellRunner.__init__` 从 `target.extra` 读 `password`（别名 `ssh_password`）；
   `local` target 配密码直接报错（本地没有登录这回事，配了说明配置错了）。
2. `_ensure_askpass()` 在私有临时目录（`0o700`）里写一个 askpass 脚本：
   - Windows：`askpass.bat`，内容 `@echo off` + `echo %BUGFIX_ASKPASS_SECRET%`
   - 其他：`askpass.sh`，内容 `printf '%s\n' "$BUGFIX_ASKPASS_SECRET"`
   **脚本本身不含明文**，只回读环境变量。
3. `_password_env()` 返回 `SSH_ASKPASS` / `SSH_ASKPASS_REQUIRE=force` / `DISPLAY` /
   `BUGFIX_ASKPASS_SECRET` 四项，由 `run()` 合并进子进程环境。
4. `_wrap` 在**有密码时**才关掉 BatchMode，并限定
   `PreferredAuthentications=password,keyboard-interactive` + `PubkeyAuthentication=no`
   + `NumberOfPasswordPrompts=1` + `StrictHostKeyChecking=accept-new`；
   没密码时**逐字保持** `BatchMode=yes`（新功能不能改掉默认路径）。

**为什么不用 plink / sshpass**

- `plink` 可用（`-batch -no-antispoof -hostkey SHA256:... -pw ...` 实测成功），但它是
  一个外部可执行文件的路径依赖，且必须预先钉住 hostkey（否则报
  `FATAL ERROR: Cannot confirm a host key in batch mode`），换一台设备就要重钉一次。
- Windows 上 `SSH_ASKPASS` 指向 `.sh` 会失败（`ssh_askpass: posix_spawnp: No such file
  or directory`），必须给 `.bat`——这一点在实现里写进了注释，避免以后有人「顺手改成 sh」。

**关键取舍：密码只经过子进程环境**

| 去处 | 是否含明文 | 说明 |
| --- | --- | --- |
| argv | **否** | 进程列表对同机其他用户可见，密码进 argv 等于公开 |
| askpass 脚本 | **否** | 只 `echo` 环境变量 |
| `ExecResult` | **否** | `run()` 不把 env 写进结果 |
| 落库 / API | **否** | 见 `ISSUE-CRED-LEAK-1`（引擎侧已有兜底脱敏） |

**回归用例**（`tests/unit/test_exec_password.py`，14 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_without_password_keeps_batch_mode_and_ignores_askpass` | 默认路径逐字不变 |
| `test_without_password_injects_no_askpass_env` | 无密码不注入 askpass 环境 |
| `test_password_switches_off_batch_mode` | 有密码才关 BatchMode |
| `test_password_limits_auth_methods_so_ssh_does_not_try_publickey_first` | 限定认证方式 |
| `test_password_never_appears_in_argv` | 密码不进 argv |
| `test_password_goes_through_a_dedicated_env_var` | 走专用环境变量 |
| `test_ssh_password_alias_is_accepted` | 别名可用 |
| `test_empty_password_falls_back_to_batch_mode` | 空串视同未配 |
| `test_askpass_script_does_not_contain_the_password` | 脚本不含明文 |
| `test_askpass_uses_the_right_flavour_per_platform` | 平台各用各的脚本 |
| `test_askpass_template_matches_platform_expectations` | 模板含变量名 |
| `test_askpass_is_reused_within_one_runner` | 同一 runner 复用脚本 |
| `test_password_on_local_target_is_rejected` | 误配早报错 |
| `test_password_does_not_leak_into_exec_result` | 结果不含密码 |

**变异验证**

| 变异 | 结果 |
| --- | --- |
| 密码分支整段拆掉（回到恒 `BatchMode=yes`） | **2 红**（`..._switches_off_batch_mode`、`..._limits_auth_methods...`） |
| `full_env.update(self._password_env())` 换成只设 `SSH_ASKPASS_REQUIRE` | **1 红**（`..._does_not_leak_into_exec_result`，`KeyError: 'BUGFIX_ASKPASS_SECRET'`） |
| `_ASKPASS_BAT` 里写死 `echo pica8` | **2 红**（`..._script_does_not_contain_the_password`、`..._template_matches...`） |

**真机验证（2026-11-28）**

```
ShellRunner(TargetDef(key="dut2", kind="ssh", host=..., user="admin",
                      extra={"login_shell": "plain", "password": "***"}))
  -> exit=0  stdout="armv7l\nREAL_PW_OK"  stderr=""
  -> password NOT in argv: True
  -> pw in result: False
```

**仍未覆盖**

- 只验证了 Windows OpenSSH 9.5p1 的 askpass 行为。Linux/macOS 走 `.sh` 分支只有单测覆盖，没真机跑。
- 键盘交互式认证（`keyboard-interactive`）只在 `PreferredAuthentications` 里列了，没有单独构造场景验证。
- 密码轮换：`ShellRunner` 在构造时读一次密码，run 中途换密码不会生效（一个 run 内不需要）。

## ISSUE-REPRO-EXIT127-1：命令没到设备上，`repro.run` 却报 `ok=True`

**位置**：`bugfix/capabilities/net.py` 的 `infra_failure_kind`；`bugfix/capabilities/repro.py` 的失败分支

**现象（实测复现）**

```
ReproRunCap().run(ctx, {"device": "dut2", "steps": ["show interface brief"],
                       "__runner__": ShellRunner(TargetDef(key="control_local",
                                                          kind="local"))})
  -> ok=True                      <-- 节点被当成「跑通了」
  -> steps[0].exit_code = 127
  -> steps[0].stderr = "bash: line 1: show: command not found"
  -> steps_done = 1, executed = 1
```

`show interface brief` 是设备 CLI 命令，在 Windows 控制机的 bash 上当然不存在。
旧实现只把 97 与 255 当基础设施失败（`looks_like_infra_failure`），127 被归到
「命令自己失败」那一支，于是 `executed += 1`、节点 `ok=True`，回传给 analyze 的
`repro_evidence` 是一条**假观察值**：看起来「命令跑了、输出是空」。

**为什么危险**：下一轮 analyze 会基于「设备上跑过 show interface brief 但什么都没输出」
去推理，可能得出「设备没有接口」这类完全错误的根因，而且报告里看不出破绽
——退出码 127 埋在 `steps[i].exit_code` 里，摘要只说「1/1 步真正执行」。

**修法**

新增 `infra_failure_kind(result) -> "not_found" | "unreachable" | None`：

| 退出码 | stderr 特征 | 返回 |
| --- | --- | --- |
| 97 | — | `unreachable`（workdir 不存在） |
| 126 / 127 | 含 `command not found` / `: not found` / `no such file or directory`，或 stderr 为空 | `not_found` |
| 255 | 含 ssh 失败特征，或 stderr 为空 | `unreachable` |
| 其他 | — | `None`（命令自己失败，算证据） |

`repro.run` 的失败分支据此分成两个错误码：

- 全部步骤都没跑起来、且有 `not_found` → `COMMAND_NOT_FOUND`（`retryable=False`，
  因为要人改 target 或改步骤，重试同样配置不会变）
- 否则 → `DEVICE_UNREACHABLE`（`retryable=True`，网络类问题值得重试）

报错文案也分开：`not_found` 会说「这些命令没有到达设备，请确认复现命令属于设备 CLI
且 target 指向设备本身」。

**为什么不改 `looks_like_infra_failure`**

第一版就是这么改的，结果 `test_capabilities_switch_gdb.py::test_gdb_check_missing_binary_is_gdb_missing`
立刻红。原因：`switch.gdb action=check` **故意依赖 127**——它跑
`command -v <binary> && <binary> --version`，没装 gdb 时就是 127，那正是它要报告的
`GDB_MISSING`。把 127 提到基础设施层，等于把「gdb 没装」判成「设备连不上」。

⇒ 两个场景对 127 的语义相反，必须各用各的判据。`looks_like_infra_failure`
保持原样（只认 97 / 255），`infra_failure_kind` 是 repro 专用的新函数。

**回归用例**（`tests/unit/test_capabilities_b.py`）

| 用例 | 锁住什么 |
| --- | --- |
| `test_repro_run_command_not_found_is_not_a_success` | 127 + `command not found` ⇒ `ok=False`、`COMMAND_NOT_FOUND`、`retryable=False`、`executed=0` |
| `test_repro_run_partial_not_found_keeps_going` | 一步 127、一步真跑 ⇒ `ok=True` 但 `executed=1`、`failed_steps[0].category="not_found"` |

**变异验证**

| 变异 | 结果 |
| --- | --- |
| `infra_failure_kind` 退回「只复用 `looks_like_infra_failure`」 | **2 红**（上面两条） |

**仍未覆盖**

- 只覆盖了 `exit 127 + command not found` 与「stderr 为空」两种。126（不可执行）、
  设备自己脚本内部 127（stderr 带设备路径）没有单独用例。
- 「命令发错机器」这一类里，`not_found` 只能事后从退出码看出来；平台没有在
  **执行前**判断「这条命令是否属于目标机器的能力」。属于设计边界（平台不可能
  知道任意设备支持哪些命令）。

## ISSUE-DEPLOY-PULL-1：产物在编译机上，`deploy` 却让控制机去读它

**位置**：`bugfix/capabilities/deploy.py` 的 `_build_command`（新增 `pull` 分支）与 `run()`（通道切换）

**现象（实测复现）**

`build.run` 只在编译机上算 sha256，**不把产物搬回控制机**
（`build.py` 头部：「只记录路径/大小/sha256……产物仍留在目标机上」，:17-18）。
而 `build` 与 `deploy` 的 target 不同：前者 `code_linux`，后者 `control_local`。
于是 tftp 部署拼出来的命令是：

```
curl -sS --fail --tftp-blksize 512 -T /home/dev/repos/your-repo/build/PicOS-x86h.bin tftp://192.0.2.22/
```

在 Windows 控制机上执行：

```
ok=False  code=DEPLOY_FAILED  exit=26
curl: cannot open 'C:/Users\dev\repos\your-repo\build\PicOS-x86h.bin'
curl: (26) Failed to open/read local data from file/application
```

（MSYS 把 `/home/...` 当成了 `C:/Users/...`。）

**为什么不能靠「把产物拉回控制机」解决**

P0-1 真编出来的包是 **327317797 字节**。控制机 → 设备如果走推送，等于
「编译机 → 控制机 → 设备」两跳，中间那跳还要多存 327 MB，且控制机与设备之间
的链路未必比编译机到设备更快（实测编译机与设备同网段，两者直连）。

**用户给的方案（2026-11-28）**：「使用 curl -u 不能下载吗。有账号密码。还有文件
位置路径。使用 ftp 协议下载即可。或使用 scp 也行」「登录交换机 linux 直接使用
第二点的方式不就可以获取版本包了吗」⇒ **让设备自己拉**。

**实测：设备侧确实能拉（决定性证据）**

编译机上放一个小探针文件 `/srv/vic/_wf_probe.txt`（内容 `hello`），从设备上：

```
$ curl -sS -m 15 -w "code=%{http_code} size=%{size_download}"        http://192.0.2.16/vic/_wf_probe.txt
hello
code=200 size=6

$ tftp -g -r vic/_wf_probe.txt -l /tmp/t2.txt 192.0.2.16
hello
```

两条路都通，因为编译机上 **http 的 `DocumentRoot` 与 tftp 的 `TFTP_DIRECTORY`
是同一个目录**（`/home/tftp -> /srv`，Apache `DocumentRoot /srv`）。

> **落点已改：包不要放 `/srv`。** 上面那次探针是在公共目录上做的，事后被用户
> 纠正（2026-12-02）。`/srv/vic` 虽 777 可写，但它是公共下载目录：放进去等于
> 对内网任何人不鉴权可下。**现在用 `sftp://`，文件放自己的家目录**：
> `sftp://<user>@<build-host>/home/<user>/pkgs/PicOS.bin`。设备侧 curl 带
> libssh2，sftp 直接可用。依据：ISSUE-SRV-VIC-1。

**注意：编译机上没有 ftp 服务端**（用户提到 `curl -u` 走 ftp）：

```
$ ls /usr/sbin | grep -E 'vsftpd|proftpd|pure-ftpd|in.ftpd'   # 全 MISSING
$ curl ftp://192.0.2.16/                                       # port 21: Connection refused
```

⇒ 用 http 或 tftp，`curl -u` 那套在这台机器上没有服务端可连。这也是为什么
实现里统一用 `curl`（设备上的 curl 的 `Protocols:` 同时含 http/https/ftp/tftp，
一个工具覆盖全部情况）。

**修法**

1. `_METHODS` 增加 `"pull"`，`_build_command` 增加对应分支：

   ```
   curl -sS -fL -o <dest> <source_url>
   ```

   `source_url`（别名 `url`）与 `dest` 都是必填，缺哪个就报哪个。
2. `run()` 在 `method == "pull"` 时**换通道**：部署命令交给
   `__verify_runner__`（设备通道）执行，而不是 `__runner__`（控制机）。
   没有设备通道时直接 `MISSING_DEVICE_CHANNEL`（`retryable=False`），
   **不**退化成在控制机上执行。
3. pull 不要求本地产物（`source is None and method != "pull"`），也不传 `workdir`
   （workdir 属于控制机，设备上没有那个目录，带过去会撞 `exit 97`）。
4. `schemas` 增加 `source_url` / `deploy_dest`，`deploy_method` 枚举加 `pull`
   并把默认值改成 `pull`——默认值选「能真的跑通的那条」，而不是「设计文档里
   最先写的那条」。
5. `definitions/bug_fix.yaml` 的 `deploy` 节点补 `source_url: "{{ inputs.source_url }}"`
   与 `dest: "{{ inputs.deploy_dest }}"`。

**为什么通道写错比「报错」更危险**

如果 pull 命令发到控制机：`curl` 会成功（它确实从源站下到了控制机本地），
`verify_cmd`（走设备通道）会读到**设备的当前版本**。若设备恰好已经是目标版本，
整条流程会显示「部署成功」而设备其实一个新字节都没变；若版本不同，则会报
`VERIFY_FAILED`，让人以为「下载的文件是坏的」。两种结论都指向错误方向。

**真机端到端验证（2026-11-28，dut2 = `192.0.2.22`，真 PicOS）**

```
预检（设备直连编译机 http）:
  exit=0  out="hello"  code=200 size=6

pull 部署（源=http 探针文件，dest=/data/pulltest.txt，不用真镜像以免刷机）:
  [info] [deploy] $ curl -sS -fL -o /data/pulltest.txt http://192.0.2.16/vic/_wf_probe.txt
  [info] [deploy] $ cat /data/pulltest.txt
  ok=True  summary=部署到 dut2 成功  verify_output='hello'

设备上的文件:
  -rw-r--r-- 1 admin xorp 6 Nov 28 05:07 /data/pulltest.txt
  hello

反例（不声明 verify_target，只有控制机通道）:
  [warn] 没有独立的 verify_target……
  ok=False  code=MISSING_DEVICE_CHANNEL  发出的命令: 0 条
```

**回归用例**（`tests/unit/test_deploy_pull.py`，10 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_pull_builds_a_download_not_an_upload` | 是 `-o`（下载）不是 `-T`（上传） |
| `test_pull_requires_a_source_url` | 缺地址报错，不拿本地路径凑 |
| `test_pull_requires_a_destination` | 缺落地路径报错 |
| `test_pull_accepts_url_alias` | `url` 别名可用 |
| `test_pull_runs_download_on_the_device_channel` | **下载发给设备通道，控制机收到 0 条** |
| `test_pull_without_a_device_channel_is_refused` | 只有一条通道时报 `MISSING_DEVICE_CHANNEL` 且不发命令 |
| `test_pull_does_not_pass_the_control_machine_workdir` | 不带控制机 workdir |
| `test_non_pull_method_still_uses_the_deploy_channel` | tftp 等旧方式行为不变 |
| `test_pull_is_in_the_supported_method_list` | 枚举里有 pull |
| `test_unknown_method_still_fails_loudly` | 未知方式仍报 `UNSUPPORTED_METHOD` |

**变异验证**

| 变异 | 结果 |
| --- | --- |
| pull 不换通道（退回「全都用 `runner`」） | **3 红**（`..._device_channel`、`..._without_a_device_channel_is_refused`、`..._does_not_pass_the_control_machine_workdir`） |
| pull 也要求本地产物（去掉 `method != "pull"`） | **3 红**（同上三条） |

**仍未覆盖**

- 真机只跑了 6 字节探针文件，没跑 327 MB 真镜像（会真刷机）。大文件在 `/data`
  上的空间够（443 MB 总 / 328 MB 可用），但没有实测过一次完整下载的耗时与校验。
- `verify_cmd` 与下载的配合只验证了 `cat <dest>`；真正的刷机（`sudo upgrade
  <镜像>`）串接、刷机后重启、版本回读这一整套没有跑。刷机命令的正确形态已在
  dut3 上查明并写进 `docs/HARNESS_INTEGRATION.md` 的「刷机」一节：用
  `sudo upgrade <镜像>`，不要调 `/pica/bin/upgrade.sh` 之类的包装脚本；注意该
  命令在 ssh 会话里会**断开连接并自动重启**（`upgrade_by_inband_serial` 把升级丢到
  后台后无条件 `reboot -f`），所以 `deploy.run` 的 `verify_cmd` 不能与它放同一节点。
- 设备侧 curl 的 tftp 分支实测可用（`tftp -g` 也通），但 `curl tftp://` 只在编译机
  侧试过；`_build_command` 生成的是单条 curl，两种 URL 都能表达，没有为 tftp 单独写用例。
- 编译机没有 ftp 服务端，所以用户提到的 `curl -u ftp://` 这条路目前无服务端可连；
  若将来要支持，需要在编译机上装 vsftpd 并配用户，属环境变更（未做）。

## ISSUE-GIT-MOTD-1：编译机的 MOTD 混进 stdout，`git` 把登录横幅当成 commit SHA

- 位置：`bugfix/capabilities/_exec.py` 的 `_wrap_with_marks` / `_strip_marks` 与
  `run()` 里的剥离调用；`bugfix/capabilities/git.py` 的 `_pick_commit` / `_rev_parse`。
- 发现者：lead（真机端到端验证 `git.prepare_workspace` 时踩到）。
- 状态：已由 lead 修复（两道防线：执行层剥标记 + `git` 层只认 40/64 位 hex）。

### 现象

对编译机（`login_shell=login`，即 `bash -lc`）执行 `git.prepare_workspace`：

```
ok=False  code=WORKTREE_CREATE_FAILED
Preparing worktree (new branch 'bugfix-runP2')
fatal: not a valid object name: 'System information as of time: 	Sat Nov 28 01:31:26 PM CST 2026'
```

`base_commit` 不是 commit，而是 MOTD 的第一行。

### 根因

`ShellRunner._wrap` 的 ssh 远端是 `bash -lc '<inner>'`；`bash -lc` 会加载
`/etc/profile`，而该编译机在 profile 里打印 MOTD（`System information as of time:`
/ `System load:` / `* Code Repo:` …）。MOTD 走 stdout，进到 `ExecResult.stdout`。

`git.py` 的 `_rev_parse` 当时写作：

```python
return r.stdout.strip().splitlines()[0] if r.stdout.strip() else None
```

「取第一行」在干净输出上正确，在带横幅的输出上必然取错。

### 影响面（不止 rev-parse）

| 消费者 | 后果 |
| --- | --- |
| `_rev_parse`（`git.py:129`） | `base_commit` 是 MOTD 文本 → `worktree add` 失败 |
| `git.diff` 的 `patch.stdout` | 落盘的 `changes.patch` 以 MOTD 开头，**不能直接 `git apply`** |
| `git.status` / `git.list_changed` | 行解析遇到横幅行可能误判为路径 |
| `_dir_exists`（`git.py:151`） | 用 `.endswith("yes")`，侥幸不受影响 |

与 ISSUE-BUILD-MOTD-1 同源（那边用 `@@ART@@` 前缀过滤），区别是本条影响的是
所有基于 stdout 的消费者，不只是产物收集。

### 修法

**第一道防线：执行层剥标记。** `_exec.py` 新增

```python
_BEGIN_MARK = "@@BUGFIX-OUTPUT-BEGIN@@"
_END_MARK = "@@BUGFIX-OUTPUT-END@@"

def _wrap_with_marks(command: str) -> str:
    return (
        f"printf '%s\\n' {_BEGIN_MARK!r}; "
        f"{command}; "
        "__bugfix_rc=$?; "
        f"printf '%s\\n' {_END_MARK!r}; "
        "exit $__bugfix_rc"
    )

def _strip_marks(text: str) -> str: ...
```

`_wrap` 的 `inner` 由 `set -o pipefail; {command}` 改为
`set -o pipefail; {_wrap_with_marks(command)}`；`run()` 在 `_truncate` 之前
`out = _strip_marks(out)`。

为什么不逐个解析器修：解析器只能猜「哪一行才是答案」，猜错就是静默取到垃圾；
在执行层剥掉之后，上游看到的 `stdout` 就等于命令自己的 stdout，与对端打了多少
banner 无关。`login_shell="none"` 不加标记（没有 shell 能执行 `printf`）。

一处细节：`_strip_marks` **不能**剥结束标记之前的尾换行——`printf` 的换行在标记
之后，剥了会把 `echo out` 变成 `out`，与 `printf out` 无法区分。

**第二道防线：`git` 层只认 SHA。** 新增

```python
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")

def _pick_commit(stdout: str) -> str | None:
    for line in stdout.splitlines():
        token = line.strip()
        if _COMMIT_RE.match(token):
            return token
    return None
```

`_rev_parse` 改为 `return _pick_commit(r.stdout)`。挑不到时返回 `None`（而不是
拿「看起来像第一个」的东西顶上），调用方已有「base_commit 为 None 就报错」的路径。

### 用例（`tests/unit/test_exec_wrap.py` 24 例，新增 9 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_strip_marks_keeps_only_command_output` | MOTD/提示符在标记之外，只留中间 |
| `test_strip_marks_without_marks_returns_input_unchanged` | 无标记时不能吞内容（`none` 模式与旧对端） |
| `test_strip_marks_without_end_mark_keeps_everything_after_begin` | 对端被打断时给标记之后的内容，不是空串 |
| `test_marks_flow_preserves_exit_code_and_pipefail` | 0/1/42 与 `false \| true` == 1 |
| `test_marks_flow_keeps_stdout_and_stderr_apart` | `stdout`/`stderr` 不混 |
| `test_marks_flow_still_returns_97_for_missing_workdir` | `exit 97` 穿过标记层 |
| `test_marks_are_not_added_in_none_mode` | `none` 模式不长标记 |
| `test_run_strips_login_banner_from_real_output` | 端到端：假进程返回 MOTD+标记，`run()` 只留 SHA |
| `test_run_output_never_contains_marks` | 真跑一次，标记不泄漏给调用方 |

另 `tests/unit/test_capabilities_a.py` 新增
`test_git_prepare_workspace_ignores_login_banner_before_sha`（假 runner 返回
「MOTD + SHA」，断言 `base_commit` 是 `a`×40 且不含 `System information`）。

原有 4 条逐字断言改为标记感知（`argv[-1] == "bash -lc " + shlex.quote(_inner(...))`、
`argv[1:] == ["-lc", _inner(...)]` 等），并把期望值收敛到 `_inner()` 助手。

### 变异验证

| 变异 | 结果 |
| --- | --- |
| `run()` 里去掉 `out = _strip_marks(out)` | **4 红**（`test_local_runner_keeps_loops_intact`、`..._stdout_and_stderr_apart`、`..._strips_login_banner_from_real_output`、`..._output_never_contains_marks`） |
| `_strip_marks` 退化成原样返回 | **6 红** |
| `_rev_parse` 退回「取第一行」 | **1 红**（`test_git_prepare_workspace_ignores_login_banner_before_sha`） |

恢复后 24 + 42 全绿，全量 **581 → 591 passed**。

### 真机验证（2026-11-28 13:50，编译机 `build-host`）

```
prepare ok= True
  base_commit= 04385b26910bf3b36760706463127409876df2eb  len= 40
  workspace= <build-host>/tmp/wt-marker-probe/bugfix-runMOTD
diff ok= True  empty= True  stat_lines= 0
cleanup rc= 0
```

修复前同一调用报 `WORKTREE_CREATE_FAILED` + `not a valid object name: 'System
information as of time: ...'`。探针 worktree / 分支 / 临时目录已清理，
`git worktree list` 只剩主工作区。

### 仍未覆盖

- 只在这台 Debian 编译机上验证过 MOTD 场景；其他发行版若把横幅打到 **stderr**
  则本来就不受影响（本修法也不改变 stderr 行为）。
- `login_shell="none"` 没有标记，因此对端 CLI 自己的 banner 仍会留在 stdout；
  那条路径依赖 `switch.picos` 之类的文本清洗，不在本条范围。
- `git.status` / `git.list_changed` 未单独造「带 MOTD 的输入」用例；它们靠执行层
  第一道防线保护，第二道防线只覆盖了 `_rev_parse`。

## ISSUE-VERIFY-CRED-1：换设备只换了地址，凭据还挂在原来那台机器上

**位置**：`bugfix/engine/engine.py` 的 `verify_target` 注入段（`verify_host` 之后新增 `verify_device`）；`definitions/bug_fix.yaml` 的 `deploy` 节点参数；`definitions/targets.local.yaml`（不进仓库）。

### 现象

真跑 14 节点工作流，前 13 个全过，`deploy` 报：

```
deploy FAILED DEPLOY_FAILED  部署到 dut3 失败（exit=255）：
admin@192.0.2.23: Permission denied (publickey,password).
```

`verify_host` 明明已经把地址换成了 dut3 的 `192.0.2.23`，密码却还是 `device_picos` 里那一个。

### 根因

`verify_host` 只覆盖 `TargetDef.host`，`extra` 原样带过去。而实验室 6 台同型号机器的**账号一样、密码不一样**（本席逐台串行实测，避免触发设备的 recent 限速）：

| 设备 | mgmt_ip | 密码 | `uname -m` |
|---|---|---|---|
| dut1 | 192.0.2.21 | `pica8` | armv7l |
| dut2 | 192.0.2.22 | `pica8` | armv7l |
| dut3 | 192.0.2.23 | `<设备密码>` | armv7l |
| dut4 | 192.0.2.24 | `<设备密码>` | armv7l |
| dut5 | 192.0.2.25 | `<设备密码>` | armv7l |
| dut6 | 192.0.2.26 | `<设备密码>` | armv7l |

于是 `device_picos.extra.password = <A 组密码>` 只能连 dut1/dut2/dut5，dut3/dut4/dut6 一律 `Permission denied`。

### 为什么这是缺陷，不是配置没写对

`verify_host` 的语义是「同类设备里挑一台连」，凭据是「每台一个」。把两件事塞进同一个 target，必然串用 —— 而串用的表现是 `Permission denied`，看起来像网络问题或部署命令写错，排查方向会被完全带偏。多机型实验室（甚至只是同一批机器换了密码）都会踩。

### 修法

新增节点参数 `verify_device`（设备名），引擎据此从 `target.extra.device_credentials` 里取那一份凭据，**浅合并**进 `extra`：

```python
verify_device = params.get("verify_device")
if isinstance(verify_device, str) and verify_device.strip():
    device_name = verify_device.strip()
    creds = (verify_target.extra or {}).get("device_credentials")
    if isinstance(creds, dict) and creds:
        patch = creds.get(device_name)
        if not isinstance(patch, dict):
            raise EngineError(
                f"target {verify_key!r} 的 extra.device_credentials 里没有"
                f"设备 {device_name!r}（已配置 {sorted(creds)}）；"
                "静默回落会拿别的机器的密码去连，报出来的却是认证失败"
            )
        merged_extra = dict(verify_target.extra or {})
        merged_extra.update(patch)
        verify_target = replace(verify_target, extra=merged_extra)
```

四条设计取舍：

1. **凭据不进拓扑库**：`inventory.load` 会把整份拓扑读入并落成 `topology_snapshot.json` 证据，密码写进去就等于写进证据（与 ISSUE-CRED-LEAK-1 是同一类风险）。所以凭据表挂在 target 的 `extra` 上，通常落在 `targets.local.yaml`（已被 `.gitignore:52` 排除）。
2. **配了表却没有这台机器时直接报错**，不回落共享密码。回落就是本条 bug 本身。
3. **浅合并而非整段替换**：只改 `password` 时不能把 `login_shell: plain` 丢掉 —— 丢掉就会拿 `bash -lc` 去连 PicOS，命令被 `/etc/profile.d/picos.sh` 吞掉还返回 0（ISSUE-EXEC-LOGIN-1）。
4. **用 `replace` 不改 `wf.targets`**：同进程后续节点还要用原始定义。

`definitions/bug_fix.yaml` 的 `deploy` 节点新增一行：

```yaml
verify_device: "{{ inputs.device }}"
```

### 回归用例（`tests/unit/test_target_injection.py`，7 → 12 例）

| 用例 | 锁住什么 |
|---|---|
| `test_verify_device_swaps_in_that_machines_password` | 连 dut3 时用 `pw-three`，且 `login_shell` 仍是 `plain` |
| `test_verify_device_picks_a_different_password_for_a_different_machine` | 同一份定义换一台机器，密码跟着换 |
| `test_verify_device_does_not_mutate_the_definition` | `wf.targets` 里的 `password`/`host` 不变 |
| `test_unknown_verify_device_fails_instead_of_falling_back` | 表里没有这台 → 节点 FAILED、能力没被调用 |
| `test_without_device_credentials_the_shared_password_still_works` | 没配表时保持原行为（单机型实验室不受影响） |

### 变异验证

| 变异 | 结果 |
|---|---|
| 整段 `verify_device` 逻辑删掉（回到只换 host） | **3 红**（swaps_in_that_machines_password / picks_a_different_password / unknown_verify_device_fails） |
| 表里没有这台时静默 `pass` 而不是报错 | **1 红**（`unknown_verify_device_fails_instead_of_falling_back`） |
| `merged_extra = dict(patch)`（整段替换而非合并） | **1 红**（`swaps_in_that_machines_password`，`login_shell` 丢了） |

### 真机验证（2026-11-28 14:16）

同一份 `_probe_run.py`、`device: dut3`（密码与 `device_picos.extra.password` 不同）：

```
deploy SUCCEEDED  deployed_version=Software Version : 9.8.7-fixbug-18897-EC1/bdc7bfe9b1
verify_fix SUCCEEDED  verdict=pass total=1 passed=1
regression SUCCEEDED  verdict=pass total=1 passed=1
report SUCCEEDED  markdown_bytes=2200
handoff SUCCEEDED
FINAL: WAITING_FOR_REVIEW
```

14 个节点里 13 个 SUCCEEDED、`reproduce` 按 `when` 跳过（`needs_repro == false`）。

### 仍未覆盖

- 只有 6 台 arm 设备可用；既是 `verify_host` 又是 `verify_device` 的组合在真实多机型（不同 `login_shell`）上没验过 —— 现有 6 台全是 `plain`。
- `device_credentials` 的值除了 `password` 之外还能放什么（如 `user`、`login_shell`）没有用例锁住，实现上是 `extra.update`，理论上都支持。
- 凭据表本身没有校验（拼错设备名只有到运行时报错）；也未检查明文密码是否被误提交 —— 靠 `.gitignore` 与 `tools/check_no_internal_ids.py` 两道防线。

---

## ISSUE-DEPLOY-UPGRADE-1：刷机必须「提交 → 等回来 → 回读」，不能一条命令干完

**位置**：`bugfix/capabilities/deploy.py`（`_looks_like_disconnect` / `_probe_ok` /
`_sleep` / `_resolve_wait_sec` / `_resolve_attempts`，以及 `DeployRunCapability.run`
第 2 段「真刷机」）；`definitions/bug_fix.yaml` 的 `deploy` 节点；
`schemas/bug_fix_input.json` 的 `upgrade_cmd` / `reconnect_wait_sec` / `reconnect_attempts`。

**现象**：`deploy` 原来只做到「包落地 + 版本回读」。想加自动刷机，最直觉的写法是
把 `sudo upgrade <bin>` 和随后的 `show version` 拼成一条命令，或者紧接着发下去。
这两种写法都错，而且错法相反：

- 把刷机命令的**非零退出**当失败 → 刷机永远失败。因为 `sudo upgrade` 在 ssh 会话里
  的正常结局就是连接被掐断（设备重启），客户端拿到的是 255 和
  `client_loop: send disconnect: Connection reset`。
- 把**退出码 0** 当成功 → 刷失败也报成功。因为脚本内部是
  `(run_bin "$@" || true); sync; sudo reboot -f`：退出码被 `|| true` 吞掉，
  `reboot -f` 无条件执行。命令「成功返回」既不能证明刷上了，也不能证明没刷上。
- 紧接着发 `show version` → 设备正在重启，连接被拒，得到一个与镜像无关的失败。

**实测依据**（dut3 / PicOS 9.8.7 / S5860-48XMG-U / armv7l）：
`/usr/sbin/upgrade` 在 `IS_RJ_ARM=1` 且 `arch=armv7l` 时走
`upgrade_by_inband_serial`；dut3 的 `systemctl` 存在、`tty` 不是 `ttyS`、`is_serial=0`
⇒ 走 ssh 分支，实际执行

```
sudo nohup bash -c '. /usr/sbin/upgrade-functions; ... (run_bin "$@" || true); sync; sudo reboot -f' -- "$@" >nohup.out 2>&1 &
sleep 1800
```

`sudo upgrade --help`（把 `--help` 当镜像名）实测触发了一次重启：15:04 断开、
15:08 恢复，约 3–4 分钟；版本号未变（本来就没真刷）。这条既是「退出码不可信」的
证据，也是「读用法必须不带参数」的教训。

**修法**（三段式，全部在 `deploy.run` 内）：

1. `upgrade_cmd` 在**设备通道**上执行（`deploy_runner`，pull 模式下即
   `__verify_runner__`），不带 workdir。退出码 0 → `upgrade_submitted = True`；
   `_looks_like_disconnect()` 命中 → 也 `True` 并记日志「这是设备重启的预期症状」；
   否则 `UPGRADE_FAILED`（`retryable=False`，重试会再刷一次）。
2. 定时探测：`for index in range(1, attempts + 1)`，先 `_sleep(wait_sec)` 再发
   `echo __bugfix_ready__`；`_probe_ok()` 要求 **退出码 0 且回显含标记**。用尽报
   `DEVICE_NOT_BACK`（`retryable=False`）。
3. 设备回来后**才**执行 `deploy_verify_cmd`，继续走原有版本比对（刷机成功 ≠
   刷对了镜像，版本对不上仍报 `VERSION_MISMATCH`）。

四条设计取舍：

- **为什么断连算成功**：断连是重启的症状，不是失败证据。真正的判据只能是「它回来了
  并且版本变了」。
- **为什么 5 分钟 × 6 次**：dut3 一次实测约 3 分钟回来；设备启动后还要稳一会儿。
  6 × 5 = 30 分钟，对 arm 刷 60MB 镜像（通常 5–10 分钟）留了 3 倍余量。两个数都能
  被 `reconnect_wait_sec` / `reconnect_attempts` 覆盖，真机调试时不必干等。
- **为什么探测命令必须极轻**：设备刚启动 CPU 很紧，`show version` 要拉 CLI，会把
  「还在启动」误判成「没回来」，白等一轮。
- **为什么 `__sleep__` 要单独抽出来**：一条刷机用例真等 30 分钟，测试就没人跑了。
  `_sleep(seconds, override)` 让用例只记录「想等多久」。

**回归用例**（`tests/unit/test_deploy_upgrade.py`，14 例）：

| 用例 | 锁的是什么 |
| --- | --- |
| `test_reconnect_defaults_match_the_documented_policy` | 300 / 6 / 探测命令是文档写死的约定 |
| `test_upgrade_disconnect_then_reconnect_then_version_read` | 断连→探测到→回读，happy path |
| `test_upgrade_clean_exit_is_also_accepted` | 同步刷机的平台也能用 |
| `test_reconnect_keeps_trying_until_the_device_answers` | 第 3 次才回来时前两次不能放弃 |
| `test_device_never_comes_back_after_all_attempts` | 用尽报 `DEVICE_NOT_BACK`，且只探 6 次 |
| `test_upgrade_command_error_is_not_treated_as_success` | 真报错报 `UPGRADE_FAILED` 且不进探测循环 |
| `test_probe_without_marker_is_not_counted_as_recovered` | 退出码 0 但没标记不算恢复 |
| `test_without_upgrade_cmd_nothing_changes` | 不填时行为与旧版完全一致 |
| `test_wait_and_attempts_can_be_overridden` | 间隔/次数可覆盖 |
| `test_invalid_reconnect_values_fall_back_to_defaults` | 非法值回落默认 |
| `test_wrong_version_after_upgrade_fails` | 刷上了但不是这个镜像 → `VERSION_MISMATCH` |
| `test_log_records_every_probe_attempt` | 日志里有 `(reconnect 2/6)` 与「第 2 次恢复」 |
| `test_definition_wires_upgrade_inputs_into_deploy` | YAML 三个参数真接到 `inputs.*` |
| `test_none_upgrade_cmd_means_no_upgrade` | 插值成 `None` 时不会把 `"None"` 当命令发 |

**变异验证（6 次，全部精准触发）**：

| 变异 | 结果 |
| --- | --- |
| `_looks_like_disconnect` 恒返回 False | 7 红 |
| `_probe_ok` 不看标记只看出码 | 1 红（`..._without_marker_...`） |
| 去掉 `_sleep` 调用 | 5 红 |
| 任何非零退出都算断连 | 1 红（`..._error_is_not_treated_as_success`） |
| `attempts = 1` | 4 红 |
| YAML 去掉 `upgrade_cmd` 接线 | 1 红（`..._wires_upgrade_inputs_...`） |

恢复后全量 **610 passed**。

**仍未覆盖**：

- **没有真机跑过完整刷机**。本轮只验证了「`--help` 会触发重启」这条副作用，以及
  三段各自的判据；真正的「刷 327MB / 60MB 镜像 → 版本变化」需用户授权指定设备
  （会真刷机，回滚要再刷一次）。
- **5 分钟间隔只有 dut3 一次样本**（约 3 分钟回来）。苦等 30 分钟的上限是估算，
  不是实测。
- Windows OpenSSH 在断连时把错误写 stderr 还是 stdout 未逐一确认，
  `_looks_like_disconnect` 两处都看，但只验证了两种来自真机的文案。

## ISSUE-ENV-PARAMS-1：运维参数散在四处，改一个地址要动代码或手改 YAML

**位置**：新建 `bugfix/envfile.py`（参数目录 + `.env` 解析 + overlay 合成）、
`tools/gen_env_docs.py`（从参数目录生成 `.env.example` 与 `docs/CONFIG.md`）、
`tests/conftest.py`（测试环境隔离）；接线点 `bugfix/__main__.py`、`bugfix/api/app.py`、
`bugfix/mcp/server.py`、`bugfix/runtime.py`、`bugfix/capabilities/{net,build,deploy,repro,switch}.py`。

**现象**：想换一台编译机或一台被测设备，得同时改四个地方，而且其中三处没有任何提示。

1. `definitions/targets.local.yaml` —— 地址、账号、密码、`workdir`。
2. 各能力模块的模块级常量：`build.py:41 DEFAULT_TIMEOUT_SEC=3600`、
   `deploy.py:33 DEFAULT_TIMEOUT_SEC=1800`、`net.py:57 DEFAULT_TIMEOUT_SEC=60`、
   `net.py:60 MAX_CAPTURE_SEC=1800`、`repro.py:54 DEFAULT_REPRO_TIMEOUT_SEC=120`、
   `switch.py:191 DEFAULT_TIMEOUT_SEC=60`、`switch.py:201 MAX_CONFIG_COMMANDS=200`、
   `switch.py:1357 MAX_PICOS_COMMANDS=MAX_CONFIG_COMMANDS`、
   `db/store.py:37 DEFAULT_MAX_LEASE_EXPIRIES=3`、`api/app.py:52 DEFAULT_SCHEDULER_INTERVAL=5.0`。
3. `schemas/bug_fix_input.json` —— 30 个业务输入字段。
4. 零散 `os.environ.get(...)`：`api/app.py:128-134`、`mcp/server.py:354-386`、
   `runtime.py:129`（`BUGFIX_TARGETS_OVERLAY`）、`_exec.py`（`BUGFIX_ASKPASS_SECRET` / `DISPLAY`）、
   `switch.py:3030`（`BUGFIX_SCP_PASS`）。

后果不是「不方便」，是「配了不生效」：同一个变量名在 API 与 CLI 两处默认值可以不一样；
超时想调只能改源码；开发机上有一份 `.env` 会让测试用真地址跑（见下）。

**修法**：把参数收进一个可枚举的目录，其余全部由目录派生。

- `bugfix/envfile.py` 的 `PARAM_SPECS: tuple[ParamSpec, ...]` 现 **37 项**，
  分七组：部署形态、编译机、被测设备、资产库、超时、重试与等待、上限。
  `ParamSpec` 是 `NamedTuple(name, kind, default, doc)`，`kind` 只允许 `str/int/float/bool`。
- 读取一律走 `env_str` / `env_int` / `env_float` / `env_bool` / `env_int_list`。
  **调用点每次现读，不在模块级写 `X = env_int(...)`**：模块级只在 import 时求值一次，
  之后 `load_env_files()` 就不再生效，测试也无法逐例覆盖。
- `targets_overlay_from_env()` 把 `BUGFIX_BUILD_*` / `BUGFIX_DEVICE_*` 拼成与
  `targets.local.yaml` 同形状的覆盖结构；**只输出配了值的字段**（空字符串不当成
  「覆盖成空」，否则会清掉 `host`）。`BUGFIX_DEVICE_CREDENTIALS` 支持
  `dut3=<密码>` 与 `dut3=admin:<密码>` 两种写法。
- `runtime._load_targets_overlay` 现在是三源合并，后者覆盖前者：
  `.env` → `definitions/targets.local.yaml` → `$BUGFIX_TARGETS_OVERLAY`。
- `tools/gen_env_docs.py` 从 `PARAM_SPECS` 同时生成 `.env.example` 与 `docs/CONFIG.md`，
  `--check` 只比对不写；`GROUPS` 必须完整划分 `PARAM_SPECS`（漏一个参数就 `SystemExit`）。

**两类参数的边界（重要，不是风格问题）**：
运维参数（地址、账号、超时、上限）进 `.env`；业务参数（`bug_id` / `device` /
`build_command` / `source_url` …）**必须**走 `bug_input`，不进 `.env`。
理由：把「这次刷哪台机器」做成 env 兜底，就会变成「忘了传就默默刷到默认那台」——
这正是 ISSUE-VERIFY-CRED-1 那类事故的形状（用别的机器的凭据连上了，报出来的却是别的问题）。

**顺带修掉两个测试隔离缺陷**（实测数字，不是推测）：
- 单文件内泄漏：`_clean_environ` 原来只用 `monkeypatch.delenv` 清进入时的变量，
  但被测代码是直接写 `os.environ[key] = value`，monkeypatch 记录不到这种写入。
  `pytest tests/unit/test_envfile.py tests/unit/test_frozen_fixes.py` → **7 failed, 94 passed**，
  而单独跑 `test_frozen_fixes.py` 是 37 passed。修法：快照 + 结束时双向还原。
- 全仓泄漏：开发机上真有一份 `.env` 时，那些没传 `targets_overlay={}` 的 `Runtime(...)`
  构造会把真地址带进来。`BUGFIX_BUILD_HOST=192.0.2.16 pytest tests/ -q` →
  **53 failed, 622 passed**（基线 675 passed）。修法：新建 `tests/conftest.py`，
  autouse 在每个用例前摘掉全部 `BUGFIX_*`、结束后剥一遍再还原。
  验证四种场景（无 env / 设了 `BUGFIX_BUILD_HOST` / 仓库根有真 `.env` / 删掉 `.env`）全部 675 passed。

**回归用例**：`tests/unit/test_envfile.py`（LF 569 行，**65 例**）
- 解析器 9 例：空行与 `#` 注释、`export ` 前缀、引号内含 `#`、行尾 `" #"` 注释、
  未闭合引号取剩余、无 `=` 的行跳过、空值保留。
- 加载 6 例：已存在的环境变量优先、`override=True` 才覆盖、文件不存在返回 `{}`、
  传目录报「读取失败」而不是静默空字典。
- 发现 6 例：`$BUGFIX_ENV_FILE` 优先、指向不存在要报错、回落 `.env`、都没有返回 `None`。
- 类型化读取 18 例：`env_int` 接受 `"1800.0"`；`env_bool` 参数化 6 真 / 6 假写法；
  `env_int_list` 坏项只丢那一项（`"5,abc,30"` → `(5, 30)`）；非法值一律告警回落不抛异常。
- overlay 合成 8 例：空配置产出空字典、空 host 不进 overlay、密码进 `extra`、
  `user:password` 解析、坏项跳过、`login_shell` 保留。
- 拼错的键 4 例：37 个键全配一遍断言 `unknown_env_keys() == []`；
  `BUGFIX_DEVICE_PASSWORD_DUT3` 这种臆造写法必须被报出来（真源是 `BUGFIX_DEVICE_CREDENTIALS`）。
- 生成物漂移 1 例：跑 `python tools/gen_env_docs.py --check`，返回码必须为 0。
- 与 Runtime 合流 3 例：`.env` overlay 进得去、显式 `targets_overlay={}` 优先、
  `.env` 与 `targets.local.yaml` 叠加时定义里的 `login_shell: plain` 不丢。

**变异验证（9 次全部精准触发）**：

| 变异 | 结果 |
| --- | --- |
| 不检查变量是否已存在（总是覆盖） | 1 红（`test_load_env_file_does_not_override_existing`） |
| 空 host 当成「配了」 | 1 红（`test_targets_overlay_skips_empty_host`） |
| 不剥行尾注释 | 1 红（`test_parse_strips_trailing_comment_on_unquoted_value`） |
| `targets_overlay_from_env()` 退化成 `{}` | 2 红（合流用例） |
| 凭据不再支持 `user:password` | 1 红 |
| `unknown_env_keys` 恒返回 `[]` | 2 红 |
| `env_int` 用 `int(raw)` 而非 `int(float(raw))` | 1 红 |
| `.env.example` 少一行 | 2 红（目录一致性 + 漂移检查） |
| 往 `PARAM_SPECS` 加项但不重新生成 | 2 红（同上两条） |

**仍未覆盖**：
- 没有用 `.env` 真跑过一次完整 14 节点（真编译 3–4 小时、真刷机会重启设备，
  两者都需用户授权）。目前的真机证据只到「`Runtime` 拿到的 target 是 `.env` 里那台」。
- `BUGFIX_DEVICE_CREDENTIALS` 只支持 `password` 与 `user` 两个字段，
  每台机器不同 `login_shell` / 不同端口时仍需回落到 `targets.local.yaml`。
- `.env` 里配错设备名只在运行时（`verify_device` 查表失败）报错，启动时不校验——
  设备清单属于资产库，`.env` 没有分组校验的能力。

## ISSUE-AGENT-SCHEMA-1：领 Agent 任务时 `result_schema` 恒为 `null`

**位置**：`bugfix/runtime.py` 的 `claim_agent_task` / `_task_result_schema`；`bugfix/engine/loader.py` 的 `resolve_schema_ref`。

**现象**：通过 MCP 领任务，返回
```json
{"task_id": "...", "node_key": "analyze", "instructions": "...(150 字中文)",
 "result_schema": null}
```
而设计 `§7.2` 明确要求 `claim_agent_task -> {..., result_schema}`，且 `submit_agent_result` 会按 schema 校验。

**实测后果**（照 `instructions` 的自然语言猜类型）：
```
[0] claimed analyze -> submit accepted=False
    err=[{'code': 'INVALID_RESULT',
          'message': '结果不符合 result_schema: $.confidence: 类型应为 number，实际 str'}]
```
`confidence` 在 `schemas/analyze_result.json` 里是 `{"type":"number","minimum":0,"maximum":1}`，
但提示词只写「对根因的把握程度」，按自然语言很容易写成 `"high"`。错误在**提交之后**
才出现，而正确类型本应在**领取时**就能看到。

**双重根因（两处必须一起修）**

1. **交付侧只认 dict**。`runtime.claim_agent_task` 原文：
   ```python
   "result_schema": task.result_schema
   or (node.result_schema if isinstance(node.result_schema, dict) else None),
   ```
   定义里写的是**文件名**（`result_schema: schemas/analyze_result.json`，
   `definitions/bug_fix.yaml` 三个 agent 节点都这么写），字符串被 `isinstance(..., dict)`
   判假 ⇒ 一律 `None`。`store.claim_agent_task` 返回的 `AgentTask.result_schema` 更是
   硬编码 `{}`（`db/store.py:696`「由调用方（engine）填充」，但从没人填）。

2. **两个解析器不一致**（修 1 之后才暴露）。`Engine.submit_agent_result` 校验时：
   ```python
   p = Path(schema)
   if p.is_file(): schema = json.loads(...)
   else: schema = None          # 读不到 -> 静默跳过校验
   ```
   只试**进程 cwd**；而 `Runtime._load_schema_file` 试 cwd / `definitions/` /
   `definitions/` 的父目录。实测从别处启动（`cd /tmp && python -m bugfix`）：
   ```
   node.result_schema = schemas/probe_s.json
   runtime._task_result_schema -> ['confidence']      # 交付侧读到了
   engine Path(ref).is_file() -> False                # 校验侧读不到 -> 不校验
   ```
   ⇒ **校验被静默取消**，任何形状的结果都被接受。这比返回 `null` 更危险：
   交付侧看着有 schema，实际没人执行它。用例 `test_engine_rejects_wrong_type_regardless_of_cwd`
   就是把这个 cwd 依赖钉死。

**修法**

1. `bugfix/engine/loader.py` 新增 `resolve_schema_ref(ref, *, source)`：候选顺序
   cwd → 定义文件所在目录 → 该目录的父目录（与 `Runtime._load_schema_file` 同一条）。
2. `load_workflow_def_text` 解析完节点后**就地解析**：
   ```python
   for _node in nodes.values():
       _ref = _node.result_schema
       if isinstance(_ref, str) and _ref.strip():
           _resolved = resolve_schema_ref(_ref.strip(), source=source)
           if _resolved is not None:
               _node.result_schema = _resolved
   ```
   **这是唯一解析点**：装载完 `node.result_schema` 就是 dict，引擎校验与
   `claim` 交付读的是同一个对象，不会再各走一条路。
3. `bugfix/runtime.py` 新增 `_task_result_schema(def_id, node)`：dict 直接返回；
   仍是字符串（装载阶段没读到的极端情况）就再试一次 `_load_schema_file`；
   都拿不到返回 `None`——与引擎侧「读不到就不校验」保持一致，不把同一种部署
   缺失在两个地方表现成两种错误。

**回归用例**：`tests/unit/test_agent_schema.py`（10 例）

| 用例 | 锁什么 |
| --- | --- |
| `test_definition_load_resolves_the_schema_ref_once` | 装载后 `node.result_schema` 已是 dict（**只锁 claim 侧会被 runtime 的兜底掩盖**） |
| `test_claim_delivers_the_file_schema_as_a_mapping` | 交付侧拿到 dict，`required` 三项齐全 |
| `test_claim_delivers_the_same_schema_the_engine_validates_with` | 交付的那份与磁盘上的**完全相等**（同源） |
| `test_engine_rejects_wrong_type_regardless_of_cwd` | `monkeypatch.chdir` 挪走 cwd 后仍能校验出类型错误 |
| `test_claim_keeps_an_inline_schema_as_is` | 内联映射不被改写 |
| `test_claim_returns_none_without_a_declared_schema` | 没声明就是 `None`，不伪造空 schema |
| `test_claim_tolerates_a_missing_schema_file` | 文件漏拷按「没声明」处理，不把领任务搞崩 |
| `test_mcp_claim_tool_exposes_the_schema` | MCP 层不再吞掉这个字段 |
| `test_result_shaped_by_delivered_schema_is_accepted` | 照 schema 写一次就过 |
| `test_wrong_type_is_rejected_with_the_field_name` | 写错类型被点名拒绝（`confidence` / `number`） |

**变异验证（3 次，全部精准触发）**

| 变异 | 结果 |
| --- | --- |
| `loader` 不再就地解析（`if False: _node.result_schema = _resolved`） | **2 红**（`test_definition_load_resolves_the_schema_ref_once`、`test_wrong_type_is_rejected_with_the_field_name`） |
| `runtime` 交付侧改回 `"result_schema": None` | **4 红**（两个 claim 断言、inline、MCP 层） |
| `resolve_schema_ref` 只试 cwd（退回旧行为） | **2 红**（同上两条） |

第一次跑变异 1 只红了 1 条（`test_wrong_type_...`），因为 `Runtime._load_schema_file`
自己也能按候选目录找到文件，替装载阶段掩盖了问题 —— 于是补了
`test_definition_load_resolves_the_schema_ref_once` 直接断装载结果。这条补强是本
ISSUE 最有价值的部分：**只断言最终行为会被兜底逻辑吃掉，必须直接断中间产物**。

**真机/协议层验证**：真 uvicorn + 真 MCP client（`streamable-http`），三个 agent 节点依次
`claim -> submit`，每次都打印 `schema_required` 与实际字段类型：
```
analyze    schema_required=['root_cause','confidence','needs_repro']
           property_types={'root_cause':'string','confidence':'number','needs_repro':'boolean'}
           accepted=True
plan_fix   schema_required=['changes','rationale']  accepted=True
apply_fix  schema_required=['applied','files_changed'] accepted=True
final: WAITING_FOR_HUMAN at build
```
修复前同一路径在第一个节点就 `accepted=False`。

**仍未覆盖**
- `schemas/*_result.json` 里 `additionalProperties: true`，多余字段不报错——这是有意的
  （Harness 可能给补充说明），但也就意味着 schema 只约束必填项与已声明字段的类型。
- 定义里若写**绝对路径**的 schema，三条候选的第一条就命中；这一点只有逻辑覆盖，
  没有专门用例（生产定义都用相对路径）。
- `db/store.py:696` 的 `AgentTask.result_schema={}` 仍是硬编码空值，改由 runtime 覆盖；
  store 层本身不解析文件（它没有定义上下文）——保持现状。

## ISSUE-AGENT-INSTRUCTIONS-1：`plan_fix` / `apply_fix` 的 `instructions` 是空的

**位置**：`definitions/bug_fix.yaml` 的 `plan_fix` / `apply_fix` 节点。

**现象**：MCP 实测领任务时，`analyze` 节点的 `instructions` 是完整的 150 字中文提示，
而紧接着的 `plan_fix`、`apply_fix` 两个节点返回 `"instructions": ""`：

```
  analyze    instructions len 150
  plan_fix   instructions len 0     <- 空
  apply_fix  instructions len 0     <- 空
```

原因不是引擎丢了值：`runtime.claim_agent_task` 的写法是
`"instructions": task.instructions or node.instructions`（`bugfix/runtime.py:389`），
而 `store.claim_agent_task` 返回的 `AgentTask.instructions` 是硬编码空串
（`bugfix/db/store.py:695`「由调用方（engine）填充」，但从来没人填）。
所以最终能下发的只有**节点定义里写的那份**——`plan_fix` / `apply_fix` 里根本没写。

**为什么是缺陷而不是「留白让 agent 自由发挥」**

agent 领到的载荷只有 `inputs`、`result_schema`，加上 `instructions`。前两者是**数据**，
`instructions` 是唯一说「你该做什么、哪些不许做」的地方。空着等于：

1. **`apply_fix` 没有「不要 commit」这条禁令**。`apply_fix_result.json` 里
   `committed` 字段是 `{"const": false}`，但那是**事后校验**：模型先自己
   `git commit`，再回来填 `committed: false`，两边都对不上——而 V1 §14 明令
   禁止 commit/push/merge。schema 的 description 里确实写了这条，但 schema 是
   校验器，不是任务书；指望模型去读 `additionalProperties` 旁边的说明来获得
   行为约束，是不现实的。
2. **`plan_fix` 没有「必须给改前/改后对照」的提醒**。`plan_fix_result.json` 里
   `before` / `after` 都是**可选**字段，只有 description 提到「协议行为变化时必须给」。
   没有 instructions，这一步大概率直接跳过。
3. **两个节点都没有「不要扩大范围」的约束**。`apply_fix` 拿到 `plan` 后顺手重构
   无关代码、升级依赖，都是常见行为；改动最小化是交付要求（AGENTS.md §4），
   必须在任务书里说。

**修法**（`definitions/bug_fix.yaml`，CRLF 367 → 390 行）

- `plan_fix` 新增 5 条要求：① 每个改动点写 `file` + `intent`，行为变化给
  `before`/`after`；② `suspected_files` 必须是真实存在的路径，不许按命名习惯编造；
  ③ `risk` 按「改坏的后果」判而非按行数；④ 否决过的方案写进
  `alternatives_rejected` 并给理由；⑤ 方案要能被 `apply_fix` 直接执行。
- `apply_fix` 新增 5 条硬约束：① **不要 commit / push / merge**（V1 §14）；
  ② 只改 `plan` 列出的文件，发现漏项就 `applied=false` 转人工，不许自行扩大范围；
  ③ `files_changed` 要列全，漏报会让 `collect_diff` 的补丁与自述对不上；
  ④ 最小可回滚，不顺手重构/改格式/升依赖；⑤ 没改成要如实报 `false`，
  **不许为了返回成功而写一个编译不过的改动**。

**回归用例**：`tests/unit/test_agent_instructions.py`（4 例）

| 用例 | 锁什么 |
| --- | --- |
| `test_every_agent_node_carries_instructions` | 遍历 `wf.node_order`，所有 `type == "agent"` 的节点都必须有非空 `instructions`（新增 agent 节点忘了写会红） |
| `test_apply_fix_forbids_commit_and_push` | `apply_fix` 的提示词必须含 commit/push/merge 三个词 |
| `test_plan_fix_asks_for_before_after_on_behaviour_change` | `plan_fix` 必须提到 before/after |
| `test_agent_instructions_reach_the_claim_payload` | 走 `Runtime.claim_agent_task` 全链路，断言节点里写的指令真能出现在返回体（**不能只测 store，那里恒为空串**） |

最后一条用自建的最小 YAML（`MINI_YAML` + 自带 `schemas/analyze_result.json`），
不依赖仓库 `definitions/`——否则这条用例会因为生产定义变化而假红/假绿。

**变异验证（2 次，都精准触发）**

| 变异 | 结果 |
| --- | --- |
| 删掉 `plan_fix` 的 `instructions` 整段 | **2 红**（`test_every_agent_node_carries_instructions`、`test_plan_fix_asks_for_before_after_on_behaviour_change`） |
| `apply_fix` 删掉「不要 commit、不要 push、不要 merge」那行 | **1 红**（`test_apply_fix_forbids_commit_and_push`） |

**仍未覆盖**
- 提示词里说的「真实存在的路径」靠 agent 自觉，平台没有在 `plan_fix` 之后校验
  `suspected_files` 是否真的存在于 worktree（`collect_diff` 只算实际改动的 diff）。
- `instructions` 的长度没有上限校验；目前最长的是 `apply_fix` 450 字
  （UTF-8 约 1.2 KB），塞进 MCP 响应没问题，但如果继续加会需要留意。
- 改 `definitions/*.yaml` 后**已启动的 MCP server 不会重载**（定义在
  `Runtime.__init__` 里一次性加载），必须重启进程或让 DSH 重连 bundle 才生效。
  这一点没写进文档，容易让人以为改动没生效。

## ISSUE-EXPR-FILTER-1：设计要求的 `default()` / `length` / `map` / `all` / `any` 一个都没实现

**位置**：`bugfix/engine/expr.py`（整篇重写，251 → 520 行）。

**现象**：设计文档点了名，代码里语法都解析不了。

`Bug_Fix工作流_V1.1_设计补全.md:615` 原文把表达式能力列成一张清单：
「比较运算符、`and`/`or`/`not`、`in`、`default()`、`length`、`map`、`all`、`any`」。
`:600` 给的门禁示例是 `result.evidence | length > 0`，`:614` 给的是
`all(result.skipped_cases | map(.reason))`。

而旧 `expr.py` 的语法只到 `or_expr → and_expr → not_expr → comparison → atom`：

```
>>> evaluate("1 in [1,2]", {})
ExprError: 无法识别的字符 '1 in [1,2]' 位置 2
>>> evaluate("nodes.build.output.exit_code == 0 and inputs.x | length > 0", {...})
ExprError: 无法识别的字符 ... 位置 ...
```

`|` 与 `[` 都不在词法表里 ⇒ **管道、列表字面量、`in`、五个内置函数全不可用**。
生产 `definitions/bug_fix.yaml` 目前只用了 3 条 `accept_when`（`==` 与 `and`），
所以没炸；但那是没人用，不是能用的证据。

**为什么这条值得修，而不是「用不到就先放着」**

`interpolate` 也走同一个 `_resolve_text`。`{{ inputs.deploy_method | default('pull') }}`
这种写法是最自然的兜底写法，而它此前**静默不生效**——表达式解析失败会抛
`ExprError`，但写在 `{{ }}` 里被赋值语境吃掉时，落到 `inputs.x` 为空就变成
字符串 `""`。写的人会以为兜底生效了。

**修法**

词法/语法扩到（`expr.py` 头部注释同步更新）：

```
comparison := pipe_expr (("=="|"!="|">"|">="|"<"|"<=") pipe_expr
                       | "in" pipe_expr
                       | "not" "in" pipe_expr)?
pipe_expr  := atom ("|" filter)*
filter     := IDENT ("(" args ")")?
atom       := literal | list | builtin_call | reference | "(" or_expr ")"
list       := "[" (or_expr ("," or_expr)*)? "]"
```

- 新增导出 `evaluate_value(expr, scope) -> Any`（返回**值**而不只是布尔，供 `interpolate`
  与 `map` 的中间结果使用）与 `is_plain_path(text) -> bool`
  （`_PLAIN_PATH_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*\Z")`）。
- `_BUILTINS = frozenset({"default", "length", "map", "all", "any"})`，
  **管道形态与函数形态等价**：`inputs.a | default('smoke')` ≡ `default(inputs.a, 'smoke')`，
  `x | length` ≡ `length(x)`。
- 新增 `_Selector` + `_select(selector, item)` 支持 `map(.field)` 的 jq 风格相对路径。
- `_resolve_text` 改成：`is_plain_path(text)` 为真时**仍走 `resolve_path`**，
  其余走 `evaluate_value`。这一条是为了保住 `test_expr_rejects_unknown_root`
  的报错语义——`foo.bar` 仍要报「未知根命名空间」，不能被当成字符串字面量吞掉。

**两条刻意的语义**（价值就在这两条上，实现细节都是围绕它们）

1. **`length`/`map`/`all`/`any` 作用于 `None` 时抛 `ExprError`**，不当成 `0` / 空列表。
   理由：`all([])` 恒为 `True`。把「字段没取到」当成空列表，等于让门禁在证据
   根本没采到的时候**静默通过**——这正是门禁最不该有的失败方向。
   `_require_iterable(name, value)` 承担这件事，报错文案里带上过滤器名。
2. **`default` 是唯一允许把 `None` 换成值的过滤器**。这是它与其余四个的边界：
   其余四个问的是「里面有什么」，`default` 问的是「没有的话用什么」。
3. `in` 的右侧为 `None` 时同样抛错（`_contains`），不答「不在里面」——
   答 False 会让人去改判定值，而错的其实是路径。

**用例**：`tests/unit/test_expr_filters.py`（新文件，LF，258 行，**24 例**）。
覆盖：管道与函数两种形态、`length`/`map`/`all`/`any`/`default` 各自的正反例、
`in` / `not in`、列表字面量、`map(.field)` 的嵌套选择、`{{ }}` 与字面文本混排、
未知过滤器名报错、以及上面三条语义的边界（`None` 必须抛错）。

**变异验证（3 次，全部精准触发，恢复后回绿）**

| 变异 | 结果 |
| --- | --- |
| `_require_iterable` 的 `if value is None: raise` 改成 `return []` | **1 红**（`test_all_and_any_reject_a_missing_field_instead_of_guessing`，`DID NOT RAISE ExprError`） |
| `_contains` 的 `if haystack is None: raise` 改成 `return negate` | **1 红**（`test_in_operator_raises_when_the_right_side_is_missing`） |
| `_resolve_text` 退回只走 `resolve_path` | **2 红**（`test_default_filters_a_missing_value_in_pipe_form` 得到 `suite=;` 而非 `suite=smoke;`、`test_interpolate_mixes_filters_with_literal_text`） |

**过程教训**：`test_in_operator_on_a_reference_list` 第一版把 `nodes` 与 `inputs`
塞进同一个 scope 字面量，后续又就地改写 `scope["inputs"]`，导致第二次断言读到的
是脏数据。用例本身有问题，不是代码有问题——手工 REPL 复验 `in` 对真列表 True/False
都对。**每个用例各自建 scope，别复用可变夹具。**

**仍未覆盖**
- 表达式没有白名单式的资源限制（深度/长度都靠递归自然终止）。`expr` 只被定义
  文件作者使用，不是外部输入，所以没加；如果将来表达式来自 API，需要补。
- `map(.a.b)` 只支持单层 dict 取值，不能取列表下标（`map(.a[0])` 不支持）。

## ISSUE-INTAKE-DEAD-1：`intake.normalize` 的归一结果没有任何节点读，24 处 `{{ inputs.* }}` 全部绕过它

**位置**：`bugfix/contracts.py`（`NodeDef.input_from`）、`bugfix/engine/loader.py`（解析并校验）、`bugfix/db/store.py`（`update_run_input`）、`bugfix/engine/engine.py`（`_apply_input_from`）、`bugfix/capabilities/intake.py`（`normalized_inputs`）、`definitions/bug_fix.yaml`（`input_from: normalized_inputs`）。

**现象**：`intake` 节点跑成功了，输出也在 `nodes.intake.output` 里，但**没有任何节点读它**。

`definitions/bug_fix.yaml` 的 intake 节点原本只有两行：

```yaml
intake:
  type: capability
  capability: intake.normalize
  params:
    bug: "{{ inputs }}"
```

全仓 `grep "nodes\.intake"` 零命中；`report` 节点的 `bindings` 读的是
`inputs/analysis/plan/applied/diff/build/deploy/verify/regression/repro`，不含 intake。
而 `{{ inputs.* }}` 在定义里出现 **24 处**（`definitions/bug_fix.yaml` 的
`:106 topology`、`:107 device`、`:120 repo`、`:121 base_ref`、`:150 device`、
`:220 build_command`、`:221 build_artifact_globs`、`:233 device`、`:247 device_host`、
`:249 deploy_method`、`:252 source_url`、`:253 deploy_dest`、`:255 deploy_verify_cmd`、
`:256 expect_version`、`:275 device`、`:287 upgrade_cmd`、`:288 reconnect_wait_sec`、
`:289 reconnect_attempts`、`:305 device`、`:306 verify_suite`、`:309 device`、
`:320 device`、`:321 regression_suite`、`:323 device`），全部读**原始 `bug_input`**。

**这不是「少个字段」，是「正常设计里的死胡同」**

`{{ inputs.x }}` 读的是 `run["bug_input"]`，而它在 `create_run` 之后就不再变。
`intake.normalize` 干了三件有实际作用的事，三件都没生效：

1. 补默认值 —— `_DEFAULT_DEPLOY_METHOD = "tftp"`（`intake.py:59`）。
2. 类型归一 —— `_as_comments`（comments 允许 str / dict / list 三种写法）、
   `_as_str_list`（`build_artifact_globs` 允许单个字符串）。
3. 保留未知字段 —— `_unrecognized` 子树（topology / source_url / deploy_dest /
   device_host / upgrade_cmd / expect_version / deploy_verify_cmd 都不在 schema 里）。

调用方按 schema 写 `"deploy_method": "tftp"` 之外，什么都没发生；把
`build_artifact_globs` 写成字符串 `"build/*.bin"` 而不是列表，也照旧不生效。
**全程没有任何报错。**

设计文档 `Bug_Fix工作流_V1.1_设计补全.md:517-520` 也只写了
`params: {bug: "{{ inputs }}"}`，没规定归一结果回写 —— 所以「回写」是本席补的
实现决策，不是文档漏抄。

**修法（声明式字段，不在引擎里认能力名）**

1. **`contracts.NodeDef` 新增 `input_from: str | None = None`**。docstring 写清
   理由：引擎不该知道具体能力的名字，否则换个归一能力就要改引擎。
2. **`loader._parse_node` 校验并解析**：非 str 报 `DefinitionError`；空串同样报错
   （「要么不写，要么写键名」）；取值前后去空白。
3. **`store.update_run_input(run_id, bug_input)`**：整体替换 `bug_input_json`；
   拒绝 `None`（`StoreError("update_run_input 不接受 None；要清空输入请显式给 {}")`）
   与非 dict。整体替换而非增量补丁，是因为补丁语义需要知道「哪些键是归一化产物」，
   而那个信息只有能力自己知道。
4. **`engine._apply_input_from(run_id, node, outputs)`**：`key = node.input_from`；
   `key` 为空或 `outputs` 不是 dict 就 return；`outputs.get(key)` 不是 dict 也
   return（沉默比塞坏值安全）。两个调用点：能力成功分支（`_merge_output` 之后、
   `_advance_pc` 之前）与 agent 结果接受分支（`_merge_agent_output` 之后）。
5. **`intake.normalize` 输出新增 `normalized_inputs`**，由模块级
   `_flatten_normalized(normalized)` 生成：把 `normalized["_unrecognized"]` 摊平回
   顶层、去掉 `_unrecognized` 键、未识别字段**后覆盖**同名键。

**为什么不直接让下游读 `nodes.intake.output.normalized`**

因为它把 schema 之外的字段全收在 `_unrecognized` 子树里。整份替换进 `bug_input`
会让 `{{ inputs.topology }}` 变成 `None` —— 比不归一更糟。反过来「只补缺失键」
也不行：类型归一（`"a"` → `["a"]`）和默认值都是**覆盖**语义。
所以要两份产物：`normalized`（带 `_unrecognized`，给人和证据看）与
`normalized_inputs`（摊平，给 `{{ inputs.* }}` 用）。

**用例**：`tests/unit/test_input_from.py`（新文件，LF，256 行，**6 例**）。

| 用例 | 锁什么 |
| --- | --- |
| `test_output_key_is_written_back_to_bug_input` | `run["bug_input"]["deploy_method"] == "pull"`，且下游节点插值真的读到 `"pull"` |
| `test_missing_output_key_leaves_inputs_untouched` | 输出里没那个键时 inputs **原样不动**（不能清空） |
| `test_non_mapping_output_is_ignored` | 那个键是字符串/列表时不落库 |
| `test_update_run_input_rejects_none` | `StoreError` 而不是静默写成 `{}` |
| `test_production_intake_declares_input_from` | 直接断生产 YAML 的 `input_from` |
| `test_intake_capability_emits_the_declared_key` | 跑真能力，断 `flat["deploy_method"] == "tftp"`、`flat["topology"] == "topo.yaml"`、`"_unrecognized" not in flat` |

**变异验证（3 次，全部精准触发，恢复后 721 passed）**

| 变异 | 结果 |
| --- | --- |
| `_apply_input_from` 里 `update_run_input` 调用改 `pass` | **1 红**（下游插值 `KeyError: 'deploy_method'`） |
| `_flatten_normalized` 改成 `return normalized` | **1 红**（`KeyError: 'topology'`） |
| 删 YAML 的 `input_from: normalized_inputs` | **1 红**（`assert None == 'normalized_inputs'`） |

**踩坑**：`load_workflow_def(path)` 返回 **`tuple[WorkflowDef, str]`**（第二项是
原文，用于版本追踪），不是 `WorkflowDef`。写成 `wf = load_workflow_def(...)` 会报
`'tuple' object has no attribute 'node'`。要 def 用 `load_workflow_def_text()` 或解包。

**仍未覆盖**
- 回写是**整体替换**，所以归一能力若丢掉某个原始字段，那个字段就真丢了。
  目前 `_flatten_normalized` 保留 `_unrecognized` 里的全部键，但这条约束靠能力
  自觉，引擎没有「字段不能变少」的校验。
- `input_from` 只支持一个键。若将来需要「从多个输出合并」，要改成列表。
- 回写发生在节点成功后、`_advance_pc` 前。若门禁挂在 intake 上并且失败，
  回写不会发生（这是对的），但没有用例锁住。

## ISSUE-DEPLOY-DEST-1：`scp` / `usb` / `local` 想拿到落点，只能借 `deploy_dest` 这个描述写着「pull 专用」的字段

**位置**：`schemas/bug_fix_input.json`（`deploy_method.enum` 与 `deploy_dest.description`）。

**现象**：`deploy.run` 支持 6 种方式，schema 只放行 4 种，且落点字段的描述与其中两种矛盾。

`bugfix/capabilities/deploy.py` 的 `_METHODS = ("scp", "tftp", "usb", "local", "pull", "manual")`，
`_build_command` 里 scp / usb / local / pull 都要求 `dest`（`usb`/`local` 拼
`cp -f <source> <dest>`，`scp` 拼 `scp ... <user>@<host>:<dest>`）。

而 `schemas/bug_fix_input.json` 的 `deploy_method.enum` 只有
`["pull", "tftp", "scp", "manual"]` ⇒ **`usb` / `local` 在 `create_run` 就被
`INVALID_ARGUMENT` 拒掉**，根本到不了能力层。同时 `deploy_dest` 的描述写死了

> `deploy_method=pull` 时设备上的落地路径（如 /data/PicOS.bin）；pull 必填，tftp 可省略

于是填 `scp` 的人看到这个字段会犹豫（「它说是 pull 专用的」），不填就撞
`MISSING_DEPLOY_PARAM`，而那条报错只说「缺 dest，必须由节点参数提供」，
不会告诉他该填哪个字段。

**为什么不能只改描述、或只加 enum**

两个方向都得走：
- 只加 enum ⇒ `usb`/`local` 能进来了，但落点字段看起来仍与它们无关，全靠猜。
- 只改描述 ⇒ enum 仍拒，`usb`/`local` 是死代码。

**修法**

1. `deploy_method.enum` 补 `"usb"`、`"local"`。description 重写为：
   「pull = 设备自己从 source_url 下载；tftp/scp = 由控制机推送到设备；
   usb/local = 拷到 U 盘挂载点 / 控制机本地目录（不经过设备通道）；
   manual = 人工刷机。无论哪种，落点都由 deploy_dest 给出（tftp 可省略）」。
2. `deploy_dest.description` 改成按方式列举含义：
   「部署落点，**所有推送类方式都读它**，含义随 deploy_method 变：pull = 设备上的
   落地路径（如 /data/PicOS.bin）；scp = 设备上的目标路径；tftp = 设备上的远端
   文件名（相对 TFTP 根，可省略）；usb = U 盘挂载点下的目标路径；local = 控制机
   本地目标路径。除 tftp 外必填，缺了节点报 MISSING_DEPLOY_PARAM」。
3. **字段名不改**。改成 `push_dest` 之类会破坏所有既有调用方与已存的 run 记录，
   而收益只是措辞更准 —— 描述已经能说清。

`definitions/bug_fix.yaml` 的 deploy 节点本来就是
`dest: "{{ inputs.deploy_dest }}"` + `method: "{{ inputs.deploy_method }}"`，无需改；
用例锁住这条接线不被后来的人误删。

**用例**：`tests/unit/test_deploy_dest.py`（新文件，LF，240 行，**14 例**）。

| 用例 | 锁什么 |
| --- | --- |
| `test_schema_enum_admits_push_methods_the_capability_supports[usb/local]` | enum 必须覆盖 `deploy._METHODS`（并断言 `set(_METHODS) - set(enum)` 为空） |
| `test_deploy_dest_documents_every_method_that_needs_it` | pull/scp/usb/local/tftp 五个词都要出现在描述里 |
| `test_create_run_accepts_every_supported_method[6 种]` | 走真 `Runtime.create_run`，不是只读 JSON |
| `test_create_run_still_rejects_an_unknown_method` | `tftp2` → `InputValidationError`，且消息含 `deploy_method` |
| `test_production_deploy_node_wires_dest_from_deploy_dest` | 生产 YAML 的接线 |
| `test_push_methods_build_a_command_with_the_given_dest[usb/local]` | 命令行里真出现 `cp -f ... /target/picos.bin`，且 `status == "success"` |
| `test_missing_dest_names_the_field_instead_of_a_vague_message` | 缺 dest 报 `MISSING_DEPLOY_PARAM` 且消息含 `dest` |

**注意**：`result.outputs["deployed_version"]` 存的是**回读的整段文本**
（`'Software Version : 9.8.7'`），不是剥出来的版本号，断言要用 `in`。

**变异验证（3 次，全部精准触发，恢复后 735 passed）**

| 变异 | 结果 |
| --- | --- |
| enum 删 `"usb"` / `"local"` | **4 红**（enum 参数化 2 + create_run 参数化 2） |
| 删 YAML 的 `dest: "{{ inputs.deploy_dest }}"` | **1 红**（`test_production_deploy_node_wires_dest_from_deploy_dest`） |
| `deploy_dest` 描述改回旧文案 | **1 红**（`test_deploy_dest_documents_every_method_that_needs_it`） |

**过程教训**：第一次做第 3 个变异时用「找索引起了再截断」改 JSON 文本，
把结构改坏了 → 10 红。改成精确 `replace` 重做才只红 1 条。
**改 JSON 文本必须精确 replace，不要用索引截断。**

**仍未覆盖**
- `manual` 方式在能力层直接报「不执行」并返回说明，没有校验它是否真的被人做了；
  报告里 `deploy.status` 会是 `manual`，门禁 `deploy_result` 要求 `== "success"`
  所以必然不过 —— 这是有意为之（人工刷机本来就该转人工），但没有用例锁住。
- `deploy_dest` 允许绝对路径，能力层没有「不许写 `/` 根目录」之类的保护；
  `cp -f` 到错误路径属于调用方责任。

## ISSUE-CRED-CTX-1：凭据经 `ctx.context["target"]` 的落库路径没有被用例锁住

**位置**：`bugfix/engine/engine.py` 构造 `CapabilityContext.context` 的那一段；用例 `tests/unit/test_cred_context.py`。

**现象**：`test_cred_leak.py` 只锁了**节点参数**那条出口，第二条没人管。

引擎在 `_run_capability` 里把整个 `TargetDef` 放进 context：

```python
ctx = CapabilityContext(..., context={
    "nodes": run["context"],
    "inputs": run["bug_input"],
    "target": target,          # 含 extra.password / extra.device_credentials
    "device_locks": self.store.list_device_locks(),
})
```

能力靠它拿 `extra.password`（ISSUE-EXEC-PASSWORD-1）与
`extra.device_credentials`（ISSUE-VERIFY-CRED-1）去连设备。只要某个能力
把 `target` 顺手写进 `outputs`（调试时极容易这么干），`_merge_output` 就会把
它整份写进 `workflow_run.context_json` 与 `node_run.output_json` ——
两个字段都会经无鉴权的 `GET /api/runs/{id}` 原样返回。

**2026-11-30 探针实测确认过**（`_probe_ctx.py`，已删）：把 target 原样回显后，

```
=== 全库扫明文 ===
LEAK ('workflow_run', 'context_json', 1)
LEAK ('node_run', 'output_json', 1)
hits: 2
```

改成「能力只回报布尔」后 `hits: 0`。⇒ 现有能力都没这么干，但**没有任何用例
阻止下一个能力这么干**。

**修法**：不改进代码，补用例 —— 因为代码路径本身是对的（引擎没有义务拦
能力自己回显自己的输入）。新增 `tests/unit/test_cred_context.py`（LF，228 行，**4 例**），
锁四件事：

1. **能力确实拿得到真密码** —— 脱敏只能发生在落库副本上，执行那份必须仍是真的，
   否则等于「为了安全把功能改坏」。
2. **全库每表每列扫不到明文** —— 不能只断 API：备份、拷 DB、直连 sqlite 都能
   读到库里的东西。用 `_scan_every_column(db, needle)` 扫 `sqlite_master` 里所有表。
3. **`run["context"]` 只装节点输出，不装 target** —— 否则每个节点都会把 target
   复制一份进库。断言 `set(ctx) == {"probe"}` 且整份 JSON 里没有
   `device_credentials`、没有明文。
4. **API 响应里既无明文也无 `device_credentials` 这个键名** —— 连凭据表结构都
   不该往外返。

**变异验证（1 次，精准触发）**

| 变异 | 结果 |
| --- | --- |
| 删 `context={...}` 里的 `"target": target` | **1 红**（`test_capability_receives_the_real_password`，`target_in_context` 为 False） |

其余三条不断言 target 存在，所以不会因这个变异变红 —— 这是刻意的：它们锁的是
「不该出现的东西」，与 target 在不在无关。

**仍未覆盖（能力侧责任，引擎拦不了）**
- 能力若主动把 `target` 原样放进 `outputs`，密码仍会随之落库。引擎不做拦截的
  理由：`target` 里既有密码也有 host / user / `login_shell`，整份替换成 `***`
  会让 `build` / `git` / `test` 里「拿不到注入 runner 就按 `ctx.context['target']`
  自建」的回落分支失去 target；按字段挑着抹又等于在引擎里维护一份「哪些 extra
  字段是凭据」的清单，而 `extra` 是开放字典（`login_shell`、`device_credentials`、
  `password`、将来还会有别的）。
- `workflow_run.bug_input_json` 完全不脱敏（`redact.py` 的「已知局限」第 2 条）。
  凭据本就不该走 `bug_input`，但没有技术手段阻止。

## ISSUE-WORKTREE-SUBMODULE-1：worktree 里的 `linux` 是空目录，`build.sh` 的 fetch 落到父仓库上必失败

**位置**：`bugfix/capabilities/git.py`（`GitPrepareWorkspaceCapability.run`）；触发点在 `pica8/build.sh:407`。

**现象**：真跑 bug20861 时，`git.prepare_workspace` 报 SUCCEEDED、`base_commit` 正常，
后续 `analyze` / `plan_fix` / `apply_fix` / `collect_diff` 全部成功（`apply_fix` 真改了
`pica/sif/mlag/mlag_mgr.cc`），然后 `build` 两次 `BUILD_FAILED exit=128`，真跑约 5.5 分钟
才失败。

失败原文（build.log 尾部）：

```
fatal: couldn't find remote ref refs/heads/4.19.y-picos-main
[exit 128]
```

**根因**：`git worktree add` **不初始化子模块**，worktree 里的 `linux` 是一个空目录。
`build.sh:407` 那段是

```sh
(cd linux && git remote set-branches origin ${LINUX_BRANCH} && git fetch --depth 1 && \
  git checkout ${LINUX_BRANCH} && ...)
```

在空目录里 `cd linux` 成功，但 `git` 会向上找到**父仓库** `pica8`，于是
`git remote set-branches` 改的是 `pica8` 的 refspec，`git fetch` 去 `pica8` 的远端找
`refs/heads/4.19.y-picos-main`（那是 kernel 仓库的分支，`pica8` 里没有）⇒ `exit 128`。

**干净实验复现**（不动真仓库）：

```
git worktree add -b probe-submod-test <wt> 191f32c84254...
ls <wt>/linux | wc -l                      -> 0        （无 .git）
cd <wt>/linux && git remote set-branches origin 4.19.y-picos-main   -> rc=0
cd <wt>/linux && git fetch --depth 1                                -> rc=128
fatal: couldn't find remote ref refs/heads/4.19.y-picos-main
```

对照：主仓库 `<main>/linux` 是正常的（有 `.git`、37 个条目、
`git submodule status` = `+88ab240f27... linux (heads/4.19.y-picos-main)`）。

**为什么这是平台级阻塞而不是某个仓库的配置问题**：任何「bug 修复要编译」的流程都会
经 `git.prepare_workspace` 建 worktree，而 `pica8` 把内核放在子模块里。所以这不是
bug20861 特有，是**每次真编译都会踩**。历史上 `ISSUE-GIT-MOTD-1` 记录过同一处
`build.sh:407` 把父仓库 refspec 改坏的现象，当时归因为 MOTD 污染 stdout；实际同一段
代码还有一个更根本的触发条件——worktree 没有子模块。

**修法**

1. `_READ_ONLY_VERBS` 加 `"submodule"` 与 `"config"`（`submodule update` 只做 checkout，
   不会 rebase，属只读意图）。
2. 新增模块级 `_init_submodules(runner, workspace, timeout)`：先
   `git -C <workspace> submodule status --recursive`，取 `startswith("-")` 的项
   （前导 `-` = 未初始化），有待办就
   `git -C <workspace> submodule update --init --checkout -- <paths>`。
3. `GitPrepareWorkspaceCapability.run` 在 reuse 校验之后、组装 `outputs` 之前调用它，
   结果写进 `outputs["submodules_ok"]` / `outputs["submodule_note"]` / `outputs["submodules"]`，
   `summary` 有子模块时追加一句。

**为什么必须带 `--checkout`**：`.gitmodules` 给 `submodule.linux` 配了
`update = rebase`，默认策略会走 rebase。实测在容器里跑默认策略：

```
CONFLICT (add/add): Merge conflict in virt/lib/Makefile
... init_rc=128
```

worktree 里留下 **48411 个冲突文件**。换成 `--checkout` 后 **9 秒成功**：

```
 4caebe45d902a4703fe1a2463d23b6bd628b1c59 linux (4caebe45d9)
```

**为什么失败不 raise**：有些仓库没有子模块。把「没有子模块」升级成 `PREPARE_FAILED`
会让本来能跑的场景跑不动。所以失败时返回 `(False, note, paths)`，把 note 写进
`outputs["submodule_note"]`，让下游和读日志的人看到——但不阻断。

**为什么查的是 worktree 而不是主仓库**：第一次实现查的是主仓库，主仓库子模块早就
就绪，于是「跳过初始化」——worktree 里仍然是空目录。这一点单独写了用例
（`test_submodule_check_runs_inside_the_worktree_not_the_repo`）锁住。

**用例**：`tests/unit/test_worktree_submodule.py`（LF，7 例）——未初始化会被初始化、
必须带 `--checkout`、已就绪不重复 init、多个未初始化项都要点名、失败要报不要 raise、
无子模块不算问题、检查发生在 worktree 内。

**变异验证（3 次，全部精准触发）**

| 变异 | 结果 |
| --- | --- |
| 不调用初始化（`sub_ok, sub_note, sub_paths = True, "skipped", []`） | **6 红** |
| `submodule status` 改查主仓库路径 | **6 红** |
| 去掉 `--checkout` | **3 红** |

**连带改动**：`tests/integration/test_e2e.py` 的 `FakeShell.run` 路由表要加
`submodule status` / `submodule update` 两条假响应，否则 4 个 e2e 用例会多出一条
未预期的 git 调用。

**仍未覆盖**：本修法只保证「子模块被初始化到 `.gitmodules` 指定的 commit」。若某个
仓库子模块的 url 需要凭据（`git@host:` 形式在本环境是可用的），初始化仍会失败——
那时靠 `submodules_ok=false` + note 报出来，属可接受的人工介入点。

## ISSUE-DEPLOY-EXPECT-VERSION-1：`expect_version` 是整份输出的子串匹配，刷错平台的包也判部署成功

**位置**：`bugfix/capabilities/deploy.py`（部署后回读版本那一段）。

**现象**：真跑 bug20861 时子 agent 报告——用一个明显不成立的期望值（`9.8.7-bugfix`）
也能「部署成功」。旧判定是：

```python
if expect_s and expect_s not in verify_output:
    return CapabilityResult.failure("VERSION_MISMATCH", ...)
```

`verify_output` 是整段回读文本，里面除 `Software Version :` 那一行之外还有镜像文件名、
上次启动的版本、升级日志路径等等。于是「期望值出现在输出的某个角落」就判成功。

**为什么这是真缺陷，不是「期望值写得不严谨」**：`show version` 会同时打出

```
Software Version : 9.8.7-fixbug-18897-EC2/bdc7bfe9b1
Software Image   : /data/PicOS-9.8.7-fixbug-18897-EC1-bdc7bfe9b1.bin
```

**跑的是 EC2 的包，文件名里却有 EC1**（镜像名是上一次传上去的名字）。子串匹配下，
期望 `...EC1` 的人会被告知「部署成功」——而这正是本项目最怕的失败形态：设备跑着
错误平台的包，平台说一切正常，直到有人手工 `show version` 才发现。

同一类问题还包括：
- 期望值写 `9.8.7`，匹配到 `9.8.7-...-EC2`，产品码/commit 一个都没核；
- 期望值是升级日志里出现过的旧版本号，也能「匹配」。

**修法**：先取权威版本串，再按段比较。

1. `_VERSION_LABEL_RE = re.compile(r"Software\s+Version\s*[:=]\s*(\S+)", re.IGNORECASE)`
   —— 有标签就**只认标签后面那个串**，不再去别处捡数字。
2. 无标签时退到 `_VERSION_TOKEN_RE`（形如 `4.6.1` / `9.8.7-main-abc`），兼容
   `PicOS 4.6.1 build 20260101` 这类首行输出。
3. `_version_match(expect, candidate)` 按 `[.\-/]` 切段比较，返回四档：
   - `exact`：段数相同且逐段相等 —— 这才叫「跑的就是这个镜像」；
   - `prefix`：候选以期望值开头但更长 —— 版本号核到了，产品码/commit 没核；
   - `contained`：期望值是 **commit 缩写**（`[0-9a-f]{7,}`）且出现在候选里；
   - `""`：不匹配。
4. 只有 `""` 判 `VERSION_MISMATCH`；`prefix` / `contained` 照常成功，但把程度写进
   `outputs["version_match"]`、日志、`ctx.log_warn`、以及 `summary` 的一句
   「（与期望只匹配到 prefix）」。理由：人常常只知道 `9.8.7`，为此判失败会把正常
   部署卡死；但必须让人看见这次没核到产品码。
5. 错误信息从「回读的版本不含期望值 X」改成「读到 A、B、C」——排查时首先要看的是
   **设备实际在跑什么**，而不是「不含期望值」。

**为什么 `contained` 只对 commit 开放**：这是我第一版的错误。最初按「任意段包含」
实现，于是期望值 `8.7` 在 `9.8.7-fixbug-...` 里也「包含」得进去，刷错大版本照样通过
——正好把刚修掉的洞又开回来。收紧成「单段 + 形如 git 缩写」后：
`bdc7bfe9b1` 判 `contained`（保留「我只记得那个 commit」的真实用法），
`18897` 判 `""`（那是 bug 号形状，不是 commit）。

**用例**：`tests/unit/test_deploy_version_match.py`（LF，18 例）——纯函数层锁
候选提取与四档语义（含大小写、EC1 vs EC2、`8.7` 不能蒙过、`18897` 不算 commit），
端到端层锁「输出里出现 EC1 但跑的是 EC2 必须失败」、`exact` 通过、`prefix` 通过但
摘要点明、无版本串判失败、不给 `expect_version` 时不做判定。

**变异验证（3 次，全部精准触发）**

| 变异 | 结果 |
| --- | --- |
| 判定退回 `expect_s not in verify_output` | **1 红**（`test_image_name_in_the_output_does_not_prove_the_running_version`） |
| 候选提取不优先标签（直接扫全文 token） | **2 红**（同上 + `test_candidates_prefer_the_labelled_version_over_other_lines`） |
| `contained` 放宽成任意段包含 | **4 红**（`EC1` vs `EC2`、`8.7`、`18897`、端到端） |

**schema 同步**：`schemas/bug_fix_input.json` 的 `expect_version.description` 从
「回读输出里必须包含它」改成说明分段比较、写完整串才能核到产品码、只写版本号时
`version_match` 记 `prefix`、只写 commit 也认、不写则不做版本判定。

**仍未覆盖**
- 只支持 `Software Version :` 这一种标签。换平台若把标签换成 `Version:`，
  `_VERSION_LABEL_RE` 命中不了，会退到 token 兜底——那时比较仍然发生，只是
  可信度降一档（会落到 `prefix` 而不是 `exact`）。
- 多行都带版本标签时取**全部**候选，任一命中即通过。这在「设备同时打当前版本和
  待生效版本」的场景下偏宽松，但那种输出本身就有歧义，判失败只会制造人工工单。

## ISSUE-BUILD-LONG-TASK-1：全量编译 3~5 小时，而 build 节点 1 小时超时、MCP 调用 30 分钟超时

**位置**：`definitions/bug_fix.yaml` 的 `build` 节点（`timeout_sec` 原 3600，现 21600）；`dsh-bundle/cordis.patch.yml`（`toolCallTimeoutMs: 1800000`）；`bugfix/engine/engine.py` 的推进模型。

**现象**：真跑 bug20861 时暴露——链路上每一环单独看都没问题，合在一起就是跑不完。

**三层时间预算互不相容**

| 层 | 上限 | 出处 |
| --- | --- | --- |
| MCP 工具调用 | 30 分钟 | `dsh-bundle/cordis.patch.yml` 的 `toolCallTimeoutMs: 1800000` |
| build 节点 | ~~1 小时~~ → **6 小时** | `definitions/bug_fix.yaml` 的 `timeout_sec`，已从 3600 改成 21600 |
| 全量 `build.sh` 实测 | 2~5 小时 | 本机历史 7401 秒（2.05 小时，且有全部增量缓存）；worktree 从零 + s5860 无 `BUILD_LITE`，实测已跑 5 小时未完成 |

**为什么这不是「把数字调大」就能解决**

引擎是**同步推进**的：`submit_agent_result` 返回前，引擎会把 `build` → `deploy` → `verify_fix` → `regression` 全部跑完（`bugfix/engine/engine.py` 的 `_advance` 循环）。所以：

- 把节点 `timeout_sec` 调到 6 小时 ⇒ 那次 MCP 调用要挂 6 小时 ⇒ 先被 `toolCallTimeoutMs` 切断；
- 把 `toolCallTimeoutMs` 也调到 6 小时 ⇒ 客户端、反代、Harness 的超时链路里还有别的 30 分钟级限制，且一个 MCP 调用挂 6 小时期间没有心跳、没有进度，调用方无从判断是「在编」还是「挂了」；
- 而且 worktree 每次都是全新目录（`git.prepare_workspace` 建 `bugfix-<run_id>`），`build/` 4.4G 缓存与 `pica`/`xorp` 已配置产物都带绝对路径（`Makefile:278 abs_srcdir`），**拷过去也不能增量用** ⇒ 每个 run 都从零编。

**当前可用的绕法（已实测可行）**

人工在容器里后台编，编完把产物放进 tftp/Apache 根，然后让工作流从 `deploy` 开始：

```
标记 build 为 skip_node（设计 §7.3 的正规枚举）
  reason: 镜像已由人工在 <路径> 编出、sha256=...、跳过以免重复编译 3~5 小时
→ deploy（method=pull，设备自己从 source_url 拉）
→ verify_fix / regression 用真实设备回读
```

这条路走的是平台自己的 `skip_node` 语义，不是偷偷改库，代价是 build 节点没有自动产物证据（`artifacts` 为空、门禁 `build_result` 被跳过）。

**根治方向**（方向 1 已落地，见文末「lead 的修法」；2/3 仍需产品定）

1. **异步 build**：`build.run` 提交即返回 `{task_id, log_path}`，引擎进入 `WAITING_FOR_EXTERNAL`，由轮询/回调推进。这是架构级改动，涉及 `contracts.py` 的节点状态机与 `engine` 的推进模型（冻结层）。
2. **共享构建缓存**：让 worktree 复用主仓库的 `build/`，前提是把 `Makefile`/`.d` 里的绝对路径改成相对路径（`pica8` 侧的改动，按用户 m03224 的「只改业务代码」约束不可行）。
3. **只编受影响的子树**：改 `pica/sif/mlag/*.cc` 时其实只需要 `make -C os-dev DRIVER` 或 `utils`，几分钟即可出结果。但那样出的不是可刷机镜像，`deploy` 无法验证 —— 属「编译验证」而非「端到端验证」，两种目标要分开设计。

**本轮处置（lead）。**

已落地的部分：build 节点的 `timeout_sec` 从 3600 改成 **21600**（`build.py` 的
`DEFAULT_TIMEOUT_SEC` 同步，两处必须一致，`test_build_timeout_budget.py` 里有一条
专锁「定义与默认值相等」）。这把「2~5 小时的编译被 1 小时判死」这条消除了，但
**没有**消除三层预算互不相容本身：MCP 调用仍是 30 分钟（`dsh-bundle/cordis.patch.yml`
的 `toolCallTimeoutMs: 1800000`），一次 `bugfix_submit_agent_result` 若触发 build
仍会先被 30 分钟切断。

根治方向 1（异步 build）本轮**不做**，依据是代码现状而不是排期：

- `bugfix/contracts.py:20-46` 的 `RunStatus` 只有
  `PENDING / RUNNING / PAUSED / WAITING_FOR_AGENT / WAITING_FOR_HUMAN /
  WAITING_FOR_REVIEW / FAILED / CANCELLED`，**没有** `WAITING_FOR_EXTERNAL`
  （全仓 `grep -r WAITING_FOR_EXTERNAL` 零命中），新增枚举值要连带改
  `ALLOWED_RUN_TRANSITIONS`、`TERMINAL_RUN_STATUSES`，而 `contracts.py` 在冻结层。
- `bugfix/engine/engine.py:291-333` 的 `advance()` 是 `while True:` 同步循环
  （注释即「尽可能推进，直到需要等待外部事件」），异步化要把它拆成「提交 / 轮询」
  两段，`Engine._execute` 的 lease 与 `run_lock`（TTL 300s）语义也要跟着变。
- 根治方向 2（共享缓存）要改 pica8 侧 `Makefile` 的绝对路径，超出「只改业务代码」
  的约束；方向 3（只编子树）出不了可刷机镜像，`deploy` 无法验证。

**lead 的修法（已落地，2026-12-04，两段）**

根治方向 1 分两段做完。第一段只让出推进权，第二段才真正做到「任务活着、平台可重启」。

**第一段：能力节点可以声明 `background: true`，run 让出推进租约。**
`RunStatus` 新增 `WAITING_FOR_EXTERNAL`，`ALLOWED_RUN_TRANSITIONS` 加
`RUNNING → WAITING_FOR_EXTERNAL` 与
`WAITING_FOR_EXTERNAL → {RUNNING, WAITING_FOR_HUMAN, FAILED, CANCELLED}`；`NodeDef.background`；
`bugfix/engine/loader.py` 解析并校验（非 bool 报错、非 capability 节点报错）。
`definitions/bug_fix.yaml` 的 `build` 节点已声明 `background: true`。

**第二段：任务搬到目标机的 shell 里，句柄落库，靠回探续跑。**
第一段的实现是进程内 daemon 线程，解决了「一次 MCP 调用等满 2~5 小时」，
但没解决「进程重启要从头再编」——线程随进程消失。第二段把「跑」交给目标机：

- `bugfix/capabilities/_bgjob.py`：`start_job` 用
  `setsid nohup bash -c <script> </dev/null ><log> 2>&1 & echo __bugfix_job_started__`
  提交（与 `deploy._detach_upgrade` 同源，`</dev/null` 与 `setsid` 的理由相同），
  脚本里先落 pid、每条命令失败即落退出码并退出、全成功落 0；`probe_job` 回探
  `done / running / gone / unknown` 四态；`read_log_tail` 读日志尾巴。
- `bugfix/capabilities/build.py`：`build.run` 按 `action` 分派——`submit` 走
  `_submit`（预检 → 清缓存 → 建远端目录 → 提交 → 返回句柄），`collect` 走
  `_collect`（回探；`pending` 原样返回，结束则按同步路径的语义收尾），
  不传 `action` 仍是原来的同步实现 `_run_sync`（向后兼容）。
- `bugfix/db/schema.sql` 与 `store.py`：`node_run.external_json` 存句柄，
  `SCHEMA_VERSION` 1 → 2 并加了 `_migrate`（`CREATE TABLE IF NOT EXISTS` 不给
  老表补列，必须显式 `ALTER TABLE`）；`set_node_external` / `list_external_node_runs`。
- `bugfix/engine/engine.py`：`_start_external`（提交 + 落句柄 + 置
  `WAITING_FOR_EXTERNAL`）、`poll_external`（回探 → 收尾 → 继续推进；可重试失败
  会开新 attempt 并**重新提交**）。
- `bugfix/runtime.py`：`tick()` 增加一条 `WAITING_FOR_EXTERNAL` 扫描，
  `poll_external_run` 走与 `advance_run` 相同的锁与租约。
- `bugfix/db/store.py` 的 `recover_interrupted()`：**带句柄的 `RUNNING` 节点不判死**
  （任务在目标机上还在跑，判 FAILED 等于白丢 2~5 小时）；只有不带句柄的
  `WAITING_FOR_EXTERNAL` run 才拉回 `RUNNING` 重跑。

三个设计取舍值得记下来：

1. **不给 `WAITING_FOR_EXTERNAL → PAUSED`**。暂停后恢复会重新提交同一节点，
   正好撞回 `ISSUE-ORPHAN-EXEC-1`（两份编译写同一棵 `build/`）。要停就 cancel。
2. **回探失败不是任务失败**。`probe_job` 把「连不上」报成 `unknown` 而不是
   `gone`，`poll_external` 遇到异常也只记一条 warn 日志继续等——判失败会把一份
   还在跑的两小时编译丢掉。
3. **`gone` 单独成一个结论**。进程没了又没写退出码（被 SIGKILL / 机器重启掐掉）
   是**不可知**，既不能算成功也不能算普通失败，所以落 `BUILD_LOST` 并要求人工
   确认现场，而不是自动重试。

用例：`tests/unit/test_node_background.py`（14 例，提交/回探/重试/恢复/取消）、
`tests/unit/test_build_background_job.py`（13 例，`_bgjob` 的路径、脚本、四态回探、
读日志失败不丢退出码）、`tests/unit/test_external_status_ui.py`（4 例，锁前端接线）、
`tests/integration/test_e2e.py` 的驱动循环用 `poll_external_run` 收结果。

变异验证：去掉 `_execute` 的 background 分支 → 用例挂住（同步跑慢任务）；
把 `probe_job` 的 `unknown` 并成 `gone` → `test_probe_says_unknown_instead_of_gone`
与 `test_a_probe_error_is_not_a_task_failure` 双红；
`recover_interrupted` 不区分有无句柄 → 「带句柄不判死」与「无句柄要救回」两条同时红；
`_collect` 的 `pending` 直接当失败 → 重试用例红。

**lead 的第二轮修法（已落地，2026-12-04 晚）** —— 把上面四条逐个收口：

① **回探退避**：句柄里记 `poll_count` 与 `next_poll_at`，间隔从 `external_poll_initial_sec`
（默认 5 秒）翻倍到 `external_poll_max_sec`（默认 300 秒）封顶；`_poll_due()` 没到点
就不去问目标机，只把 `RunOutcome` 原样返回。一份三小时的编译因此只被回探几十次。
配置值 0 是合法值（关掉退避），所以读配置用 `_poll_sec()` 而不是 `x or default`。

② **`cancel_run` 杀远端任务**：新增 `_bgjob.stop_job()`（`kill -TERM -<pid>` 打**整个
进程组**，`setsid` 起的会话首进程就是组号；宽限 `grace_sec` 秒不走再 `-KILL`）与
`build.run` 的 `action=stop` 分支。`Runtime.cancel_run()` 在 run 处于
`WAITING_FOR_EXTERNAL` 时先调 `Engine.stop_external()` 再改状态，事件里带
`stopped_external`。只杀 bash 会留下 `docker exec` / `make` 继续写 `build/`，
下一轮又踩着「目录非空」，所以必须打组。停不掉**不算**失败（run 已经取消了，
这里只负责尽力清场），`_stop` 一律返回 `ok=True`。

③ **失联不再无限静默**：`_on_poll_error()` 把 `unknown` 单独计数（`external_errors`，
探到一次就归零），连续到 `external_poll_max_errors`（默认 12）次就把该 node_run
判 `EXTERNAL_POLL_LOST` 并转 `WAITING_FOR_HUMAN`，`human_action` 里带日志路径与
最后一次错误原文。单次连不上仍然只是继续等——判失败会白丢一份还在跑的编译。

④ **产物时效**：`_stale_artifacts()` 比对产物 `mtime` 与句柄里的 `started_at`
（留 60 秒时钟容差），比任务开始还旧就报 `BUILD_ARTIFACT_STALE`（不可重试）：
`make` 认为无事可做直接成功时，`build/` 里留着的是上一轮的镜像，刷上去就是
旧固件。同步路径（`_run_sync`）与后台路径（`_collect`）都接了这个检查。

用例：`tests/unit/test_external_poll_backoff.py`（8 例，翻倍/封顶/0 关退避/
未到点不探/计数归零/停人工/停完清句柄）、`tests/unit/test_build_stop_and_stale.py`
（8 例，stop 打进程组、无 pid 路径报错、旧产物判 stale、新产物放行、取消真调 stop）、
`tests/unit/test_build_background_job.py` 补 5 例 `stop_job` 四态。

变异验证：`_poll_due` 恒真 → 未到点不探红；`_stale_artifacts` 恒返回空 →
两条 stale 用例红；`cancel_run` 不调 `stop_external` → 「取消要真去停」红。

**仍未覆盖**：①`stop_job` 依赖目标机上还能执行命令——ssh 彻底断了就杀不掉，
只会在事件里留一条 warn；②`BUILD_ARTIFACT_STALE` 只比 `mtime`，「产物被别的
任务覆盖但时间更新」这种情况看不出来；③回探间隔是全局默认值，没有按任务类型
区分（未来若加别的后台能力可能要拆）。④第二段的 `build.run` 只有在节点声明
`background: true` 时才走 submit/collect，写在同一节点上的 `gate`（`build_result`）
是在 `collect` 之后才评的，中间隔着最长数小时——门禁本身没问题，但「门禁判定时
用的还是不是当初那份产物」只靠第 ④ 条的 `mtime` 兜着。

**已知相关记录**：`definitions/bug_fix.yaml` 的 `build` 节点 `timeout_sec: 3600` 是设计阶段定的，当时按「增量编译」估的；worktree 模型是后来加的，两者没有对齐过。

## ISSUE-UPGRADE-FOREGROUND-SLEEP-1：厂商 `upgrade` 在 ssh 会话里前台 `sleep 1800`，正好撞满 deploy 节点超时

**位置**：设备侧 `/usr/sbin/upgrade-functions` 的 `upgrade_by_inband_serial()`（设备上 `:438-470`）；平台侧 `definitions/bug_fix.yaml` 的 `deploy` 节点 `timeout_sec: 1800`。

**设备脚本原文**（dut4 实测，`sed -n '438,470p' /usr/sbin/upgrade-functions`）

```sh
upgrade_by_inband_serial()
{
    is_serial=$(tty | grep -c 'ttyS')
    if [[ ! -x "/bin/systemctl" ]] || [[ -x "/bin/systemctl" && "$is_serial" -eq 0 ]]; then
        # s3000,ssh/serial upgrade
        # s58xx,ssh upgrade
        echo "Upgrading system..."
        echo "The connection may be interrupted. Please wait a moment to complete the upgrading procedure."
        sudo nohup bash -c '
        . /usr/sbin/upgrade-functions
        echo "Stopping PicOS..." &&
        stop_picos_service && ... (run_bin "$@" || true);
        sync; sudo reboot -f
        ' -- "$@" >nohup.out 2>&1 &
        # wait reboot,avoid entering shell during ZTP update process
        sleep 1800
    else
        # s58xx,serial upgrade
        check_stop_service
        run_bin "$@" "$self"
    fi
}
```

**后果**：`is_serial` 靠 `tty | grep -c ttyS` 判断——ssh 会话下是 0，走上面这条分支。真正的刷机被 `nohup ... &` 甩到后台，但脚本自己**前台 `sleep 1800`**（注释写明「wait reboot, avoid entering shell during ZTP update process」）。

于是写 `upgrade_cmd: "sudo upgrade /data/PicOS.bin"` 时：

1. `deploy.run` 用 `deploy_runner.run(upgrade_cmd_s, timeout=timeout)` 同步等它，`timeout` 来自节点 `timeout_sec: 1800`；
2. 设备那条命令**正好睡 1800 秒**才返回；
3. 平台的 `_looks_like_disconnect()` 匹配不到断连特征（连接其实一直活着），于是既不是「干净退出」也不是「预期断连」，落进 `UPGRADE_FAILED`；
4. 而 deploy 节点 `max_attempts: 1`（设计 §1.10：部署不重试），一次就终局。

**这不是设备 bug**：脚本的 `sleep 1800` 是为交互式 ssh 用户设计的（防呆在重启窗口里敲命令），行为正确。**是平台对 `upgrade_cmd` 的约定没考虑到它会长时间不返回。**

**修法（平台侧，本轮采用第一种）**

1. **把刷机命令自己后台化**，让 `upgrade_cmd` 立即返回：
   ```
   nohup sudo upgrade /data/PicOS.bin </dev/null >/tmp/upgrade.log 2>&1 & echo UPGRADE_STARTED
   ```
   `deploy.run` 看到 `exit 0` 判 `upgrade_submitted=True`，随后按 `reconnect_wait_sec` 间隔探测 ssh 恢复——这正是它设计的「提交 vs 完成」两段式。**注意**：外层再套 `nohup ... &` 后，那个 `sleep 1800` 也留在后台，不影响平台。
2. 配套把 `reconnect_wait_sec` 调小、`reconnect_attempts` 调大，让「等待窗口」覆盖重启时间但不吃满节点超时。实测 dut3 重启约 3~4 分钟，按 `30s × 20 次 = 10 分钟` 足够，且总耗时（拉包 + 10 分钟）稳在 `timeout_sec: 1800` 内。

**待定（需产品定）**：`deploy` 节点是否应把 `timeout_sec` 与 `reconnect_wait_sec × reconnect_attempts` 做一致性校验——现在两个参数各自独立，写大了就是「等到一半被节点超时砍掉」，报出来的错还是 `UPGRADE_FAILED`，与真实原因（探测窗口超过节点预算）差得很远。这与 ISSUE-BUILD-LONG-TASK-1 是同一类问题：**节点级超时与内部多段等待没有互相约束。**

**★ 代码事实与既有实测记录冲突，本条未定论（必须实测才能结论）**

- **代码事实（已核实）**：`upgrade_by_inband_serial()` 在 ssh 会话（`tty | grep -c ttyS` = 0）下走 `sudo nohup bash -c '...' &` + 前台 `sleep 1800`。`ssh.service` 是**独立 unit**，`stop_picos_service()` 只 `systemctl stop picos`（`upgrade-functions:3079-3089`），不动 sshd ⇒ 单看代码，这条命令会在前台待到 1800 秒，`deploy_runner.run(..., timeout=1800)` 正好卡在边界上。
- **既有实测记录（`bugfix/capabilities/deploy.py:46-52` 的注释）**：写下那段注释时实测的是「`sudo upgrade <bin>` 在 ssh 会话里**会立刻断开**……设备约 3 分钟回来」，`DEFAULT_RECONNECT_WAIT_SEC = 300` 就是按这个行为定的。
- 两者不能同时为真。可能的解释（**均未验证，属推断**）：真刷机跑到 `reboot -f` 时 ssh 连接被掐断，`ssh` 客户端以 255 退出，平台看到的就是「立刻断开」；而 `sleep 1800` 那 30 分钟并不总是等满——取决于 `run_bin` 有多快结束。
- **结论：本条按「风险已知、行为未定」记录，不作为已确认缺陷。** 唯一确定的是：把刷机命令放后台化后，两种情形都不会踩节点超时。

**验证**：设备脚本原文如上（dut4 `192.0.2.24`，2026-11-30 15:41 抓取）；`picos.service` 的 `TimeoutStopSec=960s`、`ssh.service` 独立于 `picos`（同上设备 `systemctl cat picos` 输出）；`deploy.py` 的 `up = deploy_runner.run(upgrade_cmd_s, timeout=timeout)` 在 `bugfix/capabilities/deploy.py:557`，`_looks_like_disconnect` 在 `:186`。

## ISSUE-BUILD-PARAMS-1：`build_command` 是自由字符串，平台名写错要等编译几小时才发现

### 现象

给一个真实 run 填 `build_command` 时，平台名只能靠人肉查表。填错的两种后果都很难在
提交那一刻发现：

- 填了一个**合法但不匹配的**平台名（例如目标是 S5860 却写 `s3410`）：`create_run`
  照收，`prepare_repo` 成功，`build` 节点在容器里真编译，几分钟后因为工具链/配置不对
  而失败 —— 报错是 `arm-linux-gnueabi-gcc: command not found` 或 `NOT supported model`，
  看不出「平台名写错了」这一层。
- 更糟的一种：编出来的包**能刷**，但产品码/机型对不上。此时 `deploy` 的 `expect_version`
  又是一次子串匹配（见 ISSUE-DEPLOY-EXPECT-VERSION-1），`verify_fix` 拿到的是一台跑着
  错误固件的设备。

### 根因

`schemas/bug_fix_input.json` 的 `build_command` 是 `{"type": "string"}`，**没有 enum
也没有任何校验**。这是设计上的有意选择（`Bug_Fix工作流_V1.1_设计补全.md` §1.7：命令
不许硬编码在能力里，必须来自 `bug_input`），但它把「平台名必须正确」这件事完全交给了
调用方 —— 而平台名并非不言自明：

- 型号到平台名的映射不是一对一（`S3100`/`S3910`/`S3410L` 都要传 `s3410`）；
- 有些型号在表里查不到（`S3410L-48TF` 就是，需要查
  `os-dev/installer_common/machine_common*.conf` 的 `MACHINE_NAME_ARRAY`）；
- 镜像还得跟平台匹配：`^s3[0-9]0` 走 `picos-buildroot-arm:v0`，`^s58` 走
  `picos-build:debian-bookworm-arm`，用错镜像会缺工具链。

`picos-build-params` skill 已经把这些规则整理成一张可执行的表，但它此前**只是给人看的**：
工作流里没有任何一处调用它，`build_command` 仍然是调用方自己拼。

### 修法

新增能力 `build.params`（`bugfix/capabilities/buildparams.py`）与同名节点：

- 能力调用 skill 的 `scripts/lookup_model.py <型号> --json`，把结果转成节点输出。
  **不把平台表抄进本仓库**：那张表来自 `pica8/run.sh` 与 `pica8/build.sh` 的分派逻辑，
  会随 pica8 版本变；抄一份进来必然漂移，而漂移的方向是「安静地给出旧答案」——
  正是本 issue 要防的事。
- 输出 `build_command` / `build_artifact_globs` **与 `bug_input` 字段同名**，可以直接拼进
  输入；另给 `build_resolved`（只含这两项）供 `input_from` 写回。
- 节点 `when: "inputs.build_command == null and (inputs.platform != null or inputs.model != null)"`：
  已经给了 `build_command` 就不覆盖（人可能有表里没有的平台或 `--driver n3132` 这类特殊参数），
  没给 platform/model 就没有可查的东西。跳过记 SKIPPED。
- 查不到判 **`PLATFORM_NOT_FOUND`（retryable=False）**，并带 `reason`/`candidates`/`hint`。
  不返回「成功但没答案」：这个节点的目的就是产出 `build_command`，交不出来就是没完成；
  若返回 ok=True，下游 build 只会报「缺少 build_command」，那句话离真正原因隔了一个节点。
- `schemas/bug_fix_input.json` 新增 `platform` 与 `model` 两个可选字段。
  **两者同时给时 platform 优先** —— 它是直接对着 `build.sh` 的那个维度。

节点数 14 → **15**（`order` 里紧贴 `build` 之前）。

### 一个必须注意的坑

`lookup_model.py` 在「型号查不到」时**以退出码 1 结束，但同时打出一份完整合法的 JSON**
（`{"resolved": false, "reason": ...}`）。只看退出码会把「查过了，没这个型号」误判成
「脚本坏了」，而这两件事的处置完全相反：前者要人补型号，后者要人修环境。因此
`_looks_like_json()` 先判内容再判退出码。第一版就是只看退出码，用例
`test_unknown_model_fails_with_reason_not_a_guess` 直接抓到。

### 覆盖

`tests/unit/test_build_params.py`（9 例）：型号→平台→命令的完整映射、平台名直查、
派生值（`arch`/`cross_compile`/镜像名）、arm 与 x86 必须区分、查不到报
`PLATFORM_NOT_FOUND` 且给 reason/hint、缺参数即拒、skill 缺失时 fail-closed
（不回落默认值）、输出键名与 schema 一致、platform 优先、
`build_resolved` 只含两项不夹带 `raw`/`run_sh`/`build_sh`。

`tests/unit/test_build_params_node.py`（6 例）：只给型号时 `./build.sh s5860`
真的到了 build 节点、显式 `build_command` 不被覆盖且节点记 SKIPPED、
两者都没给时 SKIPPED、生产 YAML 里 `build_params` 紧贴 `build` 之前且声明
`input_from: build_resolved`、能力输出里真有那个被声明的键。

第 6 例 `test_production_build_reads_the_field_this_node_writes` 专门盯「两端同名字段」：
build_params 写 `build_command`、build 节点读 `{{ inputs.build_command }}`，任何一边改名
都不会报错，症状是 build 拿到 None 然后报「缺少命令」。

**变异 5 次全部精准触发**（恢复后 16 passed）：

| 变异 | 结果 |
| --- | --- |
| `order` 里把 `build_params` 挪到 `build` 之后 | 1 红（`test_production_definition_places_the_node_before_build`） |
| 删掉 YAML 的 `input_from: build_resolved` | 2 红（同上 + `test_capability_emits_the_declared_writeback_key`） |
| 能力输出把 `build_resolved` 改名 | 3 红（含 `test_build_resolved_carries_exactly_what_input_from_writes_back`） |
| `when` 去掉 `inputs.build_command == null` | 1 红（生产定义断言） |
| build 节点读的字段改名成 `inputs.build_cmd` | 1 红（`test_production_build_reads_the_field_this_node_writes`） |

### 仍未覆盖

- 只对 `S5860-48XMG-U` / `x86h` / `s5860` / `S3410L-48TF` 做过实测；16 个平台参数
  没有逐个跑过（表本身由 skill 维护，这里只验证「查表结果能被工作流用上」）。
- 依赖 skill 安装在 `~/.agents/skills` 或 `$DSH_HOME/skills`。装在别处时用
  `BUGFIX_SKILLS_DIR` 指过去；没装则节点报 `SKILL_NOT_FOUND` 并停下 —— 属有意设计
  （猜平台名的代价是编几小时出废包或刷错机器），但意味着**部署环境必须装这个 skill**。
- `model` 与 `platform` 同时给出且互相矛盾时不做交叉校验（platform 直接胜出）。
  真正的矛盾（例如 model=S5860 但 platform=x86h）仍要靠人在输入阶段避免。

## ISSUE-REMOTE-PATH-1（远端日志与小文件落盘位置：不许写 `/tmp`）

**现象**

工作流在远端主机上产生的文件写进了系统级 `/tmp`：

- `net.capture` 抓包落 `/tmp/bugfix_capture.pcap`（`net.py` 的
  `DEFAULT_CAPTURE_PATH`）；
- `deploy` 把刷机命令包成 `setsid nohup ... >/tmp/bugfix-upgrade.log`。

用户 2026-11-30 提出硬性要求：工作流产生的日志与调试文件**全部落在登录用户的
个人目录**，不要影响整台服务器，放在个人目录下也便于自己操作。

**为什么这是缺陷而不只是偏好**

`/tmp` 在单机上用着没问题，问题只在共享实验服上才显形，而三条后果都落在
「证据」上：

1. **名字会撞。** 目录是系统级、名字是固定的，两个人同时跑就互相覆盖。
   刷机日志被覆盖意味着失败原因永久丢失。
2. **会被系统清理。** `/tmp` 通常有定期清理任务。pcap 与刷机日志是审查要看的
   东西，审查前消失等于这次复现白做。
3. **容量算别人的。** `/tmp` 常是 tmpfs 或独立小分区，一个几百 MB 的 pcap 会
   把同机其他人的临时空间吃掉——这正是用户说的「影响整个服务器」。

还有一个可操作性理由：出问题时要人去 `/tmp` 翻，而那是**所有人的**垃圾堆，
不是「我的东西」。

**根因**

两处各自硬编码绝对路径，没有一个统一的落盘位置概念：

- `bugfix/capabilities/net.py:85` `DEFAULT_CAPTURE_PATH = "/tmp/bugfix_capture.pcap"`
- `bugfix/capabilities/deploy.py` 的 `_UPGRADE_DETACH_TEMPLATE` 里
  `>/tmp/bugfix-upgrade.log`

**修法**

新增 `bugfix/remotepaths.py` 作为唯一出处：

- `DEFAULT_REMOTE_DIR = "$HOME/bugfix-logs"`，可由新增参数
  `BUGFIX_REMOTE_DIR` 覆盖；`~` 与 `~/x` 归一成 `$HOME`。
- `prepare(runner)` 在远端执行 `mkdir -p "<dir>" && cd "<dir>" && pwd`，
  **建好目录并回传绝对路径**，返回 `(absolute_dir, error)`，失败不抛异常。
- `remote_dir()` / `remote_file(name)` / `validate_name(name)` 表示「逻辑路径」
  与文件名校验；`quote()` 只用于 `prepare` 内部那条命令。

`net.capture` 与 `deploy` 都改成先 `prepare()` 再拼**绝对路径**使用。

**两个必须记下来的技术判断**

1. **不能把含 `$HOME` 的串直接交给 shell。** 后续读文件
   （`ShellRunner.read_file` 内部用 `shlex.quote`）、`rm -f`、重定向全部会加
   **单引号**，而单引号抑制展开——`'$HOME/x'` 会落到一个名字就叫 `$HOME` 的
   相对目录。故障表现是「文件不存在」而不是「变量没展开」，极难排查。
   所以真实流程是「先 `cd` 进去再 `pwd` 拿绝对路径」，之后一律用绝对路径。
   这也是 `prepare()` 要返回 `(path, error)` 而不是返回一个字符串的原因。
2. **目录准备失败时刷机不提交。** `UPGRADE_LOG_UNAVAILABLE`（不可重试）。
   刷机跑起来了却没有日志，等于下次出问题只能靠猜；而设备重启后那条日志是
   唯一能说明「到底刷成功没有」的东西。抓包则相反——`CAPTURE_DIR_UNAVAILABLE`
   直接失败但不重试，因为抓包本来就常被跳过，没有落点就没必要发命令。
   两个能力的处置不同，是各自语义决定的，不是不一致。

**另外补的两处**

- `net.capture` 的 `outputs` 增加 `pcap_path`（设备上那份原始文件的位置），
  `deploy` 的 `outputs` 增加 `upgrade_log_path`。既然文件落在人的目录里，
  就得让人知道去哪儿看。
- 给 `pcap_path` 保留「显式传绝对路径就用它」的逃生口：有人可能故意要放到
  `/data` 或 U 盘上，平台不该替他决定。默认值才走 `BUGFIX_REMOTE_DIR`。

**覆盖**

`tests/unit/test_remote_paths.py` 新增 23 例：
默认目录在 `$HOME` 下、默认路径里不出现 `/tmp`、env 覆盖、`~` 归一、尾斜杠、
空串回落、文件名合法/危险各 8 种、`prepare` 建目录并回传绝对路径、MOTD 在前
时取最后一行、失败不抛、相对路径被拒、空回显被拒。
`test_deploy_upgrade.py` 增 2 例（日志落 `$HOME` 且不是 `/tmp`、目录不可用不提交），
`test_capabilities_b.py` 增 2 例（pcap 落 `$HOME` 且不是 `/tmp`、目录不可用不抓包）。

**变异验证（5 次，全部精准触发）**

| 变异 | 结果 |
| --- | --- |
| `DEFAULT_REMOTE_DIR` 改回 `"/tmp"` | 5 红 |
| `deploy` 把 `upgrade_log_path` 写回 `/tmp/...` | 1 红（`test_upgrade_log_goes_under_home_not_tmp`） |
| `net` 把 `pcap_path` 写回 `/tmp/...` | 3 红 |
| `prepare()` 去掉绝对路径校验 | 1 红（`test_prepare_rejects_a_relative_path_...`） |
| `deploy` 忽略 `dir_error` 继续提交 | 1 红（`test_upgrade_is_not_submitted_when_...`） |

**真机验证（两台，不同账号）**

- 编译机 `build-host.example.internal`（构建账号 `your-name`）：`$HOME` 指向
  该账号家目录，`prepare` 回 `<home>/bugfix-logs`，属主即该账号、权限 `755`，
  写入/删除成功。
- 交换机 dut3（设备账号 `admin`）：`$HOME` → `<home>`，`prepare` 回
  `<home>/bugfix-logs`，属主即该账号、权限 `755`，写入/删除成功。
  ⇒ 同一份代码在两种账号下都落在「谁执行就落谁家」，这正是选 `$HOME` 而非
  绝对路径的理由。

**存量清理**

编译机 `/tmp` 下有 6 个本工作流产生的文件（两个子 agent 留下的编译日志与脚本，
共约 58 MB），已迁到 `<home>/bugfix-logs/legacy-tmp/`，`/tmp` 清空。

**仍未覆盖**

1. `BUGFIX_REMOTE_DIR` 指到 `/tmp` 时不做拦截——用户可能确实有理由这么配。
   风险是重新踩回本 ISSUE，故在 `.env.example` 与 `docs/CONFIG.md` 的描述里
   写明「不要指向 /tmp 或系统目录」。
2. 只改了「远端」落盘。**本地**（运行平台那台机器）的产物仍按
   `BUGFIX_ARTIFACTS` 走相对路径，不受本 ISSUE 影响。
3. 设备侧 `/data` 上的部署落地文件（`deploy_dest`）不在此列：那是设备自己的
   数据分区，且刷机要求它在那里，不属于「日志」。

## ISSUE-BUILD-STALE-CACHE-1：同一个 worktree 换平台编译，残留 `build/` 缓存让 make 去找上一个平台的 sysroot

- **模块**：`bugfix/capabilities/build.py`
- **状态**：已修复（`platform_cache` 参数 + 平台戳）

### 现象

真机（`build-host.example.internal`，arm 仓库 worktree）按 `./build.sh s5860` 编译，跑了几十分钟后在 SDK 阶段失败：

```
make[2]: *** No rule to make target
'/opt/host/arm-buildroot-linux-gnueabi/sysroot/usr/include/stdc-predef.h',
needed by 'build/sdk/arm_epdm/blackfin/libs/phymod/phymod.o'.  Stop.
```

`/opt/host/arm-buildroot-...` 是 **s3410**（buildroot 镜像）的 sysroot；这次要编的是 s5860，用的是 debian 的 `arm-linux-gnueabi-`。同一个 worktree 上一次编的是 s3410。

### 根因

`build/` 在 pica8 里是**跨平台共用目录**：`build/sdk`、`build/linux`、`build/arm`、`build/s3410` 都平铺在里面，而 make 生成的 `.d` 依赖文件里写的是 sysroot 的**绝对路径**。换平台后旧 `.d` 仍在，make 按它去找旧 sysroot 下的头文件，找不到就停。

子 agent 当时手工删了 `build/arm` 与 `build/linux/arm`，没删 `build/sdk` —— 所以第二次仍然失败在同一处。

### 为什么不是简单的 `rm -rf build/`

- `build/installer`、`build/rootfs.tar.gz` 与平台无关，清掉等于让下一次编译白跑几十分钟；
- 反过来「从不清」也不成立：`build/` 会被 be bug 工作流反复复用（同一个 `bugfix-<run_id>` worktree 在多轮迭代里反复编译）。

### 修法

`bugfix/capabilities/build.py` 新增三个模块级函数与一个常量：

- `_PLATFORM_STAMP_NAME = ".bugfix-platform"` —— 落在 `<workdir>/build/` 下，记录「这份缓存是给哪个平台编的」。
- `_PLATFORM_CACHE_DIRS = ("sdk", "arm", "linux", "s3410", "s5860", "s5810", "s3270")` —— 只清这几个跨平台共用的子目录。
- `_platform_signature(commands, globs)` —— 取**命令串 + 产物 glob** 的 sha256 前 16 位。不解析平台名：`build.sh s5860` 里有平台名，`--driver n3132` 这种形态没有，解析必然漏；哈希对两种都成立。产物名也跟着平台走（`-S3410.bin` / `-S5860.bin`），所以 glob 也算进签名。
- `_read_stamp(runner, build_dir, timeout)` —— 读戳，不存在返回空串。
- `_prepare_platform_cache(ctx, runner, workdir, commands, globs, *, timeout, policy)` —— 在**编译命令执行之前**调用。

策略三档（`params.platform_cache`，默认 `auto`）：

| 值 | 行为 |
| --- | --- |
| `auto` | 戳存在且与本次签名不同才清；戳不存在则**不清**、只补写戳 |
| `always` | 无条件清（人确认缓存脏了） |
| `never` | 从不清（共享缓存、确认同平台复用） |

失败分类也加了：日志里同时出现 `No rule to make target` 与 `sysroot` 时，错误码判 `BUILD_STALE_CACHE` 且 `retryable=False` —— 重试同一条件还会失败，该做的是清缓存重编，而不是自动重试。

### 两个判断

**没有戳时不清。** 首次在新 worktree 编译时戳本来就不存在，这时候清缓存纯属浪费几十分钟。而如果缓存确实来自别的平台，make 会自己报错，报错里有 sysroot 字样，能被 `_looks_like_stale_cache` 认出来 —— 那时候给人一句可执行的下一步，比事先无差别清缓存划算。**第一版实现写错了**（`policy != "always"` 落进清理分支），是 `test_first_build_without_a_stamp_does_not_clear` 抓到的。

**清缓存失败不中断编译。** 只 `log_warn` 然后继续。静默继续是不行的（人会以为已经清了），但为此中断编译也不对（多半还能编成功）。

### 覆盖

`tests/unit/test_build_platform_cache.py`（15 例）：签名随平台变/不随重跑变/跟着 glob 变、换平台清缓存且 installer 之类不在清理清单、同平台不清、无戳只写戳、`always` 无条件清、`never` 不清、清理失败不中断、残留缓存特征识别、普通编译错误不误判、失败文案与 `retryable=False`、YAML 接线默认 `auto`、schema 三档齐全。

变异验证 4 次（全部精准触发）：

| 变异 | 结果 |
| --- | --- |
| 同平台也清（去掉 `old == signature` 短路） | 1 红 |
| 无戳也清（去掉 `not old` 短路） | 1 红 |
| 不认残留缓存特征 | 2 红 |
| 签名恒定（不含命令与 glob） | 3 红 |

真机验证（编译机临时目录，验证完已删）：首次无戳只写戳、同平台不动、换平台清掉 `sdk`/`arm` 且**保留 `installer`**、`policy=never` 不动。

### 仍未覆盖

1. **清理清单是写死的平台名**。新增平台（比如以后的 arm64）要记得加进 `_PLATFORM_CACHE_DIRS`，否则那一个目录不会被清。没有改成「除了白名单以外全清」，是因为 `build/` 里与平台无关的东西（`installer`、`rootfs.tar.gz`、`exlib`、`frr`）不少，全清代价太大。
2. **戳与缓存的一致性没有校验**。如果人在 worktree 里手工换了缓存内容却没动戳，这边的判断仍是「同平台」。
3. **只验证了 s3410→s5860 这一个真实场景**。s5810/s3270 走同一机制但没有实测过。

## ISSUE-WORKTREE-SYMLINK-1：worktree 源码树里残留上一平台的悬空 autotools 软链，换镜像编译必炸在 xorplus

**现象**：同一个 worktree 先用 buildroot 镜像（`picos-buildroot-arm:v0`，s3410）编过一次，
再换 debian 镜像（`picos-build:debian-bookworm-arm`，s5860）重编，`build.sh` 在
`>>> Start building xorplus` 阶段失败：

```
aclocal: error: aclocal: file 'm4macros/lt~obsolete.m4' does not exist
autoreconf: aclocal failed with exit status: 1
ERROR: Failed in building XORPLUS
```

**根因**：`rootfs/package/kea/m4macros/` 下 5 个软链（`libtool.m4`、`lt~obsolete.m4`、
`ltoptions.m4`、`ltsugar.m4`、`ltversion.m4`）全部指向

```
/opt/host/share/aclocal/libtool.m4 …
```

`/opt/host` 是 **buildroot 镜像**里的 host 工具链目录。debian 镜像里没有它
（`ls /opt/host` → `No such file or directory`，`aclocal --print-ac-dir` → `/usr/share/aclocal`），
于是这 5 个软链成了悬空链接。`kea/configure.ac:26` 是 `AC_CONFIG_MACRO_DIR([m4macros])`，
`aclocal` 只在该目录找宏，找不到 `lt~obsolete.m4` 直接报错。

谁留下的：上一轮 s3410 编译在 buildroot 容器里跑 `autoreconf`，`libtoolize` 把
`/opt/host/share/aclocal/*.m4` 链进了源码树。而这些 `*.m4` 被 `.gitignore` 的
`m4/`、`*.m4`、`aclocal.m4`、`autom4te.cache/`、`Makefile.in`、`configure` 排除 ⇒
`git worktree add` 不会带过来、`git submodule update` 也不会动，只有
`git clean -xfd` 会清掉。所以「换镜像重编」就一定踩。

**这不是 `build/` 缓存问题**：ISSUE-BUILD-STALE-CACHE-1 解决的是 `build/` 目录里
带绝对路径的 `.d` 文件，清了 `build/` 就好；本条的问题在**源码树**里，
`build/` 清空对它无效。两者必须都处理。

**已做的手工绕过**（真机验证可行）：

```
# 1. 删掉 kea 下 5 个悬空宏链
find <worktree>/rootfs/package/kea/m4macros -xtype l -delete
# 2. xorp 的 m4 目录整个不在（xorp/m4 是 untracked，worktree 里没有）
mkdir -p <worktree>/xorp/m4
docker exec -u 1064:1067 -w <worktree>/xorp <container> autoreconf -fis
```

两步之后 `./build.sh s5860` 可以从 pcre2 一路往前走。

**待修（平台侧）**：`build.py` 在执行编译前应识别「源码树里指向不存在路径的软链」，
比 `_prepare_platform_cache` 更保守——只清理**autotools 宏目录**下的悬空链
（`rootfs/package/*/m4macros`、`xorp/m4`），不要全仓扫。全仓
`find <worktree> -xtype l` 在本 worktree 上有 46512 条，绝大多数是
`pica/etc/x86/.../data-models/*.yang` 这类正常的模板链，全删会砸掉别的东西。

**为什么不能全量清理**：上面的 46512 条里，真正坏的是「指向 `/opt/host/...`」的那些。
判定条件应该是「目标是绝对路径且不在当前环境里」，而不是「链接断了」——后者会把
本该指向相对路径的模板链一起干掉。

**已落地**：`bugfix/capabilities/build.py` 新增 `_clean_dangling_macro_links()`，
在编译前扫 `rootfs/package/*/m4macros`、`rootfs/package/*/m4`、`xorp/m4` 三处，
只删「是软链 **且** 已断 **且** `readlink` 结果是绝对路径」的项，逐个回显
`@@DANGLING@@ <路径> -> <目标>`；顺带 `mkdir -p <worktree>/xorp/m4`（幂等）。
失败只记警告不中断。编译失败时若尾部同时含 `aclocal failed` 与 `does not exist`，
分类为 `BUILD_DANGLING_MACROS`（不可重试）并给出排查提示。
用例 `tests/unit/test_build_symlink.py`（13 例）+ 3 次变异验证。

**仍未覆盖**：
- 只实测了 `kea` 与 `xorp` 两处；其它包（`frr`、`gnmi`、`pcre2`）若也有同样的
  `libtoolize` 产物，理论上同样会踩，未逐一验证。
- 判据里「目标是绝对路径」这一条能挡住正常的相对模板链，但**不能**识别
  「绝对路径存在、只是指向了另一个镜像的同名文件」这种更隐蔽的错配。

## ISSUE-WORKTREE-AUX-1：worktree 里缺 untracked 的 autotools 辅助脚本，`configure` 直接退出

**现象**：bug20861 的 s5860 编译（run_bdc53b5655f145ce），悬空软链那条修好之后
（ISSUE-WORKTREE-SYMLINK-1），`>>> Start building xorplus` 阶段换成另一种失败：

```
configure.ac:24: installing '../../compile'
configure.ac:6: installing '../../missing'
configure: WARNING: using cross tools not prefixed with host triplet
configure: error: cannot find install-sh, install.sh, or shtool in "." "./.." "./../.."
configure: error: ./configure failed for xorp

ERROR: Failed in building XORPLUS
```

**根因**：`git worktree add` 只还原 **Git 跟踪**的文件。而 pica8 的 `install-sh`、
`missing`、`compile`、`depcomp`、`config.guess`、`config.sub`、`ltmain.sh`、`ar-lib`
都是 autoreconf / libtoolize 的产物，被 `.gitignore` 的 `*.m4`、`aclocal.m4`、
`configure`、`Makefile.in` 一系规则排除：

```
$ git ls-files -- install-sh missing compile configure aclocal.m4   # 0 条
$ git status --porcelain --ignored | head -4
!! aclocal.m4
!! compile
!! config.guess
```

于是**同一份 commit、同一个容器**：主工作区能编、worktree 编不了，差别只在这几个
untracked 文件上。实测差异（2026-11-30）：

| 位置 | 主仓库 | worktree |
| --- | --- | --- |
| `./install-sh` `./missing` `./compile` `./config.guess` `./config.sub` `./ltmain.sh` | 有（软链） | **全缺** |
| `rootfs/package/libnss-tacplus/config/*` | 7 个 | **全缺** |
| `rootfs/package/pam_tacplus-1.3.8/config/*` | 7 个 | **全缺** |
| `xorp/config/*` | 23 个 | 有（`autoreconf` 会重建） |

`xorp/configure.ac:4` 是 `AC_CONFIG_AUX_DIR(config)`，`xorp/config/` 存在就不受影响；
炸的是仓库根 `configure.ac:4` 的 `AC_CONFIG_SUBDIRS([xorp pica])`——它先在自己的
`ac_aux_dir` 里找 `install-sh`，而仓库根那几个被 gitignore 排除、worktree 里没有。

**与 ISSUE-WORKTREE-SYMLINK-1 的区别**：那条是「有文件但指向别处镜像」；本条是
「文件压根不存在」。同一个机制（untracked 的 autotools 产物），两种病。

**修法**：`bugfix/capabilities/git.py` 新增 `_mirror_build_aux(runner, repo, workspace, timeout)`，
在建好 worktree、初始化子模块之后调用，把主仓库里这 8 个名字的文件**按相对路径**
补进 worktree：
- 只补 worktree 里**不存在**的路径（`[ -e "$W/$rel" ] && continue`），已存在的一律不动
  ——worktree 才是本轮要编的东西，覆盖等于冲掉改动；
- 跳过 `build/*`、`linux/*`、`.worktrees/*`（前者 4~5 GB 产物、中者是子模块、
  后者是别的 run 的工作区，都不是模板来源）；
- `cp -a` 保留软链形态（主仓库的 `install-sh` 本身指向
  `/usr/share/automake-1.16/install-sh`），「换镜像后链接悬空」交给
  `build._clean_dangling_macro_links` 处理；
- 失败只上报不中断（有些仓库/平台确实不需要这些文件）。

`outputs` 新增 `build_aux` / `build_aux_ok` / `build_aux_note`。

**用例**：`tests/unit/test_worktree_aux.py`（7 例）锁三件事——真的复制了、
只补缺的、不扫 `build/` `linux/` `.worktrees/`；另有「源是主仓库、目标是 worktree」
「8 个名字全覆盖」「失败不抛」「全就绪不噪音」。

**变异验证**（3 次全部精准触发，恢复后 851 passed）：

| 变异 | 结果 |
| --- | --- |
| 解析回显时 `if False and line.startswith(_AUX_MARK)`（不认复制结果） | 1 红 |
| 脚本里 `[ -e "$W/$rel" ] && continue` 改成 `true`（不判存在） | 1 红 |
| 接线改成 `aux_ok, aux_note, aux_paths = True, 'skipped', []`（不镜像） | 6 红 |

### 第二轮：真机复跑暴露了修法自己的两个缺陷（已修）

第一版落地后全量测试全绿，但**在真仓库上连跑两次都报「补齐 14 个」**——同样 14 个
文件被反复重拷。查下去是两个独立的错：

**缺陷 A：判「已存在」只用了 `-e`，而 `-e` 会跟随软链。**

```sh
[ -e "$W/$rel" ] && continue      # 错
```

主仓库里这些辅助脚本本身就是软链。worktree 里已经复制过去的那份仍是软链，目标
（`/opt/host/share/automake-1.15/...`）在 debian 镜像里不存在，于是 `-e` 返回**假**，
下一轮又当成「不存在」重新复制。实测 `[ -e ]` = FALSE 而 `[ -L ]` = TRUE。

修法：`if [ -e "$W/$rel" ] || [ -L "$W/$rel" ]; then continue; fi`。

> 这个缺陷的性质值得记一笔：它**不会报错**，只会在每次运行里多做 14 次无害的拷贝。
> 单测里断言的是「脚本里有 `[ -e ... ] && continue`」——**断言了实现，没断言语义**，
> 所以它对缺陷 A 完全无感。

**缺陷 B：把源自己的断链原样复制过去。**

主仓库有 3 个包（`libnss-tacplus`、`pam_tacplus-1.3.8`、`kea`）的 `config/` 下共
11 个链接指向 `/opt/host/share/automake-1.15/*`（**buildroot 镜像**的路径）。原来的
`cp -a` 把它们照原样搬进 worktree，结果是 worktree 里多出同样打不开的文件——
而 `configure` 报的是「找不到 install-sh」，看不出「文件在但链接烂了」。

修法：源是断链（`[ -L "$f" ] && [ ! -e "$f" ]`）就跳过，并用独立标记
`@@AUXDEAD@@` 回显，落在 `summary` 里：

```
补齐 N 个 autotools 辅助脚本；跳过 11 个源断链（指向镜像外的绝对路径，复制过去也打不开）：...
```

**为什么选择「跳过」而不是「修好」**：断链指向的是 buildroot 镜像的 automake-1.15，
而当前容器是 debian 的 automake-1.16；把 1.15 的脚本换成 1.16 的版本是**改上游构建
输入**，属于用户 m03224 明确禁止的「为绕开平台问题改 pica8 非业务代码」。跳过是
唯一不越界的处置，代价是这几个包在 debian 镜像下可能仍编不过——那属于 pica8 自己
的构建脚本问题，不是平台该替他决定的。

**四处实测证据（2026-11-30，arm 仓库 + `picos-build:debian-bookworm-arm`）**：

| 观察 | 结果 |
| --- | --- |
| 主仓库根 8 个 aux | 6 个 `OK -> /usr/share/automake-1.16/*`、`depcomp`/`ar-lib` 缺 |
| `pam_tacplus-1.3.8/config/` 12 个 | **全部 `BROKEN -> /opt/host/share/automake-1.15/*`** |
| `-e` vs `-L`（断链） | `-e` = FALSE、`-L` = TRUE |
| 容器内 | `automake --print-libdir` = `/usr/share/automake-1.16`；`/opt/host` 不存在 |
| 修好后连跑两次 | `first: ok=True n=0`、`second: ok=True n=0`（此前两次都是 n=14） |

**新增用例**（`tests/unit/test_worktree_aux.py` 从 7 → 9 例）：

- `test_only_missing_paths_are_filled` 改成断言 `[ -e "$W/$rel" ] || [ -L "$W/$rel" ]`
  （断言语义而非某一种写法）；
- `test_dangling_source_links_are_not_copied`：喂一条 `@@AUXDEAD@@`，断 `build_aux`
  里不含它、`summary` 含「跳过 1 个源断链」且带上目标路径；
- `test_mirror_script_skips_dead_sources`：断脚本里有 `[ -L "$f" ] && [ ! -e "$f" ]`
  与 `@@AUXDEAD@@`（不能只靠 Python 侧过滤回显）。

**变异验证**（3 次，全部精准，恢复后 857 passed）：

| 变异 | 结果 |
| --- | --- |
| 判存在退回 `[ -e "$W/$rel" ] && continue`（缺陷 A 原样） | 1 红（`test_only_missing_paths_are_filled`） |
| 删掉断链跳过那 4 行（缺陷 B 原样） | 1 红（`test_mirror_script_skips_dead_sources`） |
| 解析回显只认 `_AUX_MARK`（不上报断链） | 1 红（`test_dangling_source_links_are_not_copied`） |

**仍未覆盖**：
- 只实测了 `install-sh`/`missing`/`compile`/`config.guess`/`config.sub`/`ltmain.sh`/
  `depcomp`/`ar-lib` 这 8 个名字；其它 autotools 产物（`ylwrap`、`texinfo.tex`、
  `test-driver`…）若某个包需要，仍会缺，未逐一验证。
- 按**文件名**而非按「是不是 untracked 生成物」判定，理论上可能把用户手写的同名
  脚本也复制过去；实际这几名字在 autotools 项目里有约定俗成的语义，风险低但未消除。
- 只覆盖「主仓库有、worktree 没有」这一个方向；反过来（worktree 里有主仓库没有的
  生成物）不在修法范围内。

## ISSUE-EXEC-WRAP-NEWLINE-1：以换行结尾的多行脚本被包装器改坏（已修）

- **现象**：能力里用三引号拼出来的 shell 脚本（末尾天然带一个换行）整条以 rc=2 失败，
  stderr 只有：
  ```
  bash: -c: line 18: syntax error near unexpected token `;'
  bash: -c: line 18: `; __bugfix_rc=$?; printf '%s\n' '@@BUGFIX-OUTPUT-END@@'; exit $__bugfix_rc'
  ```
  报错文本只提 bash，看不出是被平台的输出标记层改坏的，第一反应都会去查脚本本身。
- **根因**：`bugfix/capabilities/_exec.py` 的 `_wrap_with_marks(command)` 是
  `f"printf '%s\n' {_BEGIN_MARK!r}; {command}; __bugfix_rc=$?; ..."`。
  `command` 以 `\n` 结尾时拼出来就是 `... echo @@DONE@@\n; __bugfix_rc=$?`，
  `;` 落在行首是 bash 语法错误。多行脚本恰恰是最常见的形态。
- **修法**：拼之前 `body = command.rstrip()`，docstring 记全文。
- **为什么以前没暴露**：绝大多数调用传的是单行命令；真机上 `_mirror_build_aux`
  用 `while IFS= read -r -d ''` 拼的多行脚本第一次踩到。
- **用例**：`tests/unit/test_exec_wrap.py` 新增 4 例
  （多行脚本能跑通 / 包装结果里不出现行首 `;` / 退出码仍透传 / stderr 仍分离）。
- **变异验证**：把 `body = command.rstrip()` 改回 `body = command` → **3 红**
  （`test_multiline_script_ending_with_newline_runs`、
  `test_trailing_newline_never_produces_a_stray_semicolon`、
  `test_multiline_script_stderr_is_still_separate`），恢复后 28 passed。
- **仍未覆盖**：只有本地通道真跑过；ssh 通道上的同一现象未复现（包装串相同，
  理论上一致）。`command` 中间行尾随空白不做处理——`x  \n;` 才是错的，
  而 `x ;` 在 bash 里合法，不做过度规整。

## ISSUE-LAB-EVIDENCE-OVERWRITE-1：复现证据被下一次运行覆盖（已修）

**现象**：`tools/lab/mlag_20861_verify.py verify` 的证据文件名是固定格式
`verify-<role>-<name>.txt`。跑「触发前 → 触发后 → 回退后」三轮，目录里只剩最后一轮，
而这三者**恰恰是要对比的东西**：

| 轮次 | `show mlag link summary` |
| --- | --- |
| 配置一致 | `1  ae1  FULL  UP  UP  Yes` |
| 触发后（未修复固件） | `1  ae1  ASDOWN  DOWN  DOWN  No` |
| 回退后 | `1  ae1  FULL  UP  UP  Yes` |

第一次发现时我只能证明「回退后是 FULL」，中间的 ASDOWN 已经被覆盖掉了——
**bug 本身复现过，但复现记录自己没了**。这类「跑一次就对一次的产物」在排查里
等于没有。

**修法**：文件名加轮次标记 `verify-<tag>-<role>-<name>.txt`；`tag` 默认 UTC
时间戳，可用 `BUGFIX_LAB_RUN_TAG=before-unfixed` 之类的人读标记覆盖。判定输出
末尾会打印本轮证据路径，免得人去 `ls` 猜。

**验证**（真机，dut3/dut4）：

```
BUGFIX_LAB_RUN_TAG=baseline-consistent  → 1  ae1  FULL   UP    UP    Yes
BUGFIX_LAB_RUN_TAG=before-unfixed       → 1  ae1  ASDOWN DOWN  DOWN  No
BUGFIX_LAB_RUN_TAG=restored             → 1  ae1  FULL   UP    UP    Yes
```

三份证据同时留在 `artifacts/lab-20861/`，可直接对比。

**仍未覆盖**：只改了 `verify`；`baseline` 阶段仍是固定名（它本来就只采一次，
重跑覆盖不算损失，但同一目录混着两种命名规则）。清理旧的无标记文件靠人工。

## ISSUE-REPORT-SUMMARY-1：修复总结报告缺位，交付时没人知道改动在哪个 worktree

**现象**（用户 m14591 第 1、3 条）。跑完一轮 16 节点，`report.generate` 出的
`bug_fix_report.md` 是**过程报告**：复现结果、门禁判定、未验证项清单，面向
"这次运行发生了什么"。而团队归档与代码审查要的是另一份东西——
`picos-bug-summary` skill 定义的四段式（问题描述 / 根本原因 / 影响范围 /
修复代码引入影响范围）。这一份此前**没有任何节点产出**，只能人工再写一遍。

同一处还缺第二件事：`handoff` 是 `type: noop`，`engine.py:487` 只写
`{"ok": True}`。跑完 16 个节点，最后一屏没告诉人"改动在哪个 worktree、哪个
分支、改了哪几个文件"。用户要拿着这几个值去 `git commit`，只能自己翻
`prepare_repo` 的节点输出。

**根因**

1. 职责划分漏了一层。`report.generate` 的设计依据是 `docs/TEAM_SPEC.md` §3
   规则 1（报告内容只能来自上游节点真实输出）+ V1.1 §8.6（模板渲染），它解决
   的是"把本次运行摊开讲清楚"，没有人负责"把这次修复讲成一份能进评审文档的
   交付物"。两者读者不同：前者是排查这次运行为什么卡住的人，后者是审查这段
   代码能不能合的人。
2. `handoff` 当初写成 noop 的理由是"让 `_finalize` 时 `current_node` 落在明确
   的交付点上"（YAML 注释原话）——那是个**指针占位**需求，不是交付信息需求。
   需求方变了（现在要报 worktree），noop 就不够了。

**修法**

- 新增 `bugfix/capabilities/summary.py`（`report.summary`）。`render_summary`
  按 skill 的五节模板渲染，读 `inputs/analysis/plan/applied/diff/verify/
  regression/repo` 七个区块。缺字段一律走 `_missing(label, what)` 输出
  `**缺失**：{label}；需要补充：{what}`——skill 的「核心原则」明确禁止
  「待填写」这类敷衍。
- 新增 `bugfix/capabilities/handoff.py`（`handoff.report`）。输出
  `workspace/branch/base_commit/files/patch_sha256/ready_to_commit`，并写
  `handoff.md` 证据。**`ok=bool(workspace)`**：拿不到 worktree 路径就失败，
  不能"交付成功但没说在哪儿提交"。
- `definitions/bug_fix.yaml`：`order` 加 `summary`（在 `report` 之后
  `handoff` 之前），`handoff` 从 `type: noop` 改为 `capability: handoff.report`
  + `bindings: {nodes: "{{ nodes }}"}`。节点数 15 → **16**。

**`{{ nodes }}` 能不能插值**：实测可以。`interpolate(dict(node.params), scope)`
把整个 nodes 映射展开成 dict，不需要引擎为这个场景加特殊通道。

**用例** `tests/unit/test_report_summary.py`（11 例）分三组：

| 组 | 断言 |
|---|---|
| 渲染内容 | 五节标题齐全、根因与改前改后来自上游、缺根因写清"重跑 analyze"、缺 `files_changed` 写清"重跑 apply_fix"、worktree 路径进报告、**无 worktree 时写明缺失** |
| 能力行为 | 写 artifact 并报字节数与 sha256、`suggested_path` 形如 `bug-reports/bug-<id>-fix-summary.md`、handoff 的 `ready_to_commit is True`、handoff 无 workspace 时 `not r.ok` 且 summary 点名 `prepare_repo` |
| 生产接线 | `summary` 紧跟 `report`、`handoff` 紧跟 `summary`、`node.when is None`（每轮必出，不能加条件）、`handoff.type == "capability"` |

**变异验证 3 次**

| 变异 | 结果 |
|---|---|
| 根因缺失时留空（不写「需要补充」） | 1 红 |
| 渲染里 worktree 的缺失占位符删掉 | **第一次 0 红** → 补 `test_without_worktree_the_report_says_it_is_missing` 后 1 红 |
| `handoff` 的 `ok=bool(workspace)` 改 `ok=True` | 1 红 |

第二次变异第一次跑没红，是本轮最值得记的一处：用例里只构造了"有 worktree"
的 bindings，缺失分支根本走不到。**只测正常路径的用例，删掉错误处理它照样绿。**

**覆盖不到的地方**

- `render_summary` 只认 `plan["changes"][0]` 的 before/after。多文件改动时
  其余文件的改前改后不进报告正文（进的是第四节的文件清单）。要全量需要在
  skill 模板里加循环，属模板设计决定，未擅自改。
- `handoff.report` 的 `files` 依赖 `apply_fix` 产出的 `files_changed`；
  agent 少写就是空清单，此时回落成"未逐个列出，共 N 个文件，见
  collect_diff"，仍是**不完整但不撒谎**的交代。
- 报告落 `artifacts/<run>/<nr>/bug-<id>-fix-summary.md`（`save_text` 的既定
  布局），不是直接写工作区 `bug-reports/`。要落到仓库里需人工复制或多加一个
  输出路径参数——没有擅自决定写到工作区，因为那会让每次跑测试都在源码树里
  留文件。

## ISSUE-PACKAGING-1（没有 `pyproject.toml`，`python -m bugfix` 报 `No module named bugfix`）

### 现象

用户按 README 起服务，直接报：

```
PS C:\Users\you> python -m bugfix
C:\Users\you\AppData\Local\Programs\Python\Python315\python.exe:
No module named bugfix
```

两个原因叠加，报错文本一模一样，靠这一行分不出来：

1. 仓库里**没有 `pyproject.toml` / `setup.py`**，`bugfix` 从来不是可安装的包。README
   当时写的是「仓库目前没有 pyproject.toml，依赖就是上面那一行」，装依赖只装第三方库，
   不装自己 —— 所以只有 `cd` 到仓库根执行才碰巧能用（当前目录在 `sys.path` 里）。
2. 报错里那条路径是**系统 Python 3.15**，不是 `.venv` 里那个。用户敲 `python` 敲错了，
   但文档从没提醒过这件事，也没给出「装成包就能任意目录跑」这条路。

### 根因

开发期一直用 `cd <repo> && .venv/Scripts/python.exe -m pytest`，当前目录替 `sys.path`
兜了底，问题被掩盖了整个开发周期。**这是「只有开发者的用法被验证过」的典型形态**：
所有测试都用 `python -m pytest` 从仓库根跑，没有一条用例从别的目录启动进程。

顺带暴露第二处：`--db` / `--definitions` / `--artifacts` 的默认值是相对路径（`./bugfix.db`
等）。装上包之后从 `C:\Users\xxx` 执行，于是会在**用户家目录**里新建一个空库和空
`artifacts/`：服务起来了、控制台打得开、什么都看不见，也没有任何报错。实测已在家目录
留下过 `bugfix.db`(4K) / `-shm`(32K) / `-wal`(230K) 与空 `artifacts/`（已删除）。

### 修法

1. 新增 `pyproject.toml`：`[project.scripts] bugfix = "bugfix.__main__:main"`，
   `package-data` 带上 `api/static/*.html` 与 `db/schema.sql`（这两个不是 `.py`，
   漏了会在装好的包上 `FileNotFoundError`）。
2. `bugfix/__main__.py` 加两个默认路径助手：
   - `_default_path(raw)`：相对路径在 cwd 里不存在时退回**仓库根**那份（`definitions`）。
   - `_default_data_path(raw)`：**总是**落到仓库根（`db` / `artifacts`）。
     单独一个函数是因为「cwd 里有就赢」这条判据对它们无效 —— 库文件一开始不存在，
     判据恒假，等于总是落到 cwd。
   两者都只作用于**默认值**：显式传了参数就按调用方的算，不猜。
3. README 的「装依赖」改成 `uv pip install --python .venv/Scripts/python.exe -e ".[dev]"`，
   并把那个报错的两种原因与两种跑法写在报错旁边。

### 覆盖

`tests/unit/test_main_paths.py` 6 例：从空目录解析 `definitions`/`db`/`artifacts` 都落到
仓库根、显式路径不被改写、cwd 里真有 `definitions/` 时优先用它、`.env` 里的相对路径
同样归到仓库根。

### 仍未覆盖

- `pip install .`（非 editable）后 `package-data` 是否真的带全，只做了接口推演，没在
  干净环境里实装验证过。
- Windows 之外的启动路径（`--host 0.0.0.0` + 反向代理）没测。

## ISSUE-CONSOLE-AUTOSTART-1（已修）：建运行之后没人告诉用户「进度去哪看」

**现象**：`bugfix_create_run` 建完运行、引擎开始推进，但**没有任何进程在监听端口**。
用户想看一眼进度，只能自己另开一个终端敲 `python -m bugfix`——不知道要敲、敲错目录
（`No module named bugfix`，见 ISSUE-PACKAGING-1）、或者敲了但端口被别人占着，
都是常见结局。MCP 桥本体是 **stdio 子进程**，按协议就不监听端口，所以这不是
「忘了起服务」的偶发疏漏，而是设计上缺了这一环。

**修法**（`bugfix/webconsole.py`，新增模块）：

1. `ensure_web_console(runtime, *, host, port, wait_seconds=0.0) -> ConsoleStatus`：
   - **先 TCP 探活，不靠 pid 文件**。pid 文件会和现实脱节（进程被 `kill -9`、
     端口被别的程序占了都会让它说谎），而「连不上」就是真没起来。
   - 探到端口有人听时，再读 `/api/health` 判断**是不是自己的服务**：
     是自己的就复用并告诉 URL，是别人的就报「端口被别的程序占用」——
     否则用户会对着一个不是本平台的页面点半天。
   - 没有服务就用 `sys.executable -m bugfix --host/--port/--db/--definitions/--artifacts`
     拉起一个，`cwd` 取库文件所在目录（仓库根，`python -m bugfix` 要在那里才 import 得到包）。
   - **不抛异常**：控制台起不来不该让建运行失败，只把原因放进 `ConsoleStatus.reason`。
2. 子进程必须**脱离父进程**（Windows `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`，
   POSIX `start_new_session=True`），否则 MCP 子进程的 stdin 一关，控制台跟着死。
3. 子进程环境里强制 `BUGFIX_AUTOSTART_WEB=0`——将来若把自动拉起挪进 `main()`，
   没有这一条就是无限套娃。
4. 接线点只有一处：`bugfix_create_run` 在 `start_run` 之后调一次，返回体加
   `"console": {url, started, already_running, pid, log_path, reason}`，
   agent 才有东西可以告诉用户。
5. `__main__.py` 加对称守卫：端口上是自己的服务 → 打印 `已有服务：<url>` 并 `return 0`；
   是别人的程序 → stderr 提示换 `--port` 并 `return 2`。

**测试**：`tests/unit/test_webconsole.py`（14 例，假 socket / 假 Popen，不真起 uvicorn）、
`tests/unit/test_console_autostart.py`（6 例，含「建运行拉起一次」「起不来不影响建运行」）、
`tests/unit/test_main_paths.py` 新增 3 例（重复启动 / 端口被占 / 干净端口正常起）。

**变异验证 5 次**：去掉 `ensure_web_console(runtime)` 调用 → 2 红；
`/api/runs` 退回 store 原始行 → 3 红；`get_run` 不返回 `definition_nodes` → 1 红；
`loader` 不解析 `title` → 7 红；`main()` 去掉重复端口守卫 → **首次全绿**
（说明守卫没有用例覆盖，补 3 例后重跑 → 2 红）。

**真机验证**：`bugfix_create_run` → `console.started=True`、`pid` 真实、
`_smoke/bugfix-web.log` 里 `Application startup complete` + `Uvicorn running on http://127.0.0.1:8145`，
`GET /api/health` 返回 `{"status":"ok",...}`、`GET /` 返回控制台页面。
**默认等待 8 秒**（实测子进程要 1.5~3 秒才起监听，2 秒会误报失败）。

**已知未覆盖**：Windows 与 POSIX 的 detachment 分支只跑过 Windows。
另注：在**临时命令行作业**里起的话，作业结束时整个进程树会被回收——那是宿主
（job object）的行为，不是本模块的缺陷；真实用法里 MCP server 长期存活，控制台也就一直活着。

## ISSUE-NODE-TITLES-1（已修）：节点名只有英文键，界面上看不出「走到哪一步」

**现象**：Web 控制台把 16 个节点画成 `intake / resolve_device / prepare_repo / …`
这些键名。键名是给代码和事件日志用的（`nodes.intake.output` 这类表达式就靠它），
但对「快速看一眼现在跑到哪」这个唯一用途来说，`build_params` 和 `prepare_repo`
在没有上下文时几乎分不出先后关系。

**修法**——中文名走**读路径**，不落库、不进事件：

1. `NodeDef` 新增 `title: str = ""`（可选字段；不写就是空串，展示层回落键名）。
   写成非字符串（`title: 123`）在装载阶段就报 `DefinitionError`，不静默转字符串。
2. `definitions/bug_fix.yaml` 的 16 个节点各写一行 `title:`。
3. `Runtime.get_run` 附带 `node_titles`（只含有名字的节点）与 `definition_nodes`
   （**定义里的完整顺序，含还没跑到的**）——界面靠后者给未执行节点占位，
   只按执行记录画的话看不出「还剩几步」。
4. `MCP._node_view` 加 `title`；`_run_brief` 加 `current_node_title`（拿着
   `current_node` 还要再查一次才知道是哪一步，纯属让每个调用方各查一遍）。
5. `GET /api/runs` 改为返回**加工过的行**：`bug_input_json` 这个原始字符串列
   pop 掉并解析成 `bug_input`，另补 `node_titles`。改之前列表上永远是
   「(无 bug 输入)」和英文节点键——**前端不报错**，只是那两个位置一直空着。
6. 前端：`nodeStrip` 改按 `definition_nodes` 铺流程条（圆形序号/✓/!、中文名、
   状态中文名、耗时、「第 N 轮」「重试 N」、箭号、`N / 总步数 步完成` 小结），
   列表行 / 详情头 / 人工横幅统一用中文名。

**为什么放读路径而不是落库**：中文名是展示用的，改了定义就该立刻生效，
不该要求重跑历史 run 才看到新名字。

**测试**：`tests/unit/test_node_titles.py`（9 例：生产 YAML 16 个 title 全对且都是中文、
strip、非 str 报错、缺省空串、`get_run` 暴露两张表、`list_definitions` 带 titles、
MCP 视图回落到空串、改定义不用重跑就生效）、
`tests/unit/test_console_autostart.py`（3 例锁 `/api/runs` 的形状，含**坏 JSON 不 500**）。

**变异验证**：`loader` 不解析 `title` → 7 红；`get_run` 不返回 `definition_nodes` → 1 红；
`/api/runs` 退回原始行 → 3 红。

## ISSUE-CRED-IN-REPO-1（已修）：真实构建机地址、设备地址与密码被推到了 GitHub

### 现象

用户在一次推送后直接指出：

> 1 产出的 bug-reports，产出的修复总结报告不需要上传到 github
> 2 BUGFIX_BUILD_HOST=<构建机地址> ... BUGFIX_DEVICE_PASSWORD=<设备密码>
> 前面三个参数是别人使用时需要填自己的相关参数。你怎么给我全部传输到 github 了。
> 到时候别人用我的资源怎么办

`git grep` 统计（跟踪文件里）：设备密码字面量 22 处、人员账号 9 处、
真实管理地址段多处、编译机目录 8 处。首个明文提交是 `1999bdf`，
另有 `845d58c`、`79cf23d` 两个提交把它扩散到 README。

### 根因：不是漏配 gitignore，是一条写错在文档里的策略

`.env` 与 `definitions/targets.local.yaml` 一直在 `.gitignore` 里，也确实没被
跟踪过。真正的泄漏源是**被刻意写进跟踪文件的真实值**，依据是两处白纸黑字的旧决定：

1. `tools/check_no_internal_ids.py` 的 docstring 原文：「本仓库只在内网使用，
   **机器地址与拓扑按实际写进仓库是刻意的**（同一个组用同一套设备，隐藏地址
   只会让人配置时多错一次）。内网 IPv4 因此不在拦截范围。」
2. `examples/lab_topology.lab.yaml` 的头注释：「这个是本组实际在用的拓扑，
   地址是真的」。附带 `skills/` 里 9 处真实设备地址 + 密码的示例代码。

这两条策略在「仓库只在内网、只有本组人看」时还算成立；一旦仓库要给组外
clone 就立刻变成事故。而且守卫按设计**不拦内网 IPv4**，所以它一路绿灯通过了
每一个提交——守卫没报错不是它失效，是它被要求不拦。

### 修法

- **通用规则加 RFC1918**：`_GENERIC_PATTERNS` 增加「内网 IPv4（RFC1918）」，
  覆盖 `10/8`、`192.168/16`、`172.16/12`；`192.0.2.0/24`、`198.51.100.0/24`、
  `203.0.113.0/24`（RFC5737 文档地址）与 `*.example.internal` 不拦。
- **拆两档密码规则**：源码里 `password = value.partition(":")[2]` 是代码，
  配置里 `password: "<真密码>"` 是凭据。带引号的字面量对所有文件生效；
  不带引号的只对非源码后缀生效（`SOURCE_SUFFIXES = {".py",".js",".ts",".sh",".ps1",".bat"}`）。
  `"<设备密码>"` / `"${X}"` / `"***"` / `"change-me"` / `""` 是占位符，不拦。
- **全部跟踪文件脱敏**：`definitions/bug_fix.yaml`（`code_linux`/`device_picos`
  改占位符）、`README.md`（`.env` 示例、`repo` 路径、`source_url`、`device_host`、
  拓扑路径）、`docs/ISSUES.md`（设备表密码、历史命令）、`bugfix/engine/engine.py`
  与 `tests/unit/test_target_injection.py`（注释里的实测密码）、
  `skills/picos-env-configurer/SKILL.md`（9 处地址 + 8 处密码）、
  `skills/picos-bug-analyzer/*`（Bugzilla 地址改 `$BUGZILLA_BASE_URL`，
  `fetch_bug.py` 的 `DEFAULT_BASE_URL` 也从环境变量读）、
  `skills/picos-bug-summary/SKILL.md` 与 `picos_cli_reference.md`（示例网段改 RFC5737）、
  `tools/lab/mlag_20861_verify.py`（VLAN 示例地址）。
- **真实拓扑移出仓库**：`examples/lab_topology.lab.yaml`（含 6 台设备的管理地址与
  console server）删库内副本，移到仓库外的 `D:/dsh-workspace/topo/`。
  `.gitignore` 加 `examples/*.lab.yaml` 兜底。
- **修复报告不进仓库**：`bug-reports/` 加进 `.gitignore`，`bug-reports/bug-20861-fix-summary.md`
  `git rm --cached`。
- **站点规则改回「地址也拦」**：`.githooks/internal_ids.local` 原先的注释写着
  「地址/主机名/人员账号/目录路径都不隐藏」，已改写并恢复全部规则。

### 用例 `tests/unit/test_guard_patterns.py`（25 例）

直接用 `importlib` 载入守卫模块，对着 `_GENERIC_PATTERNS` 编译后的正则断言：
6 个私网地址必拦、7 个文档地址/公网地址/版本号必放行、4 种带引号密码必拦、
5 种占位符必放行、源码赋值不误报、守卫跳过自身、非源码规则只对非源码生效。

三处变异全部精准触发（恢复后 933 passed）：

| 变异 | 结果 |
|---|---|
| RFC1918 规则换成 `(?!x)x` | 6 红（6 个私网地址用例） |
| 带引号密码规则换成 `(?!x)x` | 4 红 |
| RFC1918 去掉 `172.16/12` 段 | 2 红 |

第一次写用例时 `scp_password: "<值>"` 没被拦住——`\b` 在 `scp_password`
里匹配的是 `password` 前面那个 `_` 与 `p` 之间的位置，`_` 是非词字符，
所以 `\bpassword` 能命中；但加了 `(?:...)*` 前缀后语义变了。改成
`(?<![A-Za-z0-9])(?:[A-Za-z0-9_]*password|...)` 才对。

### 写这条 ISSUE 时又踩了一次

第一版这条记录里直接引用了那串构建机地址与设备密码的原值，
被守卫当场拦住（6 处）。和 `.githooks/internal_ids.local` 必须在仓库外是同一个
道理：**描述泄漏的文档本身也是泄漏源**。改成 `<构建机地址>` / `<设备密码>` 之后才通过。

顺带把守卫自己的用例文件 `tests/unit/test_guard_patterns.py` 加进了跳过名单——
它要断言「带引号的密码会被抓」，就必须在源码里写出样本，否则守卫永远拦自己，
最后只能把规则删掉。

### 仍未覆盖

- **Git 历史里的明文还在**。强推不删对象（旧提交仍可按完整 SHA 读取），
  要彻底清除只能删库重建。是否重建由项目所有者决定。
- 守卫只扫**已跟踪**文件；未跟踪草稿（`_probe*.py` 之类）靠 `.gitignore` 挡，
  挡不住「先写草稿再 `git add -f`」。这一次的 `checks/probe_models.py` 就是
  这么进来的（已删）。

## ISSUE-CONSOLE-JOB-1：自动拉起的 Web 控制台被父进程的 job 一起杀掉

**现象。** 建运行后 `console.reason` 是空的、`started` 也是真的，但用户过一会儿
打开 `http://127.0.0.1:8080` 却连不上；`bugfix-web.log` 里也没有任何异常，服务
就像自己消失了。用 `bugfix_create_run` 建完立刻访问是能开的，隔几分钟再访问就
不行 —— 所以长时间没人把它当 bug 报，只当「没起来」。

**根因。** `bugfix/webconsole.py` 的 `_spawn` 只给了
`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`。`DETACHED_PROCESS` 解决的是
「控制台窗口」和「Ctrl+C 广播」，**不解决 job 归属**：DSH 把自己的 MCP 子进程
放进一个带 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 job 里，job 句柄关闭（MCP
进程退出、或 DSH 换一代进程）时 Windows 会杀掉该 job 里的**所有**进程，包括
MCP 进程拉起的孙进程。表现就是「控制台自己消失」。

实测对比（同一个探针 `/tmp/probe_breakaway.py`，父进程退出后 3 秒 curl
`/api/health`）：

| 子进程 flags | 父进程退出后 |
| --- | --- |
| `DETACHED_PROCESS \| CREATE_NEW_PROCESS_GROUP` | 端口立刻沉默 |
| 上面再加 `CREATE_BREAKAWAY_FROM_JOB`（0x01000000） | 仍返回 `{"status":"ok"}` |

**修法。** `bugfix/webconsole.py` 新增模块常量

```python
#: ``subprocess`` 没有导出这个名字，值取自 ``winbase.h``。
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
```

`_spawn` 的 Windows 分支改成

```python
flags = (
    getattr(subprocess, "DETACHED_PROCESS", 0)
    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    | _CREATE_BREAKAWAY_FROM_JOB
)
```

用 `getattr(..., 0)` 取而非直接属性访问：这两个常量只在 Windows 的
`subprocess` 上存在，模块本身要能 import（其他平台走 `start_new_session=True`）。

**用例。** `tests/unit/test_webconsole.py::test_child_breaks_away_from_the_callers_job`
（`skipif(os.name != "nt")`，用假 `Popen` 捕获 `creationflags`，断
`flags & webconsole._CREATE_BREAKAWAY_FROM_JOB`）。

**变异验证。** 去掉 `| _CREATE_BREAKAWAY_FROM_JOB` → 该用例红（
`test_webconsole.py:321`）；恢复后 19 passed。

**仍未覆盖。** `BREAKAWAY` 要求调用方进程不在「禁止 breakaway」的 job 里
（`JOB_OBJECT_LIMIT_BREAKAWAY_OK` 未设时反而会失败）。当前实测 DSH 的 job 允许
breakaway；换了宿主（其他 GUI、CI）需要用同样的探针再验一次，不能假定。

---

## ISSUE-CONSOLE-RAISE-1：承诺「不抛异常」的函数，前半段全在 try 外面

**现象。** 另一个会话调 `bugfix_create_run` 拿到
`Error: [object Object]`（无错误码、无消息），但库里 run 确实建好了、前面两个
节点也跑完了。调用方据此判断「没建成」，转头改输入再建一次 —— 同一个 bug 在
库里堆两个 run。

**根因。** `bugfix_create_run`（`bugfix/mcp/tools.py`）的顺序是
`runtime.create_run` → `runtime.start_run` → `ensure_web_console(runtime)`，最后
一步**没有 try**。而 `ensure_web_console` 的 docstring 写着「这个函数不抛异常」，
实际只把 `_spawn(...)` 包在 `try/except` 里，前面这些全在保护之外：

```python
listen_port = int(port if port is not None else env_int("BUGFIX_PORT", 8080))  # 环境变量不是数字就炸
url = console_url(listen_host, listen_port)
if port_open(listen_host, listen_port):        # socket 用尽 / 权限问题
    existing = describe_existing(...)          # urllib 任何意外
db_path = Path(str(getattr(runtime, "db_path", "./bugfix.db")))
```

任何一个抛出，异常就穿过 `create_run` 传到 `_translate`，变成一个工具错误。
此时**成果已经产生**（run 已建、节点已在跑），但调用方拿到的信号是「失败」。

**为什么危险。** 这不是「日志不好看」，是**把已成功的副作用报成失败**：调用方
的合理反应是重试，而重试会再建一个 run。同一份工作被做两遍，且两个 run 都会继续
往后推进（各自抢设备锁、各自跑编译）。

**修法（两层，故意冗余）。**

1. `bugfix/webconsole.py`：原实现整体改名 `_ensure_web_console`（逻辑一字未改），
   新的 `ensure_web_console` 只做兜底：

   ```python
   def ensure_web_console(runtime, *, host=None, port=None, wait_seconds=None) -> ConsoleStatus:
       try:
           return _ensure_web_console(runtime, host=host, port=port, wait_seconds=wait_seconds)
       except Exception as exc:  # noqa: BLE001 - 这个函数的契约就是不许抛
           log.warning("拉起 Web 控制台时出错（不影响任何业务动作）: %s", exc, exc_info=True)
           return ConsoleStatus(
               url=_best_effort_url(host, port),
               started=False,
               already_running=False,
               reason=f"内部错误: {type(exc).__name__}: {exc}",
           )
   ```

   新增 `_best_effort_url(host, port) -> str`：自己也算不出来时 `return ""`。
   兜底路径**不许再抛**，否则最外层 `except` 成了新的漏洞。
   docstring 里写明「契约不能靠『我记得每个前置步骤都写了 try』来兑现」。

2. `bugfix/mcp/tools.py`：`bugfix_create_run` 里那一步再包一层，返回一个
   `ConsoleStatus(... reason="内部错误: ...")` 而不是让它中断整个调用。注释写清
   这是**故意的冗余**：坏掉的后果是双 run，比多一层 try 贵得多。

**用例（3 例）。**

| 用例 | 造法 | 断言 |
| --- | --- | --- |
| `test_child_breaks_away_from_the_callers_job` | 假 `Popen` 捕获 flags | 含 breakaway 位 |
| `test_broken_environment_never_reaches_the_caller` | `monkeypatch` 让 `env_int` 抛 `ValueError("BUGFIX_PORT 不是整数")` | `"ValueError" in reason`、`"BUGFIX_PORT" in reason`、`url == ""` |
| `test_port_probe_failure_never_reaches_the_caller` | `port_open` 抛 `OSError("socket 用完了")` | `"OSError" in reason`、`url == "http://127.0.0.1:8099"` |

**变异验证。** 把包装的 `try/except` 用 `if True:` 短路掉 → 后两例红
（`test_webconsole.py:356` 抛 `OSError`）；恢复后 22 passed（含
`test_console_autostart.py` 的 3 例）。

**仍未覆盖。** `[object Object]` 的**确切**来源没有复现出来。已经确认产生点在
DSH 的 `toolErrorContent(e)`（`app.asar` 内）：
`` e instanceof ToolError ? e.content : `Error: ${e instanceof Error ? e.message : String(e)}` ``
—— 抛出物既不是 `ToolError` 也不是 `Error` 时才会 `String(e)` 得到
`[object Object]`。而本仓库 `bugfix/mcp/server.py` 两个分支都构造
`ToolError(<字符串>)`，当前代码走不到那条路。那次调用来自 16:10:03 起的
MCP 进程（早于 15:03 的提交），已经无法复现，按「症状已消除、路径未定论」记录。

---

## ISSUE-ACTIVE-NODE-1：界面把「上一个做完的节点」当成进度显示

**现象。** `run_6bc25c4ba14d4ff8`（bug 21746）在 Web 里一直显示
「节点: 准备代码工作区」，用户以为卡在准备阶段；实际
`/api/runs/{id}` 里 `analyze` 是 `WAITING_AGENT`，run 在等 agent 领任务。
`current_node_title` 还是 `null`，于是标题也退化成英文键名。

**根因（两件不同的事）。**

1. `current_node` 的语义是**已经执行完的节点**（引擎游标），不是「正在做的」。
   引擎在 `analyze` 派完任务后把游标留在 `prepare_repo`，等 agent 回结果才前进。
   界面却把它当「当前节点」渲染。数据没错，是**把游标当成了进度**。
2. HTTP API 从来没补过 `current_node_title`（只有 MCP 的 `_run_brief` 补，且没
   title 时给空串），所以 `run.current_node_title` 在浏览器里恒为 `undefined`，
   走了 `nodeTitle()` 回落 —— 回落本身是对的，但两个视图各算一套形状这件事本身
   就是对不齐的源头。

**修法。** 后端算一个专门给界面用的键，前端只读它：

- `bugfix/api/app.py` 新增 `_active_node_key(runtime, run) -> str`：
  ① 有 `RUNNING` / `WAITING_AGENT` 的 node_run 就用它（那是真的在发生）；
  ② 都没有但 run 是 `WAITING_FOR_AGENT` 时，按 `definition_nodes` 顺序取
  `current_node` 的下一个（列表视图拿不到 node_runs，走的就是这条）；
  ③ 其余情况返回 `""`（跑完了就不该再标「等待/进行中」）。
- `_brief_run` 与 `GET /api/runs/{id}` 都补 `out["active_node"]`。
- `bugfix/api/static/index.html` 三个展示点改读 `run.active_node`：
  列表行（`:527`）、详情头部（`:565`）、等待人工横幅（`:824`）。取不到时明确写
  「已完成 <节点>」/「上一步完成: <节点>」，不再冒充「当前节点」。

**用例（4 例）。** `test_active_node_prefers_the_one_that_is_actually_running`、
`test_active_node_walks_past_the_cursor_when_waiting_for_an_agent`、
`test_active_node_is_empty_when_nothing_is_in_flight`（含「current_node 已是最后
一个节点时不许越界」）、`test_run_views_carry_active_node`，外加一条前端契约
`test_sidebar_labels_the_waiting_node_not_the_finished_one`（断页面上
`run.active_node` 至少出现 3 次、且存在「上一步」文案）。

**变异验证。** `_active_node_key` 改成直接 `return run.get("current_node")` →
3 红（三个行为断言全中）；恢复后 37 passed。

**仍未覆盖。** ~~`_active_node_key` 的 ① 分支（有 RUNNING 节点）只有单测覆盖，
没有在真跑中的 run 上验过~~ —— **2026-12-07 复测发现这不是「覆盖不足」，是这条
分支在 HTTP 列表上从来没被执行过**，见下一条补记。`current_node_title` 已随本次
改动补到列表与详情（同一个键、同一个来源）。

**补记（2026-12-07）：修法只落在函数上，没接上数据，列表依旧显示上一步。**

上面写的「列表视图拿不到 node_runs，走的就是这条」当时被当成已知边界接受了，
但实际后果比注释描述的严重：**所有非 WAITING_FOR_AGENT 的 run，`active_node`
恒为空串**。

- 证据：`bugfix/db/store.py:385-402` 的 `list_runs` 只 `SELECT * FROM
  workflow_run`，行里没有 `node_runs` 键；`bugfix/api/app.py:508-524` 的
  `GET /api/runs` 把这样的行直接喂给 `_brief_run`，`_active_node_key` 第一句
  `rows = run.get("node_runs") or []` 因此恒为空。
- 实测（2026-12-07 18:19，`/api/runs` 与 `/api/runs/<id>` 同时抓）：列表返回的
  5 条 run 的 `active_node` **全是 `''`**，而同一时刻
  `GET /api/runs/run_602dc642ee064dcb` 的 `active_node` 是 `'prepare_repo'`
  （该 run 的 `analyze` 行确实处于 `WAITING_AGENT`）。同一个键、同一份数据，
  两条路径给出不同答案，说明差别只在「有没有把 `node_runs` 挂上去」。
- 最小复现（不用起服务，直接对比两个数据源喂进去的结果）：

  ```python
  run = rt.create_run({"bug_id": "1"}, def_id="d")          # 定义 a → b
  rt.store.set_run_status(run["id"], RunStatus.RUNNING, current_node="a")
  nr = rt.store.create_node_run(run["id"], "b")
  rt.store.start_node(nr["id"])
  # 把 b 置成 WAITING_AGENT（引擎的等待态），run 仍是 RUNNING
  ...
  _active_node_key(rt, rt.get_run(run["id"]))        # → 'b'      ← 详情路径
  _active_node_key(rt, rt.store.list_runs()[0])      # → ''       ← 列表路径
  ```

  输出：

  ```
  run status RUNNING
  detail  active_node = 'b'
  list    active_node = ''
  brief keys has node_runs? False
  ```

- 因此「agent 在干活、列表写着我上一步」的现象**从未被修掉**，只是它出现在
  RUNNING 状态而不是当初发现的 WAITING_FOR_AGENT 状态。
- 修法：`GET /api/runs` 对**非终态** run 补一次
  `runtime.store.list_node_runs(run["id"])`（终态 run 的 `active_node` 恒为空，
  白查一次库不值当），`_brief_run` 算完 `active_node` / `skip_kind` 之后再把
  `node_runs` 摘掉 —— 列表每行带整份节点行会让 50 条 run 的响应多出几百 KB，
  而列表只用 `active_node` 一个字段。
- 用例：`tests/unit/test_run_elapsed.py::test_list_marks_the_node_that_is_running`
  （RUNNING 的 `cleanup` 必须胜出，同时 `current_node` 仍是 `prepare`）、
  `test_list_does_not_ship_node_rows`（算完摘掉，但详情照旧带明细）、
  `test_terminal_run_is_not_annotated_with_an_old_running_node`（终态 run 不被
  陈旧的 RUNNING 行「复活」）。

---

## ISSUE-RUN-ELAPSED-1：界面没有 run 级耗时，节点耗时之和与真实耗时差一个数量级

**现象。** run `run_f6586baa92cc4747`（bug 21899）在 Web 上每个节点加起来不到
5 小时，而 `创建 2026-12-05 15:20` → `结束` 跨了 **8.4 小时**；反过来
`run_6bc25c4ba14d4ff8` 一直挂在那里「等 Agent」，界面上完全看不出它已经挂了
6 天。用户的原话是「为什么 agent 跑很久但网页耗时很少」。

**根因（两条，都在展示层）。**

1. `renderDetail()` 只列 `创建 / 开始 / 结束` 三个时间点，**没有算差值**；
   一个 run 跨了多久要人自己减。列表页同理，只有 `创建时间` 一个时间戳。
2. 节点 `duration_ms` 的语义是「这个节点自己的执行时间」。run 停在
   `WAITING_FOR_AGENT` / `WAITING_FOR_HUMAN` 的空档**不属于任何节点**，而这段
   恰恰是最长的。两个数都摆出来、差额自解释，比单独把某一边做大更可信。

**修法。**

- `bugfix/api/app.py` 新增 `_elapsed_ms(run, now=None)`：`started_at` 为空返
  `None`；`ended_at` 为空就记到此刻（进行中的 run 才有「已用」）；时间列解析
  失败返 `None`，不让一条脏数据打挂整个列表。列表与详情都补 `elapsed_ms`。
- `bugfix/api/static/index.html`：
  - 列表行第三行在 run 未结束时追加 `已用 <时长>`（原来只有创建时间）；
  - 详情头部 `结束` 之后追加 `耗时 / 已用`；
  - 流程条右上追加 `节点合计 <时长>`，与头部的墙钟并排，差额即「停下来等人」。

**用例（7 例）。** `tests/unit/test_run_elapsed.py` 的
`test_elapsed_is_none_before_the_run_starts`、
`test_elapsed_measures_wall_clock_between_start_and_end`（30279 秒的定点值）、
`test_elapsed_keeps_counting_while_the_run_is_open`、
`test_elapsed_survives_a_malformed_timestamp`、
`test_detail_carries_elapsed_ms`、`test_list_carries_elapsed_ms`、
`test_page_shows_wall_clock_and_node_sum`。

**变异验证。** 把 `GET /api/runs` 里补 `node_runs` 那两行换成 `pass` →
`test_list_marks_the_node_that_is_running` 1 红（`assert '' == 'cleanup'`），
其余 9 例仍绿（说明只靠 `current_node` 也能过的那些断言没在替这条兜底）；
恢复后 10 passed，全量 1184 passed。

**仍未覆盖。** 「已用」在浏览器里是 2 秒轮询刷新的，没有秒级跳动需求，所以前端
直接用后端算好的毫秒数，不自己 tick；这意味着后台断了以后「已用」会停在最后
一次成功轮询的值 —— 与状态徽章的降级行为一致，暂不单独处理。

---

## ISSUE-RETRY-ATTEMPT-1 人工 retry 后重入节点撞 UNIQUE，run 永久卡在 RUNNING

- **现象**：run `run_37d58bbb9c544605`（bug 21746）停在 `RUNNING` 再也不动。界面上只显示「运行中」，既等不到结果也看不到错误；`bugfix-web.log` 里每 5 秒刷同一条栈：

  ```
  sqlite3.IntegrityError: UNIQUE constraint failed: node_run.run_id, node_run.node_key, node_run.iteration, node_run.attempt
    File "bugfix\runtime.py", line 628, in tick -> self.advance_run(run["id"])
    File "bugfix\runtime.py", line 339, in advance_run -> eng.advance(run_id)
    File "bugfix\engine\engine.py", line 331, in advance -> self._execute(run, node)
    File "bugfix\engine\engine.py", line 504, in _execute -> self.store.create_node_run(
    File "bugfix\db\store.py", line 410, in create_node_run
  ```

  该 run 当时的节点状态：`intake` att0 SUCCEEDED、`resolve_device` att0 SUCCEEDED、`prepare_repo` att0 SUCCEEDED（638 s）+ `prepare_repo` att1 SKIPPED，`current_node=resolve_device`。
- **根因**：`bugfix/engine/engine.py` 里 `_execute` 用「非 SUCCEEDED 的记录条数」当下一次 attempt：

  ```python
  existing = [
      r for r in self.store.find_node_run(run_id, node.key, iteration)
      if r["status"] != NodeStatus.SUCCEEDED.value
  ]
  attempt = len(existing)
  ```

  这个写法在两种形状下必然撞键：
  1. **有 SUCCEEDED 历史**（循环体再次进入同一节点）：列表被过滤成空，`len=0` ⇒ 又建 `attempt=0`，与已有的 att0 冲突；
  2. **编号稀疏**（并发 attempt + 人工 retry）：`reset_failed_node_run` 只把「最近一个 FAILED」置成 `SKIPPED`，剩下的记录条数小于已用过的最大编号，`len` 落在已占用的号上。

  事故现场正是第 2 种：`prepare_repo` 的两个 attempt 并发跑，att1 先失败触发 `WAITING_FOR_HUMAN`，att0 后到并成功（`node.succeeded nr_7623e9a4b8cb4308 duration_ms=638000`）。人工 `retry` 把 att1 置 SKIPPED 后，`len(existing)=1`，于是又去建 `attempt=1` —— 而 att1 就在表里。
- **为什么没人发现**：`Runtime.tick()` 对推进异常只 `log.exception` 然后进入下一轮（`bugfix/runtime.py:622-631`）；`IntegrityError` 不是「这个 run 该结束」而是「这次写库失败」，于是一个**不可恢复**的错误被当成**可重试**的抖动处理，症状从「报错」变成「永远转圈」。日志在被托管的后台进程里，用户根本看不到。
- **修法**：attempt 改成「已有记录的最大 attempt + 1」，与条数无关。

  ```python
  records = self.store.find_node_run(run_id, node.key, iteration)
  attempt = max((int(r["attempt"]) for r in records), default=-1) + 1
  ```

  同一处早有用例记录过同类问题：`_run_gate` 的注释写着「attempt 必须由调用方按已有记录数算出……原实现硬编码 0，门禁被人工 retry 重入时第二圈必撞 UNIQUE（依据：ISSUE-MCP-1）」。那次把 `0` 换成 `len(existing)`，但「按条数」的思路本身没变，所以在编号不连续时会再犯一次。
- **用例**：新增 `tests/unit/test_retry_attempt.py`（4 例）
  - `test_reentry_after_succeeded_plus_skipped_does_not_collide`：事故现场（att0 成功 + att1 失败→SKIPPED），重入必须拿到 `attempt=2`；
  - `test_reentry_after_only_succeeded_history_does_not_collide`：只有 SUCCEEDED 历史时必须拿到 `attempt=1`（旧实现 `len=0` 撞 att0）；
  - `test_first_execution_still_starts_at_zero`：没有历史时仍是 `attempt=0`（防修复把首跑挤到 1）；
  - `test_attempt_follows_the_maximum_not_a_sparse_count`：att0 成功、att1/att2 失败、只把最近一条置 SKIPPED（`len=2` 而 2 号已占用），必须拿到 `attempt=3`。
- **变异验证**（每次改完跑本文件，恢复后 4 passed）
  | 变异 | 结果 |
  | --- | --- |
  | 改回 `attempt = len(existing)` | **3 红**（前两条 + 稀疏编号那条，均为 `sqlite3.IntegrityError: UNIQUE constraint failed`） |
  | `max` 只对非 SUCCEEDED 记录取值（保留「排除成功」的过滤） | **1 红**（`test_reentry_after_only_succeeded_history_does_not_collide`） |
- **仍未覆盖 / 待定**：
  - ~~`Runtime.tick()` 遇到不可恢复的写库错误是否应把 run 置 `FAILED`~~ → **已解决**：见 `ISSUE-TICK-SILENT-1`。`tick()` 现在按 run 记连续失败数，到上限（`DEFAULT_MAX_ADVANCE_FAILURES = 3`，可用 `BUGFIX_MAX_ADVANCE_FAILURES`覆盖）把 run 置 `FAILED`，错误码 `ADVANCE_FAILED`，并释放该 run 的设备锁。
  - 事故 run `run_37d58bbb9c544605` 仍停在 RUNNING（旧的失败记录已落库，修复只保证**新**的重入不再撞键）。是否用人工动作推进/取消它，待定。
  - 并发 attempt 本身没有被禁止：同一节点同时存在两个 RUNNING 记录时，两个都会真的执行能力（设备锁能挡住写冲突，但读类能力会重复跑）。是否要在 `_execute` 入口做「同键已有 RUNNING 就等待」，未定。

## ISSUE-DUAL-DRIVER-1：同一个 run 被两个进程同时推进，节点跑两遍

**严重度**：高（会重复刷机、重复编译，且外部看不出异常）

### 现象

本机同一个 `bugfix.db` 会被两个进程打开：MCP server（DSH bundle 拉起）
与 Web 控制台（`ensure_web_console` 自动拉起）。两边都有后台心跳
（默认 5 秒一次 `runtime.tick()`），于是会同时推进同一个 run。

实测（两个 `Runtime` 指向同一个 db / definitions / artifacts，同时
`start_run` 同一个 run）：

```
entered: 2 ['nr_c179589faa744471', 'nr_87a65e8de18f42e2']
node_runs: [('work', 0, 'SUCCEEDED'), ('work', 1, 'SUCCEEDED')]
```

同一个能力被执行两次、`node_run` 留下两条 SUCCEEDED。对本项目意味着：
`build` 编两遍包（各 3~5 小时），`deploy` 把同一台交换机连刷两轮
（`upgrade` 会重启设备，两轮交错时结果不可信），`switch.configure`
把同一段配置下发两次（若命令不是幂等的就是事故）。

### 根因

互斥只在**进程内**有：`Runtime._lock(run_id)` 是一把 `threading.RLock`。
单实例部署是设计前提（§1.3），但 `ensure_web_console` 恰好破坏了这个前提
——它主动再拉起一个 `python -m bugfix` 进程，指向同一个库。设备锁
（`device_lock`）拦不住这件事：它管的是「谁占这台机器」，不是「谁推这个 run」；
两个进程推的是**同一个** run 的**同一个**节点，此时该节点还没到 `_acquire_device`。

### 修法

新增与 `device_lock` 同形的「推进租约」：

1. `bugfix/db/schema.sql` 新增表
   ```sql
   CREATE TABLE IF NOT EXISTS run_lock (
       run_id      TEXT PRIMARY KEY,
       owner       TEXT NOT NULL,
       acquired_at TEXT NOT NULL,
       expires_at  TEXT NOT NULL
   );
   CREATE INDEX IF NOT EXISTS idx_run_lock_expires ON run_lock(expires_at);
   ```
2. `bugfix/db/store.py` 新增 `acquire_run_lock` / `renew_run_lock` /
   `release_run_lock` / `sweep_expired_run_locks` / `list_run_locks`；
   `recover_interrupted()` 顺手清过期租约。
3. `bugfix/runtime.py` 新增 `class RunLease`（心跳按 `ttl/3` 续租，daemon 线程，
   续租失败置 `lost` 并发 `run.lease_lost` 事件）、`_acquire_run_lease`、
   `_run_lease_ctx`（上下文管理器，**同线程重入直接放行**）与
   `_busy_outcome`（拿不到锁时如实返回「被跳过」，不抛异常）。
   `start_run` / `advance_run` / `resume_run` 全部走它。
4. `submit_agent_result` 特殊处理：**不许跳过**。等 `BUGFIX_RUN_LOCK_WAIT_SEC`
   （默认 30 秒），等不到就报错让调用方重试——`claim_token` 未被消耗，重试安全。
   理由是它交付的是成果，不是可重来的一轮推进。

### 为什么是租约而不是「谁先占谁一直有」

进程会被杀（关掉 MCP server、关掉控制台窗口）。没有过期时间的话，一条死锁
会让那个 run 再也推不动。有租期，崩溃最多浪费一个 TTL（默认 300 秒）。

### 为什么重入要豁免

`create_run` → `start_run` → `advance_run` 是同一次调用链，
`submit_agent_result` 里也会再走一段推进。每次都重抢锁的话，第二次会被自己
上一次持有的那条行挡住，表现成「自己把自己锁在门外」，run 停在 PENDING。

### 验证

`tests/unit/test_run_lease.py` 7 例：

| 用例 | 锁住什么 |
| --- | --- |
| `test_only_one_process_actually_runs_the_node` | 能力只执行一次、只留一条 `node_run` |
| `test_the_loser_says_it_was_skipped` | 没抢到的不假装跑过，reason 里带 owner |
| `test_the_lease_is_released_afterwards` | 推进完必须还锁 |
| `test_a_released_lease_can_be_taken_again` | 锁不是一次性的 |
| `test_reentrancy_within_one_call_chain_is_allowed` | 同线程重入放行，内层退出不还外层的锁 |
| `test_owner_is_unique_per_runtime` | 同机两个 Runtime 的 owner 可区分 |
| `test_submit_agent_result_is_not_silently_dropped` | 交付成果等不到就报错，不吞 |

变异验证 3 次（全部精准，恢复后 7 passed）：`start_run` 不拿租约 → 2 红；
去掉重入豁免 → 1 红；`RunLease.release` 不还锁 → 3 红。

### 仍未覆盖

- 只在同一台机器、同一个文件系统上的两个进程之间验证过。跨机器共享
  SQLite（SMB/NFS）没有验证，那类文件系统上的锁语义本身就不可靠。
- `tick()` 拿到「被跳过」的 `RunOutcome` 时不重试，等下一轮心跳——最坏情形是
  run 推进被拖慢一个心跳间隔，不影响正确性。
- 事故现场 `run_37d58bbb9c544605` 里那条重复的 `node_run` 记录没有清理
  （它已自然推进到后续节点，删历史会破坏证据链）。

## ISSUE-CRED-IN-URL-1：URL 里夹带的凭据绕过脱敏，从四处出口泄漏

**现象**

真机 run `run_37d58bbb9c544605` 的 `bug_input_json` 与 `node_run.input_json` 里都能查到明文的
构建机口令，键名却是 `source_url`：

```
sftp://buildbot:hunter2-do-not-store@example.internal/srv/builder/pkgs/bug21746-latest.bin
```

`GET /api/runs/{id}/logs` 返回的 `run.created` 事件里带着同一份明文 —— 事件是**写入时**定格的，
事后改代码也追不回来。

**根因**

`bugfix/engine/redact.py` 只按键名判敏感：

```python
SENSITIVE_KEY_PATTERN = re.compile(
    r"(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|credential)",
    re.IGNORECASE,
)
```

`source_url`、`deploy_dest`、`build_command` 这些键名完全无辜，而口令藏在**值的 URL userinfo
段**里。四个出口一个都没拦住：

| 出口 | 修前 |
| --- | --- |
| `node_run.input_json` | 落库时调 `redact_params`，但只对键名生效 ⇒ 原样 |
| `workflow_run.bug_input_json` | 库内保留原值（能力要用），`/api/runs` 与 `/api/runs/{id}` 原样返回 |
| `run_event.run.created` payload | `bugfix/runtime.py` 塞了 `bug_input` 整份副本，`/logs` 静态返回 |
| `GET /api/runs/{id}` | 除 `bug_input` 外还有 `bug_input_json` 这个字符串副本，只抹前者仍漏 |
| `context` / `node_runs[].output` / `output_json` | **回显型节点**（如 `intake.normalize`）把输入抄进自己的输出 ⇒ 凭据又多三份；只抹 `bug_input` 时列表干净、点进去就看到 |
| `GET /api/runs`（列表）的 `context_json` | 列表返回的是整串 JSON 列，修完前五个出口后**它仍原样返回明文** —— 而列表是打开界面第一眼就看到的 |

第五、第六个出口都是修完前四个之后**实测发现**的，一次比一次靠外：

- 第五个：只抹 `bug_input` 时 `GET /api/runs/{id}` 仍从
  `context.intake.output.normalized_inputs.source_url`、
  `node_runs[*].output_json`、`node_runs[*].input_json` 三处返回明文 ——
  「回显型」节点天生会把输入搬进输出。
- 第六个：把详情抹干净之后，`GET /api/runs` 列表仍从 `context_json`
  这个整串 JSON 列返回明文。列表视图从来不展示那串 JSON，所以肉眼更难发现。

这两次都是「列举出口字段」这种方法自身的失败。最后定稿改成
**整份视图（列表与详情各一份）统一过一遍 `redact_params`**：
出口字段是开放的（`context` 的键随定义变、`output` 的键随能力变），
挑着抹就得维护一份永远不全的清单。

**为什么库内不能直接清掉**

`{{ inputs.source_url }}` 要插值给 `deploy.run` 去下载，抹了就没法部署。所以策略是
「**库里留原值、出口处抹**」，而不是「入库就抹」。

**修法**

`bugfix/engine/redact.py`（LF，133 → 203 行）新增：

```python
URL_CREDENTIAL_PATTERN = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@]+):(?!\*{3}@)[^\s/@]+@"
)

def redact_text(text: str) -> str:
    if not isinstance(text, str) or "://" not in text:
        return text
    return URL_CREDENTIAL_PATTERN.sub(lambda m: f"{m.group(1)}:{REDACTED}@", text)
```

- 分组 `\1` 是 `scheme://user`，替换成 `scheme://user:***@` —— **保留用户名**，排查时
  「是谁的账号」往往就是线索。
- `(?!\*{3}@)` 负向前瞻让已抹过的串不被二次处理（否则每次读都改一遍）。
- `redact_params` 的字符串叶子改成 `return redact_text(value)`。
- `redacted_keys` 增加 `elif isinstance(value, str) and redact_text(value) != value:
  found.append("(url)")` —— 事件里要能解释「这次抹了什么」，否则库里被改过而日志说没抹，
  比不抹更难查。
- 故意**不**匹配 `git@host:repo`（SCP 风格、无 `//`）：它没有口令段，动它会破坏 SSH 地址。

调用点五处（前四处的写法在补第五个出口时被收窄过一次，下表是最终形态）：

| 位置 | 最终写法 |
| --- | --- |
| `bugfix/api/app.py::_brief_run` | `return redact_params(out)` —— 注意 `bug_input` 之外还有 `context_json`/`loop_state_json`/`error_json` |
| `bugfix/api/app.py::GET /api/runs/{run_id}` | `run.pop("bug_input_json", None)` 后 **`return redact_params(run)`** —— 整份视图过一遍，而不是逐字段列举 |
| `bugfix/mcp/tools.py::bugfix_get_run` | `"context": redact_params(run.get("context") or {})`，`bug_input` 同 |
| `bugfix/mcp/tools.py::_node_view` | `return redact_params({...})` —— `output` 里会有能力回显的 URL |
| `bugfix/runtime.py::create_run` | `run.created` 载荷用 `redact_params(bug_input)` |

**为什么最后是「整份过一遍」而不是「挑字段抹」**：出口字段是开放的
（`context` 的键随定义变、`output` 的键随能力变），挑着抹就得维护一份永远
不全的清单，而漏掉的后果是明文。反过来整份过一遍的成本只是多递归一层，
且 `redact_params` 本来就不改入参、只返回副本。

**覆盖**

`tests/unit/test_cred_leak.py`（LF，267 → 399 行，10 → 35 例）新增 6 组：

| 用例 | 锁住什么 |
| --- | --- |
| `test_plain_url_credentials_are_removed_from_any_string` | `redact_text` 本体 |
| `test_redact_text_leaves_harmless_strings_alone` | 5 组参数化：`ssh://git@h/r.git`、`https://h/p.bin`、`git@h:pub/pcre2`、已抹过的、无 URL |
| `test_redact_params_reaches_url_credentials_under_an_innocent_key` | 键名无辜也要抹 |
| `test_redacted_keys_reports_url_credentials_too` | 断 `"source_url.(url)" in keys` |
| `test_url_credentials_in_bug_input_never_reach_the_api` | 库里仍是原值 **且** 列表/详情都不含口令 |
| `test_run_created_event_does_not_carry_url_credentials` | 事件流不泄漏，库内保原值 |
| `test_context_and_node_output_are_redacted_too` | **回显型节点**把输入抄进 `context`/`output` 后，整份详情里仍找不到口令 |
| `test_mcp_get_run_does_not_leak_either` | MCP 出口独立断言 —— 只改 HTTP 那条会让用例红 |
| `test_run_list_is_redacted_as_well` | 列表出口（`context_json`）单独断言 |

变异验证 3 次，全部精准触发：

| 变异 | 结果 |
| --- | --- |
| `redact_params` 去掉字符串叶子的 `redact_text` | 2 红 |
| `GET /api/runs/{id}` 去掉 `run.pop("bug_input_json")` | 1 红 |
| `run.created` 载荷改回裸 `bug_input` | 1 红 |
| `GET /api/runs/{id}` 退回「逐字段抹」写法（只抹 `bug_input` + 各节点 `input`） | 1 红（`test_context_and_node_output_are_redacted_too`） |
| `bugfix_get_run` 的 `context` 改回裸值 | 1 红（`test_mcp_get_run_does_not_leak_either`） |
| `_node_view` 的返回值去掉 `redact_params` | 1 红（同上） |
| `_brief_run` 退回「只抹 `bug_input`」 | 1 红（`test_run_list_is_redacted_as_well`） |

全量 960 → **973 passed**。

**仍未覆盖**

1. 只认 `scheme://user:pass@host` 这种形状。口令若拼在别的字符串里（如 `build_command`
   里的 `sshpass -p xxx`），本模块看不出来 —— 那需要按命令语法解析，不在这里做。
2. `redact_text` 会改动 URL 的**可读性**（用户名保留、口令变成 `***`），若某个能力要把
   URL 原样回显给下游，拿到的是抹过的串。当前无此需求，若将来有，必须显式取库内原值。
3. 历史 run 的 `run_event` 已定格，本次修复不追溯。
4. 用例里的探针能力名曾与 `tests/unit/test_node_titles.py` 的 `t.echo` 撞车，
   `registry.register` 直接抛 `RegistryError`，而且只在**全量**跑时炸（单跑那个文件是绿的）。
   已改名 `t.echo_cred`。教训：探针能力名要带自己的前缀，`t.` 不足以隔离。


## ISSUE-ORPHAN-EXEC-1：`recover_interrupted` 只改库状态不发信号，孤儿进程与新 attempt 双跑

**现象**

`run_37d58bbb9c544605` 的 `build` 节点有两条 attempt，`started_at` **同为
`2026-12-01T09:55:04Z`**：

| attempt | 状态 | 报错 |
| --- | --- | --- |
| 0 | FAILED | `INTERRUPTED / 引擎重启时节点处于 RUNNING` |
| 1 | FAILED | `BUILD_FAILED exit=1`（`ERROR: Failed in building gNMI`） |

而真机上那个 attempt 0 起的编译**还在跑**：`ssh` 实测进程链
`2149223`（`bash -lc`）→ `2149271`（`docker exec`）→ 容器内 `655603 bash ./build.sh s5860`
+ `723086 make -C os-dev SDK`，已跑 45 分钟、`build/` 从 3544M 涨到 3840M。

**根因**

`bugfix/runtime.py` 启动时调 `store.recover_interrupted()`，后者（`bugfix/db/store.py`）做的
是「把 `RUNNING` 的 node_run 改成 `FAILED(INTERRUPTED)`」——**纯数据库操作，不碰进程**。而
`_execute` 的 attempt 号由 `max(已有 attempt) + 1` 算出（ISSUE-RETRY-ATTEMPT-1 的修法），
于是新进程算出 att1 开跑，旧进程继续在真机上编 —— 两个 `build.sh` 同时写同一个
`<worktree>/build/` 目录。

第二个 attempt 的失败正是被这个双跑打出来的：`pica8/build_gnmi.sh` 在
`build/pcre2` 目录存在但缺 `configure.ac` 时走 `git clone` 到非空目录，
`fatal: destination path '...' already exists and is not an empty directory.` → `exit 1`。

**为什么不能只靠数据库**

引擎从不知道它起的子进程是谁。`ShellRunner` 走 `subprocess.run` 同步等待，进程一被中断
（引擎重启 / 节点超时 / 人工取消）就成孤儿，而数据库里那条记录只能描述「我们以为它怎样」。

**候选修法（未定）**

- ~~**推荐**~~（本轮未采用，见下）：`recover_interrupted` 在改状态前**先记下待清理的 node_run**，由引擎启动时尽力
  清理它们的进程组（若 `_exec.py` 用 `start_new_session=True` 起的进程，可对整个 pgid 发
  `SIGTERM`）。跨机器（`docker exec` 进容器）时做不到，只能标记。
- **备选（本轮已采用，见 ISSUE-BUILD-WORKSPACE-BUSY-1）**：`build` 这类长任务节点加「先探测上一次的产物/工作目录是否被占用」的前置检查，
  冲突就报 `WORKSPACE_BUSY` 而不是硬跑。
- 备选：让 attempt 号带上 owner（`pgid` 或 pid），重复时能识别出「这是上一条命」。

**为什么不本轮直接改**

清理进程组涉及平台（Linux 进程组）与远程（容器内 pid namespace）两层，且误杀风险高
（同一 pgid 里可能有用户自己的进程）。需要先把「谁有资格杀谁」定下来。

## ISSUE-BUILD-WORKSPACE-BUSY-1：起编译前不检查这棵树上有没有别的编译在跑

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/build.py:412`（`_probe_orphan_build`）、`:451`（`_preflight_workspace`）、`:901`（`BuildRunCapability._preflight`）；`definitions/bug_fix.yaml:294` |
| 严重度 | 高（第二个 attempt 会并发写同一个 `build/`，报错却是 `git clone` 到非空目录，离真实原因隔了一整个节点） |
| 发现者 | lead（事故 run 复盘） |
| 状态 | **已由 lead 修复**（`f6dfb7f`；`preflight_busy` 的 schema 与 README 补登记见本条末尾） |

**现象**：`ISSUE-ORPHAN-EXEC-1` 里 `recover_interrupted` 把上个 attempt 判成
`INTERRUPTED`，可它的 `build.sh` 还在容器里写同一个 `build/`；新 attempt 照常开跑，
最后报的是 `git clone` 到非空目录——离真实原因隔了一整个节点。

**为什么本轮不杀进程**：进程杀不掉（跨机器、且不知道哪个 pid 属于谁），
所以改成在「起编译」这一步守：看见编译进程就拒绝。推理与取舍见
`ISSUE-ORPHAN-EXEC-1` 的「为什么不本轮直接改」。

**lead 的修法（已落地）**：用了「备选：前置占用检查」，`bugfix/capabilities/build.py`：

- 新增 `_preflight_workspace(runner, workdir, timeout)`，复用已有的 `_probe_orphan_build`
  （`ps -eo pid,ppid,etime,args | grep -F 'build.sh'`），返回三态：
  `{"workspace_busy": True, "workspace_processes": [...]}` / `{"workspace_busy": None,
  "workspace_probe_error": ...}` / `{"workspace_busy": False}`。
- `BuildRunCapability.run()` 在 `_prepare_platform_cache`（清跨平台缓存）**之前**调用它：
  忙 → 直接 `CapabilityResult.failure("WORKSPACE_BUSY", ..., retryable=False, **busy)`，
  文案把事故链写进去（「两棵编译树写同一份 `build/`，第二个只会报 git clone 到非空目录」）
  并给 `preflight_busy=off` 这个显式出口；探测不到 → 只 `log_warn` 放行。
- `WORKSPACE_BUSY` 加进 `_NON_RETRYABLE_BUILD`：自动重试只会再起一份并发编译，
  与 ISSUE-BUILD-TIMEOUT-RETRY-1 同一道理。

排在清缓存**之前**是有意的：`_prepare_platform_cache` 会 `rm -rf build/sdk build/arm`，
在别人正写的树上做这件事本身就是二次破坏。

三态而不是两态，是因为「ps 看不见」既可能是没在跑，也可能是目标机不可达/没有 `ps`
（`docker exec` 到容器里更常见）。把 None 当 False 会造成「一次探测失败 → 之后每次都
放行」，把 None 当 True 则会让一次偶发失败把编译永久卡死。所以只告警，把判断留给人。

没采用推荐项（`recover_interrupted` 记 pid 后 killpg）的原因：`node_run` 表没有 pid/pgid 列
（`bugfix/db/schema.sql`，`SCHEMA_VERSION = 1` 且没有迁移框架），而 `_exec.py` 在 POSIX 侧用的是
`creationflags=0`，没有 `start_new_session=True`——要杀进程组得先动冻结层的表结构与执行通道，
且「同一 pgid 里可能有用户自己的进程」这个决策还没定。前置检查不动这两处，却正好堵住
事故的直接路径（两个 `build.sh` 写同一棵树）。

**用例（新增 `tests/unit/test_build_workspace_busy.py`，9 例）**：
`test_preflight_reports_busy_when_a_build_is_running`、
`test_preflight_reports_idle_when_nothing_is_running`、
`test_preflight_says_unknown_instead_of_idle_when_it_cannot_look`、
`test_busy_workspace_refuses_to_start_a_second_build`（断言 `error.code`、`retryable is False`、
文案含 ISSUE 号与进程行）、
`test_busy_check_runs_before_the_cache_is_touched`（断言没发过 `@@CLEARED@@` 那条命令）、
`test_busy_workspace_is_not_auto_retried`、`test_free_workspace_still_builds`（正常路径
`outputs["workspace_busy"] is False`）、`test_unknown_probe_warns_and_keeps_going`、
`test_preflight_busy_off_skips_the_probe`（断言 `ps_calls() == 0` 且照常编译）。

**变异验证**：①把 `_preflight_workspace` 开头直接 `return {"workspace_busy": False}` →
5 红（三条探测断言 + 拒绝 + 告警），恢复后 9 passed；②把 `WORKSPACE_BUSY` 那处
`retryable=False` 改成 `True` → `test_busy_workspace_refuses_to_start_a_second_build` 红，
恢复后 9 passed。

另外 `tests/integration/test_e2e.py` 的 `FakeShell` 补了一条 `ps -eo` 路由（回空 = 没人编），
否则 e2e 的 `assert_no_unmatched` 会把这个新命令当成漏匹配。

**收尾补登记（`f6dfb7f` 只改了代码与 YAML，漏了两处对外契约）**：

- `schemas/bug_fix_input.json` 之前没有 `preflight_busy` 这个属性。因为 schema 是
  `additionalProperties: true`，调用方写它不会报错，但 `bugfix_list_runs` /
  文档 / MCP 工具描述里都看不到这个字段——**半登记状态比不登记更坏**：
  人会以为「写错了也没关系」。现已补在 `platform_cache` 之后，`enum` 为
  `["auto", "off", null]`。
- `README.md` 的 `bug_input` 字段表补了同名一行；同一次提交还修了 README 里两处
  与实现已经不符的说法（`pytest` 用例数 868 → 1174；「`build` 要人工后台编再
  `skip_node`」——它从 `ISSUE-BUILD-LONG-TASK-1` 的第一段起就已经是
  `background: true` 的异步节点，`timeout_sec` 也已从 3600 放到 21600）。

**仍未覆盖**

1. 跨机器孤儿（`docker exec` 进容器）无法从控制机清理，只能在容器内另建清理机制。
2. 同机孤儿若被 `SIGKILL` 后仍持有 `<worktree>/build/` 的锁文件（`make` 的 `.d` 依赖），
   下一轮仍可能踩 `git clone` 到非空目录。

## ISSUE-PROVIDE-INFO-EMPTY-1（`provide_info` 是一个空动作）

**现象**：设计 §7.3 的人工动作有五枚举，`provide_info` 的语义是「补充信息后继续」。
实测它什么也不做：`ACTION_MAP` 把它映射成 `resume`，而 `resume` 对**已失败**的 run
只走 `_advance_pc` / `Engine.resume`——节点仍是 `FAILED`，指针没动，`bug_input` 更不会变。
调用方补进去的 `payload` 只落进 `human_action` 表当审计，流程停在原地。

**为什么这不是「设计如此」**：设计写的是「补充信息**后继续**」，而当前实现是
「补充信息后**继续等**」。用户真正想做的两件事都做不到：把参数改对、让失败节点重跑。

**真实代价**：`run_bdc53b5655f145ce`（bug 20861）的 `build_command` 用了错误的平台
（`s3410`，而目标机是 `S5860-48XMG-U`）、`source_url` 指向不存在的文件名
（`PicOS-bug20861-S3410.bin`）。这三个字段错了以后没有任何合法修改通道：
- `provide_info` 是空的（本 ISSUE）；
- 重建 run 会建**新的 worktree**（`git.py` 的 `workspace = <repo>/.worktrees/bugfix-<run_id>`），
  已经编了三小时的 `build/` 缓存（7.4G）与修复分支全部作废；
- 直接改库会绕过审计链，事后无法回答「谁把参数改成了什么」。

**修法**（`bugfix/runtime.py`）：
1. 新增 `Runtime.amend_inputs(run_id, patch, *, reason, actor)`：浅合并 `patch` 进
   `bug_input`，先 `_require` 再校验状态（只允许 `WAITING_FOR_HUMAN`/`FAILED`/`PAUSED`），
   记录「改了哪些键」（不含值），发 `human.inputs_amended` 事件，返回 `{run_id, changed, bug_input_keys}`。
2. `submit_human_action` 新增 `amend` 动作：先改输入、**再**重置失败节点并重跑
   （顺序不能反——先重跑就是拿旧参数再演一遍同一个失败）。
3. `provide_info` 在 API 与 MCP 两层都改映射为 `amend`。**没给 `payload.inputs` 时
   退化为 `resume`**：设计里「贴一段日志供后续参考」是正常用法，强制要求 inputs
   会把正常用法变成报错。

**为什么是浅合并而不是整体替换**：调用方通常只想改一个字段，要求他抄完整对象
（几十个字段）时抄错的后果比不改更糟。这与 `targets` 覆盖
（ISSUE-TARGETS-OVERLAY-1）的取舍一致。

**覆盖**：`tests/unit/test_human_amend.py` 9 例（补丁落库、未触及的键不动、
`changed` 准确、同值不算修改、空 dict 直接调用报错、改完真重跑、审计留痕、
无补丁退化为 resume、RUNNING 时拒绝）+ 更新 `test_api.py`/`test_mcp.py` 4 例。

**变异验证 3 次**（全部精准，恢复后 984 passed）：

| 变异 | 结果 |
| --- | --- |
| `amend` 分支不调用 `amend_inputs`（只记审计） | 2 红（`test_amend_action_reruns_the_failed_node`、`test_amend_records_the_change_in_audit`） |
| `amend` 分支去掉 reset+rewind（只改输入不重跑） | 1 红（`test_amend_action_reruns_the_failed_node`，`assert 6 > 6`） |
| 浅合并改成 `after = dict(patch)` | 1 红（`test_untouched_keys_are_left_alone`，`KeyError: 'bug_id'`） |

**仍未覆盖**：
1. `payload.inputs` 里的值**不做 schema 校验**——把 `build_command` 改成非字符串也会被接受，
   直到节点执行时才炸。理由是 `amend` 的定位是「人工兜底通道」，加 schema 校验会让
   「临时试一个值」变成要改 schema。
2. 没有「撤销」：改错了只能再 amend 一次，历史在 `human_action` 表里能查。
3. 只对 `bug_input` 生效，**改不了 `context`**（节点输出）；需要重跑才能刷新下游。

## ISSUE-DEPLOY-RTRMGR-1 刷机后只等 ssh 恢复、不等 CLI 就绪，每次真刷机都判「部署失败」

**现象**：`deploy` 节点刷完机、ssh 秒回，但紧接着的 `verify_cmd`
（`cli -c 'show version'`）报 `Rtrmgr is not ready`，节点以
`DEPLOY_VERIFY_FAILED`（`retryable: false`）失败。而设备其实正在正常启动，
约 4 分钟后就能答。

真机原文（dut3，`run_bdc53b5655f145ce`，2026-12-01）：

```
$ curl -sS -fL -o /data/PicOS.bin sftp://192.0.2.16/home/dev/pkgs/PicOS-...-e170686def-S5860.bin
[deploy exit 0]
$ sudo upgrade /data/PicOS.bin
# 已后台化执行：setsid nohup bash -c 'sudo upgrade /data/PicOS.bin' </dev/null ...
__bugfix_upgrade_started__
[upgrade exit 0]
$ (reconnect 1/15) echo __bugfix_ready__ -> exit=0
# 设备在第 1 次探测时恢复
$ cli -c 'show version'
Rtrmgr is not ready
[verify exit 1]
```

**根因**：`RECONNECT_PROBE_CMD = "echo __bugfix_ready__"`（`bugfix/capabilities/deploy.py:179`）
只证明 **ssh + shell 通了**。PICOS 的 CLI 要等 `rtrmgr` 把配置加载完，这是
两件事：传输层恢复在前，业务层就绪在后，中间实测约 4 分钟。只等前者，
`verify_cmd` 必然打在一个「能登录但还不能干活」的窗口里。

**为什么这个缺陷比「没等到」更糟**：它给出的错误码是 `DEPLOY_VERIFY_FAILED`
（部署校验失败），失败信息是设备的一句 `Rtrmgr is not ready`。人看到会去查
「刷机是不是坏了」，而真相是「刷机成功了，设备在起」。判错方向带来的是
排查成本，不是等待成本。

**修法**（`bugfix/capabilities/deploy.py`）：

1. `_probe_ok()` 的 docstring 补一条边界说明：它只是传输层判据，不证明业务层
   可用，业务层就绪由 verify 段负责。带 `依据：ISSUE-DEPLOY-RTRMGR-1` 标注。
2. 新增模块级 `_RECONNECT_PENDING_PATTERNS`（小写比较）：

   ```
   rtrmgr is not ready / rtrmgr is loading / failed to register with router manager
   / shell can't login now / cannot login now / the picos cli can only be launched
   / connection refused / connection reset / connection closed / not ready
   ```

3. 新增 `_verify_pending(result) -> bool`：`exit_code == 0` 一律 `False`
   （成功不进「等不等」的判断，那是版本比对的事）；文本为空 → `True`
   （ssh 层刚通、命令还没真正执行）；命中任一 pattern → `True`。
4. verify 段从「跑一次」改成 while 循环：次数用 `_resolve_attempts(params)`
   （即 `reconnect_attempts`），每次未就绪就 `_sleep(reconnect_wait_sec)` 后
   重试，并把 `reconnect_waited_sec` 累加进 `duration_sec`。到上限才判失败，
   日志写「设备仍未就绪（已试 N 次），按失败处理」。
5. 三个分支（成功 / `DEPLOY_VERIFY_FAILED` / `VERSION_MISMATCH`）的
   `outputs`/`details` 都带 `verify_attempts_used`。

**设计取舍（写进了 `_verify_pending` 的 docstring）**：只认几个明确的「在起」
字样，其余一律当失败。两个方向的代价不对称 —— 把真失败当慢启动，代价是白等
几分钟再报同一个错；把慢启动当真失败，是**每次**刷机都误报。所以宁漏不滥。

**为什么复用 `reconnect_attempts` 而不另立参数**：刷机等待与就绪等待是同一件
事（设备起没起）的两个阶段，各配一个参数必然出现「一个调了另一个没调」的
半配置状态。

**覆盖**：`tests/unit/test_deploy_verify_retry.py`（14 例）

| 用例 | 锁住什么 |
| --- | --- |
| `test_pending_outputs_are_recognised`（6 组参数化） | 六种「在起」回显都认得出，含大小写与空输出 |
| `test_real_failures_are_not_treated_as_starting_up`（3 组） | `command not found` / `Permission denied` / `syntax error` 不许当慢启动 |
| `test_success_is_never_pending` | 退出码 0 不进等待判断 |
| `test_device_that_is_still_booting_gets_waited_for` | 真机序列（两次 not ready 后成功）判成功、`verify_attempts_used == 3`、**真睡过** |
| `test_giving_up_says_how_many_times_it_tried` | 到上限判失败且信息里带次数与原文 |
| `test_a_real_failure_fails_on_the_first_verify` | 真失败只消耗一次探测 |
| `test_waiting_is_bounded_by_reconnect_attempts` | 次数由 `reconnect_attempts` 控制 |

**变异验证**（3 次，全部精准触发，恢复后 14 passed）：

| 变异 | 结果 |
| --- | --- |
| `_verify_pending` 的空输出分支改 `return False` | 1 红（空输出那组参数化） |
| `_verify_pending` 整体 `return False`（= 修前行为） | 9 红（6 组参数化 + 3 个端到端） |
| `verify_attempts = 1` | 3 红（等待、放弃、上限三例） |

**仍未覆盖**：

- 「在起」字样是**按实测输出穷举**的，换了平台的 CLI 措辞可能落不进名单 ——
  那时会退回「白等一次后失败」的旧行为，不会更糟但也没帮忙。要根治得让设备
  侧给一个明确的就绪信号，那是 pica8 业务代码的事（按约束不动）。
- `_RECONNECT_PENDING_PATTERNS` 里的 `not ready` 很宽，理论上可能盖住某句真
  错误。目前只用于刷机后的短窗口（最多 `reconnect_attempts` 次），影响有限。
- 等待发生在**同步的 MCP 调用里**，`reconnect_attempts × reconnect_wait_sec`
  会被算进 `deploy` 节点的 `timeout_sec: 1800`；配到 15×20=300 秒是安全的，
  但配成 100×60 会让 deploy 先撞节点超时而不是给出「设备没起来」。这条边界
  没做一致性校验（同 ISSUE-BUILD-LONG-TASK-1 一类的「三层时间预算」问题）。

## ISSUE-SRV-VIC-1 平台文档把 `/srv/vic` 当交付通道，等于教人往公共下载目录放包

**现象**：真机验证 bug 20861 时，179 MB 的修复镜像被 `cp` 进编译机的
`/srv/vic/`，两次（`...-191f32c842-S5860.bin`、`...-e170686def-S5860.bin`），
当晚被用户质问「为什么还是把新镜像发布到了 srv/vic」。

**为什么这是错的**：`/srv` 是 Apache `DocumentRoot`、`/home/tftp` 也软链到它，
`/srv/vic` 权限 `0777 tftp:users` 可写，于是：

1. 任何人都能 `http://<build-host>/vic/xxx.bin` 不鉴权下载未发布的 bug 修复镜像；
2. 直接违反「只操作自己目录下的文件」这条约束。

**根因在文档，不在当事人**：`docs/HARNESS_INTEGRATION.md` 把 `/srv/vic` 写成
首选通道（「文件放在 `/srv/vic/x` 时，http 路径是 `/vic/x`」），`schemas/bug_fix_input.json`
的 `source_url` 描述、`tools/gen_env_docs.py` 与 `README.md` 的示例全都举着
`http://build-host/vic/PicOS.bin`。示例是最强的行为引导，照抄示例就会踩线。

**当时其实有更好的路**：设备侧 `curl 7.88.1` 的 `Protocols:` 明确含 `sftp`
（`libssh2/1.10.0`），`sftp://<user>@<build-host>/home/<user>/pkgs/x.bin` 直接可用，
不需要编译机起任何服务；用户家目录天然只对自己可见。

**修法**：
1. `docs/HARNESS_INTEGRATION.md` 的交付通道段整段改写为「用 `sftp://`，落点在自己
   家目录」，并加一条「不要用 `/srv`」的说明；两处 `upgrade_cmd` 示例同步换掉。
2. `schemas/bug_fix_input.json` 的 `source_url.description` 改为首选 sftp，
   并说明「http/tftp 指向 `/srv` 时虽然能下，但不要往那里放包」。
3. `tools/gen_env_docs.py` 的示例与 `README.md` 的字段表同步改；重跑
   `python tools/gen_env_docs.py` 生成 `docs/CONFIG.md` 与 `.env.example`。
4. 本条 ISSUE 所在文档里那段「文件放在 `/srv/vic/x` 时……」的历史记录加注说明，
   保留事实但标明落点已改。

**仍未覆盖**：
1. 没有机制强制阻止写入：`/srv/vic` 依然 777 可写，发现只能靠人看。给该目录
   收权限（比如改成 `tftp:users` 且 750）属环境变更，需运维配合，未做。
2. 历史 run 的 `source_url` 仍可能指向 `/srv/vic`（如 `run_bdc53b5655f145ce`），
   用 `provide_info` 改输入即可，平台不会自动纠正。

## ISSUE-EXEC-WSL-EXITCODE-1：`exit $__bugfix_rc` 被 WSL 启动器预先展开，127 静默变 0

**位置**：`bugfix/capabilities/_exec.py` 的 `_wrap_with_marks` 与 `_resolve_local_shell`

**现象**（实测，run `run_37d58bbb9c544605` 的 `reproduce` 节点）

`analyze` 给出的复现步骤是设备 CLI 命令 `run show version` 这类，节点把它交给
`control_local` 执行。落库的 `repro_summary.json` 里 8 步全是：

```json
{"index": 0, "command": "run show version", "exit_code": 0, "judged": "executed_only"}
```

但磁盘上 `repro_r0_step00.txt` 的 stderr 明明是
`/bin/bash: line 1: run: command not found`。**退出码 0 与 stderr 矛盾。**

**根因**：包装器最后一句是 `exit $__bugfix_rc`。当 `_resolve_local_shell()` 命中
`C:\Windows\System32\bash.exe`（WSL 启动器）时，该启动器在把 argv 交给 WSL 内的
bash **之前**，会按父进程环境把 argv 里的 `$NAME` 预先展开一遍（同 ISSUE-EXEC-ARGV-1
记录的机制）。`$__bugfix_rc` 在父进程里不存在 ⇒ 展开成空串 ⇒ 脚本实际执行的是
`exit ` ⇒ 退出码 0。

对照实测（同一条包装脚本，只换 shell）：

| shell | stderr | 退出码 |
| --- | --- | --- |
| `C:\Windows\System32\bash.exe`（WSL 启动器） | `run: command not found` | **0** |
| `...\winuxcmd\usr\bin\bash.EXE`（MSYS） | `run: command not found` | **127** |

**为什么危险**：这会把 ISSUE-REPRO-EXIT127-1 的修复**整个抵消**。那个修复的前提是
「127 能读出来就能判 `COMMAND_NOT_FOUND`」；退出码被抹成 0 之后，`infra_failure_kind`
拿到的是一条「命令成功、输出为空」的假观察值，节点 `ok=True`、判 `SUCCEEDED`，
回传给 analyze 的 `repro_evidence` 全是噪声。本 run 的 `reproduce` 节点就是这样
假成功的（`reproduced=false`、`decidable=false`、`executed=8/8`，实际 8 步一步都没到设备）。

**复现方式**（不依赖工作流）：

```python
from bugfix.capabilities._exec import ShellRunner
from bugfix.contracts import TargetDef
r = ShellRunner(TargetDef(key="control_local", kind="local"))
print(r.run("run show version", timeout=30).exit_code)   # WSL 命中时是 0，MSYS 命中时是 127
```

**修法**（lead 已落地，见下）：

1. 包装器不要用 `$VAR` 回传退出码，改成不依赖变量展开的形式，例如
   `... ; exit $?` 也不行（`$?` 同样会被展开）。可行写法是把整段脚本走 **stdin**
   而不是 `-c`（TEAM_SPEC 开篇第 1 条已记录「走 stdin 就正常」）。
2. 或者 `_resolve_local_shell()` 显式拒绝 `System32\bash.exe`，改选 Git bash
   （`C:\Program Files\Git\bin\bash.exe`）或 winuxcmd，并在找不到时报错而不是
   静默退化成 WSL 启动器。ISSUE-EXEC-ARGV-1 的「仍未覆盖」第 1 条已经点到这个缺口。

**lead 的修法（已落地）**：采用修法建议的第 2 条，把「命中 WSL 启动器」从
静默接受改成显式拒绝，`bugfix/capabilities/_exec.py` 的 `_resolve_local_shell()`：

- 新增 `_is_wsl_launcher(path)`：`Path(path).resolve().name == "bash.exe"` 且其父目录
  就是 `%SystemRoot%\System32`。判的是**最终路径**，所以 `PATH` 里绕一圈的别名也能识别。
- 解析顺序改为 `BUGFIX_LOCAL_SHELL` → `shutil.which("bash")` → 三个 Git bash 常见路径
  （`C:\Program Files\Git\bin\bash.exe` 等），每一步都跳过 WSL 启动器。
- 全都不行就 `raise ExecError`，错误文案点名「会把 `$__bugfix_rc` 预展开成空串、
  退出码 127 静默变 0」并给出 `BUGFIX_LOCAL_SHELL` 这个出口，**不再回退裸 `"bash"`**。
  原来那句 `or "bash"` 正是本 ISSUE 的成因：裸名会被 `CreateProcess` 的搜索顺序
  （app 目录 → 当前目录 → `System32` → Windows → PATH）钉在 `System32` 上。

没走第 1 条（改 stdin）的原因：实测 WSL 启动器对 `exit $?`、`exit ${__bugfix_rc}`
同样预展开，而 `input=script` 走 stdin 虽能保住退出码，但 `\r\n` 会污染命令名（`$'x\r'`），
还得让所有调用方改传 LF 文本；脚本里真正的 `read` 又会和 stdin 抢管道（ISSUE-EXEC-ARGV-1
的「考虑过但没采用」已记）。拒绝启动器只动一个函数，且能把「环境不对」变成开跑前就报错。

**用例**（`tests/unit/test_exec_wrap.py`）：`test_wsl_launcher_is_recognised_and_rejected_as_local_shell`、
`test_forced_wsl_launcher_fails_loudly`（`BUGFIX_LOCAL_SHELL` 指到启动器时必须抛）、
`test_missing_bash_never_falls_back_to_bare_name`（`which` 与常见路径都空时必须抛）。

**仍未覆盖**：

- 只在 `control_local` 上验证过。远端 `ssh` 分支的 shell 是设备/编译机上的真 bash，
  不存在 argv 预展开，`$__bugfix_rc` 正常。
- 本机 PATH 上同时有 MSYS 与 Git bash，但 `shutil.which("bash")` 在 `subprocess`
  的搜索顺序下仍可能先命中 `System32`（见 ISSUE-EXEC-ARGV-1），取决于调用方环境。

## ISSUE-EXEC-PYTHONHOME-1：`control_local` 子进程继承 MCP server 的 uv 3.12 环境，脚本报 `SRE module mismatch`

**位置**：`bugfix/capabilities/_exec.py` 的 `ShellRunner`（local 分支）与 MCP server 的启动方式

**现象**（run `run_37d58bbb9c544605` 的 `verify_fix` / `regression` 节点）

`regression_suite` 是本机 Python 3.15 脚本，落库的 `test.log` 全文是：

```
Traceback (most recent call last):
  File "D:\dsh-workspace\_bug21746\regress_bug21746.py", line 19, in <module>
    import traceback
  File "C:\Users\ezra.zhang\AppData\Roaming\uv\python\cpython-3.12-windows-x86_64-none\Lib\traceback.py", line 5, in <module>
    import linecache
  ...
  File "...\cpython-3.12-windows-x86_64-none\Lib\re\_compiler.py", line 18, in <module>
    assert _sre.MAGIC == MAGIC, "SRE module mismatch"
AssertionError: SRE module mismatch
```

解释器是 3.15（`sys.version` = `3.15.0a6 ... [MSC v.1944 64 bit (AMD64)]`、
`sys.executable` = `...\Python315\python.exe`），标准库却来自 3.12。

**根因**：平台子进程继承 MCP server 的 `PYTHONHOME`。用只依赖内建 `sys`/`os` 的探针
脚本（不 `import re`）在节点里跑，拿到：

```
PYTHONHOME=C:\Users\ezra.zhang\AppData\Roaming\uv\python\cpython-3.12-windows-x86_64-none
UV_INTERNAL__PYTHONHOME=（同上）
sys.path 里混进 4 条 cpython-3.12 的 DLLs/Lib/site-packages
cwd=D:\dsh-workspace\bug-workflow
```

MCP server 是被 uv 用 3.12 拉起的（`Get-CimInstance Win32_Process` 可见
`"...\uv\python\cpython-3.12-windows-x86_64-none\python.exe" -m bugfix.mcp.server`），
它把 `PYTHONHOME` 传给了每一个 `control_local` 子进程。同一个脚本在 `ops_bash`
（干净环境）里永远不报错，所以这个问题只在**平台内**出现。

**为什么 `env -u` 救不了**：`env -u PYTHONHOME ...` 在 MSYS bash 里有效，但当
local shell 是 WSL 启动器时，WSL interop 层会**重新注入** Windows 侧环境变量，
`env -u` 管不到。实测三种写法在 WSL bash 下全部仍报 `SRE module mismatch`：

| 写法 | 结果 |
| --- | --- |
| `env -u PYTHONHOME python315 x.py` | 仍失败 |
| `PYTHONHOME=<3.15 路径> python315 x.py` | 仍失败 |
| `python315 -E x.py`（忽略所有 `PYTHON*`） | **通过** |
| `python315 -I x.py`（隔离模式） | **通过** |

**当前绕过方式**（写进 `bug_input`，不是平台修复）：`verify_suite` /
`regression_suite` 前面加 `-E`。

**修法建议**（与 lead 实际做法一致，见下）：`ShellRunner` 的 local 分支在 `env` 里显式
剔除 `PYTHONHOME` / `PYTHONPATH` / `PYTHONSTARTUP` / `UV_INTERNAL__*`，或整体改成
「白名单环境 + 必要变量」。能力层跑的是**用户脚本**，不该继承平台自身的解释器环境。

**lead 的修法（已落地）**：`bugfix/capabilities/_exec.py` 新增 `_sanitized_env()`，
`ShellRunner.run()` 里 `full_env = dict(os.environ)` 换成 `full_env = _sanitized_env()`。
剔除两类：按名精确的 `_ENV_STRIP_EXACT = ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP")`，
和按前缀的 `_ENV_STRIP_PREFIXES = ("UV_INTERNAL__",)`（uv 自己的内部变量名不稳定，只能按前缀）。

选「剔除黑名单」而不是「白名单环境」的原因：能力层跑的是**用户脚本**，用户脚本经常要用
`PATH`、`HOME`、`LANG`、各种 `*_API_KEY`，白名单要么漏配要么逼用户自己补；而这里的问题
只出在解释器变量上，黑名单能精确切掉且不影响既有脚本。

**用例**：`test_child_env_drops_interpreter_variables`（构造一个带 `PYTHONHOME`/`UV_INTERNAL__X`
的畸形环境，断言 `_sanitized_env()` 里没有）、`test_local_runner_does_not_inherit_pythonhome`
（真起进程，把 `PYTHONHOME` 指到别处，断言子进程里读不到）。

**副作用**：`env=` 显式传入的值仍然生效（在 sanitize 之后再 `update`），所以用户想传
`PYTHONHOME` 依然可以——只是不再**默认**继承平台的。

**仍未覆盖**：

- 只验证了 Windows + WSL/uv 这一种组合。Linux 上 MCP server 若被 venv 拉起，
  同样会把 `PYTHONHOME` 带下去，未验证。
- `-E` 只是绕开，不是修复：任何未加 `-E` 的用户脚本仍会踩到。

## ISSUE-DEF-RELOAD-1：改了 `definitions/*.yaml` 之后，运行中的 Runtime 不重载

**位置**：`bugfix/runtime.py` 的 `_load_definitions`（只在 `__init__` 里调一次）

**现象**：把 `definitions/bug_fix.yaml` 里 `summary` 节点的 `bindings` 补上
`verify`/`regression`/`repo` 三项（`file sha256` 与 `workflow_def.yaml_sha256`
都已是新值）之后，`bugfix_resume_run` 生成的 `summary` 节点仍然只拿到
`['inputs','analysis','plan','applied','diff']` 五个键，报告继续印「未修复验证判定：未运行」。

**根因**：`Runtime.__init__` → `_load_definitions()` 把 YAML 解析结果缓存进
`self._defs`，此后不再读盘；`upsert_workflow_def` 只写库，`Engine` 用的是
`self._defs` 里的对象。进程不重启，定义就永远是启动那一刻的版本。而
`bugfix/api/app.py`、`bugfix/mcp/tools.py` 里都**没有** reload 入口
（`grep -n reload` 零命中）。

**影响**：所有「改定义 → 重跑某个节点」的操作都会静默失效，且没有任何提示。
本轮我只能起一个独立进程（`Runtime('bugfix.db','definitions','artifacts')` +
`resume_run`）来完成重生成——这不是用户能自然想到的操作。

**修法建议**：加 `Runtime.reload_definitions()`（重扫目录 + `upsert` + 刷新
`_defs`），并暴露成 `POST /api/definitions/reload` 与 MCP 工具；或在
`_engine()` 里比对 `yaml_sha256` 与磁盘，不一致就重载。

**lead 的修法（已落地）**：按建议第一条做，三处：

- `bugfix/runtime.py` 新增 `reload_definitions() -> dict[str, Any]`：重扫
  `definitions_dir` 的 `*.y*ml`（跳过 overlay），逐个 `load_workflow_def` +
  `upsert_workflow_def`，**整体替换** `self._defs`（不是在旧缓存上合并——删掉的 YAML
  必须跟着消失，否则「文件已删但还在跑」比不重载更难查），`_default_definition`
  不在新集合时重置。单个文件坏掉只进 `errors`，不影响其余；一个可用定义都没有时
  抛错并**保留旧缓存**（宁可继续用旧的，也不能把运行时清空）。返回值带
  `added` / `changed` / `removed` / `errors` 四个差集，调用方能看出重载到底动了什么。
- `bugfix/api/app.py` 新增 `POST /api/definitions/reload`，响应体附
  `definitions_detail`（与 `GET /api/definitions` 同形）。
- `bugfix/mcp/tools.py` 新增第 15 个工具 `bugfix_reload_definitions`（`server.py`
  的注册表同步），Agent 不用切 HTTP 就能重载。

没有做「`_engine()` 里比对 `yaml_sha256` 不一致就自动重载」：那会让「改定义」与
「正在跑的 run」之间产生隐式耦合，同一个 run 的前后两个节点可能跑在不同版本的定义上，
排查时完全看不出来。现在改成显式动作，重载时机由调用方决定，`def_version` 记的仍是
建 run 时的事实。

**用例**：`tests/unit/test_api.py::test_reload_definitions_picks_up_yaml_change`
（改 YAML 的节点名 + order 后 POST，断言 `changed == ["test_flow"]` 且
`GET /api/definitions` 返回新节点序）、
`test_reload_definitions_reports_broken_yaml_without_losing_cache`（把 YAML 写坏，
断言 400 且旧定义仍在）、`tests/unit/test_mcp.py` 的工具总数断言（14 → 15）与
`bugfix_reload_definitions` 调用断言。

**仍未覆盖**：上次验证过 `file sha256 == db sha256`（`7e007442...`），所以不是
「没写库」，纯粹是内存缓存。另需注意：重载会改变已存在 run 的后续行为，
是否要按 run 冻结定义版本（`workflow_run.def_version` 已存 1）需产品决策。

## ISSUE-DIFF-SIDE-EFFECTS-1：`collect_diff` 把编译副产物一起抓进补丁

**位置**：`definitions/bug_fix.yaml` 的 `collect_diff` 节点（`capability: git.diff`）
+ `bugfix/capabilities/git.py:672-675`

**现象**：`run_37d58bbb9c544605`（bug 21746）第一次 `collect_diff` 抓到三个文件：

```
 linux                              | 2 +-
 pica/sif/mlag/mlag_mgr.cc          | 2 +-
 pica/webserver/frontend/angular.json | 38 +++++++-------
 1 file changed, 16 insertions(+), 26 deletions(-)
```

其中 `linux` 是子模块指针（`4caebe45d90` → `88ab240f27e`），`angular.json` 被
`configure`/autogen 改写——两者都跟修复无关，是 `build` 阶段留下的。

**根因**：`git.diff` 本身支持 `params.paths` 白名单
（`git diff <since> -- <paths>`，`git.py:672-675`），但 `definitions/bug_fix.yaml`
里 `collect_diff` 节点**没设 `paths`**，于是 `git diff <base_commit>` 把工作区
所有改动都算进来。

**影响**：交付给审查的 patch 混入无关改动；更糟的是 `apply_fix` 节点自己在
`files_changed` 里只报真实改动（+9/-1），两边对不上，审查者会怀疑补丁完整性。
本轮是靠手工 `git checkout -- linux angular.json` 还原后才得到干净补丁。

**修法建议**：`collect_diff` 的 `paths` 取 `{{ nodes.apply_fix.output.files_changed }}`
的 `path` 列表（`apply_fix` 的输出里已有），从源头把范围钉死；或者
`git.diff` 增加 `exclude_paths` 默认排除子模块与 autogen 目标文件。

**已修一部分**：同一份报告里出现两个加删数的次要问题（`summary.py` 的文件清单用
`apply_fix` 自述的 `+9/-1`，§五 用 git 实算的 `+2/-1`）已经处理——
`render_summary` 在「单文件 + `diff.files_changed == 1`」时改用
`diff.insertions/deletions`，多文件仍保留逐文件自述（git 只给总数）。
用例：`tests/unit/test_report_summary.py` 的
`test_per_file_line_counts_prefer_the_git_diff_over_the_agent_claim` 与
`test_multi_file_diff_keeps_the_per_file_breakdown`。

**仍未覆盖**：`apply_fix` 的 `files_changed` 是 Agent 自述，不是 git 实算，
两者不一致时应该以谁为准需要产品决策（本轮以 git 实算为准并人工核对）。

## ISSUE-REPORT-CASES-1：报告印了「判定：pass」，却看不出跑了几条用例

**位置**：`report/bug_fix.md` 的 §7.1 / §7.2

**现象**：`run_37d58bbb9c544605` 的 `verify_fix` 与 `regression` 都真跑过
（4/4 与 8/8 通过，各 8 分钟），但报告第 7 节只有两行：

```
### 7.1 修复验证
- **判定**：pass
### 7.2 回归
- **判定**：pass
```

**根因**：模板判断的是 `verify.cases_total is defined`，而 `test.run` 输出的键
是 `total` / `passed` / `failed` / `skipped`（见 `bugfix/capabilities/test.py`
的返回结构与 `run_37d58bbb9c544605` 的 `output_json`）。字段名对不上，`is defined`
恒假，整段被跳过。同理 `verify.reason`（「命令退出码 0，解析到 4 条通过用例」）
也没被渲染。

**影响**：这比缺字段更危险——「真跑了 4 条全过」和「根本没跑」在报告里长得一样，
都是「判定：pass」。审查者无法据此判断验证强度。

**修法**：模板改用 `total` / `passed`，并把 `reason`、`failed_cases` 一起渲染。
用例：`tests/unit/test_capabilities_a.py` 的
`test_report_section7_renders_case_counts_from_real_node_output`。

## ISSUE-REPORT-UNVERIFIED-1：第 9 节只会印「未验证项：无」，说不出「验到什么程度」

**位置**：`definitions/bug_fix.yaml` 的 `report` 节点 bindings +
`bugfix/capabilities/report.py:_collect_missing`

**现象**：报告第 9 节印 `无。`，而实际情况是——实验室拓扑复现不出该缺陷、根因只有
静态收敛（confidence 0.55）、`reproduce` 节点的命令全部 `command not found`、
`deploy` 的版本回读是人工补的。这些全都进了报告正文的别处，唯独第 9 节说「无」。

**根因**：`_collect_missing` 只收集「字段缺失」（`_REQUIRED_BLOCKS` /
`_KEY_FIELDS`），而上面这些是**结论层面的不确定**，字段一个不少，所以一条都不进
`unverified`。

**影响**：`verify` 的 pass 只证明「没引入回退」，不等于「缺陷已被修复」。第 9 节
把两者混为一谈，等于替审查者下了他没下过的结论。

**修法**：`report` 节点的 bindings 增加 `unverified: "{{ inputs.unverified }}"`，
由建 run 的人在 `bug_input.unverified` 里逐条写清「验证到了什么程度」；
`schemas/bug_fix_input.json` 补上该字段声明（`array` of `string`）。用例：
`test_report_section9_lists_caller_supplied_unverified_items`。

**仍未覆盖**：`unverified` 目前只能建 run 时给，run 中途补不了（`provide_info`
不回写 inputs，见 ISSUE-PROVIDE-INFO-EMPTY-1）。跑完才发现「该记的没记」时，
只能改库里的 `bug_input_json` 再重跑 `report`。

## ISSUE-UI-LAYOUT-1：侧栏拖宽后详情区被压塌，上半部分被内容覆盖

**现象。** 用户反馈两条：①Web 控制台「UI 太丑」；②「左边侧栏拉伸时，拉长会直接
覆盖右边部分的上半部分」。复现（Chrome CDP，视口 1100x760，侧栏拖到 clamp 上限
770px）：详情区只剩 330px，`#log` 的 `clientWidth` 是 **24px**，日志文字竖排换行、
标题「事件日志（增量）」被挤成三行；视口 1440x860 拖到上限 984px 时 `#log` 只有
106px。用户看到的「覆盖上半部分」就是这种压塌后的溢出观感。

**根因（三件叠加，都不是层级问题）。**

1. `aside` 的上限只有 `max-width: 70vw`。1440 视口下侧栏能到 984px，只剩 440px
   给详情区，而 70vw 这个数跟「详情区到底需要多宽」没有任何关系。
2. `section.detail` 里三段（`.run-head`、节点条、`.lower`）**没有一个带
   `min-height: 0` + 自己的滚动容器**，头部又是不换行的 grid，详情区一变窄，
   头部就被撑高，把下面的区块顶出可视区。
3. `.lower` 写死 `display: flex` + `.col.arts { width: 320px; flex: 0 0 auto }`。
   详情区 330px 时产物列仍要占 320px，日志列被判成「剩下多少算多少」——24px。

**修法。**

- CSS 给侧栏加上限 `max-width: min(70vw, 100vw - 440px)`；JS 的 `initSplitter`
  用同一个保底值 `const MIN_DETAIL = 440;` 参与 clamp
  （`Math.min(window.innerWidth * 0.7, window.innerWidth - MIN_DETAIL)`）。
  两处数值必须同源，否则拖到底时 CSS 和 JS 各让一步，还是能压塌。
- 详情区三段各自独立：`.run-head { flex: 0 0 auto; max-height: 46%; overflow-y: auto }`、
  `.strip { flex: 0 0 auto; max-height: 40%; min-height: 0 }`、`.lower { flex: 1 1 auto;
  min-height: 0 }`。兄弟节点不再可能溢出压到彼此身上。
- 自适应判定看**详情区自身宽度**，不看窗口宽度（窗口没变、侧栏在变）：
  `initDetailFit()` 用 `ResizeObserver` 观察 `#detail`，`< 720px` 时加 `.compact`。
  `.detail.compact .lower { flex-direction: column }`，产物列转
  `width: auto; max-height: 40%`，产物行改成 `flex: 1 1 190px` 的卡片流。
- 顺带改版：状态徽标改中文短名 + 圆点 + `title` 保留原枚举值；`.meta` 改
  `grid-template-columns: repeat(auto-fit, minmax(158px, 1fr))`；节点条加进度条与
  「悬停查看耗时与错误」；日志行 hover 高亮；产物两行式（mime · size · 时间）；
  顶栏按钮收进分段控件。

**用例（1 例）。** `tests/unit/test_api.py::test_detail_pane_never_collapses_under_the_sidebar`
锁住 `max-width: min(70vw, 100vw - 440px)`、`const MIN_DETAIL = 440;`、
`window.innerWidth - MIN_DETAIL`、`new ResizeObserver(fit).observe(detail)`、
`.detail.compact .lower { flex-direction: column; }`，并要求 `width: 320px`
不再出现（防止把死宽改回去）。

**变异验证。** 把 `index.html` 还原成 `HEAD` 版本 →
`test_detail_pane_never_collapses_under_the_sidebar` 红
（`tests/unit/test_api.py:656`，`assert 'max-width: min(70vw, 100vw - 440px)' in '<!DOCTYPE html>...'`）；
恢复后 39 passed。

**仍未覆盖。** ①只做了 Chrome 桌面端三个视口（1440x900 / 上限 984px / 1100x560 短屏）
的截图核对，Safari 与 Firefox 的 `ResizeObserver` 行为没验；②触摸板双指拖动分隔条
的手感没做真机验证，只验了 `mousedown` + `mousemove`；③`.compact` 的 720px 阈值是
按截图目测定的，没有对照真实产物名长度做回归。

## ISSUE-BUILD-NODE-BUDGET-1：workflow 里写 `timeout_sec` 对 build/deploy/verify 不生效

**现象。** `definitions/bug_fix.yaml` 把 build 写成 `timeout_sec: 3600`，改成 7200 再跑，
实际仍然在 3600 秒被判超时；`BUGFIX_NODE_TIMEOUT_SEC` 也是这样被绕过的。

**根因。** 引擎按节点预算建好 runner 并注入：

```python
# bugfix/engine/engine.py
default_timeout = int(node.timeout_sec or self._defaults["node_timeout_sec"])
params.setdefault("__runner__", ShellRunner(target, default_timeout=default_timeout))
```

但能力层自己的 `_resolve_timeout(params)` 只认 `params.timeout_sec` 和无参的 env 常量
（`build.py` / `deploy.py` 读 `BUGFIX_BUILD_TIMEOUT_SEC` / `BUGFIX_DEPLOY_TIMEOUT_SEC`，
`test.py` 直接吃 1800）。没人去读 runner 上那个已经设好的值，于是节点的
`timeout_sec` 只影响引擎创建的 runner 对象，从不影响 `runner.run(timeout=...)` 的实参。
三处 `_resolve_timeout` 的形参签名里还有个 `default`，调用方无一处传，等于死参数。

**修法。** `bugfix/capabilities/_exec.py` 增 `node_timeout_sec(params, default)`：优先取
`params["__runner__"].default_timeout`（`isinstance(int)`、非 bool、>0 才算数），
否则回落调用方给的默认值。`build.py` / `test.py` / `deploy.py` 的 `_resolve_timeout`
把各自的 env 常量作为 `default` 传进去，显式 `params.timeout_sec` 仍然最优先。

**用例（11 例，新增文件）。** `tests/unit/test_node_budget_idempotent.py`：
`test_build_uses_node_budget_when_timeout_not_given` 断言
`[t for cmd, t in runner.calls if cmd == "make"] == [7200]`；另有
`test_node_timeout_sec_reads_injected_runner`、`test_node_timeout_sec_falls_back_without_runner_budget`
（无 `__runner__`、假 runner 无该属性、值为 0）与
`test_explicit_timeout_still_wins_over_node_budget`。

**变异验证。** 把 `build.py` 的 default 分支改回只读 `env_int(...)` →
`test_build_uses_node_budget_when_timeout_not_given` 红
（`assert [3600] == [7200]`）；恢复后 11 passed。

**② 的口径不一致（lead 已落地：改成开跑前告警，不自动压窗口）。**
`bugfix/capabilities/deploy.py` 新增 `budget_conflict(timeout, wait_sec, attempts, *, margin=1.2)`：
`window = wait_sec × attempts`，只有 `window >= timeout / 1.2`（即窗口吃掉预算的 83% 以上）
才返回 `{"reason": "RECONNECT_WINDOW_EXCEEDS_BUDGET", "timeout_sec", "reconnect_wait_sec",
"reconnect_attempts", "reconnect_window_sec", "message"}`，否则返回 `{}`。
接入三处：`run()` 开跑前 `ctx.log_warn`、`DEVICE_NOT_BACK` 的消息尾部、该分支的
`details["budget_conflict"]`。

只报不压，是因为「压窗口」等于替人决定「等多久算够」——设备重启时间随机型与镜像变，
猜短了就是「明明会回来却判失败」，比「报错文案不精确」更难查。默认值 300×6 = 1800
对 deploy 的 1800 会命中；调成 300×2 或 60×10 就不命中（用例 `test_budget_conflict_is_silent_when_window_fits`）。

用例 5 例（`tests/unit/test_deploy_upgrade.py`）：`test_budget_conflict_is_silent_when_window_fits`、
`test_budget_conflict_reports_window_and_budget`、`test_budget_conflict_sees_the_problem_before_waiting`、
`test_budget_conflict_is_attached_to_device_not_back`、`test_no_budget_notes_when_the_window_fits`。
变异（`budget_conflict` 开头直接 `return {}`）→ 3 红，恢复后 26 passed。

**仍未覆盖。** ① `verify_fix` / `regression` 的 `__verify_runner__` 走的是同一条路，
但本轮只给 build 加了"节点预算优先"的用例，`test.py` 的改动靠既有 71 例回归兜着；
② 已由上面的 `budget_conflict` 覆盖「发现并告警」，但**没有**替用户自动改参数
（`definitions/bug_fix.yaml` 里 deploy 仍是 `timeout_sec: 1800` 配 `reconnect_wait_sec: 300`
× `reconnect_attempts: 6`，每次真刷机都会打一条 warn，这是有意的：等产品定完再改默认值）。

## ISSUE-BUILD-TIMEOUT-RETRY-1：编译超时后自动重试，在脏现场再起一份编译

**现象。** 真跑 build（bug 18531，`run_503825e44d49464d`）：attempt 0 跑满 3600 秒被判
`BUILD_TIMEOUT`（exit=124），引擎按 `retryable` 立刻起 attempt 1，393 秒后
`BUILD_FAILED`：`configure: error: could not determine arm-linux-gnueabi-ar interface`
→ `configure: error: ./configure failed for pica` → `ERROR: Failed in building XORPLUS`。
同一时刻人工去远端看，容器里的 `bash ./build.sh s5860` 还在跑（etimes 4015s+），
`build/` 目录还在从 5.3G 往上涨。

**根因。** 两层叠加：

1. `bugfix/capabilities/build.py` 的 `retryable=(code not in ("BUILD_STALE_CACHE", "BUILD_DANGLING_MACROS"))`
   把 `BUILD_TIMEOUT` 归进了"可重试"，注释写的是"编译失败可重试（环境抖动居多）"；
2. `ShellRunner.run()` 的超时只终止发起命令的那一端（ssh / `docker exec` 的本地进程），
   远端容器里的编译进程变成孤儿继续写同一棵 `build/` 树。于是重试的两份 `configure`
   在同一 `pica/` 目录里并发，互相看到半成品。

**修法。** `build.py` 提常量 `_NON_RETRYABLE_BUILD = ("BUILD_TIMEOUT", "BUILD_STALE_CACHE", "BUILD_DANGLING_MACROS")`，
返回时 `retryable=(code not in _NON_RETRYABLE_BUILD)`；超时分支单独给 hint：
超时只终止了本地执行通道，远端可能仍有编译在写同一份 `build/`，先确认并清理残留
编译进程（如 `docker exec ... ps -ef | grep build.sh`）再人工 retry。

**用例（同上文件）。** `test_build_timeout_is_not_retryable` 断言
`code == "BUILD_TIMEOUT"`、`retryable is False` 且消息含"残留"；
`test_build_plain_failure_stays_retryable` 守住反面：普通编译失败（`exit_code=2`、
`stderr="error: expected ';'"`）仍必须是 `BUILD_FAILED` + `retryable is True`。

**变异验证。** 把 `BUILD_TIMEOUT` 从 `_NON_RETRYABLE_BUILD` 里删掉 →
`test_build_timeout_is_not_retryable` 红（`assert True is False`）；恢复后 11 passed。

**仍未覆盖。** ① ~~只把"自动重试"关掉了，**没有**自动清理远端孤儿进程，超时后仍然要人工确认~~
→ 已补：超时后 `_probe_orphan_build()` 回探一次 `ps -eo pid,ppid,etime,args | grep build.sh`，
把「仍在跑 / 已无编译进程 / 观测不到」三态写进 `error.details`（`orphan_running`、
`orphan_processes`、`orphan_unknown`）与提示文案，人不用再自己去 `ps`。仍然只观测、不杀进程
（杀错会毁掉正在产出的镜像）。用例 `test_probe_detects_the_orphan_build_script`、
`test_probe_does_not_claim_absence_when_it_cannot_see`、`test_hint_says_wait_when_the_orphan_is_alive`
等 8 条；变异（把 `orphan_running` 写死 `False`）→ 2 条红。② 与本文件
`ISSUE-BUILD-LONG-TASK-1`（三层时间预算互不相容）是互补关系而非替代：那条讲"预算总量不够"，
这条讲"超时后别在脏现场再来一遍"。

## ISSUE-SUBMIT-IDEMPOTENT-1：提交响应丢失后重发，只能收到 STALE_CLAIM

**现象。** MCP 侧 `bugfix_submit_agent_result` 超时（客户端先断），但服务端其实已经接受；
调用方按"没收到就是没成功"重发同一份结果，收到
`STALE_CLAIM: 节点状态为 SUCCEEDED，不再是待回传状态`。整条链路上没有任何信号能把
"我提交了两次"和"别人抢先提交了"区分开。

**根因。** `bugfix/db/store.py` 的 `verify_claim()` 只认 `status == WAITING_AGENT` +
`claim_token` 相等 + 租约未过期，而"接受成功"这条路径上 `finish_node()` 的 UPDATE 固定带
`lease_owner = NULL, lease_expires_at = NULL, claim_token = NULL` —— 成功的那一刻凭据就被
销毁了。于是重发时三条校验全不成立，且`output_json` 里那份已经落盘的结果根本没被看过。

**修法。** 不改表结构，改用"结果内容"判重放：`store.py` 增
`find_replayed_submission(task_id, result) -> sqlite3.Row | None`，只在
"节点已 `SUCCEEDED` 且 `output_json` 内层 `{"result": ...}` 与本次 result 相等"时返回该行；
`engine.submit_agent_result()` 开头命中就直接返回当前 run 的 `RunOutcome`
（`reason="该结果此前已被接受（重放提交），未重复推进"`），不重复 `finish_node`、
不重复 `advance`；`runtime.submit_agent_result()` 的预校验同样先看重放再 `verify_claim`。
结果不同、状态是 FAILED、`output_json` 解不开，一律退回原语义继续 `STALE_CLAIM`。

**用例（同上文件）。** `test_replayed_submission_is_accepted_without_re_advancing`
（断言 `"已被接受" in reason`，且 `node_run` 记录数不变）、
`test_different_result_after_success_is_still_stale`、
`test_replay_detection_requires_success_status`、
`test_replay_detection_survives_non_json_output`、
`test_replay_payload_is_the_stored_result_itself`。既有三处必须保持的语义（
`tests/unit/test_foundation.py::test_agent_claim_and_stale_submit` 的"换内容即迟到"、
`tests/unit/test_mcp.py::test_stale_claim_after_lease_expiry` 的"旧 token 必拒"、
`tests/unit/test_run_lease.py::test_submit_agent_result_is_not_silently_dropped`）
全部未改且通过。

**变异验证。** 把 `engine.py` 里的 `find_replayed_submission(...)` 换成 `replayed = None` →
`test_replayed_submission_is_accepted_without_re_advancing` 红
（`StoreError: STALE_CLAIM: 节点状态为 SUCCEEDED`）；恢复后 11 passed。

**仍未覆盖。** ① 判据是"结果逐字节相同"，调用方若在重发前重排了 JSON 键顺序
仍会被判迟到（实际无影响，只是不够宽松）；② 幂等只在 `SUCCEEDED` 上生效，
`FAILED` / `SKIPPED` 的重发仍报 `STALE_CLAIM`，人工重试要靠 `submit_human_action(retry_node)`。

## ISSUE-BUILD-BUDGET-FALSE-FAIL-1：编译预算小于真实编译时长，节点"假失败"

**现象。** bug 18599（`run_832e628a8d07443b`）：build 节点两次跑满 3600 秒被判
`BUILD_TIMEOUT`（`exit_code=124`、`duration_ms=3604000` / `3603000`），界面两格红；
但同一份 `build.log` 里 `grep -cE " error: |Error [0-9]+$"` 是 **0**，全是 GCC 的
`note:`（`parameter passing ... changed in GCC 7.1`、`variable tracking size limit
exceeded`）。核对远端：编译进程仍在正常推进（`arm-linux-gnueabi-gcc` → SDK →
`Building library libepdm`），最终 15:35 正常产出
`PicOS-9.7-...-S5860.bin`（179082774 字节，两次 `stat -c%s` 一致），日志末
`>>> Finished building s5860 on ...`。

即"节点红了，活其实在正常干"，产物还比节点结论晚出——用户第一反应是"编译失败了？"，
而实际什么都没坏。

**根因（两条叠加）。**

1. **预算不足。** `definitions/bug_fix.yaml` 的 build 节点 `timeout_sec: 3600`，
   `bugfix/capabilities/build.py` 的 `DEFAULT_TIMEOUT_SEC = 3600`。而 s5860 从零全量
   编译实测 **2~5 小时**（`ISSUE-BUILD-LONG-TASK-1` 已记录这个量级，但数字一直没改）。
   3600 秒必然落在"编译还在正常跑"的区间里，把节点判成 `BUILD_TIMEOUT`。
2. **服务器跑的是旧代码。** 决定性证据：Web 控制台进程与 MCP server 进程分别启动于
   2026-12-02 19:02 / 16:44，而"`BUILD_TIMEOUT` 不可自动重试"的修复 `5348214`
   提交于 2026-12-03 11:52。所以那次 run 里 `BUILD_TIMEOUT` 仍被判成可重试
   （`run_event` `seq=42 node.failed` 之后紧跟 `seq=43 node.retry_scheduled`），
   自动起了第二棵编译树——与 `ISSUE-BUILD-TIMEOUT-RETRY-1` 是同一类并发编译，
   只是因为进程没重启而绕过了该修复。

**修法。**

- `build.py`：`DEFAULT_TIMEOUT_SEC` 3600 → **21600**（6 小时，覆盖实测上界再留余量），
  注释写明依据。
- `definitions/bug_fix.yaml`：build 节点 `timeout_sec` 同步改 21600（定义里的值会盖掉
  默认值，两处必须一致）。
- `envfile.py` 的 `PARAM_SPECS` 与 `docs/CONFIG.md` / `.env.example`（由
  `tools/gen_env_docs.py` 生成）同步，否则 `test_generated_docs_are_up_to_date` 会红。
- 超时文案抽成 `_timeout_hint(seconds)`，明确写"**不要 retry**，等它自己产包后用
  `skip_node` 跳过本节点、从 deploy 继续"。实测人工第一反应就是点重试，然后撞
  `configure: error: could not determine arm-linux-gnueabi-ar interface`。

**用例。** `tests/unit/test_build_timeout_budget.py`（5 条）：默认预算 ≥5h、
定义与默认值一致、`BUILD_TIMEOUT` 在 `_NON_RETRYABLE_BUILD` 里、超时文案含
retry 提醒与 `skip_node`、文案保留实际耗时。

**变异验证。** ① `DEFAULT_TIMEOUT_SEC` 改回 3600 → 2 条红；② yaml 里改回 3600 →
`test_definition_build_node_matches_the_default` 红；均恢复后 5 passed。

**仍未覆盖。** 进程不重启这一环是运维动作，代码管不了；界面仍会显示"失败"格，
只是节点不会再在一个小时处假红。真正的判据改进（超时后探测远端编译是否仍在跑、
若在跑就长等而不判失败）需要 build 能力能访问远端进程表，留作后续。

## ISSUE-SKIP-STATUS-AMBIGUOUS-1：一个 SKIPPED 三种含义，界面上分不出来

**现象。** bug 18599 的 run 里，网页上 `reproduce`、`build_params`、`build`、
`verify_fix`（两次）都显示"跳过"，但它们是**三件完全不同的事**：

| 节点 | 实际情况 |
| --- | --- |
| `reproduce` / `build_params` | `when` 条件为假，引擎自己跳过；这次 run 本来就不需要它们 |
| `build` | 两次 3600s 超时失败后人工 `skip_node` 绕过；节点**没有产出**，deploy 是从"没包"的状态接着走的（包是人工另行产出后补上的） |
| `verify_fix` ×2 | 人工 `retry_node`：这两行历史被置 SKIPPED，同一节点后面**又跑了一次并成功** |

第三类最容易误读：用户看到 verify 节点标着"跳过"，实际它后来成功了。

**根因。** 三种来源写同一个 `NodeStatus.SKIPPED`：

- `engine.py` 的 `when` 分支调 `store.mark_node_skipped(...)`，`error` 是
  `{"code":"SKIPPED","message":"when 条件为假: ..."}`；
- `runtime.py` 的人工 `skip` / `retry` 都走 `store.reset_failed_node_run()`，
  只靠 `error.superseded_reason` 的**自由文本**区分（调用方可以自定义 reason，
  不可靠）；
- 前端 `index.html` 用 `lastByKey(nrs)` 取每个 node_key 最后一条记录，统一渲染
  `SKIPPED: "跳过"` 与 `.node.skip`（半透明 + 删除线）。

于是"重试被取代"也被划了一道删除线。

**修法。**

- `store.mark_node_skipped()` 增可选 `source`，`when` 跳过写 `source="when"`。
- `store.reset_failed_node_run()` 增 `kind`（默认 `"retry"`），落库为
  `error.superseded_kind`；`runtime.py` 的 skip 分支传 `kind="skip"`。
- `bugfix/api/app.py` 增 `_annotate_skip_kinds(run)`，在 `/api/runs` 与
  `/api/runs/{id}` 上为每条 SKIPPED 行派生 `skip_kind`
  ∈ `when` / `human_skip` / `superseded_retry` / `""`；老行（没有
  `superseded_kind`、只有 `superseded_by_human`）按 retry 解释，因为加这个字段前
  的 SKIPPED 全部来自 `reset_failed_node_run`。
- `index.html`：`nodeStatusZh(status, nr)` 按 `skip_kind` 显示
  「条件跳过」/「人工跳过」/「已重跑」，`superseded_retry` 用 `.node.superseded`
  中性色、**去掉删除线**，tooltip 分别解释。

**用例。** `tests/unit/test_skip_kind.py`（13 条：派生规则 7 条 + 落库 4 条 +
API 端到端 2 条）与 `tests/unit/test_skip_kind_ui.py`（5 条：文案映射、渲染签名、
两处调用点、样式类、tooltip）。

**变异验证。** ① `_annotate_skip_kinds` 直接 return → 8 条红；② `store` 不写
`superseded_kind` → 3 条红；③ `engine` 不传 `source` → 1 条红（这条最初**没红**，
因为派生逻辑有 message 前缀兜底，补了"落库必须带 `source`"的断言后才红）；
④ 前端去掉 `SKIP_KIND_ZH` 分支 → 1 条红；⑤ `superseded` 退回 `skip` 类 → 1 条红。
均恢复后分别 13 / 5 passed。

**仍未覆盖。** 列表接口的 `node_runs` 走同一函数，但现有用例只覆盖了详情页；
另外"跳过"的格子仍占位显示，没有在流程条上直接标出"绕过"与"重跑过"的视觉差异
（只换了文案与颜色）。

## ISSUE-REPORT-STEPS-1：第五节「自测过程」印的是脚本自己的摘要，不是设备会话

**现象。** bug 18599 的总结第五节长这样：

```
修复验证（verify_bug18599.py）
[prepare] connecting dut3
[state] dut4 ae1 -> Physical interface: ae1, Enabled, error-discard False, Physical link is Up
[trigger] dut4 set interface aggregate-ethernet ae1 family ethernet-switching vlan members 201
[rollback] dut4 delete interface aggregate-ethernet ae1 family ethernet-switching vlan members 201
```

读者看到的全是脚本**自己写的摘要行**，交换机实际回了什么——提示符、敲下去的命令、
`show interface aggregate-ethernet ae1` 的整段输出——一句都没有。用户要的恰恰是后者：
「我说的自测过程是在交换机上面输入输出的那些，而不是你自己写的相关验证的 python
脚本」（m01653）。

**根因。** 早期实现把「自测过程」定义成脚本按 `[prepare]/[state]/[trigger]/[rollback]`
前缀打的标签行（`test.py:extract_steps` 只认这几种正则），而 `lab.py` 的
`Dev.show()/config()` 只把原始回显写进 `self.log`，**从不 print**。两边一配合，
平台上能看到的就只有摘要。

**修法。**

- 用例脚本侧（`_bug18599/verify_bug18599.py`、`regress_bug18599.py` +
  `_bug21746/lab.py`）：`open_dev(name, echo=True)` 打开回显，`run()/show()/config()`
  在每次交互后把 `normalize()` 过的原文按
  `===== CLI SESSION <设备> =====` / `===== END CLI SESSION =====` 打到 stdout；
  `config(..., echo="brief")` 只丢 `The same value is set to node` 这类纯回执，
  铺配置时不会把报告刷满。脚本自己不再打 `[state]` 摘要。
- 平台侧：`extract_steps` 认这两个分隔符，产出
  `{"kind": "session", "device": <dev>, "text": <原文>}`；`_render_steps` 把会话渲染成
  带设备名的 ```` ```text <dev> ```` 代码块，`[tag]` 行与 `PASS CASE` 行仍按列表项输出。
  单段会话超过 60 行时截断并写明「已截断，完整内容见 test.log」，不静默丢。

**用例。** `tests/unit/test_summary_steps.py` 重写为 23 条，围绕会话块：
识别/设备名/正文保留 `Commit OK.`/超长截断/未闭合不吞后文/渲染成代码块（原文不能加
列表前缀）/第五节端到端能查到 `Physical link is Down(MLAG)`/缺少会话时的提示文案。

**变异验证。** ① `extract_steps` 不认会话块 → 6 条红；② `_render_steps` 把会话当普通
步骤 → 2 条红；③ 会话体过滤掉 `Commit OK.` → 1 条红；④ 超长会话静默截断 → 1 条红；
⑤ END 之后多吞一行 → 1 条红；⑥ session 步骤丢掉 `device` → 3 条红。
全部恢复后 23 passed。

**仍未覆盖。** 会话原文按行截断在 60 行，`show running-config` 这类整段输出仍要靠
产物里的 `test.log`；另外 `_render_steps` 只对 verify/regression 两个节点生效，
`reproduce` 节点的设备交互目前不进第五节。
## ISSUE-REPORT-STEPS-2：自测过程只认显式会话标记，老脚本一条都抽不出来

**位置** `bugfix/capabilities/test.py:extract_steps`（会话块识别）、
`bugfix/capabilities/summary.py:_render_steps`（渲染形态）。

**现象** ISSUE-REPORT-STEPS-1 修完、代码也提交了，用户第二天再看别的 run，第五节的
`### 自测过程` 仍然不存在。用户 m02476：「自测过程需要集成到工作流中，而不是单指这
一个 bug。昨天跑工作流的其他会话还是没有生成自测过程这个章节。」

查下来是两个独立原因叠加：

1. **跑着的服务是旧代码。** MCP server（PID 36732，2026-12-02 16:44 启动）与 Web 控制台
   （PID 30460，2026-12-02 19:02 启动）都启动于 `aee73ba`（12-03 17:57，「第五节给出
   自测过程」）与 `c32f06c`（12-03 18:42，「贴真实会话」）之前，从没重启过。Python 进程
   不会自己重新导入已加载的模块，所以 bug22236 在 12-04 02:05 生成的总结里连
   `### 自测过程` 这一行都没有——**代码是对的，跑的是旧的**。
2. **老脚本不打会话标记。** `extract_steps` 只认 `===== CLI SESSION <设备> =====`，
   而用户实际在跑的 `lab.py` 早期版本从不打印它。`run_503825e44d49464d`（bug 18531）、
   `run_37d58bbb9c544605`（bug 21746）的 `test.log` 里只有 `admin@dut3>` 这种提示符，
   一个标记都没有。**即使服务重启，这些日志也抽不出内容。**

**根因。** 第一版把「能否看到自测过程」的责任推给了写脚本的人：你得先学会打标记。
在真实环境里这条走不通——脚本是几天前写的，没人会为一个报告章节回头改脚本。

**修法。**

- `extract_steps` 增加提示符兜底（`_RE_DEVICE_PROMPT`）：日志里没有任何会话标记时，
  以 `admin@<设备>[>#]` 为锚点切段。打了标记就按标记切，**两者不并存**（否则显式标记
  的日志会被切成双份）。
- 切段规则：当前段里已经出现过「设备回显」（非提示符的非空行）时，下一条提示符才另起
  一段。连续几条 `set` 命令归为一段（否则铺 20 条配置就是 20 个碎块），`show` 拿到
  表格后下一条命令自然另起一段。
- 纯空提示符（无命令无回显）不记录，否则报告里全是只有 `admin@dut4#` 一行的块。
- `_render_steps` 按用户 m02439 / m02445 收紧形态：整节**只有一个** ```` ```text ```` 块，
  设备之间用 `----- <设备> -----` 分隔；CASE 清单、「合计 N 例」行、`[prepare]` 摘要行
  都不再进报告（判定在上一行已有，重复只会把设备交互挤走）。
- 整节 120 行封顶，但**保留头尾各一段**、只省略中间：开头是「改之前什么样」，结尾才是
  「改完什么样」，恰恰是判断修没修好的两个关键点。第一版直接截前面，实测 bug 22236 的
  日志被切在半截的 `show mlag domain 1` 表头，最终那条 `CONNECTING` 恰好被吃掉。
- 设备回显按 ``\r\n`` 切行后会「内容 / 空行 / 内容」相间，一个 30 行的 show 撑成 60 行。
  空行占比超过三分之一时整体删除（传输产物），否则只压成一个（真实分节）。

**用例。** `tests/unit/test_summary_steps.py` 从 23 条扩到 28 条，新增：无标记日志靠
提示符抽出会话、兜底不吞 `[state]`/`VERDICT`/`Total:`、空提示符不记录、有标记时不按
提示符重复切、单块渲染、按设备分节、CASE 与合计不进块、120 行封顶且**头尾都留**。

**变异验证。** ① 关掉提示符兜底 → 2 红；② 空提示符也记录 → 2 红；③ 切段不等回显 →
1 红；④ 遇脚本行不断段 → 1 红。全部恢复后 28 passed。

**仍未覆盖。** ① 服务进程重启这件事平台没有提示——改完代码、不重启，跑出来的还是旧
行为，用户只能靠自己发现（见 ISSUE-SERVICE-STALE-CODE-1）；② 提示符兜底假设设备提示
符形如 `admin@<名字>`，换成别的用户名（如 `root@switch`）需要改正则。

## ISSUE-SERVICE-STALE-CODE-1：改了代码没重启服务，跑出来的还是旧行为

**位置** `bugfix/__main__.py`（Web 控制台 `python -m bugfix --host ... --port ...`）、
`bugfix/mcp/server.py`（`python -m bugfix.mcp.server --transport stdio`）。

**现象** 12-03 提交了两版「第五节给出自测过程」的改动（`aee73ba`、`c32f06c`），12-04
凌晨跑 bug22236 的 run，生成的总结里**连 `### 自测过程` 标题都没有**。查进程启动时间：

```
MCP server  PID 36732  2026-12-02 16:44:12
Web 控制台  PID 30460  2026-12-02 19:02:23
aee73ba（引入 extract_steps + steps 字段）  2026-12-03 17:57:46
c32f06c（渲染真实会话）                      2026-12-03 18:42:07
```

两个常驻进程都启动于改动之前，从没重启。当时的 HEAD 是 `60081c0`（12-02 17:28），
`extract_steps` 根本不存在，`test.run` 的 outputs 里也没有 `steps` 字段——所以报告
渲染出来就是老样子。

**根因。** Python 进程只在启动时导入模块，之后改磁盘上的 `.py` 不会生效。
`bugfix.capabilities.load_all()` 在 import 时跑一次注册，`summary.py` 的函数对象也
在进程内存里。平台没有任何机制提示「你跑的是旧代码」。

更麻烦的是**证据链断裂**：run 的产物（artifacts 里的 `test.log`、`test_report.json`）
和报告都是旧进程写的，事后看产物只能确认「当时没输出 steps」，看不出原因是
「代码没这么写」还是「进程没重启」。这次是靠 `git log` 时间 + `Get-Process StartTime`
交叉比对才定位的。

**修法（已实施）。** `bugfix/codestamp.py` 提供「进程加载时刻 vs 磁盘代码 mtime」：

1. `code_stamp()` 返回 `loaded_at`（本模块 import 时刻，≈进程启动）、`code_mtime`
   （`bugfix/` 下所有 `.py` 的最大 mtime）、`git_head`、`stale`；`stale` 只在
   `code_mtime > loaded_at` 时为真，不依赖 git（部署目录可能不是仓库）。
2. 进程启动时 `__main__.py` 打一行 `代码版本：HEAD=… 进程启动=… 代码mtime=…`，
   stale 时追加 `log.warning`，把「重启服务后重跑才能拿到新逻辑」写清楚。
3. `/api/health` 增加 `code`（结构化）与 `code_stale_reason`；Web 控制台头部按它渲染
   一个胶囊：正常只显示 HEAD，stale 时标红写「⚠ 代码已更新未重启」并把两个时间放进
   hover —— 正好覆盖这次踩的坑，也不去打断正在跑的 run（自动 reload 的代价问题还在）。

**用例。** `tests/unit/test_codestamp.py`：`test_newer_code_on_disk_is_stale` 把
`_LOADED_AT` 挪到 2 小时前、再改一个 `.py`，断言 `stale is True` 且理由含「重启服务」；
`test_fresh_code_is_not_stale` 守反面、`test_pycache_does_not_count` 防止编一次字节码
就永久标红；`test_health_exposes_code_stamp` 断言 HTTP 层真的吐出 `code.stale`。

**变异验证。** 把 `"stale": mtime > _LOADED_AT,` 改成 `"stale": False,` →
`test_newer_code_on_disk_is_stale` 红；恢复后 5 passed。

**真机验证（这一步抓出了缓存缺陷）。** 起一份控制台 `python -m bugfix --host 127.0.0.1 --port 8099`，
确认启动日志里有 `HEAD=<sha> 进程启动=… 代码mtime=…`。随后对着同一个进程做：
往 `bugfix/codestamp.py` 追加一行 → 等 7 秒 → `curl /api/health`。

第一版这里是 **`stale=False`**：`code_stamp()` 把结果缓存在函数属性上且无 TTL，
页面每 5 秒轮询看到的永远是启动那一刻的结论，「改完代码该重启」永远不会亮 ——
功能等于没做。改成模块级 `_CACHE` + `_CACHE_TTL=5.0`（`_git_head` 单独 60s，它要 fork
子进程）后，同一步骤变成 `BEFORE stale=False / AFTER stale=True`，`code_stale_reason`
的文案是「进程加载的代码早于磁盘上的代码（进程 12:34:58，磁盘最新 12:36:01）」。
用例 `test_status_turns_stale_without_restarting` 守这条；把 TTL 判断去掉（改回无过期
缓存）→ 该用例红（`assert True is False`）。**单元测试全绿也不能替代这一跑**：
旧实现的 5 条用例都是 `recompute=True` 或新建进程，恰好绕过了缓存。

**仍未覆盖。** 自动重载（上面第 3 候选）没做：引擎同步跑在控制台进程里，reload 要
处理「正在跑的 run 不能被打断」，代价大于收益。当前策略是**暴露 + 由人决定时机**。

## ISSUE-REPORT-STEPS-3：重复的 `show running-config` 吃光自测过程配额，裁掉的正是证据

**位置** `bugfix/capabilities/summary.py:44 _render_steps()`（`_MAX_TOTAL_LINES`、
会话扁平化循环）。

**现象。** bug 22236 用新版 summary 重刷后，第五节确实出现了 `### 自测过程` 和设备
会话，但 455 行的总结里，会话块中间印的是：

```
（中间省略 675 行，完整输入输出见 test.log 产物）
```

被省略掉的恰好是 round 2 / round 3 的 `delete protocols mlag` → `rollback` →
`show mac-address table` 三段——而「连续三轮每轮都能恢复」这条结论就靠它们证明。

**根因。** 两件事叠加：

1. `verify_bug22236.py` 每轮都 `show running-config`，26 段会话里它出现 8 次，
   其中 **6 次一字不差**（每段 61 行，共 366 行）。同类重复还有 `show mlag
   domain 1`（5 次）、`show mac-address table`。
2. `_render_steps` 当时只有「总行数封顶 120 行」这一道闸，且**不做任何去重**，
   于是 795 行原始会话里 366 行是重复回显，配额被它们吃掉，
   真正会变的那几段反而被判为「中间」。

实测（两棵 test.log 现读，`extract_steps` 之后）：

```
verify  nr_f371d59068474779  steps 34  sessions 26  lines 616
regress nr_839575722417450f  steps 22  sessions 16  lines 179
合计 795 行；按整段文本去重后 495 行（阈值 30 行以上才判重，短会话不压）
```

**修法（已落地）。**

- `_MAX_TOTAL_LINES` 由 `120` 改为 `400`，注释写明「不替脚本决定哪些轮次值得看，
  只防病态输入」。
- 扁平化时按 `(设备, 整段文本)` 判重：命中则只保留命令行本身 + 一行
  `（与上面同一条命令的输出相同，省略 N 行）`；未命中整段展开。
  **必须比整段文本，不能只比命令名**——同一条 `show` 前后输出是会变的，
  按命令名判重会把真实变化一起丢掉。

改后同一份数据渲染出 **349 行、无「中间省略」**，只在重复处留 18 处省略说明。

**用例。** `tests/unit/test_summary_steps.py`：两条预算用例的输入从 `range(200)`
提到 `range(900)`、阈值断言改 `<410`；新增
`test_identical_session_output_is_shown_once`（三次同命令、两同变一：断言命令出现
3 次、含「与上面同一条命令的输出相同」、含变化后的 `members 200`）。
`pytest tests/unit/test_summary_steps.py` 29 passed；`pytest tests` 1077 passed。

**仍未覆盖。** 去重是**全等**判重，`show mac-address table` 这种「只差一行
Type/Age」的输出仍会整段重复贴出。要再省，得引入「列级差异高亮」或按命令
白名单只留头部 N 行——但那会削弱「原文可核」这条底线，本轮不做。

## ISSUE-SKIP-ATTEMPT-1 when 跳过的节点重入时撞 UNIQUE，整条 run 变 FAILED

- **现象**：run `run_f6586baa92cc4747`（bug 21899）人工把 `current_node` 退回 `analyze` 重跑后，run 立刻变成 `FAILED`，`GET /api/runs/{id}` 的 `error` 是：

  ```
  ADVANCE_FAILED: 后台推进连续失败 3 次，已停止重试：
  IntegrityError: UNIQUE constraint failed:
  node_run.run_id, node_run.node_key, node_run.iteration, node_run.attempt
  ```

  与 ISSUE-RETRY-ATTEMPT-1 的不同点：这次不是 `_execute` 的编号算法错，而是**跳过分支根本没走那套算法**。
- **根因**：`bugfix/engine/engine.py` 的 `advance()` 里，`when` 为假的分支自己建记录：

  ```python
  nr = self.store.create_node_run(run_id, nxt, self._iteration(run, node))
  ```

  `create_node_run` 的 `attempt` 默认值是 `0`（`bugfix/db/store.py:411`），于是每次重入该节点都写 `attempt=0`。第一次跳过留下 `att0/SKIPPED`，打回重跑再跳过时再写 `att0` —— 撞 `UNIQUE(run_id, node_key, iteration, attempt)`。

  `_execute()` 里已经改成 `max(已有 attempt)+1`（ISSUE-RETRY-ATTEMPT-1），但那个分支只覆盖「真正执行的节点」；`when` 跳过、`noop` 之外的跳过路径都在 `advance()` 里，看不到那行修复。事故里 `reproduce`（`needs_repro=false`）与 `build_params`（`build_command` 已直填）的 `when` 恒假，是唯一会重复跳过的节点，因此只要「打回重跑」就必踩。
- **修法**：把编号抽成 `Engine._next_attempt(run_id, node_key, iteration)`，`_execute()` 与 `when` 跳过分支共用；跳过分支改成

  ```python
  nr = self.store.create_node_run(
      run_id, nxt, self._iteration(run, node),
      self._next_attempt(run_id, nxt, self._iteration(run, node)),
  )
  ```

  不用 `except IntegrityError` 兜：编号错了就该按编号错来修，兜住只会把「卡死失败」换成「静默跳过」。
- **用例**：`tests/unit/test_retry_attempt.py::test_when_skip_reentry_does_not_reuse_attempt_zero` —— 跑一遍（`work` att0 + `guard` 跳过 att0），把 run 转回 `RUNNING`、指针退到起点，再跑一遍；断言 `guard` 的 attempt 是 `[0, 1]` 且两条都是 `SKIPPED`。
- **变异验证**：把跳过分支改回 `create_node_run(run_id, nxt, iteration)` → 该用例红（`sqlite3.IntegrityError: UNIQUE constraint failed`，`bugfix/db/store.py:417`）；恢复后 5 passed。全量 1174 passed。
- **已知未覆盖**：只验证了 `when` 跳过这一条路径。人工 `skip_node`（`_resume_after`）与 `noop` 节点重入仍靠调用方传 `attempt`，没有专门的重复跳过用例；若未来再加「同一节点可多次跳过」的路径，需要同样接 `_next_attempt`。

## ISSUE-TICK-SILENT-1：`tick()` 把不可恢复的写库错误当成抖动，run 永远转圈

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:984`（`tick`）、`:54`（`DEFAULT_MAX_ADVANCE_FAILURES`）、`:1013`（`_record_advance_failure`）、`:1065`（`_max_advance_failures`） |
| 严重度 | 高（run 表现为「运行中」永不结束，错误只留在被托管进程的日志里，用户看不到） |
| 发现者 | lead（`ISSUE-RETRY-ATTEMPT-1` 事故复盘时提出） |
| 状态 | **已修复** |

**现象**：`ISSUE-RETRY-ATTEMPT-1` 的现场是 `sqlite3.IntegrityError: UNIQUE
constraint failed: node_run...` 每 5 秒刷同一条栈，run 一直停在 `RUNNING`。
原实现里 `tick()` 捕获任何异常后只 `log.exception` 然后进入下一轮——这等于把
「这次写库失败」和「这个 run 该结束」混为一谈：前者可重试，后者不可。症状于是
从「报错」变成「永远转圈」，而日志在被托管的后台进程里。

**修法**（`bugfix/runtime.py:1000-1008`）：

```python
for run in self.store.list_runs(status=RunStatus.RUNNING, limit=50):
    run_id = run["id"]
    try:
        outcomes.append(self.advance_run(run_id))
    except Exception as exc:  # noqa: BLE001 - 失败计数要接住全部
        log.exception("推进 run %s 失败", run_id)
        self._record_advance_failure(run_id, exc)
    else:
        self._clear_advance_failures(run_id)
```

- `_record_advance_failure` 按 `run_id` 累加，到上限后先 `release_run_devices`
  再 `set_run_status(..., RunStatus.FAILED, error={"code": "ADVANCE_FAILED", ...},
  finish_reason="advance_failed")`，`attempts` 与异常类名一并写进事件。
- **阈值取 3 而不是 1**（`bugfix/runtime.py:44-53` 注释原文）：单次失败可能是
  SQLite 忙等超时之类的瞬时抖动，一次就判死会误杀本来能自己恢复的 run；
  3 次 × 默认 5 秒心跳 = 15 秒，比把一条 run 挂着转一晚上要好得多。
- **只数次数，不做「哪些异常可恢复」的知识判断**（`:1014-1019`）：那需要维护
  一份永远不全的白名单，漏一个就等于没兜住。异常原文写进 `error_json`，
  下次能在界面直接看到 `IntegrityError: ...`。

**用例**：`tests/unit/test_tick_resilience.py` 6 例——
`test_a_single_failure_does_not_kill_the_run`、
`test_persistent_failure_marks_the_run_failed`（断言 `error.code == "ADVANCE_FAILED"`
且 `finish_reason == "advance_failed"`）、`test_a_success_resets_the_failure_counter`、
`test_limit_is_configurable_by_env`、`test_bogus_limit_falls_back_to_one_not_zero`
（环境变量写成 `0` 或垃圾值时按 `max(1, ...)` 取，不会变成「永不止损」）、
`test_device_locks_are_released_when_giving_up`。

**仍未覆盖**：方向相反的那个次生问题由 `ISSUE-DUAL-DRIVER-1` 单独记——两个进程
同时推进同一个 run 时，节点会真的被执行两遍（设备锁挡得住写冲突，读类能力会
重复跑）。

## ISSUE-AMEND-ORDER-1：`amend` 必须先改输入再重跑，顺序反了等于用旧参数演一遍

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py:795`（`submit_human_action`）、`:819-826`（amend 分支）、`:853`（`amend_inputs`）、`:918`（`_rewind_to`） |
| 严重度 | 中（顺序写错不报错，只是修复看起来没生效，而且把同一个失败重演了一次） |
| 发现者 | lead（实现 `ISSUE-PROVIDE-INFO-EMPTY-1` 时） |
| 状态 | **已按正确顺序实现**（本条记录「为什么顺序不能交换」，防止后人重构时调换） |

**根因**：`amend` 想做的事是「改参数 + 让失败节点重跑」。这两件事有依赖：
重跑读的是 `run["bug_input"]` 的当前值。若先 `reset_failed_node_run` +
`_rewind_to` 再 `amend_inputs`，节点会在改之前就开跑，拿到的还是导致失败的那
份参数——真实事故里 `source_url` 指向一个不存在的文件名，先重跑等于把同一个
`404` 再演一次，而且这次失败会被写成「改完之后仍然失败」，比没改更误导。

**当前顺序**（`bugfix/runtime.py:819-826`）：

```python
amended = self.amend_inputs(run_id, patch, reason=reason, actor=actor)
reset = self.store.reset_failed_node_run(run_id)
if reset:
    self._rewind_to(run_id, reset["node_key"])
outcome = self.resume_run(run_id)
```

**用例**：`tests/unit/test_human_amend.py::test_amend_action_reruns_the_failed_node`
（:136）——失败节点记录自己看到的参数，断言重跑那次拿到的是
`"http://h/real.bin"`（补丁里的新值）而不是原值。

**与 `ISSUE-PROVIDE-INFO-EMPTY-1` 的关系**：那条记的是「`provide_info` 动作
本身是空的」，本条记的是「补上动作之后，两步的顺序不能反」。修法落在同一段
代码里，所以两条互相引用。

**仍未覆盖**：`amend_inputs` 是浅合并，嵌套 dict 只换整块不递归。当前 schema 里
没有嵌套对象参数，所以没有影响；若将来加 `targets` 这类结构化字段，需要先
确认合并语义再动。

## ISSUE-ENV-EVAL-1：环境变量不能在模块级求值，否则 `load_env_files()` 之后全不生效

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/envfile.py:28-30`（规则原文）、`:314`；`bugfix/remotepaths.py:72-73`；`bugfix/capabilities/net.py:68-69` |
| 严重度 | 中（症状是「改了 `.env` 却毫无变化」，排查方向会跑到配置解析上去） |
| 发现者 | lead |
| 状态 | **全仓已遵守**（`grep -rn '^[A-Z_]* = env_' bugfix/` 零命中），本条保留为约定 + 反例代价 |

**规则原文**（`bugfix/envfile.py:28-30`）：

> **每次调用都读环境变量**，不要在模块级写 ``X = env_int(...)``：模块级只在
> import 时求值一次，之后 ``load_env_files()`` 再改环境就不生效了，测试也没法
> 逐例覆盖。

`bugfix/envfile.py:314` 的小标题是同一句：「类型化读取（每次调用都读
`os.environ`，不要在模块级缓存）」。

**反例代价**：环境开关如果写成模块级常量，`bugfix env` 这类「先 import 再加载
`.env`」的路径会全部失效，而且不报错——只是行为与 `.env` 对不上。现有调用点
都写在函数体里：`bugfix/runtime.py:422`（`BUGFIX_RUN_LOCK_TTL_SEC`）、`:726`
（`BUGFIX_RUN_LOCK_WAIT_SEC`）、`:763`（`BUGFIX_MAX_LEASE_EXPIRIES`）、`:1071`
（`BUGFIX_MAX_ADVANCE_FAILURES`）。

**为什么记成 ISSUE 而不是只写一句注释**：这条约定被违反后**没有任何测试会红**，
只能靠 review 发现。它属于「静默失效」型缺陷，必须出现在清单里才会被新加入
的人看到——`bugfix/runtime.py:1068-1069` 的 docstring 就是这样反过来引用本条的。

**仍未覆盖**：没有静态检查挡住这种写法。`env_int`/`env_str` 若改成返回「惰性
取值对象」，能在类型层面杜绝，但那会让所有调用点从 `x = env_int(...)` 变成
`x.get()`，改动面比收益大，本轮不做。

## ISSUE-GIT-BRANCH-1：修复分支名不能带 `/`，否则 pica8 的 `build.sh` 拼出的产物路径不存在

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/git.py:120`（`_branch_safe`）、`:434`（worktree 路径）、`:440`（分支名） |
| 严重度 | 高（编译跑几小时后才在 `cp` 那一步失败，且报错指向文件不存在，不指向分支名） |
| 发现者 | lead |
| 状态 | **已修复**（`1999bdf`：`bugfix/{run_id}` → `bugfix-{run_id}`，并加 `_branch_safe`） |

**根因**：pica8 的 `build.sh` 用 `git rev-parse --abbrev-ref HEAD` 直接拼镜像名
（`build.sh:483` 的 `PICOS_IMAGE=PICOS_IMAGE=PicOS-${RELEASE}...`），而
`build.sh:129` 的 `RELEASE` 会把分支名整个带进去。分支名写成 `bugfix/run_xxx`
时，产物路径变成 `build/PicOS-x.y-bugfix/run_xxx` 这种**父目录不存在**的位置，
`cp` 直接失败；紧接着 `build/*.bin` 的 glob 也匹配不到任何东西，于是表现为
「编译成功但找不到产物」。

**修法**（`bugfix/capabilities/git.py:120-122`）：

```python
def _branch_safe(run_id: str) -> str:
    cleaned = "".join(c if (c.isalnum() or c in "-_") else "-" for c in run_id)
    return cleaned.strip("-") or "run"
```

`branch = f"bugfix-{_branch_safe(run_id)}"`（`:440`），worktree 目录名
`bugfix-<safe>`（`:434`）与分支名保持一致。参照
`docs/V2_ARCH_ISOLATION_PLAN.md` §3。

**用例**：`tests/unit/test_capabilities_a.py:203` 断言
`result.outputs["branch"] == "bugfix-run1"`（run_id 为 `run1` 时的实际值）。

**仍未覆盖**：`_branch_safe` 会丢掉 `run_id` 里的非 ASCII 字符与 `/`，两个
run_id 只有在「去掉这些字符后完全相同」时才会撞同一个分支名。run_id 是
`run_<16 hex>` 形状，实际不会发生；若将来允许用户自定义 run_id，需要加哈希
后缀去重。

## ISSUE-SUITE-ALIAS-1：回归套件不设默认值——猜一个名字只会让错因指向环境

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/intake.py:243-248`；`bugfix/capabilities/test.py:541`（`MISSING_SUITE`） |
| 严重度 | 低（不设默认值时行为明确；设了错默认值才会浪费一轮排查） |
| 发现者 | lead |
| 状态 | **已按「不给默认值」实现**（本条记录取舍，防止后人「补全」成 `smoke`） |

**规则原文**（`bugfix/capabilities/intake.py:243-246`）：

> 回归套件不设默认值：平台没有「套件名 → 命令」的映射表，凭空填
> ``"smoke"`` 只会让 ``test.run`` 把它当命令下发、拿 exit 127 回来，
> 错因指向「环境里没有 smoke 这个程序」而不是「你没配回归命令」。
> 缺省时保持 ``None``，由 ``test.run`` 报 ``MISSING_SUITE``。

**两种做法的代价**：

| 做法 | 缺省时的表现 |
| --- | --- |
| 给默认 `"smoke"` | `test.run` 把 `smoke` 当命令执行 → `exit 127 command not found`，人以为是机器缺工具 |
| 保持 `None`（现行） | `test.run` 抛 `MISSING_SUITE`，文案「`test.run` 需要 `params.suite`（测试命令）；命令必须来自节点参数」，`retryable=False` |

**用例**：`tests/unit/test_input_defaults.py:54` 的
`test_defaults_land_in_bug_input`（`:65` 断言 `"regression_suite" not in bi`）
与 `:68` 的 `test_defaults_are_visible_through_interpolation`
（`:83` 断言 `interpolate(regression["suite"], scope) is None`）。

**仍未覆盖**：平台确实没有「套件名 → 命令」的映射表，每次都要调用方写完整
命令。若将来要做套件别名，应该做成 schema 里一个显式的人写映射，而不是写死
在代码里的默认值。

## ISSUE-WORKTREE-REUSE-1：同一个 bug 每开一次 run 就新建一棵 worktree，7.6G 编译缓存全丢

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/git.py:436-447`（`workspace_key` 与 `wt_name`）、`definitions/bug_fix.yaml` 的 `prepare_repo` |
| 严重度 | 中高（不报错，但每一轮「分析↔复现」循环都要重编 3~4 小时） |
| 发现者 | 用户 |
| 状态 | **已修复**（`workspace_key` 入参 + 复用时的脏状态上报） |

**现象**：同一张 bug 单要跑几遍（分析→复现→改码→验证，中途还可能人工 retry
或整个 run 重开），每遍都得到一棵全新的 worktree。而 pica8 的 `build/` 目录是
7.6G 的增量编译缓存（`docs/V2_ARCH_ISOLATION_PLAN.md` §5.1、
`ISSUE-BUILD-LONG-TASK-1`），新树等于把这份缓存清零，每轮从头再编 3~4 小时。

**根因**：worktree 名与分支名都取自 `run_id`：

```python
wt_name = f"bugfix-{_branch_safe(run_id)}"
workspace = posixpath.join(repo, str(root).strip("/"), wt_name)
branch = f"bugfix-{_branch_safe(run_id)}"
```

`run_id` 每次 `create_run` 都是新值，所以「同源检测」（`merge-base --is-ancestor
<base_commit> HEAD`，失败报 `WORKSPACE_BASE_MISMATCH`）与「复用分支」（`reused`）
这两套机制**都在，但永远命中不到**——它们等的是一个稳定的名字。

**为什么不在平台里自己拼 bug 号**：`run` 作用域里没有 `bug_id`（它在 `inputs`
里），而「这是第几遍」也没有现成的 run 级计数器（`iteration`/`attempt` 挂在
`node_run` 上）。平台自己猜编号，最坏的结果是两次 run 悄悄撞进同一棵树、还都
以为自己在干净的基线上跑。所以编号交给调用方显式给。

**修法**：新增可选入参 `workspace_key`（`schemas/bug_fix_input.json`、
`bugfix/capabilities/intake.py` 的 `_OPTIONAL_STRINGS`、
`definitions/bug_fix.yaml` 的 `prepare_repo` 三处同步）：

```python
workspace_key = str(params.get("workspace_key") or "").strip()
key = _branch_safe(workspace_key or run_id)
```

约定值形如 `21422-v1`（bug 号 + 该 bug 的第几个版本）。不传则退回 `run_id`，
行为与修复前完全一致。分支名仍走 `_branch_safe`（只留字母数字与 `-_`），
不能带 `/`，原因见 `ISSUE-GIT-BRANCH-1`。

**配套：复用时的脏树要报出来**。复用意味着上一轮的未提交改动还在树里——
这正是复用想要的效果（保住缓存与已改代码），但下游 `collect_diff` 会把这些
改动一并算进本轮的 diff，补丁里就混进了别人的修改而没人察觉。所以复用后多跑
一次 `git status --porcelain`，把 `workspace_dirty` 放进 outputs 并写进 summary：

```python
workspace_dirty = False
if reused:
    wst = _git_in(runner, workspace, "status --porcelain=v1", timeout=timeout)
    if wst.ok:
        workspace_dirty = bool([ln for ln in wst.stdout.splitlines() if ln.strip()])
```

**用例**：`tests/unit/test_capabilities_a.py` 三条——
`test_git_prepare_workspace_uses_workspace_key`（目录/分支都取 key）、
`test_git_prepare_workspace_reuse_is_stable_across_run_ids`（换 run_id 同 key
→ `reused=True` 且不发 `worktree add`）、
`test_git_prepare_workspace_reports_reused_dirty_tree`（脏树 → `workspace_dirty=True`）。
变异验证：把 `key = _branch_safe(workspace_key or run_id)` 改回
`_branch_safe(run_id)`，三条全红。

**仍未覆盖**：一个 key 被两个不同 bug 复用时平台不会察觉（号码是人给的约定，
平台没有 bug 号可比对）。要防这个得先让 `bug_id` 进 run 作用域，属于输入模型
的改动，不在本轮。

## ISSUE-PICA8-MULTI-ARCH-1：一份代码只能编一个架构，而平台只会往同一个目录里编

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/git.py`（`_resolve_repo` / `_inplace`）、`bugfix/engine/engine.py`（`_resource_lock_id`）、`definitions/bug_fix.yaml` 的 `prepare_repo` / `build` |
| 严重度 | 高（编错架构的包刷进设备等于变砖；两个 run 共用一棵树则互相踩 `.o`） |
| 发现者 | 用户 |
| 状态 | **已修复**（arch 选目录 + inplace 模式 + `build-dir` 独占锁） |

**现象**：pica8 的 `build/` 下 `frr` / `gnmi` / `gnmi-frr` / `pcre2` **不按架构分子目录**，
两个架构在同一棵树里编译会互相踩 `.o`，报 `file format not recognized`
（`docs/V2_ARCH_ISOLATION_PLAN.md` §4.1）。而修复前的平台只有一条路：
`definitions/bug_fix.yaml` 的 `repo: "{{ inputs.repo }}"`，不给就在
`code_linux.workdir` 上干活——**所有架构抢同一个目录**。

**为什么不能靠 worktree 隔离**：worktree 里没有 `build/`（被 `.gitignore` 排除），
那是 7.6G 的增量缓存，每次从零编 3~4 小时；子模块在 worktree 里也是空目录，
`build.sh` 的 `cd linux` 会向上找到主仓库并改坏它的 refspec
（`ISSUE-WORKTREE-SUBMODULE-1`、`ISSUE-WORKTREE-REUSE-1`）。

**修法三段**（全部平台侧，不改 pica8 构建脚本——用户 2026-11-25 明确禁止）：

1. **按 arch 选目录**。`target.extra.repo_by_arch` 存 `arch → 专属代码目录`
   （真实内网路径不能进仓库，`tools/check_no_internal_ids.py` 会拦，所以只能放
   gitignored 的 `definitions/targets.local.yaml`）。优先级：
   显式 `repo` > `arch` 查表 > `ctx.workdir`。**查不到表项不回落 workdir**，
   直接 `ARCH_REPO_UNMAPPED`——回落就是给 arm 的 bug 编 x86h 的包。
2. **inplace 模式**。`mode: auto`（默认）的判据是 `repo_source == "arch_map"`
   而不是目录名：走了 arch 映射说明这是「一架构一份代码」那套目录，只有它必须
   inplace；显式给 repo 的普通仓库仍开 worktree，行为不变。inplace 只读
   `rev-parse --abbrev-ref HEAD` 取分支，detached 报 `DETACHED_HEAD`；脏目录默认
   只上报 `pre_dirty_files`（inplace 目录天然被上一轮 attempt 占着，硬拦会让重试
   无法进行），`strict_clean: true` 才 `INPLACE_REPO_DIRTY`。
3. **编译目录是一份独占资源**。`build` 节点加 `resource_lock: build-dir`，引擎按
   `build-dir:{arch}:{workdir}` 生成锁 id，复用 `store.acquire_device` 那套（不再
   新造机制）。不同架构天然并行，同架构互斥——对上用户「一般不会同时解多个 bug，
   但仍要一把锁做防御」。抢不到立刻 `DEVICE_BUSY`，不排队。

**边界**：`arch` 的取值在 `git.py` 里是 `ARCHITECTURES = ("x86", "x86h", "arm", "mips")`；
`intake.py` 对未知 arch **只警告不失败**（老输入不该被卡住），真正编的时候由
`_resolve_repo` 报错——错在「该编的时候」，不在「登记的时候」。

**用例**：`tests/unit/test_capabilities_a.py` 五条（按 arch 取目录且 `mode=="inplace"`、
unmapped 不回落且 `runner.calls == []`、显式 repo 优先并警告、无 arch 用 workdir、
YAML 三分支插值）；`tests/unit/test_resource_lock.py` 七条（同步持锁/还锁、不同 arch
并行、同目录互斥、未知 kind、缺 workdir、后台提交前抢锁且 `external["lock_id"]`
落库、回探续租+结束释放）；`tests/integration/test_e2e.py` 放宽为
`>= {"dut2"}` 并断言存在 `build-dir:` 前缀锁。

**仍未覆盖**：arch 从设备自动推断依赖 `resolve_device` 的 `output.device.arch`，
该字段在拓扑库里未必有值；取不到时 `arch` 为空串、退回 `ctx.workdir`（老行为），
此时没有「编错架构」保护，只能靠人显式传 `arch`。

## ISSUE-BUILD-ENV-LOST-1：`runner.run(env=...)` 改不到真正跑编译的那层 shell

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/_bgjob.py` 的 `_script()` / `start_job()` |
| 严重度 | 中（不报错，但 ccache / MAKEFLAGS 这类开关静默失效，白等 3~4 小时） |
| 发现者 | lead（#5 编译提速取证时发现） |
| 状态 | **已修复**（`env` 进脚本体内 `export`，并随 handle 落库） |

**现象**：`build.run` 早就支持 `params.env`（`bugfix/capabilities/build.py`
`env_raw = params.get("env")` → `runner.run(..., env=env)`），但后台编译走的是
`setsid nohup bash -c <script>`，`runner.run(env=...)` 改的是**平台本地子进程**的
环境，脚本真正执行的进程拿不到。更深一层：目标是远程机或容器时还要再穿一层
ssh 与 `bash -lc`，而 `/etc/profile` 会把 `PATH` 重置成默认值——实测
`docker exec -e PATH=/usr/lib/ccache:... bash -lc 'echo $PATH'` 打出来就是
`/usr/local/bin:/usr/bin:/bin`。

**修法**：`_script()` 在脚本体内逐行 `export KEY=<shlex.quote(value)>`（先落 pid、
再 export、再 `cd`），`start_job()` 把 `env` 一并写进 handle，重启后回探用同一份。
值必须走 `shlex.quote` 单引号，否则命令里的 `$VAR` 与空格会被提前展开。

**验证**：`tests/unit/` 里 build 相关用例覆盖 `env` 透传到脚本体；本机跑
`docker exec -e MAKEFLAGS=-j40 -e CCACHE_DIR=...` 确认 `-e` 能存活、`bash -lc`
不会把它吃掉。

## ISSUE-REPORT-INITIAL-CONFIG-1：报告只有自测过程，没有「自测开始前设备是什么样」

| 项 | 内容 |
| --- | --- |
| 位置 | `definitions/bug_fix.yaml`（新增 `capture_initial_config`）、`bugfix/engine/engine.py`（`_on_failure` 的 `continue` 分支） |
| 严重度 | 中（报告读起来像「改完就好了」；现场被 deploy 刷过，事后无法还原基线） |
| 发现者 | lead（用户 m01529 第 9 条） |
| 状态 | **已实现**（新增只读节点 + 引擎 `on_exhausted: continue` + 两处渲染） |

**现象**：整条定义里有 16 个节点，**没有任何一个接 `switch.picos`**。报告第五节
只有「自测过程」，读者只能从过程里的 `show` 反推自测开始前的配置；而 deploy
已经把设备刷成新镜像，事后不可追溯。

**为什么不是「再加一个能力节点」这么简单**：抓基线失败的原因通常是环境问题
（设备没填、ssh 不通、重启中），不是缺陷本身。按默认的 `on_exhausted:
pause_for_human`，一次连不上就把整条 run 停在等人——为了一个「有更好、没有也
能交付」的产物付出这种代价不合适。所以需要引擎真的支持 `continue`。

**修法**（三处，缺一处就不成立）：

1. `definitions/bug_fix.yaml`：在 `deploy` 与 `verify_fix` 之间插入
   `capture_initial_config`，`capability: switch.picos`，`on_exhausted: continue`，
   只发 `show | display set`，`snapshot: false`。`when` 判的是
   `nodes.resolve_device.output.mgmt_ip != null or inputs.device_host != null`——
   判 `inputs.device` 会漏掉「只给了地址」的输入，也会让纯解析失败的 run 白连一次。
2. `bugfix/engine/engine.py` 的 `_on_failure`：`on_exhausted == "continue"` 时
   **保持节点 FAILED**（报告要能区分「取不到」与「取到了但为空」），只记
   `node.continued_on_failure` 事件，然后 `_set_current` 按线性顺序前进。不能用
   `_advance_pc`：该节点若落在循环体末尾，伪造成「循环体走完」会回跳入口
   （与 `when` 跳过同一个坑，见 `ISSUE-SKIP-ATTEMPT-1`）。
3. `bugfix/engine/engine.py` 的 `_poll_external`：`_on_failure` 返回 None 有两种
   含义（「可重试，重投」与「continue 已放行」），必须看指针有没有过本节点来
   分流。少了这一步，后台节点走 continue 会回头再提交一份，超过 `max_attempts`
   后无限重投。

渲染侧：`bugfix/capabilities/summary.py` 新增 `_render_initial_config()`
（`### 初始配置` 排在 `### 自测过程` 之前，超 200 行截断并指向产物）；
`report/bug_fix.md` 新增 `### 7.1 初始配置`，原 7.1/7.2 顺延为 7.2/7.3。
取不到时**不**写空白，写「缺失 + 需要补充什么」。

**验证**：`tests/unit/test_continue_on_failure.py`（5 例：run 不被拦住、节点仍是
FAILED、事件留痕、`when` 为假仍然跳过、后台节点不重复提交；把
`_poll_external` 的分流改写成 `if False and ...` 后该例立刻失败，证明断言有效）；
`tests/integration/test_e2e.py` 端到端断言初始配置进了两份报告且排在自测过程前。

## ISSUE-BUILD-PARALLEL-1：并行度配了不生效——`-j8` 被子 make 压回，且 export 进不了容器

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/build.py`（`_resolve_env` / `_apply_docker_env`）、`definitions/bug_fix.yaml` 的 `build` 节点、`schemas/bug_fix_input.json` |
| 严重度 | 中（不报错；40 核机器按 8 核跑，一次全量编译多花几小时） |
| 发现者 | lead（用户 m01529 第 5 条） |
| 状态 | **已实现**（`build_jobs` / `build_env` / `docker_env` 三个输入 + 容器 `-e` 自动注入） |

**现象**：编译机容器 `nproc` 是 40，实际编译长时间只有一个子任务在跑。

**两个独立成因**（实测，均在编译机上）：

1. `os-dev/Makefile` 在 kernel、SDK、EPDM 三处子树里**硬编码 `-j8`**。顶层
   `make -j40` 时子 make 会把 jobserver 压回 8，日志里是
   `make[1]: warning: -j8 forced in submake: resetting jobserver mode.`——
   这条 warning 混在几万行日志中间，很容易漏掉。
2. 平台这边即使 `export MAKEFLAGS=-j40`，也只改了**宿主机**那一层 shell。
   构建命令是 `docker exec … bash -lc './build.sh s5860'`，`docker exec` 不继承
   宿主环境，容器里 `$MAKEFLAGS` 是空的（`docker exec c1 bash -c 'echo
   "$MAKEFLAGS"'` 输出空行）。

**修法的分工**：成因 1 属于 pica8 仓库，本地改 `Makefile` 不提交，平台管不了；
成因 2 平台能兜住。

- `_resolve_env(params)`：`jobs>0` 时合成 `MAKEFLAGS=-jN`；显式 `env` 里已给
  `MAKEFLAGS` 时以它为准（人要写 `--output-sync=target` 这类组合不能被覆盖）。
- `_apply_docker_env(ctx, commands, env, mode)`：给命令里的 `docker exec` /
  `docker run` 补**不带值**的 `-e KEY`（不带值 = 从当前环境继承，正好接住
  `_bgjob._script` 里的 `export`）。已有 `-e KEY` / `--env KEY` / `--env=KEY` /
  `-eKEY=` 任一形态就跳过，不重复插。`docker_env: off` 时不改命令，但缺 `-e`
  时告警——「配了不生效」必须有人说一句。
- 不改用户命令的其余部分：命令形态任意（`-u`/`-w`/`--env-file` 都可能出现），
  往里塞参数迟早塞坏，只在 `docker exec|run` 之后插。

**为什么探不到就得告警而不是静默**：这个缺陷的形态是「什么都不报，只是慢」。
如果平台只是把 `env` 塞给 `runner.run`，人得到的反馈是「配了、跑了、还是慢」，
无从判断是没生效还是真的只快了 10%。

**验证**：`tests/unit/test_build_parallel_env.py`（19 例：jobs→MAKEFLAGS、
显式 MAKEFLAGS 优先、非法 `jobs` 当没给、`docker exec`/`docker run` 注入、
四种已有 `-e` 形态不重复插、`off` 模式告警、空 env 不动命令、非法变量名不注入、
`_bgjob._script` 真的 `export`、定义与 schema 三处接线齐全）。全量 1222 passed。

**仍未解决**：`Makefile` 的三处 `-j8`。要改 pica8 仓库，且改了会影响所有用它
的构建（含 CI），不在平台侧能动的范围内。

## ISSUE-API-SCHEMA-1：新建运行只能手写 JSON，41 个字段靠记忆

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/runtime.py`（`input_schema`）、`bugfix/api/app.py`（`/api/input-schema`）、`bugfix/api/static/index.html`（表单/JSON 双模式） |
| 严重度 | 中（不报错，但建一个 run 要把字段名和类型手抄一遍；抄错要到 `create_run` 才被拒） |
| 发现者 | lead（用户 m01529 第 4 条） |
| 状态 | **已实现**（schema 端点 + schema 驱动的表单，JSON 模式保留） |

**现象**：新建运行是一个 `textarea`，默认值就一行
`{"bug_id": "22012", "title": "", "description": ""}`。而 `bug_fix` 定义的
`inputs_schema` 有 **41 个字段**，其中 `arch`（`enum` + nullable）、
`build_jobs`（带 `minimum` 的 integer）、`build_env`（object）、
`docker_env`（enum）、`preflight_busy`（enum）这些光看字段名猜不出合法值。
平台**一直在校验**这份 schema（`Runtime._validate_input`），但校验结果只在
创建失败时以一句 `bug_input 不符合 … 的 inputs_schema` 出现。

**修法**：

1. `Runtime.input_schema(def_id)`——只读访问器，走既有的 `_schema_of`
   （同一套文件定位规则：cwd / 定义目录父级 / 定义目录）。不校验、不补
   `default`、不碰任何状态。
2. `GET /api/input-schema?def_id=`：返回
   `{def_id, schema, has_schema}`。定义不存在 → 404 并带上定义 id（静默返回
   空 schema 会让前端显示「0 个字段」，看起来像定义写坏了）。
3. 页面：`表单 / JSON` 两个标签页共用同一份 `bug_input`。表单按
   `properties` 生成控件（`enum`→select、`boolean`→select、`integer`/`number`
   →number、`array`/`object`→JSON textarea、其余→text），`required` 标 `*`，
   `description` 做提示。切 JSON 时 `JSON.stringify(values)` 搬过去，切回表单时
   解析回来重绘——「看着表单、改在 JSON」不丢字段。JSON 解析不过就不切，留在
   JSON 模式报错。
4. 定义没有 `inputs_schema`（如测试里的 `noop` 定义）时，表单页禁用、只剩
   JSON——旧定义不必为了这个界面改。

**为什么保留 JSON 模式**：schema 是子集校验器（`validate_schema` 只认
type/properties/required/items/enum/const/oneOf/minimum/maximum/minLength/
maxLength），`additionalProperties` 为真时 `bug_input` 可以带 schema 里没有的
字段——`extra` 这类「平台原样转交」的用法正是靠它。只给表单就把它关死了。

**验证**：`tests/unit/test_api_input_schema.py`（5 例：端点交出原件、无 schema
返回空、未知定义 404、缺省用默认定义、页面结构与两种模式的搬运逻辑都在）；
另用 `node --check` 过了页面脚本语法，并把表单生成器接真实
`schemas/bug_fix_input.json` 跑了一遍无 DOM 校验（41 个字段全部生成：
27 text / 5 textarea / 6 select / 3 number；必填缺失能报出来；integer 与 array
的取值回环正确）。全量 1228 passed。

**仍未解决**：字段没有分组（41 个字段平铺，靠 `description` 区分用途）。
按 `bug_id`/`repo`/`device`/`build`/`deploy` 分组需要在 schema 里加自定义标注，
而 `schemas/bug_fix_input.json` 是校验器与前端共用的原件，加私有键要先确认
`validate_schema` 不会把它当非法字段——留待下一轮。

## ISSUE-GIT-LOCAL-COMMIT-1：修复分支不从问题分支迁出，改完的东西也永远留在工作区

| 项 | 内容 |
| --- | --- |
| 位置 | `bugfix/capabilities/git.py`（`GitPrepareWorkspaceCapability` 的 `branch_mode`、新增 `GitCommitCapability`、`_resolve_branch_base`）、`definitions/bug_fix.yaml`（`prepare_repo` 参数 + 新 `commit` 节点）、`schemas/bug_fix_input.json` |
| 严重度 | 高（分支起点错了，整条修复无法 rebase 回问题分支；改动不落提交，换个 run 就找不回来） |
| 发现者 | lead（用户 m11613 第 10 条、m11697） |
| 状态 | **已实现**（`branch_mode=per_bug` 默认开、`commit` 节点接在 `regression` 之后、41 个单测 + e2e 覆盖） |

**现象**：`prepare_repo` 原来直接在被指定的代码目录里干活，不看它停在哪个
分支。用户原话（m11697）：「bug的分支必须是从问题分支迁出的。比如如果main
有问题。那就是从main迁出。方便rebase」。两个后果：

1. **分支起点不可控**。目录停在哪条分支上，修复就长在哪条分支上。想
   `rebase` 回 `main` 时，基底可能是三个月前的另一个分支，等于把两个无关
   变基混在一次操作里。
2. **改动不落提交**。`apply_fix` 的任务书明令禁止 Agent `commit/push/merge`
   （V1 §14），改动只留在工作区；`collect_diff` 算完 diff 就没人管了。
   run 一结束，谁想接手都得先猜这堆未提交改动属于哪个 bug。

顺带堵了一个隐患：`collect_diff` 的 `since` 是 `base_commit`，而目录实际
停的分支不一定是它的后代，`git diff <since>` 会把无关改动算进补丁。

**修法**：

1. `branch_mode`（`per_bug` 默认 / `keep`）。`per_bug` 时检出或重置
   `bugfix-<bug号>`，起点由 `_resolve_branch_base` 归一成**本地分支名**：
   `main` → `main`、`origin/main` → 先 fetch 再落到本地 `main`、提交号 /
   `HEAD` / detached 一律拒绝（`BASE_REF_NOT_BRANCH`）。切完重读 HEAD 与
   `base_commit` 对账，不一致报 `BRANCH_BASE_MISMATCH`——「以为从 main 迁出，
   实际不是」必须当场炸，不能留给 rebase 时才发现。
2. 分支名不带 `/`：`build.sh:129` 用分支名拼镜像名，带 `/` 会让打包的 `cp`
   写到不存在的父目录（编 3~4 小时后才失败，见 `ISSUE-GIT-BRANCH-1`）。
3. 只有 `mode=inplace` 切分支。`worktree` 本来就是每次新开一棵树，分支自成一体。
4. 切分支前挡业务脏文件（`INPLACE_BUSINESS_DIRTY`）；编译副作用
   （`.container.run` / `linux` / `build/`）先 `stash push` 再切，切完 `stash pop`。
5. 新增 `git.commit` 能力 + `commit` 节点，接在 `regression` 之后、`report`
   之前。为什么在验证之后：没验过就留提交记录，同一个 bug 上会堆一串
   「看起来修好了」的中间提交。为什么由平台提交而不是 Agent：V1 §14 的禁令
   继续有效，平台只负责把 Agent 已写进工作区的改动收干净——`_COMMIT_EXCLUDE`
   排除 `.container.run`、`linux` 子模块指针、`build/` 与编译产物。
6. 提交信息按团队格式 `Fix bug#<id>,<一句话>`（前缀只认 `Fix bug`/`Add feat`/`Ref`）；
   一句话说明优先取 `plan_fix.rationale`，退 `apply_fix.diff_summary`，再退
   bug 标题。`allow_empty: true`：确实没改代码（纯回归验证）不算失败。
7. `commit` 节点 `on_exhausted: continue`：提交失败（冲突标记 / detached HEAD）
   要人看一眼，但报告与总结仍该出。

**验证**：`tests/unit/test_git_commit.py`（41 例：排除规则、`.container.run`
不被 `lstrip` 削成 `container.run`、模板生成物识别、提交信息格式与非法前缀、
`_resolve_branch_base` 六种起点、冲突标记拒绝、detached 拒绝、空改动、
`allow_empty`、以及「写动词白名单里没有 push」）；`tests/integration/test_e2e.py`
把节点顺序更新到 18 个并给 FakeShell 补上 `git.commit` 的路由。全量 1269 passed。

**仍未解决**：`worktree` 模式不切分支（`branch_mode` 只对 `inplace` 生效）。
worktree 的 `git worktree add -b` 已经自带独立分支，但它现在仍然从
`base_ref` 的默认分支起，没有按 bug 名命名——要统一需要在 worktree 里也
走一遍 `_resolve_branch_base`，等确认 pica8 侧不再强制 `inplace` 之后再改。

## ISSUE-PLAN-SIDE-EFFECTS-1：agent 只盯着这张 bug 单改，没人问「会不会碰坏别的」

| 项 | 内容 |
| --- | --- |
| 位置 | `schemas/plan_fix_result.json`、`definitions/bug_fix.yaml`（`plan_fix` / `apply_fix` 的 instructions）、`report/bug_fix.md` §6、`bugfix/capabilities/summary.py` §四、`bugfix/capabilities/report.py`（`_KEY_FIELDS`）、`bugfix/engine/engine.py`（`validate_schema`） |
| 严重度 | 高（修好一处、弄坏另一处，回归验收只覆盖 bug 单上的场景，破的那处没人看） |
| 发现者 | lead（用户 m00001） |
| 状态 | **已实现**（`side_effects` 必填、报告与总结都出该节、18 个单测 + 6 组变异验证） |

**现象**：用户原话（m00001）：「在bugfix工作流中。agent分析并解决问题时。不应只
关注解决bug单问题。同时也要注意不能引起其他的问题」。原来的流程里，`plan_fix`
的必填只有 `changes` / `rationale`：agent 只要说清「这个 bug 怎么修」，就能交差。
有没有想过共用同一函数的其它调用方、相邻的协议场景、边界配置，完全取决于当场
自觉。`apply_fix` 的任务书虽然写了「只改 plan 里列出的文件」，但 plan 本身没有
任何「影响面」的字段，等于让 agent 自己给自己划边界。

**根因**：缺的是**机械约束**而不是又一句劝告。`schemas/plan_fix_result.json`
写没写「要注意副作用」这种话没人校验；`plan_fix` 的 instructions 加两句散文，
agent 也可以照着写两句散文了事。而 `validate_schema` 当时只支持 `minLength` /
`maxLength`，不支持 `minItems` / `maxItems`——文档里写着 `changes.minItems: 1`
其实一直没生效，空数组照样能交。所以「至少评估一条」这条约束即使写进 schema
也不会拦住谁。

**修法**：

1. `schemas/plan_fix_result.json` 新增必填 `side_effects`（`minItems: 1`），每条
   `behavior`（被波及的行为/调用方/共用路径）+ `impact`（枚举 none/low/medium/high，
   确认无影响也必须显式写 none）+ `reason`（为什么被波及 / 凭什么判定无影响）
   + 可选 `check`（怎么验证没被破坏）。空数组=没评估，直接拒。
2. `validate_schema` 补上 `minItems` / `maxItems`：没有它，第 1 条只是文档约定。
3. `plan_fix` 的 instructions 加第 6 条（共用函数/表项/默认值的其它调用方、相邻
   协议场景、边界配置都要过一遍，不能只写「无影响」三个字）；`apply_fix` 加第
   7 条（只能动 `plan.side_effects` 评估过的行为面，中途发现要扩面就 applied=false
   回 `plan_fix` 重新评估，不许自作主张扩）。
4. `report/bug_fix.md` §6 加「### 副作用评估」小节（§6 就是「修复代码引入的影响范围」，
   上面是 git 实算的事实，下面紧跟评估过的波及面）；`summary.py` §四加「**副作用
   评估**」，`impact` 译成人话（none→无影响）而不是把枚举原样印给读者；没有
   `side_effects` 时走 `_missing`，明确说重跑 `plan_fix`。
5. `report.py` 的 `_KEY_FIELDS["plan"]` 补 `side_effects`：旧 payload 没有这字段
   时，报告的「未验证项」第 9 节会把它列成缺失，而不是静默少一节。

**为什么 `minItems: 1` 而不是「字段可空」**：允许空数组等于允许「我看过了，
没问题」这六个字冒充评估。现实里 agent 会临时扩面（历史记录：`apply_fix` 的
`notes` 里出现过「禁止直接复用 disable_all_ports 因为它带 pica_hw_exit/
_bcm_shutdown/soc_shutdown 全套 teardown」），所以约束必须落在数据上。

**验证**：`tests/unit/test_plan_side_effects.py`（18 例：schema 必填与枚举、
缺字段/空数组/自由文本 impact/缺 reason 四类拒绝、额外字段放行、生产模板真渲染
含与不含两态、旧 payload 进缺失清单、summary 逐条与缺失分支、任务书两条条款）。
变异验证：删掉 schema 的 required → 2 failed；模板节改标题 → 2 failed；删
summary 渲染块 → 2 failed；删 apply_fix 扩面条款 → 1 failed；
`_KEY_FIELDS` 回退 → 1 failed（第一次变异它没红，补上「旧 payload 进缺失
清单」这条用例后才捕到）；删掉 `validate_schema` 的 `minItems` → 2 failed；
还原 18 passed。全量 1287 passed。

**仍未解决**：约束只能保证「每条都有判定和依据」，判断得对不对仍靠人审
（`impact=none` 写错不会被打回）。另外 `alt` 分支的旧 run 若再 claim `plan_fix`，
会因缺 `side_effects` 被拒（§5.4 不消耗租约，agent 补字段重提即可）——这是
预期行为，不是回归。

## 仍未处理（记录在案，未纳入本轮）

以下是本轮**确认未动**的项，原因写在各条正文里，不在这里重复：

- `ISSUE-BUILD-LONG-TASK-1` 的根治方向 2/3（共享构建缓存 / 只编子树）：
  需要产品定构建体系，且方向 2 要改 pica8 侧 `Makefile` 的绝对路径。
  方向 1（异步 build）两段都已落地——后台执行为第一段，提交/回探让任务
  跨进程活着为第二段，见该条正文的「lead 的修法」。
  **ccache 只做了一半**：`build_env` 现在能把 `CCACHE_DIR` 显式送进容器
  （见 `ISSUE-BUILD-PARALLEL-1`），但要让编译真的用上 ccache 还差三步，都没做：
  (a) `build.sh` 调的是 `gcc` 而不是 `ccache gcc`，靠 PATH 前缀挂 `/usr/lib/ccache`
  在 `bash -lc` 下会被 `/etc/profile` 重置掉（实测 `-e PATH=… bash -lc 'echo $PATH'`
  打出来是 `/usr/local/bin:/usr/bin:/bin`），`CC=gcc-ccache` 之类的变量也没在
  Makefile 里接；(b) 以 `-u 1064:1067` 跑时 `/usr/local/bin` 属 root 不可写，
  挂软链要 root；(c) 编译机数据盘已用 6.8T/7.3T（剩 141G），缓存上限必须
  显式限制，不能吃默认值。
- `ISSUE-ORPHAN-EXEC-1` 的推荐项（`recover_interrupted` 记 pid/pgid 后 killpg）：
  要动 `node_run` 表结构（无 pid 列、无迁移框架）与 `_exec.py` 的进程创建方式，
  且「谁有资格杀谁」未定。已用前置占用检查（`WORKSPACE_BUSY`，见 `ISSUE-BUILD-WORKSPACE-BUSY-1`）堵住事故路径。
- `ISSUE-ACTIVE-NODE-1` 里「是否按 run 冻结定义版本」这类产品决策：
  `current_node_title` 已补到 HTTP API，剩下的只是策略选择。
