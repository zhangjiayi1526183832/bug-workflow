"""运行时装配：把 Store / 定义 / Engine / 能力注册接到一起。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.3（单进程部署）。

MCP 层与 HTTP API 层都只依赖 ``Runtime``，不直接碰 Store 或 Engine。
这样两条对外通道共享同一份状态机，行为不会漂移。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import RunStatus, WorkflowDef
from .db.store import Store, new_id
from .engine.engine import Engine, RunOutcome, validate_schema
from .engine.loader import DefinitionError, load_workflow_def

__all__ = ["Runtime", "RuntimeError_", "InputValidationError"]

log = logging.getLogger("bugfix.runtime")


class RuntimeError_(Exception):
    """运行时装配/调用错误。"""


class InputValidationError(RuntimeError_):
    """``bug_input`` 不满足工作流定义的 ``inputs_schema``。

    单独成类而不是复用 ``RuntimeError_``：调用方（MCP / HTTP）需要把
    「你传的输入缺字段」和「服务端装配出问题」区分开，前者改请求就能好。
    继承 ``RuntimeError_`` 是为了让现有 ``except RuntimeError_``（API 层 400）
    照旧接住，不必改动别人负责的文件。
    """


class Runtime:
    """进程级单例，持有 DB、定义缓存与执行引擎。

    线程安全策略：SQLite 连接本身用 ``check_same_thread=False`` + 每操作独立游标；
    真正的串行化靠 ``_advance_lock`` 保护同一个 run 的推进，
    不同 run 之间允许并行（能力执行是阻塞的，所以用线程池）。
    """

    def __init__(
        self,
        db_path: str | Path,
        definitions_dir: str | Path,
        artifact_root: str | Path,
        *,
        default_definition: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.definitions_dir = Path(definitions_dir)
        self.artifact_root = Path(artifact_root)
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.store = Store(self.db_path)
        self.store.init_schema()
        self._defs: dict[str, tuple[WorkflowDef, str]] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._default_definition = default_definition
        self._load_definitions()

    # ------------------------------------------------------------ 定义

    def _load_definitions(self) -> None:
        """加载 definitions_dir 下所有 .yaml/.yml，并写入 workflow_def 表。"""
        if not self.definitions_dir.is_dir():
            log.warning("定义目录不存在，跳过加载: %s", self.definitions_dir)
            return
        for p in sorted(self.definitions_dir.glob("*.y*ml")):
            try:
                wf, raw = load_workflow_def(p)
            except DefinitionError as e:
                log.error("定义加载失败 %s: %s", p.name, e)
                continue
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            self.store.upsert_workflow_def(wf.id, wf.version, sha, raw)
            self._defs[wf.id] = (wf, raw)
            log.info("已加载定义 %s v%s (%s)", wf.id, wf.version, p.name)
        if self._defs and self._default_definition is None:
            self._default_definition = next(iter(self._defs))

    def get_definition(self, def_id: str | None = None) -> WorkflowDef:
        key = def_id or self._default_definition
        if not key:
            raise RuntimeError_("没有任何已加载的工作流定义")
        if key not in self._defs:
            raise RuntimeError_(f"未找到定义 {key!r}，已加载: {sorted(self._defs)}")
        return self._defs[key][0]

    def list_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "id": wf.id,
                "version": wf.version,
                "nodes": list(wf.node_order),
                "loops": {k: {"entry": v.entry, "max_rounds": v.max_rounds} for k, v in wf.loops.items()},
                "gates": sorted(wf.gates),
            }
            for wf, _ in self._defs.values()
        ]

    # ------------------------------------------------------------ run 生命周期

    def _lock(self, run_id: str) -> threading.RLock:
        with self._locks_guard:
            if run_id not in self._locks:
                self._locks[run_id] = threading.RLock()
            return self._locks[run_id]

    def _engine(self, def_id: str | None = None) -> Engine:
        wf = self.get_definition(def_id)
        return Engine(self.store, wf, self.artifact_root)

    def create_run(
        self, bug_input: dict[str, Any], *, def_id: str | None = None
    ) -> dict[str, Any]:
        wf = self.get_definition(def_id)
        if not isinstance(bug_input, dict):
            raise RuntimeError_("bug_input 必须是对象")
        self._validate_input(wf, bug_input)
        run = self.store.create_run(wf.id, wf.version, bug_input)
        self.store.append_event(
            run["id"], "run.created", {"input": bug_input, "def": wf.id}
        )
        return run

    # ------------------------------------------------------- 输入校验（V1 §11-2）

    def _validate_input(self, wf: WorkflowDef, bug_input: dict[str, Any]) -> None:
        """按定义里的 ``inputs_schema`` 校验输入。

        设计依据：V1 §11-2「``inputs_schema`` 校验，无平台耦合」。

        为什么必须在建 run 之前校验：``intake.normalize`` 也会查必填字段，但那是
        第 1 个节点，等它失败时 run 已经建好、事件已落库、MCP 调用方拿到的是一个
        run_id 而不是「你少传了 title」。校验放在入口，错误就在入口报。

        刻意复用 ``engine.validate_schema`` 而不是引入 jsonschema：仓库里已有
        一份自研子集校验器（agent 结果校验用的就是它），多一份实现就会像
        ISSUE-GATE-SHA-1 那样慢慢分叉。它已支持本仓 schema 用到的全部关键字
        （type / required / properties / additionalProperties / items / enum /
        const / oneOf / minimum / maximum / minLength / maxLength）。
        """
        raw = wf.inputs_schema
        if not raw:
            return
        if isinstance(raw, dict):
            schema = raw
        else:
            schema = self._load_schema_file(wf, str(raw))
        if not isinstance(schema, dict) or not schema:
            return

        errs = validate_schema(bug_input, schema)
        if errs:
            raise InputValidationError(
                f"bug_input 不符合 {wf.id!r} 的 inputs_schema: " + "; ".join(errs[:8])
            )

    def _load_schema_file(self, wf: WorkflowDef, ref: str) -> dict[str, Any]:
        """定位并读入 schema 文件。

        依次尝试：``Path(ref)``（相对当前工作目录，与 ``result_schema`` 的既有
        解析方式一致）、``definitions_dir 的父目录``（生产定义写
        ``schemas/bug_fix_input.json``，相对仓库根，而 definitions 在仓库根下一层）、
        ``definitions_dir``（定义与 schema 放同一目录的部署方式）。
        """
        candidates = [
            Path(ref),
            self.definitions_dir.parent / ref,
            self.definitions_dir / ref,
        ]
        for p in candidates:
            if p.is_file():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError) as e:
                    raise RuntimeError_(
                        f"定义 {wf.id!r} 的 inputs_schema 读取失败（{p}）: {e}"
                    ) from e
        # 声明了却找不到，不能静默跳过——静默跳过等于没有校验
        tried = ", ".join(str(c) for c in candidates)
        raise RuntimeError_(
            f"定义 {wf.id!r} 声明了 inputs_schema={ref!r}，但以下位置都不存在该文件: {tried}"
        )

    def start_run(self, run_id: str) -> RunOutcome:
        with self._lock(run_id):
            run = self._require(run_id)
            eng = self._engine(run["def_id"])
            return eng.start(run_id)

    def advance_run(self, run_id: str) -> RunOutcome:
        with self._lock(run_id):
            run = self._require(run_id)
            eng = self._engine(run["def_id"])
            return eng.advance(run_id)

    def resume_run(self, run_id: str) -> RunOutcome:
        with self._lock(run_id):
            run = self._require(run_id)
            eng = self._engine(run["def_id"])
            return eng.resume(run_id)

    def pause_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        with self._lock(run_id):
            self._require(run_id)
            self.store.set_run_status(
                run_id, RunStatus.PAUSED, event_payload={"reason": reason}
            )
            return self.store.get_run(run_id)  # type: ignore[return-value]

    def cancel_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        with self._lock(run_id):
            self._require(run_id)
            self.store.release_run_devices(run_id)
            self.store.set_run_status(
                run_id, RunStatus.CANCELLED, event_payload={"reason": reason}
            )
            return self.store.get_run(run_id)  # type: ignore[return-value]

    # ------------------------------------------------------------ agent 交接

    def claim_agent_task(
        self, worker_id: str, run_id: str | None = None
    ) -> dict[str, Any] | None:
        task = self.store.claim_agent_task(
            worker_id,
            self._agent_lease_sec(),
            run_id,
            max_expiries=self._agent_max_expiries(),
        )
        if task is None:
            return None
        row = self.store.get_node_run(task.task_id)
        if not row:
            raise RuntimeError_(f"任务消失: {task.task_id}")
        run = self._require(row["run_id"])
        node = self.get_definition(run["def_id"]).node(task.node_key)
        return {
            "task_id": task.task_id,
            "claim_token": task.claim_token,
            "run_id": run["id"],
            "node_key": task.node_key,
            "node_type": "agent",
            "iteration": task.iteration,
            "lease_expires_at": task.lease_expires_at,
            "instructions": task.instructions or node.instructions,
            "inputs": task.inputs,
            "result_schema": task.result_schema
            or (node.result_schema if isinstance(node.result_schema, dict) else None),
        }

    def heartbeat(self, task_id: str, claim_token: str) -> dict[str, Any]:
        renewed = self.store.heartbeat_agent_task(
            task_id, claim_token, self._agent_lease_sec()
        )
        # store.heartbeat_agent_task 返回 {"lease_expires_at": "..."}；
        # 原实现把整个 dict 当成时间戳塞进 lease_expires_at，
        # 调用方拿到的是 {"lease_expires_at": {"lease_expires_at": "..."}}。
        # 依据：ISSUE-MCP-2（docs/ISSUES.md），发现者 mcp-layer。
        expires = (
            renewed.get("lease_expires_at")
            if isinstance(renewed, dict)
            else renewed
        )
        if not isinstance(expires, str):
            raise RuntimeError_(
                f"心跳返回的租约时间格式异常: {renewed!r}"
            )
        return {"task_id": task_id, "lease_expires_at": expires}

    def submit_agent_result(
        self, task_id: str, claim_token: str, result: dict[str, Any]
    ) -> RunOutcome:
        row = self.store.verify_claim(task_id, claim_token)
        run_id = row["run_id"]
        with self._lock(run_id):
            run = self._require(run_id)
            eng = self._engine(run["def_id"])
            return eng.submit_agent_result(task_id, claim_token, result)

    def _run_of(self, task_id: str) -> str:
        row = self.store.get_node_run(task_id)
        if not row:
            raise RuntimeError_(f"任务不存在: {task_id}")
        return row["run_id"]

    def _agent_lease_sec(self) -> int:
        wf = self.get_definition()
        val = (wf.agent_defaults or {}).get("claim_lease_sec")
        return int(val or (wf.defaults or {}).get("agent_lease_sec") or 1800)

    def _agent_max_expiries(self) -> int:
        """连续租约过期上限，来自定义的 ``agent_defaults.max_lease_expiries``。

        设计要求（§5.3）：连续过期超过上限说明 Agent 侧有系统性问题，
        应该转人工而不是无限重派。原实现把 3 硬编码在 store 里，
        定义里写多少都不生效——ISSUE-LEASE-1。
        """
        wf = self.get_definition()
        val = (wf.agent_defaults or {}).get("max_lease_expiries")
        try:
            limit = int(val)
        except (TypeError, ValueError):
            return 3
        return limit if limit > 0 else 3

    # ------------------------------------------------------------ 人工干预

    def pending_human(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """列「当前正在等人工处理」的动作。

        语义边界（ISSUE-API-3/4）：
        - 只看状态为 WAITING_FOR_HUMAN 的 run。已经在等人工，才有 pending；
          跑过了、取消了的 run 上那些历史动作不再 pending。
        - 两条分支（指定 run_id / 全量）返回结构一致，都带 run_id 键，
          调用方不需要为某条分支补字段。
        - 要看历史动作请用 list_human_actions()，别用这个。
        """
        if run_id:
            run = self.store.get_run(run_id)
            if not run or run.get("status") != RunStatus.WAITING_FOR_HUMAN.value:
                return []
            runs = [run]
        else:
            runs = self.store.list_runs(status=RunStatus.WAITING_FOR_HUMAN, limit=50)
        out: list[dict[str, Any]] = []
        for run in runs:
            for h in self.store.list_human_actions(run["id"]):
                out.append({**h, "run_id": run["id"]})
        return out

    def list_human_actions(self, run_id: str) -> list[dict[str, Any]]:
        """列某个 run 的人工动作历史（不限于 pending）。"""
        return self.store.list_human_actions(run_id)

    def submit_human_action(
        self,
        run_id: str,
        action: str,
        *,
        reason: str = "",
        payload: dict[str, Any] | None = None,
        actor: str = "human",
    ) -> RunOutcome:
        """人工动作：retry（重跑当前节点）/ skip（放弃该节点继续往下）/ resume（继续）/ abort（终止）。"""
        self._require(run_id)
        self.store.add_human_action(run_id, None, action, reason, payload or {}, actor)
        if action == "abort":
            self.store.release_run_devices(run_id)
            self.store.set_run_status(
                run_id, RunStatus.CANCELLED, event_payload={"reason": reason or "human abort"}
            )
            return RunOutcome(run_id, RunStatus.CANCELLED.value, reason=reason)
        if action == "retry":
            # 把当前失败节点标记为已放弃，并把指针回退到它的前驱，让它重跑
            reset = self.store.reset_failed_node_run(run_id)
            if reset:
                self._rewind_to(run_id, reset["node_key"])
            return self.resume_run(run_id)
        if action == "skip":
            # 跳过：把失败节点标记为 SKIPPED，指针留在该节点（语义见 engine 的
            # current_node = 已执行完的节点），于是下一次从它的后继开始。
            # 这与 retry 的差别：retry 回退到前驱重跑同一节点，skip 不再执行它。
            skipped = self.store.reset_failed_node_run(
                run_id, reason=reason or "人工跳过"
            )
            if skipped:
                self._resume_after(run_id, skipped["node_key"])
            return self.resume_run(run_id)
        return self.resume_run(run_id)

    def _resume_after(self, run_id: str, node_key: str) -> None:
        """把 current_node 设成 node_key 本身，使下一个被执行的是它的后继。"""
        run = self._require(run_id)
        wf = self.get_definition(run["def_id"])
        if node_key not in wf.node_order:
            return
        with self.store.tx() as cur:
            cur.execute(
                "UPDATE workflow_run SET current_node = ? WHERE id = ?",
                (node_key, run_id),
            )

    def _rewind_to(self, run_id: str, node_key: str) -> None:
        """把 current_node 设成 node_key 在 order 中的前驱，使该节点重新执行。"""
        run = self._require(run_id)
        wf = self.get_definition(run["def_id"])
        order = wf.node_order
        if node_key not in order:
            return
        idx = order.index(node_key)
        prev = order[idx - 1] if idx > 0 else None
        with self.store.tx() as cur:
            cur.execute(
                "UPDATE workflow_run SET current_node = ? WHERE id = ?", (prev, run_id)
            )

    # ------------------------------------------------------------ 查询

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self.store.get_run(run_id)
        if not run:
            return None
        run["node_runs"] = self.store.list_node_runs(run_id)
        run["artifacts"] = self.store.list_artifacts(run_id)
        return run

    def get_logs(
        self, run_id: str, since_seq: int = 0, limit: int = 200
    ) -> dict[str, Any]:
        rows, cursor = self.store.list_events(run_id, since_seq, limit)
        return {"events": rows, "cursor": cursor}

    def _require(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if not run:
            raise RuntimeError_(f"运行实例不存在: {run_id}")
        return run

    # ------------------------------------------------------------ 后台驱动

    def recover(self) -> dict[str, int]:
        """进程重启后的自愈：RUNNING 节点标失败，过期 agent 租约回收。"""
        stats = self.store.recover_interrupted()
        log.info("恢复完成: %s", stats)
        return stats

    def tick(self) -> list[RunOutcome]:
        """调度器一次心跳：推进所有 RUNNING 的 run，并清理过期租约。"""
        self.store.sweep_expired_locks()
        outcomes: list[RunOutcome] = []
        for run in self.store.list_runs(status=RunStatus.RUNNING, limit=50):
            try:
                outcomes.append(self.advance_run(run["id"]))
            except Exception:
                log.exception("推进 run %s 失败", run["id"])
        return outcomes

    def close(self) -> None:
        self.store.close()
