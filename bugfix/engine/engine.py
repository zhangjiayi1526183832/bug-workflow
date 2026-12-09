"""工作流引擎：状态机 + 循环 + 重试 + 门禁。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §2、§3、§4、§9、§10。

引擎的推进模型（刻意保持简单，便于审计）：

    advance(run) 循环执行「下一步」，直到：
      - 全部节点走完  → 终态 WAITING_FOR_REVIEW
      - 遇到 agent 节点 → 置 WAITING_FOR_AGENT 并返回（等 Harness 拉取）
      - 遇到 background 能力节点 → 提交到目标机后台，句柄落库，置 WAITING_FOR_EXTERNAL
      - 遇到需要人工的失败 → 置 WAITING_FOR_HUMAN 并返回
      - 失败且无重试 → FAILED

能力节点默认在本进程内同步执行（能力自身带子进程超时），行为可预测。
声明 ``background: true`` 的节点改到 daemon 线程执行，run 转
``WAITING_FOR_EXTERNAL`` 让出推进租约——否则一次 MCP 调用要等满整段编译
（ISSUE-BUILD-LONG-TASK-1）。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..capabilities.registry import RegistryError, get_capability
from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceRef,
    GateDef,
    NodeDef,
    NodeStatus,
    RunStatus,
    TargetDef,
    Verdict,
    WorkflowDef,
    make_idempotency_key,
)
from ..db.store import InvalidTransition, Store, StoreError, future, utcnow
from . import gates as gate_mod
from .expr import ExprError, evaluate, interpolate
from .redact import redact_params, redacted_keys

__all__ = ["Engine", "EngineError", "RunOutcome"]


class EngineError(Exception):
    """引擎内部错误（定义与状态不一致等）。"""


@dataclass
class RunOutcome:
    """一次 advance 的结果，供调度器/MCP 返回给调用方。"""

    run_id: str
    status: str
    stopped_at: str | None = None
    reason: str = ""
    waiting_task_id: str | None = None


class DeviceLease:
    """设备独占租约（设计 §1.8）。

    拿锁 → 起心跳线程续租 → 用完释放。心跳线程是 daemon 且按
    `ttl_sec / 3` 间隔续租，因此即使节点执行时间远小于 ttl 也几乎不耗 CPU；
    节点崩溃导致进程退出时，锁会在 `expires_at` 到点后被 `sweep_expired_locks`
    清掉（引擎启动时也会扫一次），不会永久泄漏。
    """

    def __init__(
        self,
        store: Store,
        device: str,
        run_id: str,
        node_run_id: str,
        ttl_sec: int,
        log: Any,
    ) -> None:
        self.store = store
        self.device = device
        self.run_id = run_id
        self.node_run_id = node_run_id
        self.ttl_sec = max(1, int(ttl_sec))
        self._log = log
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = False

    # ------------------------------------------------------------ 心跳

    def start(self) -> None:
        """开始心跳续租（幂等，重复调用不会起第二个线程）。"""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._heartbeat,
            name=f"device-lease-{self.device}",
            daemon=True,
        )
        self._thread.start()

    def _heartbeat(self) -> None:
        interval = max(1.0, self.ttl_sec / 3.0)
        while not self._stop.wait(interval):
            try:
                ok = self.store.renew_device(self.device, self.run_id, self.ttl_sec)
            except Exception as exc:  # 心跳失败不能杀死执行中的能力
                self._safe_log("warn", f"设备 {self.device} 续租异常：{exc}")
                continue
            if not ok:
                # 锁已被别人拿走（例如本进程卡死超过 ttl 被 sweep 掉）。
                # 不中止正在执行的节点，但要留痕，便于人工判断结果是否可信。
                self.lost = True
                self._safe_log(
                    "warn",
                    f"设备 {self.device} 的租约已失效（可能被 sweep 或被他 run 抢占）",
                )
                try:
                    self.store.append_event(
                        self.run_id,
                        "device.lease_lost",
                        {"device": self.device, "node_run_id": self.node_run_id},
                        node_key=None,
                    )
                except Exception:
                    pass
                return

    def _safe_log(self, level: str, msg: str) -> None:
        try:
            self._log(level, msg)
        except Exception:
            pass

    # ------------------------------------------------------------ 释放

    def release(self) -> None:
        """停心跳 + 还锁。可重复调用。"""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        try:
            self.store.release_device(self.device, self.run_id)
        except Exception as exc:
            self._safe_log("warn", f"释放设备 {self.device} 失败：{exc}")


# --------------------------------------------------------------------------
# JSON Schema 子集校验（不引依赖，只覆盖 agent 结果需要的语法）
# --------------------------------------------------------------------------


def validate_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """校验 value 是否符合 schema 子集。

    支持: type / properties / required / additionalProperties(bool) /
          items / enum / const / oneOf / minimum / maximum /
          minLength / maxLength / minItems / maxItems
    """
    errs: list[str] = []
    if not isinstance(schema, dict) or not schema:
        return errs

    if "oneOf" in schema:
        branches = schema["oneOf"]
        if not any(not validate_schema(value, b, path) for b in branches):
            errs.append(f"{path}: 不满足 oneOf 中任何一个分支")
        return errs

    if "const" in schema and value != schema["const"]:
        errs.append(f"{path}: 期望常量 {schema['const']!r}，实际 {value!r}")

    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: 值 {value!r} 不在枚举 {schema['enum']} 中")

    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        if not any(_matches_type(value, x) for x in types):
            errs.append(f"{path}: 类型应为 {t}，实际 {type(value).__name__}")
            return errs

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            if req not in value:
                errs.append(f"{path}: 缺少必填字段 {req!r}")
        for k, v in value.items():
            if k in props:
                errs.extend(validate_schema(v, props[k], f"{path}.{k}"))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: 不允许的额外字段 {k!r}")

    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, v in enumerate(value):
                errs.extend(validate_schema(v, items, f"{path}[{i}]"))
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: 元素个数 {len(value)} 少于下限 {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: 元素个数 {len(value)} 超过上限 {schema['maxItems']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: {value} 小于最小值 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: {value} 大于最大值 {schema['maximum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: 长度小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: 长度大于 {schema['maxLength']}")

    return errs


def _matches_type(value: Any, t: str) -> bool:
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    return False


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------


class Engine:
    """驱动单个工作流定义的执行。"""

    def __init__(
        self,
        store: Store,
        wf: WorkflowDef,
        artifact_root: str | Path,
        *,
        sleep_fn=time.sleep,
    ) -> None:
        self.store = store
        self.wf = wf
        self.artifact_root = Path(artifact_root)
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self._sleep = sleep_fn
        self._defaults = {
            "node_timeout_sec": 1800,
            "max_attempts": 2,
            "backoff_sec": [5, 30],
            "on_exhausted": "pause_for_human",
            "agent_lease_sec": 1800,
            "device_lock_ttl_sec": 1800,
            # 回探节奏：从 5s 起步翻倍到 300s 封顶。编 3 小时原先每 5 秒问一次
            # 目标机，共 ~2000 次 ssh；退避后只 ~40 次。
            "external_poll_initial_sec": 5,
            "external_poll_max_sec": 300,
            # 连续探测失败（连不上目标机）到这个次数就停人工。原先是无限等，
            # 目标机彻底失联时 run 永远停在 WAITING_FOR_EXTERNAL 且无人知晓。
            "external_poll_max_errors": 12,
        }
        self._defaults.update(wf.defaults)

    # ------------------------------------------------------------ 入口

    def start(self, run_id: str) -> RunOutcome:
        """PENDING → RUNNING，然后推进。"""
        run = self._require_run(run_id)
        if run["status"] == RunStatus.PENDING.value:
            self.store.set_run_status(run_id, RunStatus.RUNNING)
        return self.advance(run_id)

    def resume(self, run_id: str) -> RunOutcome:
        """从 PAUSED / WAITING_FOR_HUMAN 恢复。"""
        run = self._require_run(run_id)
        st = RunStatus(run["status"])
        if st in (RunStatus.PAUSED, RunStatus.WAITING_FOR_HUMAN):
            self.store.set_run_status(run_id, RunStatus.RUNNING)
        elif st == RunStatus.WAITING_FOR_AGENT:
            return RunOutcome(run_id, st.value, reason="该 run 在等待 Agent，无法直接恢复")
        elif st == RunStatus.WAITING_FOR_EXTERNAL:
            return RunOutcome(
                run_id, st.value, reason="该 run 的节点在目标机上后台执行，等轮询到结果后会自动推进"
            )
        return self.advance(run_id)

    # ------------------------------------------------------------ 主循环

    def advance(self, run_id: str) -> RunOutcome:
        """尽可能推进，直到需要等待外部事件。"""
        while True:
            run = self._require_run(run_id)
            if RunStatus(run["status"]) != RunStatus.RUNNING:
                return RunOutcome(run_id, run["status"], reason="运行不在 RUNNING 状态")

            nxt = self._next_node_key(run)
            if nxt is None:
                return self._finalize(run)

            node = self.wf.node(nxt)

            # --- 循环守卫：进入循环入口前检查轮次上限
            if node.loop:
                guard = self._loop_guard(run, node)
                if guard is not None:
                    return guard

            # --- 条件跳过
            scope = self._scope(run)
            if node.when:
                try:
                    if not evaluate(node.when, scope):
                        nr = self.store.create_node_run(
                            run_id, nxt, self._iteration(run, node),
                            self._next_attempt(run_id, nxt, self._iteration(run, node)),
                        )
                        self.store.mark_node_skipped(
                            nr["id"], f"when 条件为假: {node.when}", source="when"
                        )
                        # 跳过的节点按线性顺序前进，**不能**走 _advance_pc：
                        # 若该节点是循环体最后一个节点（如 reproduce），伪造成
                        # "循环体走完"会让轮次 +1 并跳回入口，导致
                        # needs_repro=false 时永远退不出循环（D1 死循环）。
                        self._set_current(run_id, node.key)
                        continue
                except ExprError as e:
                    msg = f"when 表达式错误: {e}"
                    self._fail(run_id, None, nxt, msg)
                    return RunOutcome(run_id, RunStatus.FAILED.value, nxt, msg)

            # --- 执行
            outcome = self._execute(run, node)
            if outcome is not None:
                return outcome

    # ------------------------------------------------------------ 调度位置

    def _iteration(self, run: dict[str, Any], node: NodeDef) -> int:
        if not node.loop:
            return 0
        ls = run["loop_state"].get(node.loop) or {}
        return int(ls.get("round", 0))

    def _next_node_key(self, run: dict[str, Any]) -> str | None:
        """返回下一个要执行的节点。

        约定：``current_node`` 表示「已经执行完的节点」。
        因此下一步 = order 里 current_node 之后的一个；current_node 为 None
        表示尚未开始，取 order[0]。
        """
        cur = run["current_node"]
        if cur is None:
            return self.wf.node_order[0] if self.wf.node_order else None
        if cur not in self.wf.nodes:
            raise EngineError(f"current_node={cur!r} 不在定义中")
        idx = self.wf.node_order.index(cur)
        if idx + 1 >= len(self.wf.node_order):
            return None
        return self.wf.node_order[idx + 1]

    def _advance_pc(self, run_id: str, node: NodeDef) -> None:
        """节点成功后的指针推进（含循环回跳）。"""
        run = self._require_run(run_id)
        order = self.wf.node_order

        if node.loop:
            loop = self.wf.loops[node.loop]
            body = [k for k in order if self.wf.nodes[k].loop == node.loop]
            if not body:
                raise EngineError(f"loop {node.loop!r} 没有节点")
            if node.key == body[-1]:
                # 循环体走完 → 轮次 +1，回到入口重新执行
                ls = dict(run["loop_state"])
                state = dict(ls.get(node.loop) or {})
                state["round"] = int(state.get("round", 0)) + 1
                ls[node.loop] = state
                self.store.update_run_context(run_id, loop_state=ls)
                self.store.append_event(
                    run_id,
                    "loop.round_started",
                    {"loop": node.loop, "round": state["round"]},
                    node_key=loop.entry,
                    iteration=state["round"],
                )
                self._jump_to(run_id, loop.entry)
                return

        self._set_current(run_id, node.key)

    def _next_attempt(self, run_id: str, node_key: str, iteration: int) -> int:
        """下一次 attempt 取「已有记录的最大 attempt + 1」，**不是**数出来的条数。

        必须用 max+1，不能用「非 SUCCEEDED 的记录条数」：编号会稀疏
        （并发 attempt、人工 retry 把 FAILED 置 SKIPPED），条数会落在已占用的号上，
        撞 UNIQUE(run_id, node_key, iteration, attempt)。见 ISSUE-RETRY-ATTEMPT-1。
        按 when 跳过节点时也必须走这里：否则重入同一个 when 为假的节点，
        固定建 attempt=0 会与上一条 SKIPPED 撞号（ISSUE-SKIP-ATTEMPT-1）。
        """
        records = self.store.find_node_run(run_id, node_key, iteration)
        return max((int(r["attempt"]) for r in records), default=-1) + 1

    def _set_current(self, run_id: str, key: str | None) -> None:
        """直接设置「已执行完的节点」指针。"""
        with self.store.tx() as cur:
            cur.execute(
                "UPDATE workflow_run SET current_node = ? WHERE id = ?", (key, run_id)
            )

    def _jump_to(self, run_id: str, key: str) -> None:
        """令 key 成为下一个被执行的节点（把指针放在它的前驱上）。"""
        order = self.wf.node_order
        if key not in order:
            raise EngineError(f"跳转目标 {key!r} 不在节点顺序中")
        idx = order.index(key)
        self._set_current(run_id, order[idx - 1] if idx > 0 else None)

    def _loop_guard(
        self, run: dict[str, Any], node: NodeDef
    ) -> RunOutcome | None:
        """进入循环入口前检查轮次。

        只在 node 是入口时触发；轮次已达 max_rounds 说明最后一轮已跑完，
        此时不应再进入分析（否则会产生无后续消费的证据）。
        """
        loop = self.wf.loops[node.loop]  # type: ignore[index]
        if node.key != loop.entry:
            return None
        round_no = int((run["loop_state"].get(loop.key) or {}).get("round", 0))
        if round_no < loop.max_rounds:
            return None

        # 轮次耗尽
        detail = {
            "loop": loop.key,
            "rounds": round_no,
            "max_rounds": loop.max_rounds,
            "on_exhausted": loop.on_exhausted,
            "message": (
                f"循环 {loop.key!r} 已达最大轮次 {loop.max_rounds}，"
                f"根因仍未确认（needs_repro 一直为真）"
            ),
        }
        self.store.append_event(
            run["id"], "loop.exhausted", detail, node_key=node.key, iteration=round_no
        )
        if loop.on_exhausted == "fail":
            self._fail(run["id"], None, node.key, detail["message"], detail)
            return RunOutcome(run["id"], RunStatus.FAILED.value, reason=detail["message"])
        if loop.on_exhausted == "continue":
            # 强行继续：跳出循环，执行循环体之后的节点
            body = [k for k in self.wf.node_order if self.wf.nodes[k].loop == loop.key]
            idx = self.wf.node_order.index(body[-1])
            after = self.wf.node_order[idx + 1] if idx + 1 < len(self.wf.node_order) else None
            self._set_current(run["id"], body[-1])
            self.store.append_event(
                run["id"], "loop.forced_continue",
                {"loop": loop.key, "next": after}, node_key=node.key, iteration=round_no,
            )
            return None
        # pause_for_human
        self.store.set_run_status(
            run["id"],
            RunStatus.WAITING_FOR_HUMAN,
            current_node=node.key,
            event_payload=detail,
        )
        self.store.add_human_action(
            run["id"], None, "loop_exhausted", detail["message"], detail
        )
        return RunOutcome(
            run["id"], RunStatus.WAITING_FOR_HUMAN.value, node.key, detail["message"]
        )

    # ------------------------------------------------------------ 节点执行

    def _execute(self, run: dict[str, Any], node: NodeDef) -> RunOutcome | None:
        """执行一个节点。返回 RunOutcome 表示需要停下；None 表示可继续。"""
        run_id = run["id"]
        iteration = self._iteration(run, node)

        attempt = self._next_attempt(run_id, node.key, iteration)
        max_attempts = int(
            node.max_attempts
            if node.max_attempts is not None
            else self._defaults["max_attempts"]
        )

        if node.type == "agent":
            return self._dispatch_agent(run_id, run, node, iteration, attempt)

        if node.type == "gate":
            return self._run_gate(run_id, run, node, iteration, attempt)

        if node.type == "noop":
            nr = self.store.create_node_run(
                run_id, node.key, iteration, attempt, {"type": "noop"}
            )
            self.store.start_node(nr["id"])
            self.store.finish_node(nr["id"], NodeStatus.SUCCEEDED, output={"ok": True})
            self._advance_pc(run_id, node)
            return None

        if node.type != "capability":
            raise EngineError(f"未知节点类型: {node.type}")

        # ---- capability
        # 落库的 params 必须脱敏：node_run.input_json 会经 Runtime.get_run
        # 出现在 GET /api/runs/{id} 的响应里（该 API 无鉴权）。凭据类参数
        # 只留给下面 _run_capability 内部重新插值得到的那一份，两者是不同对象。
        raw_params = self._interpolated_params(run, node)
        nr = self.store.create_node_run(
            run_id, node.key, iteration, attempt, redact_params(raw_params)
        )
        self.store.start_node(nr["id"])
        sensitive_paths = redacted_keys(raw_params)
        if sensitive_paths:
            # 记下「抹了哪些键」而不是抹掉的值：排查时看到 *** 至少知道
            # 参数为什么和给的不一样，又不会把凭据写进事件流。
            self.store.append_event(
                run_id,
                "node.params_redacted",
                {"paths": sensitive_paths},
                node_key=node.key,
                iteration=iteration,
            )
        if node.background:
            return self._start_external(
                run_id, node, nr, iteration, attempt, max_attempts
            )

        try:
            result = self._run_capability(run, node, nr, iteration, attempt)
        except RegistryError as e:
            self.store.finish_node(
                nr["id"],
                NodeStatus.FAILED,
                error={"code": "CAPABILITY_MISSING", "message": str(e), "retryable": False},
            )
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts, str(e), retryable=False,
                node_run_id=nr["id"],
            )
        except Exception as e:  # 能力内部未捕获异常
            tb = traceback.format_exc()
            self.store.finish_node(
                nr["id"],
                NodeStatus.FAILED,
                error={
                    "code": "CAPABILITY_CRASH",
                    "message": f"{type(e).__name__}: {e}",
                    "retryable": True,
                    "traceback": tb[-2000:],
                },
            )
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts,
                f"能力崩溃: {e}", retryable=True, node_run_id=nr["id"],
            )

        # 证据入库（把 artifact_id 回填到新对象上，EvidenceRef 是 frozen 的）
        result = self._persist_evidence(run_id, nr["id"], result)

        if result.ok and (result.exit_code in (None, 0)):
            # 节点挂了 gate 时，先过门禁再前进（V1 §9：门禁是前进的必要条件）
            if node.gate:
                gated = self._check_attached_gate(run, node, nr, result, iteration)
                if gated is not None:
                    return gated
            self.store.finish_node(nr["id"], NodeStatus.SUCCEEDED, result=result)
            self._merge_output(run_id, node, result, iteration)
            self._apply_input_from(run_id, node, result.outputs)
            self._advance_pc(run_id, node)
            return None

        retryable = bool(result.error and result.error.retryable)
        self.store.finish_node(nr["id"], NodeStatus.FAILED, result=result)
        return self._on_failure(
            run_id, node, iteration, attempt, max_attempts,
            result.summary, retryable=retryable, node_run_id=nr["id"],
        )

    def _start_external(
        self,
        run_id: str,
        node: NodeDef,
        nr: dict[str, Any],
        iteration: int,
        attempt: int,
        max_attempts: int,
    ) -> RunOutcome | None:
        """把节点提交到目标机后台，句柄落库，run 让出推进权。

        与上一步的进程内线程相比，任务真正活在目标机的 shell 里：平台进程
        重启后句柄还在 ``node_run.external_json``，调度器按它回探即可接着等
        （ISSUE-BUILD-LONG-TASK-1）。
        """
        run = self._require_run(run_id)
        params = self._interpolated_params(run, node)
        logs: list[tuple[str, str]] = []

        def pre_log(level: str, msg: str) -> None:
            logs.append((level, msg))

        # 资源锁（编译目录）必须在提交**之前**抢：先起编译再发现目录被占，
        # 那会儿两个 build.sh 已经在同一个 build/ 里动手了（§4.4）。
        #
        # 这里拿到的锁**不能**用 DeviceLease：那是给进程内同步节点的（心跳线程
        # 随 with 块结束就停）。后台编译要跑几小时，而引擎对象本身可能随时被
        # 重建（每个 run 操作都会 new 一个），所以只把 lock_id 写进句柄，
        # 由 poll_external 每次回探时续租、收尾时释放。
        lock_id: str | None = None
        try:
            lock_id = self._resource_lock_id(run, params)
        except EngineError as e:
            self.store.finish_node(
                nr["id"], NodeStatus.FAILED,
                error={"code": "BAD_RESOURCE_LOCK", "message": str(e), "retryable": False},
            )
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts, str(e),
                retryable=False, node_run_id=nr["id"],
            )
        if lock_id:
            busy = self._try_acquire_lock(
                lock_id, run, nr, params, pre_log, kind="资源"
            )
            if busy is not None:
                self.store.finish_node(nr["id"], NodeStatus.FAILED, result=busy)
                return self._on_failure(
                    run_id, node, iteration, attempt, max_attempts,
                    busy.summary, retryable=False, node_run_id=nr["id"],
                )

        try:
            result = self._run_capability(
                run, node, nr, iteration, attempt,
                extra_params={"action": "submit"}, skip_resource_lock=True,
            )
        except RegistryError as e:
            self.store.finish_node(
                nr["id"],
                NodeStatus.FAILED,
                error={"code": "CAPABILITY_MISSING", "message": str(e), "retryable": False},
            )
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts, str(e),
                retryable=False, node_run_id=nr["id"],
            )
        except Exception as e:
            tb = traceback.format_exc()
            self.store.finish_node(
                nr["id"],
                NodeStatus.FAILED,
                error={
                    "code": "CAPABILITY_CRASH",
                    "message": f"{type(e).__name__}: {e}",
                    "retryable": True,
                    "traceback": tb[-2000:],
                },
            )
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts,
                f"能力崩溃: {e}", retryable=True, node_run_id=nr["id"],
            )

        handle = (result.outputs or {}).get("handle")
        if not (result.ok and isinstance(handle, dict) and handle.get("exit_path")):
            # 提交本身失败（目标机不可达、远端目录建不出来……）：按普通失败走，
            # 不落句柄——没有句柄的 WAITING_FOR_EXTERNAL 没有任何东西会回来救它。
            # 刚抢到的资源锁必须还回去，否则编译目录被一个没起来的任务永久占住。
            if lock_id:
                self.store.release_device(lock_id, run["id"])
            result = self._persist_evidence(run_id, nr["id"], result)
            self.store.finish_node(nr["id"], NodeStatus.FAILED, result=result)
            retryable = bool(result.error and result.error.retryable)
            return self._on_failure(
                run_id, node, iteration, attempt, max_attempts,
                result.summary, retryable=retryable, node_run_id=nr["id"],
            )

        self.store.set_node_external(
            nr["id"],
            {
                **handle,
                "node_key": node.key,
                # 资源锁 id 落进句柄：后台任务跑在别的进程里，锁的心跳与释放
                # 只能由回探这条链路负责（编译 3~4h 远超 ttl）。
                "lock_id": lock_id,
                "iteration": iteration,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "poll_count": 0,
                "external_errors": 0,
                # 首探立刻做：刚提交完就干等 5 秒没有意义。
                "next_poll_at": "",
            },
        )
        self.store.set_run_status(
            run_id,
            RunStatus.WAITING_FOR_EXTERNAL,
            event_payload={"node_key": node.key, "task_id": nr["id"]},
        )
        return RunOutcome(
            run_id,
            RunStatus.WAITING_FOR_EXTERNAL.value,
            node.key,
            f"节点 {node.key} 已提交到目标机后台，日志 {handle.get('log_path')}",
            waiting_task_id=nr["id"],
        )

    def poll_external(self, run_id: str) -> RunOutcome:
        """回探后台节点：还在跑就原样返回，跑完了收尾并继续推进。

        节奏由句柄里的 ``next_poll_at`` 控制（见 ``_schedule_next_poll``）：
        调度心跳每 5 秒一轮，但真正去问目标机的间隔从 5s 翻倍到 300s，
        免得一份三小时的编译被问上两千次。
        """
        run = self._require_run(run_id)
        rows = [
            r for r in self.store.list_external_node_runs() if r["run_id"] == run_id
        ]
        if not rows:
            # 没有句柄却停在 WAITING_FOR_EXTERNAL：只可能是库被手改过。
            # 拉回 RUNNING 让它按普通节点重跑，比永远停着强。
            self.store.set_run_status(
                run_id, RunStatus.RUNNING, event_payload={"reason": "缺少外部句柄，重新执行"}
            )
            return self.advance(run_id)

        nr = rows[0]
        external = nr.get("external") or {}
        node = self.wf.node(str(nr["node_key"]))

        if not self._poll_due(external):
            # 没到点：什么都不做，但也别让调用方以为 run 动了。
            return RunOutcome(
                run_id,
                RunStatus.WAITING_FOR_EXTERNAL.value,
                node.key,
                f"下次回探在 {external.get('next_poll_at')}",
                waiting_task_id=nr["id"],
            )

        run = self._require_run(run_id)
        try:
            result = self._run_capability(
                run,
                node,
                nr,
                int(nr["iteration"]),
                int(nr["attempt"]),
                extra_params={"action": "collect", "handle": external},
                skip_resource_lock=True,
            )
        except Exception as e:
            return self._on_poll_error(run_id, node, nr, external, e)

        # 后台任务还在跑：顺手给编译目录续一次租。回探最长 300s 一次，
        # 而 ttl 是 1800s，续租间隔天然小于 ttl 的三分之一。
        lock_id = str(external.get("lock_id") or "")
        if lock_id:
            ttl = int(self._defaults.get("device_lock_ttl_sec") or 1800)
            try:
                self.store.renew_device(lock_id, run_id, ttl)
            except Exception as exc:  # noqa: BLE001 - 续租失败不该打断回探
                self.store.append_event(
                    run_id, "node.log",
                    {"log": f"[warn] 编译目录锁 {lock_id} 续租失败：{exc}"},
                    node_key=node.key, iteration=int(nr["iteration"]),
                )

        if (result.outputs or {}).get("status") == "pending":
            return self._reschedule(
                run_id,
                node,
                nr,
                external,
                probe_state=str((result.outputs or {}).get("probe_state") or ""),
                summary=result.summary,
            )

        if lock_id:
            self.store.release_device(lock_id, run_id)
        result = self._persist_evidence(run_id, nr["id"], result)
        self.store.set_node_external(nr["id"], None)

        if result.ok and (result.exit_code in (None, 0)):
            if node.gate:
                gated = self._check_attached_gate(run, node, nr, result, int(nr["iteration"]))
                if gated is not None:
                    return gated
            self.store.finish_node(nr["id"], NodeStatus.SUCCEEDED, result=result)
            self._merge_output(run_id, node, result, int(nr["iteration"]))
            self._apply_input_from(run_id, node, result.outputs)
            self._advance_pc(run_id, node)
            self.store.set_run_status(
                run_id, RunStatus.RUNNING, event_payload={"node_key": node.key}
            )
            return self.advance(run_id)

        retryable = bool(result.error and result.error.retryable)
        self.store.finish_node(nr["id"], NodeStatus.FAILED, result=result)
        outcome = self._on_failure(
            run_id,
            node,
            int(nr["iteration"]),
            int(nr["attempt"]),
            int(external.get("max_attempts") or self._defaults["max_attempts"]),
            result.summary,
            retryable=retryable,
            node_run_id=nr["id"],
        )
        if outcome is not None:
            return outcome

        # on_exhausted=continue 也会返回 None（表示「别停」），但它已经把指针
        # 推过了本节点。若不在这里分流，下面会再开一个 attempt 重提后台任务，
        # 超过 max_attempts 后无限重投。
        if self._require_run(run_id)["current_node"] == node.key:
            self.store.set_run_status(
                run_id, RunStatus.RUNNING, event_payload={"node_key": node.key}
            )
            return self.advance(run_id)

        # 可重试：开新的 attempt 行，再提交一次（清掉旧句柄）。
        attempt = int(nr["attempt"]) + 1
        run = self._require_run(run_id)
        fresh = self.store.create_node_run(
            run_id,
            node.key,
            int(nr["iteration"]),
            attempt,
            redact_params(self._interpolated_params(run, node)),
        )
        self.store.start_node(fresh["id"])
        started = self._start_external(
            run_id,
            node,
            fresh,
            int(nr["iteration"]),
            attempt,
            int(external.get("max_attempts") or self._defaults["max_attempts"]),
        )
        if started is not None:
            return started
        return RunOutcome(
            run_id,
            RunStatus.WAITING_FOR_EXTERNAL.value,
            node.key,
            "已重新提交后台任务",
            waiting_task_id=fresh["id"],
        )

    def stop_external(self, run_id: str) -> list[dict[str, Any]]:
        """终止这个 run 名下所有在目标机上跑的后台任务。

        ``cancel_run`` 只改库状态时，编译进程会继续往 ``build/`` 里写，下一轮
        再撞 ISSUE-ORPHAN-EXEC-1。这里是尽力清理：停不掉也返回原因，不抛异常。
        """
        stopped: list[dict[str, Any]] = []
        run = self._require_run(run_id)
        for nr in self.store.list_external_node_runs():
            if nr["run_id"] != run_id:
                continue
            external = nr.get("external") or {}
            node = self.wf.node(str(nr["node_key"]))
            try:
                result = self._run_capability(
                    run,
                    node,
                    nr,
                    int(nr["iteration"]),
                    int(nr["attempt"]),
                    extra_params={"action": "stop", "handle": external},
                )
                stopped.append(
                    {
                        "node_key": node.key,
                        "stopped": bool((result.outputs or {}).get("stopped")),
                        "message": result.summary,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - 清理失败不能挡住取消
                stopped.append(
                    {
                        "node_key": node.key,
                        "stopped": False,
                        "message": f"停止失败: {type(exc).__name__}: {exc}",
                    }
                )
            self.store.set_node_external(nr["id"], None)
            self.store.append_event(
                run_id,
                "node.log",
                {"log": f"[warn] 已尝试终止后台任务 {node.key}: {stopped[-1]['message']}"},
                node_key=node.key,
                iteration=int(nr["iteration"]),
            )
        return stopped

    def _poll_due(self, external: dict[str, Any]) -> bool:
        """句柄里的 ``next_poll_at`` 还没到就不必去问目标机。"""
        due = str(external.get("next_poll_at") or "")
        if not due:
            return True
        return utcnow() >= due

    def _poll_sec(self, key: str, default: int) -> int:
        """读回探间隔配置。**不能**写成 ``x or default``：0 是合法值（关掉退避）。"""
        raw = self._defaults.get(key)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return default

    def _next_poll(self, external: dict[str, Any], *, probe_state: str = "") -> dict[str, Any]:
        """算出下一次回探时间与下一次间隔。

        间隔按次数翻倍：5、10、20…封顶 300 秒。一份三小时的编译因此只被问
        几十次而不是几千次。``unknown``（连不上）要单独计数，连续失联到上限
        就停人工——否则目标机彻底坏了，run 会永远停在 WAITING_FOR_EXTERNAL。
        """
        count = int(external.get("poll_count") or 0) + 1
        initial = self._poll_sec("external_poll_initial_sec", 5)
        ceiling = self._poll_sec("external_poll_max_sec", 300)
        interval = min(ceiling, initial * (2 ** min(count - 1, 12)))
        errors = int(external.get("external_errors") or 0)
        if probe_state == "unknown":
            errors += 1
        else:
            errors = 0
        return {
            **external,
            "poll_count": count,
            "poll_interval_sec": interval,
            "external_errors": errors,
            "next_poll_at": future(interval),
        }

    def _reschedule(
        self,
        run_id: str,
        node: NodeDef,
        nr: dict[str, Any],
        external: dict[str, Any],
        *,
        probe_state: str,
        summary: str,
    ) -> RunOutcome:
        self.store.set_node_external(nr["id"], self._next_poll(external, probe_state=probe_state))
        return RunOutcome(
            run_id,
            RunStatus.WAITING_FOR_EXTERNAL.value,
            node.key,
            summary,
            waiting_task_id=nr["id"],
        )

    def _on_poll_error(
        self,
        run_id: str,
        node: NodeDef,
        nr: dict[str, Any],
        external: dict[str, Any],
        exc: BaseException,
    ) -> RunOutcome:
        """回探本身失败：默认继续等，连续失联到上限才停人工。

        单次连不上**不是**任务失败——判失败会把一份可能还在跑的两小时编译
        丢掉。但无限等也不行：目标机彻底失联时没人知道 run 卡在哪。
        """
        nxt = self._next_poll(external, probe_state="unknown")
        errors = int(nxt["external_errors"])
        limit = int(self._defaults.get("external_poll_max_errors") or 12)
        message = f"回探后台节点 {node.key} 失败: {type(exc).__name__}: {exc}"
        self.store.append_event(
            run_id,
            "node.log",
            {"log": f"[warn] {message}（连续 {errors}/{limit} 次）"},
            node_key=node.key,
            iteration=int(nr["iteration"]),
        )
        if errors < limit:
            self.store.set_node_external(nr["id"], nxt)
            return RunOutcome(
                run_id,
                RunStatus.WAITING_FOR_EXTERNAL.value,
                node.key,
                f"{message}；稍后重试（{errors}/{limit}）",
                waiting_task_id=nr["id"],
            )

        detail = {
            "code": "EXTERNAL_POLL_LOST",
            "node_key": node.key,
            "errors": errors,
            "last_error": f"{type(exc).__name__}: {exc}",
            "log_path": external.get("log_path"),
        }
        self.store.finish_node(
            nr["id"], NodeStatus.FAILED, error={**detail, "retryable": False}
        )
        self.store.set_node_external(nr["id"], None)
        self.store.set_run_status(
            run_id,
            RunStatus.WAITING_FOR_HUMAN,
            current_node=node.key,
            event_payload=detail,
        )
        self.store.add_human_action(
            run_id,
            nr["id"],
            "node_failed",
            f"连续 {errors} 次回探 {node.key} 都连不上目标机。任务可能还在跑，"
            f"日志 {external.get('log_path')}；确认目标机恢复后可用 retry_node 重试",
            detail,
        )
        return RunOutcome(
            run_id,
            RunStatus.WAITING_FOR_HUMAN.value,
            node.key,
            f"连续 {errors} 次回探失败，已转人工",
            waiting_task_id=nr["id"],
        )

    def _run_capability(
        self,
        run: dict[str, Any],
        node: NodeDef,
        nr: dict[str, Any],
        iteration: int,
        attempt: int,
        *,
        extra_params: dict[str, Any] | None = None,
        skip_resource_lock: bool = False,
    ) -> CapabilityResult:
        from ..capabilities._exec import ShellRunner

        cap = get_capability(node.capability or "")
        params = self._interpolated_params(run, node)
        if extra_params:
            # 引擎内部注入的分派参数（submit/collect + 句柄），优先级高于节点
            # 定义：节点不该能靠写 params.action 绕过引擎的提交-轮询协议。
            params.update(extra_params)
        target = self._resolve_target(node, params)

        logs: list[tuple[str, str]] = []

        def log(level: str, msg: str) -> None:
            logs.append((level, msg))

        # 设备独占：能力节点若声明了 device，执行前必须先拿到悲观锁（设计 §1.8）
        lease = self._acquire_device(run, node, nr, params, log)
        if isinstance(lease, CapabilityResult):
            return lease
        # 资源锁（编译目录）：后台节点已在 _start_external 抢过，这里跳过，
        # 免得同一把锁抢两次（第二次必然 DEVICE_BUSY，把自己挡住）。
        res_lease = None
        if not skip_resource_lock:
            res_lease = self._acquire_resource_lock(run, nr, params, log)
            if isinstance(res_lease, CapabilityResult):
                if lease is not None:
                    lease.release()
                return res_lease

        ctx = CapabilityContext(
            run_id=run["id"],
            node_run_id=nr["id"],
            node_key=node.key,
            iteration=iteration,
            attempt=attempt,
            idempotency_key=make_idempotency_key(run["id"], node.key, iteration, attempt),
            artifact_dir=self.artifact_root,
            workdir=target.workdir if target else None,
            log=log,
            context={
                "nodes": run["context"],
                "inputs": run["bug_input"],
                "target": target,
                # 只读的设备占用快照。能力层不得读数据库（TEAM_SPEC §3 规则 2），
                # 但「这台机器现在被谁占着」是它必须知道的事实，否则 switch.* 会
                # 在别人跑回归时照样下发配置。这里只给快照，不给 store 句柄。
                # 在 _acquire_device 之后取，所以本节点自己持有的锁也在里面
                # （能力用 run_id == ctx.run_id 判断「是我自己」）。
                "device_locks": self.store.list_device_locks(),
            },
        )
        # 把 runner 放进 params，能力就能拿到统一的执行通道
        params = dict(params)
        default_timeout = int(node.timeout_sec or self._defaults["node_timeout_sec"])
        params.setdefault("__runner__", ShellRunner(target, default_timeout=default_timeout))

        # 第二个执行通道。见 ISSUE-DEPLOY-VERIFY-TARGET-1：`deploy.run` 的两条命令
        # 天然跑在两台不同的机器上——`scp`/`curl` 必须从控制机发起（产物在编译机上，
        # 控制机才有到设备的通路），而 `verify_cmd`（如 `show version`）必须是设备
        # 自己的 CLI 才能回答。只给一个 runner，后者会被发到控制机 bash 上执行，
        # 那条命令要嘛报「command not found」，要嘛（更糟）在控制机上碰巧有同名
        # 命令而返回一个看起来正常、其实与设备无关的输出。
        #
        # 所以节点只要多写一个 `verify_target`，引擎就把第二条通道也注入进去。
        # 不给就完全保持原行为（向后兼容，只有 deploy.run 用它）。
        verify_target_key = params.get("verify_target")
        if isinstance(verify_target_key, str) and verify_target_key.strip():
            verify_key = verify_target_key.strip()
            if verify_key not in self.wf.targets:
                raise EngineError(f"verify_target {verify_key!r} 未在定义中声明")
            verify_target = self.wf.targets[verify_key]

            # verify_host：把「用哪台设备」这件事从静态 target 里解耦出来。
            #
            # 起因是实验室有 6 台同型号的机器（dut1..dut6），它们的登录方式、
            # 账号、login_shell 完全一样，只有地址不同。若为每台都写一个 target，
            # 每加一台机器就要改工作流定义；而写成 `verify_target: device_picos`
            # 则永远只连那一台，调用方填的 device 名根本到不了执行通道——那是最
            # 糟的情形：报告说在 dut3 上验证过，实际连的是 dut2。
            #
            # 所以允许节点参数给一个地址覆盖 target 里的 host。只覆盖 host，
            # 不动 user/port/extra（凭据与登录方式属于「这类设备怎么连」，
            # 不是「这次连哪台」）。用 replace 而不是原地改，避免污染 wf.targets
            # ——同一进程里后续节点还要用原始定义。
            verify_host = params.get("verify_host")
            if isinstance(verify_host, str) and verify_host.strip():
                verify_target = replace(verify_target, host=verify_host.strip())

            # verify_device：按「这次连哪台」挑这份凭据（ISSUE-VERIFY-CRED-1）。
            #
            # 只换 host 不够：同型号机器账号一样、密码可能不同，会拿 A 机密码连 B 机，
            # 报 Permission denied——而调用方看到的是「deploy 失败」，很难想到是凭据串了。
            #
            # 凭据不能进拓扑库：inventory.load 会把整份拓扑读入并落成证据
            # （见 ISSUE-CRED-LEAK-1 的同类问题）。所以按设备名把凭据写在
            # target.extra.device_credentials 里，它通常在 targets.local.yaml
            # 中（已 gitignore），落库时又被 redact 覆盖。
            verify_device = params.get("verify_device")
            if isinstance(verify_device, str) and verify_device.strip():
                device_name = verify_device.strip()
                creds = (verify_target.extra or {}).get("device_credentials")
                if isinstance(creds, dict) and creds:
                    patch = creds.get(device_name)
                    if not isinstance(patch, dict):
                        # 配了按机器区分的凭据表、却没这台——静默回落到共享密码
                        # 就是原来那个 bug，所以直接报错并把可选项列出来。
                        raise EngineError(
                            f"target {verify_key!r} 的 extra.device_credentials 里没有"
                            f"设备 {device_name!r}（已配置 {sorted(creds)}）；"
                            "静默回落会拿别的机器的密码去连，报出来的却是认证失败"
                        )
                    merged_extra = dict(verify_target.extra or {})
                    merged_extra.update(patch)
                    verify_target = replace(verify_target, extra=merged_extra)

            params.setdefault(
                "__verify_runner__",
                ShellRunner(verify_target, default_timeout=default_timeout),
            )

        try:
            if lease is not None:
                lease.start()
            if res_lease is not None:
                res_lease.start()
            result = cap.run(ctx, params)
        finally:
            if lease is not None:
                # 无论成功、失败还是能力崩溃，都必须把设备还回去；否则一台设备
                # 会被一个 run 永久占住，后续所有 run 都卡在 DEVICE_BUSY 上。
                lease.release()
            if res_lease is not None:
                res_lease.release()
            if logs:
                text = "\n".join(f"[{lv}] {m}" for lv, m in logs)
                self.store.append_event(
                    run["id"], "node.log", {"log": text[-8000:]},
                    node_key=node.key, iteration=iteration,
                )
        return result

    # ------------------------------------------------------------ 设备锁

    def _acquire_device(
        self,
        run: dict[str, Any],
        node: NodeDef,
        nr: dict[str, Any],
        params: dict[str, Any],
        log: Any,
    ) -> DeviceLease | CapabilityResult | None:
        """节点声明了 device 就先抢独占锁（设计 §1.8）。

        返回：
          - None            → 该节点不需要设备（没声明 device）
          - DeviceLease     → 已拿到锁，调用方负责 start()/release()
          - CapabilityResult→ 等待超时，返回 DEVICE_BUSY 失败（不可重试）
        """
        raw = params.get("device")
        if not isinstance(raw, str):
            return None
        device = raw.strip()
        if not device:
            return None
        return self._acquire_lock(device, run, nr, params, log, kind="设备")

    def _resource_lock_id(
        self, run: dict[str, Any], params: dict[str, Any]
    ) -> str | None:
        """把节点声明的 ``resource_lock`` 算成一把具体的锁 id。

        目前只有一种：``build-dir``。``<arch>/pica8/build`` 是独占资源——
        两个 run 同时往它里面写 ``.o`` 会互相踩，而且 ``build.sh`` 一上来就
        ``rm -rf artifacts``，后起的会把先起的产物删掉，产物归属说不清
        （docs/V2_ARCH_ISOLATION_PLAN.md §4.4）。

        锁 id 带 arch：不同架构是不同目录，天然可以并行；同架构同目录才互斥。
        目录取 ``params.workdir``（build 节点已经传了 workspace），arch 取
        prepare_repo 的输出——那是「这次到底在哪份代码上编」的唯一事实来源，
        不能靠节点参数再填一遍（填错就是把两把锁算成一把）。
        """
        kind = str(params.get("resource_lock") or "").strip()
        if not kind:
            return None
        if kind != "build-dir":
            raise EngineError(
                f"未知的 resource_lock={kind!r}，目前只支持 build-dir"
            )
        path = str(params.get("workdir") or "").strip().rstrip("/")
        if not path:
            # 没有目录就无从互斥。不要静默放过：调用方写了 resource_lock
            # 却指望不上，等于以为有锁其实没有。
            raise EngineError(
                f"节点 {kind} 锁需要 params.workdir 指明编译目录，但它是空的"
            )
        out = ((run.get("context") or {}).get("prepare_repo") or {}).get("output") or {}
        arch = str(out.get("arch") or "").strip()
        return f"{kind}:{arch or 'unknown'}:{path}"

    def _acquire_resource_lock(
        self,
        run: dict[str, Any],
        nr: dict[str, Any],
        params: dict[str, Any],
        log: Any,
    ) -> DeviceLease | CapabilityResult | None:
        """抢节点声明的资源锁（编译目录）。语义与设备锁一致。"""
        try:
            lock_id = self._resource_lock_id(run, params)
        except EngineError as e:
            # 定义写错（未知的 resource_lock / 没给 workdir）不是能力失败，而是
            # 书本身写错了：转成节点失败，别让它冒成 CAPABILITY_CRASH 再被
            # 当成可重试的偶发错误重跑一遍。
            return CapabilityResult.failure("BAD_RESOURCE_LOCK", str(e), retryable=False)
        if lock_id is None:
            return None
        return self._acquire_lock(lock_id, run, nr, params, log, kind="资源")

    def _acquire_lock(
        self,
        lock_id: str,
        run: dict[str, Any],
        nr: dict[str, Any],
        params: dict[str, Any],
        log: Any,
        *,
        kind: str,
    ) -> DeviceLease | CapabilityResult:
        """抢一把独占锁并挂上心跳租约（同步节点用）。

        ``wait_sec`` 默认 0（不等待，抢不到立刻失败）：能力节点是同步执行的，
        挂着等会堵住整个调度循环，而编译要等的是几小时，等也没有意义
        （docs/V2_ARCH_ISOLATION_PLAN.md §4.4）。
        """
        busy = self._try_acquire_lock(lock_id, run, nr, params, log, kind=kind)
        if busy is not None:
            return busy
        ttl = int(self._defaults.get("device_lock_ttl_sec") or 1800)
        return DeviceLease(self.store, lock_id, run["id"], nr["id"], ttl, log)

    def _try_acquire_lock(
        self,
        lock_id: str,
        run: dict[str, Any],
        nr: dict[str, Any],
        params: dict[str, Any],
        log: Any,
        *,
        kind: str,
    ) -> CapabilityResult | None:
        """只抢锁行、不起心跳线程；抢不到返回 DEVICE_BUSY。

        给**后台节点**用：它的锁要活到编译结束（几小时），引擎对象期间会被
        重建，所以心跳线程在这里没有意义——续租由 ``poll_external`` 每次回探
        时做，释放由它收尾时做。
        """
        ttl = int(self._defaults.get("device_lock_ttl_sec") or 1800)
        wait_sec = self._wait_sec(params.get("wait_sec"))
        deadline = time.monotonic() + wait_sec

        waited = 0.0
        while True:
            if self.store.acquire_device(lock_id, run["id"], nr["id"], ttl):
                if waited:
                    log("info", f"{kind} {lock_id} 等待 {waited:.1f}s 后获取成功")
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            step = min(5.0, remaining)
            log("warn", f"{kind} {lock_id} 被占用，{step:.1f}s 后重试")
            self._sleep(step)
            waited += step

        holder = (self.store.list_device_locks() or {}).get(lock_id) or {}
        by = f"（占用者 run {holder.get('run_id')}）" if holder.get("run_id") else ""
        msg = (
            f"{kind} {lock_id} 被其他运行占用{by}，等待 {wait_sec}s 后仍未释放"
            if wait_sec > 0
            else f"{kind} {lock_id} 被其他运行占用{by}（未配置 wait_sec，不等待）"
        )
        return CapabilityResult.failure(
            "DEVICE_BUSY", msg, retryable=False,
            device=lock_id, wait_sec=wait_sec, holder=holder or None,
        )

    @staticmethod
    def _wait_sec(raw: Any) -> float:
        """解析节点的 wait_sec（容忍字符串与非法值，非法按 0 处理）。"""
        if raw is None:
            return 0.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return value if value > 0 else 0.0

    def _resolve_target(self, run: dict[str, Any], params: dict[str, Any]) -> TargetDef | None:
        """按 params.target → 节点默认 → 第一个 target 的顺序解析。

        ``target_host`` / ``target_device`` 允许同一个 target 定义连到不同的机器，
        与 ``verify_host`` / ``verify_device`` 是同一套思路，区别只在**作用于哪条
        通道**：``verify_*`` 只覆盖 ``__verify_runner__``（deploy 里跑在设备上的那条），
        ``target_*`` 覆盖主通道 ``__runner__``。

        为什么需要后者：实验室六台同型号机器共用 ``device_picos`` 一份定义（登录
        方式、账号、login_shell 全一样，只有地址不同）。只读节点（如抓初始配置）
        既要连对机器、又用不上 deploy 那种「控制机 + 设备」双通道，没有这对参数
        就只能永远连 target 里写死的那台。
        """
        key = params.get("target") or (self.wf.defaults or {}).get("target")
        if not key and self.wf.targets:
            key = next(iter(self.wf.targets))
        if not key:
            return None
        if key not in self.wf.targets:
            raise EngineError(f"target {key!r} 未在定义中声明")
        target = self.wf.targets[key]

        host = params.get("target_host")
        if isinstance(host, str) and host.strip():
            target = replace(target, host=host.strip())

        device_name = params.get("target_device")
        if isinstance(device_name, str) and device_name.strip():
            creds = (target.extra or {}).get("device_credentials")
            if isinstance(creds, dict) and creds:
                patch = creds.get(device_name.strip())
                if not isinstance(patch, dict):
                    # 与 verify_device 同一取舍：配了按机器区分的凭据表却没这台，
                    # 静默回落到共享密码就会拿 A 机密码连 B 机。
                    raise EngineError(
                        f"target {key!r} 的 extra.device_credentials 里没有"
                        f"设备 {device_name.strip()!r}（已配置 {sorted(creds)}）；"
                        "静默回落会拿别的机器的密码去连，报出来的却是认证失败"
                    )
                merged = dict(target.extra or {})
                merged.update(patch)
                target = replace(target, extra=merged)
        return target

    def _interpolated_params(
        self, run: dict[str, Any], node: NodeDef
    ) -> dict[str, Any]:
        scope = self._scope(run)
        try:
            merged = interpolate(dict(node.params), scope)
        except ExprError as e:
            raise EngineError(f"节点 {node.key!r} 参数插值失败: {e}") from e
        if not isinstance(merged, dict):
            raise EngineError(f"节点 {node.key!r} 参数必须是映射")
        return merged

    # ------------------------------------------------------------ agent

    def _dispatch_agent(
        self,
        run_id: str,
        run: dict[str, Any],
        node: NodeDef,
        iteration: int,
        attempt: int,
    ) -> RunOutcome:
        """派发 agent 任务并停下，等 Harness 拉取。"""
        lease = int(self._defaults["agent_lease_sec"])
        inputs = self._interpolated_params(run, node)
        merged_inputs = {**inputs, **interpolate(dict(node.inputs), self._scope(run))}

        nr = self.store.create_node_run(
            run_id, node.key, iteration, attempt, redact_params(merged_inputs)
        )
        self.store.dispatch_agent_task(nr["id"], lease_sec=lease)

        if run["status"] != RunStatus.WAITING_FOR_AGENT.value:
            self.store.set_run_status(
                run_id,
                RunStatus.WAITING_FOR_AGENT,
                current_node=node.key,
                event_payload={"task_id": nr["id"], "node_key": node.key},
            )
        return RunOutcome(
            run_id,
            RunStatus.WAITING_FOR_AGENT.value,
            node.key,
            f"等待 Agent 处理 {node.key}",
            waiting_task_id=nr["id"],
        )

    def submit_agent_result(
        self, task_id: str, claim_token: str, result: dict[str, Any]
    ) -> RunOutcome:
        """Harness 回传结果。校验 token + 租约 + schema 后才接受。"""
        replayed = self.store.find_replayed_submission(task_id, result)
        if replayed is not None:
            # 同一次提交的重放：结果与已落盘的一致，状态不会再变。
            # 直接回报当前 run 状态，避免调用方把「响应丢失」当成提交失败。
            run = self._require_run(replayed["run_id"])
            return RunOutcome(
                run["id"],
                run["status"],
                run.get("current_node"),
                "该结果此前已被接受（重放提交），未重复推进",
            )

        row = self.store.verify_claim(task_id, claim_token)
        run_id = row["run_id"]
        node = self.wf.node(row["node_key"])

        # ---- schema 校验
        schema = node.result_schema
        if isinstance(schema, str) and schema:
            p = Path(schema)
            if p.is_file():
                schema = json.loads(p.read_text(encoding="utf-8"))
            else:
                schema = None
        if isinstance(schema, dict) and schema:
            errs = validate_schema(result, schema)
            if errs:
                raise EngineError(
                    "结果不符合 result_schema: " + "; ".join(errs[:8])
                )

        # ---- 接受
        self.store.finish_node(
            task_id,
            NodeStatus.SUCCEEDED,
            output={"result": result},
        )
        self._merge_agent_output(run_id, node, result, row["iteration"])
        self._apply_input_from(run_id, node, result)

        # 从 WAITING_FOR_AGENT 回到 RUNNING
        r = self._require_run(run_id)
        if RunStatus(r["status"]) == RunStatus.WAITING_FOR_AGENT:
            self.store.set_run_status(run_id, RunStatus.RUNNING)
        self._advance_pc(run_id, node)
        return self.advance(run_id)

    def _merge_agent_output(
        self, run_id: str, node: NodeDef, result: dict[str, Any], iteration: int
    ) -> None:
        run = self._require_run(run_id)
        ctx = dict(run["context"])
        entry = dict(ctx.get(node.key) or {})
        entry["output"] = result
        entry["iteration"] = iteration
        entry["attempt"] = 0
        ctx[node.key] = entry
        self.store.update_run_context(run_id, context=ctx)

    # ------------------------------------------------------------ gate

    def _check_attached_gate(
        self,
        run: dict[str, Any],
        node: NodeDef,
        nr: dict[str, Any],
        result: CapabilityResult,
        iteration: int,
    ) -> RunOutcome | None:
        """对能力节点的输出执行其挂载的门禁。

        证据范围严格限定为该节点自己产出的证据——把上游节点的证据算进来
        会让门禁在"本次测试没有任何输出"时仍然通过。
        """
        gate = self.wf.gates[node.gate or ""]  # type: ignore[index]
        evidence = self._persist_and_collect(run["id"], nr["id"], result)
        verdict_value = (result.outputs or {}).get("verdict")

        # 门禁在 _merge_output 之前判定，此时 nodes.<本节点> 还不存在。
        # 若不把本次输出临时注入 scope，"nodes.build.output.exit_code == 0"
        # 这类引用自身输出的 accept_when 会恒为假——门禁永远过不去。
        # 只注入到本次求值用的 scope，不写回 run context：门禁没过时
        # 不该留下"这个节点已成功"的上下文。
        scope = self._scope(run)
        ctx_view = dict(scope.get("nodes") or {})
        ctx_view[node.key] = {
            "output": dict(result.outputs or {}),
            "summary": result.summary,
            "iteration": iteration,
        }
        scope = {**scope, "nodes": ctx_view}

        decision = gate_mod.evaluate_gate(
            gate,
            scope=scope,
            evidence=evidence,
            artifact_root=self.artifact_root,
            verdict_value=str(verdict_value) if verdict_value is not None else None,
        )
        self.store.append_event(
            run["id"], "gate.evaluated", decision.to_dict(),
            node_key=node.key, iteration=iteration,
        )
        if decision.passed:
            return None

        msg = f"门禁 {gate.key!r} 未通过（{decision.verdict.value}）"
        # 被门禁拦下的节点，output 不能只留 verdict/gate：那等于把能力层的诊断
        # 信息（test.run 的 reason/total/failed、build 的 exit_code/steps 等）丢掉，
        # 人工判断「是测试挂了还是命令根本没跑成」就只能翻 node.log 事件。
        # 这里以能力输出为底，再覆盖 verdict/gate 两个门禁字段——
        # 门禁结论优先，但原始证据仍然可查。
        failure_output: dict[str, Any] = dict(result.outputs or {})
        failure_output["verdict"] = decision.verdict.value
        failure_output["gate"] = decision.to_dict()
        self.store.finish_node(
            nr["id"], NodeStatus.FAILED,
            output=failure_output,
            result=result,
            error={"code": "GATE_FAILED", "message": msg, "retryable": False,
                   "gate": decision.to_dict()},
        )
        if gate.on_fail == "fail":
            self._fail(run["id"], nr["id"], node.key, msg, decision.to_dict())
            return RunOutcome(run["id"], RunStatus.FAILED.value, node.key, msg)
        self.store.set_run_status(
            run["id"], RunStatus.WAITING_FOR_HUMAN, current_node=node.key,
            event_payload={"gate": decision.to_dict()},
        )
        self.store.add_human_action(
            run["id"], nr["id"], "gate_failed", msg, decision.to_dict()
        )
        return RunOutcome(run["id"], RunStatus.WAITING_FOR_HUMAN.value, node.key, msg)

    def _persist_and_collect(
        self, run_id: str, node_run_id: str, result: CapabilityResult
    ) -> list[dict[str, Any]]:
        """把证据入库并返回门禁可直接使用的证据列表。"""
        result = self._persist_evidence(run_id, node_run_id, result)
        out: list[dict[str, Any]] = []
        for ev in result.evidence:
            rel = (ev.meta or {}).get("rel_path")
            if not rel:
                continue
            out.append({
                "type": ev.type.value if hasattr(ev.type, "value") else str(ev.type),
                "rel_path": rel,
                "sha256": (ev.meta or {}).get("sha256", ""),
                "artifact_id": ev.artifact_id,
                "summary": ev.summary,
            })
        return out

    def _run_gate(
        self,
        run_id: str,
        run: dict[str, Any],
        node: NodeDef,
        iteration: int,
        attempt: int = 0,
    ) -> RunOutcome | None:
        gate = self.wf.gates[node.gate or ""]  # type: ignore[index]
        # attempt 必须由调用方按已有记录数算出（同 _execute 里的 len(existing)）。
        # 原实现硬编码 0，门禁被人工 retry 重入时第二圈必撞
        # UNIQUE(run_id,node_key,iteration,attempt)。依据：ISSUE-MCP-1。
        nr = self.store.create_node_run(
            run_id, node.key, iteration, attempt, {"gate": gate.key}
        )
        self.store.start_node(nr["id"])

        evidence = self._collect_evidence(run_id)
        scope = self._scope(run)
        decision = gate_mod.evaluate_gate(
            gate,
            scope=scope,
            evidence=evidence,
            artifact_root=self.artifact_root,
        )

        if decision.passed:
            self.store.finish_node(
                nr["id"],
                NodeStatus.SUCCEEDED,
                output={"verdict": Verdict.PASS.value, "gate": decision.to_dict()},
            )
            self._advance_pc(run_id, node)
            return None

        # 未通过
        # 输出里除结论外要带上「门禁到底看了哪些证据」：门禁节点本身没有能力层
        # 输出可继承（与 ISSUE-ENGINE-3 修的能力节点不同），如果只写 verdict/gate，
        # 人工翻 node_run 时看不出「证据是不是压根没采到」。依据：ISSUE-GATE-DIAG-1。
        self.store.finish_node(
            nr["id"],
            NodeStatus.FAILED,
            output={
                "verdict": decision.verdict.value,
                "gate": decision.to_dict(),
                "checked_evidence": len(evidence),
                "evidence": [
                    {
                        "type": ev.get("type"),
                        "rel_path": ev.get("rel_path"),
                        "artifact_id": ev.get("artifact_id"),
                    }
                    for ev in evidence[:20]
                ],
            },
            error={
                "code": "GATE_FAILED",
                "message": "门禁未通过: " + "; ".join(decision.reasons[:6]),
                "retryable": False,
                "gate": decision.to_dict(),
            },
        )
        msg = f"门禁 {gate.key!r} 未通过（{decision.verdict.value}）"
        if gate.on_fail == "fail":
            self._fail(run_id, nr["id"], node.key, msg, decision.to_dict())
            return RunOutcome(run_id, RunStatus.FAILED.value, node.key, msg)
        self.store.set_run_status(
            run_id, RunStatus.WAITING_FOR_HUMAN, current_node=node.key,
            event_payload={"gate": decision.to_dict()},
        )
        self.store.add_human_action(
            run_id, nr["id"], "gate_failed", msg, decision.to_dict()
        )
        return RunOutcome(run_id, RunStatus.WAITING_FOR_HUMAN.value, node.key, msg)

    # ------------------------------------------------------------ 失败处理

    def _on_failure(
        self,
        run_id: str,
        node: NodeDef,
        iteration: int,
        attempt: int,
        max_attempts: int,
        message: str,
        *,
        retryable: bool,
        node_run_id: str | None,
    ) -> RunOutcome | None:
        if retryable and attempt + 1 < max_attempts:
            backoff = self._backoff(attempt)
            self.store.append_event(
                run_id,
                "node.retry_scheduled",
                {"attempt": attempt + 1, "backoff_sec": backoff, "reason": message},
                node_key=node.key,
                iteration=iteration,
            )
            if backoff:
                self._sleep(backoff)
            return None  # 回到主循环，本轮 attempt+1

        on_ex = node.on_exhausted or self._defaults["on_exhausted"]
        detail = {
            "node": node.key,
            "attempts": attempt + 1,
            "max_attempts": max_attempts,
            "message": message,
        }
        if on_ex == "pause_for_human":
            self.store.set_run_status(
                run_id, RunStatus.WAITING_FOR_HUMAN, current_node=node.key,
                event_payload=detail,
            )
            self.store.add_human_action(
                run_id, node_run_id, "node_failed", message, detail
            )
            return RunOutcome(run_id, RunStatus.WAITING_FOR_HUMAN.value, node.key, message)

        if on_ex == "continue":
            # 节点状态保持 FAILED（它确实失败了，报告里要能看出这一段是
            # 「取不到」而不是「取到了但为空」）；只把「已按 continue 放行」
            # 记成事件，再按线性顺序前进。不走 _advance_pc：该节点若是循环体
            # 末节点，伪造成「循环走完」会回跳入口。
            self.store.append_event(
                run_id, "node.continued_on_failure", detail, node_key=node.key,
                iteration=iteration,
            )
            self._set_current(run_id, node.key)
            return None

        self._fail(run_id, node_run_id, node.key, message, detail)
        return RunOutcome(run_id, RunStatus.FAILED.value, node.key, message)

    def _backoff(self, attempt: int) -> int:
        seq = self._defaults.get("backoff_sec") or []
        if not isinstance(seq, list) or not seq:
            return 0
        idx = min(attempt, len(seq) - 1)
        return int(seq[idx])

    def _fail(
        self,
        run_id: str,
        node_run_id: str | None,
        node_key: str,
        message: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        # 设计 §1.8 规则 3：运行进入 FAILED 必须强制释放该 run 的全部设备锁。
        # 能力节点正常路径会在 _run_capability 里释放；这里是兜底——门禁失败、
        # when 表达式错误、循环耗尽、能力崩溃等路径不会经过那个 finally。
        try:
            self.store.release_run_devices(run_id)
        except Exception:  # 释放失败不能掩盖真正的失败原因
            pass
        self.store.set_run_status(
            run_id,
            RunStatus.FAILED,
            current_node=node_key,
            error={"code": "NODE_FAILED", "message": message, **(detail or {})},
            event_payload=detail or {"message": message},
        )

    # ------------------------------------------------------------ 完成

    def _finalize(self, run: dict[str, Any]) -> RunOutcome:
        run_id = run["id"]
        self.store.release_run_devices(run_id)
        target = self.wf.final_status
        status = RunStatus(target) if target in {s.value for s in RunStatus} else RunStatus.WAITING_FOR_REVIEW
        self.store.set_run_status(
            run_id, status, event_payload={"final": True}
        )
        return RunOutcome(run_id, status.value, reason="工作流全部节点完成")

    # ------------------------------------------------------------ 工具

    def _require_run(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise EngineError(f"运行实例不存在: {run_id}")
        return run

    def _scope(self, run: dict[str, Any]) -> dict[str, Any]:
        return {
            "nodes": run["context"],
            "inputs": run["bug_input"],
            "loop": run["loop_state"],
            "run": {
                "id": run["id"],
                "status": run["status"],
                "current_node": run["current_node"],
            },
            "config": dict(self._defaults),
            "env": {},
        }

    def _merge_output(
        self,
        run_id: str,
        node: NodeDef,
        result: CapabilityResult,
        iteration: int,
    ) -> None:
        run = self._require_run(run_id)
        ctx = dict(run["context"])
        entry = dict(ctx.get(node.key) or {})
        entry["output"] = result.outputs
        entry["summary"] = result.summary
        entry["iteration"] = iteration
        ctx[node.key] = entry
        self.store.update_run_context(run_id, context=ctx)

    def _apply_input_from(
        self, run_id: str, node: NodeDef, outputs: dict[str, Any] | None
    ) -> None:
        """把 ``node.input_from`` 指定的输出整体写回 ``run["bug_input"]``。

        键不存在或不是 dict 时什么都不做——清空 inputs 只会让后续每步都报
        「缺少字段」，掩盖真正的错因。见 ISSUE-INTAKE-DEAD-1。
        """
        key = node.input_from
        if not key or not isinstance(outputs, dict):
            return
        value = outputs.get(key)
        if not isinstance(value, dict):
            return
        self.store.update_run_input(run_id, dict(value))

    def _assign_artifact_ids(
        self, run_id: str, node_run_id: str, result: CapabilityResult
    ) -> CapabilityResult:
        """把证据写入 artifact 表，并返回**回填了 artifact_id 的新结果**。

        ``EvidenceRef`` 是 frozen dataclass（见 contracts.py），不能就地赋值；
        直接用 ``dataclasses.replace`` 造新对象。原实现写 ``ev.artifact_id = aid``
        会在任何返回证据的能力上抛 FrozenInstanceError——这是被
        tests/unit/test_loop_exit.py 抓出来的真实缺陷。
        """
        new_evidence: list[Any] = []
        for ev in result.evidence:
            meta = ev.meta or {}
            rel = meta.get("rel_path")
            if ev.artifact_id or not rel:
                new_evidence.append(ev)
                continue
            aid = self.store.add_artifact(
                run_id,
                node_run_id,
                meta.get("name") or Path(rel).name,
                rel,
                meta.get("sha256", ""),
                int(meta.get("bytes", 0)),
                meta.get("mime"),
            )
            new_evidence.append(replace(ev, artifact_id=aid))
        return replace(result, evidence=new_evidence)

    def _persist_evidence(
        self, run_id: str, node_run_id: str, result: CapabilityResult
    ) -> CapabilityResult:
        """入库证据并返回回填后的结果，供调用方继续使用。"""
        return self._assign_artifact_ids(run_id, node_run_id, result)

    def _collect_evidence(self, run_id: str) -> list[dict[str, Any]]:
        """收集本次 run 的全部证据（门禁用）。"""
        arts = self.store.list_artifacts(run_id)
        out: list[dict[str, Any]] = []
        for a in arts:
            # 证据类型从 node_run 的输出里找会更准，这里用 artifact 名推断不可靠，
            # 因此从 run_event 里记录的 evidence 元数据恢复。
            out.append(a)
        # 补 type：从 artifact 名后缀/记录里读不到时，用 node_run 的 output.evidence
        type_map = self._evidence_type_map(run_id)
        for a in out:
            a["type"] = type_map.get(a["id"], "log")
            a["rel_path"] = a["rel_path"]
        return out

    def _evidence_type_map(self, run_id: str) -> dict[str, str]:
        """从 node_run.output 里恢复 artifact_id → evidence type 的映射。"""
        mapping: dict[str, str] = {}
        for nr in self.store.list_node_runs(run_id):
            out = nr.get("output") or {}
            for ev in (out.get("evidence") or []):
                if isinstance(ev, dict) and ev.get("artifact_id"):
                    mapping[ev["artifact_id"]] = str(ev.get("type") or "log")
        return mapping
