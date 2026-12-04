"""SQLite 持久化层。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §3、§4、§5。

关键约束：
  - 单写入者（引擎 Scheduler），用 ``BEGIN IMMEDIATE`` 保证「取任务」不重复派发。
  - 状态转移必须经过 ``ALLOWED_RUN_TRANSITIONS`` 校验。
  - 每次状态变更同时追加 ``run_event``，事件日志是审计与恢复的依据。

本模块**不**包含业务逻辑（循环、门禁），只做存取 + 一致性保证。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ..contracts import (
    ALLOWED_RUN_TRANSITIONS,
    AgentTask,
    CapabilityResult,
    EvidenceRef,
    NodeStatus,
    RunStatus,
    TERMINAL_RUN_STATUSES,
)

SCHEMA_VERSION = 2

#: 设计 §5.3：Agent 租约连续过期次数的默认上限。定义里的
#: ``agent_defaults.max_lease_expiries`` 会覆盖它（见 claim_agent_task）。
DEFAULT_MAX_LEASE_EXPIRIES = 3


class StoreError(Exception):
    """存储层错误基类。"""


class InvalidTransition(StoreError):
    """非法状态转移。"""


def utcnow() -> str:
    """统一的 ISO-8601 UTC 时间字符串（秒精度，带 Z）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def future(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _is_expired(ts: str | None, now: str | None = None) -> bool:
    if not ts:
        return True
    return ts <= (now or utcnow())


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Store:
    """线程安全的 SQLite 封装。

    用法::

        store = Store("data/bugfix.db")
        store.init_schema()
        with store.tx() as cur:
            ...
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,  # 手动管理事务
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 30000")

    # ------------------------------------------------------------ 基础设施

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Cursor]:
        """写事务。失败自动回滚。"""
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
        except Exception:
            cur.execute("ROLLBACK")
            raise
        else:
            cur.execute("COMMIT")
        finally:
            cur.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Cursor]:
        cur = self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def init_schema(self) -> None:
        """建表 + 版本记录。幂等。"""
        sql = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
        self._conn.executescript(sql)
        cur = self._conn.cursor()
        cur.execute("PRAGMA user_version")
        current = cur.fetchone()[0]
        if current == 0:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif current > SCHEMA_VERSION:
            raise StoreError(
                f"数据库版本 {current} 高于代码期望的 {SCHEMA_VERSION}，拒绝启动"
            )
        else:
            self._migrate(cur, current)
        # 不能写进 schema.sql：老库先执行 schema.sql 时 external_json 还没补上，
        # 带该列的 partial index 会报 no such column。迁移之后建才安全。
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_node_run_external"
            " ON node_run(status) WHERE external_json IS NOT NULL"
        )
        cur.close()

    def _migrate(self, cur: sqlite3.Cursor, current: int) -> None:
        """把旧库就地升到 SCHEMA_VERSION。

        ``schema.sql`` 用的是 ``CREATE TABLE IF NOT EXISTS``，对已存在的表不会
        补列——新增列必须在这里显式 ALTER，否则老库读写该列直接报
        ``no such column``（长期跑着的工作流库就是这么来的）。
        """
        if current < 2:
            cols = {r["name"] for r in cur.execute("PRAGMA table_info(node_run)")}
            if "external_json" not in cols:
                cur.execute("ALTER TABLE node_run ADD COLUMN external_json TEXT")
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------ 事件

    def _append_event(
        self,
        cur: sqlite3.Cursor,
        run_id: str,
        type_: str,
        payload: dict[str, Any] | None = None,
        node_key: str | None = None,
        iteration: int | None = None,
    ) -> None:
        cur.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_event WHERE run_id = ?",
            (run_id,),
        )
        seq = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO run_event (run_id, seq, ts, type, node_key, iteration, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                seq,
                utcnow(),
                type_,
                node_key,
                iteration,
                json.dumps(payload or {}, ensure_ascii=False),
            ),
        )

    def append_event(
        self,
        run_id: str,
        type_: str,
        payload: dict[str, Any] | None = None,
        node_key: str | None = None,
        iteration: int | None = None,
    ) -> None:
        with self.tx() as cur:
            self._append_event(cur, run_id, type_, payload, node_key, iteration)

    def list_events(
        self, run_id: str, since_seq: int = 0, limit: int = 200
    ) -> tuple[list[dict[str, Any]], int]:
        with self.read() as cur:
            cur.execute(
                "SELECT * FROM run_event WHERE run_id = ? AND seq > ?"
                " ORDER BY seq LIMIT ?",
                (run_id, since_seq, limit),
            )
            rows = [dict(r) for r in cur.fetchall()]
        nxt = rows[-1]["seq"] if rows else since_seq
        for r in rows:
            r["payload"] = json.loads(r["payload"] or "{}")
        return rows, nxt

    # ------------------------------------------------------------ 工作流定义

    def upsert_workflow_def(
        self, id_: str, version: int, yaml_sha256: str, yaml_text: str
    ) -> None:
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO workflow_def (id, version, yaml_sha256, yaml_text, loaded_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(id, version) DO UPDATE SET"
                "   yaml_sha256 = excluded.yaml_sha256,"
                "   yaml_text = excluded.yaml_text,"
                "   loaded_at = excluded.loaded_at",
                (id_, version, yaml_sha256, yaml_text, utcnow()),
            )

    def get_workflow_def(self, id_: str, version: int | None = None) -> dict[str, Any] | None:
        with self.read() as cur:
            if version is None:
                cur.execute(
                    "SELECT * FROM workflow_def WHERE id = ? ORDER BY version DESC LIMIT 1",
                    (id_,),
                )
            else:
                cur.execute(
                    "SELECT * FROM workflow_def WHERE id = ? AND version = ?",
                    (id_, version),
                )
            row = cur.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------ 运行实例

    def create_run(
        self, def_id: str, def_version: int, bug_input: dict[str, Any]
    ) -> dict[str, Any]:
        run_id = new_id("run")
        now = utcnow()
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO workflow_run"
                " (id, def_id, def_version, status, bug_input_json, context_json,"
                "  loop_state_json, current_node, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    def_id,
                    def_version,
                    RunStatus.PENDING.value,
                    json.dumps(bug_input, ensure_ascii=False),
                    "{}",
                    "{}",
                    None,
                    now,
                ),
            )
            self._append_event(cur, run_id, "run.created", {"def_id": def_id})
        return self.get_run(run_id)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.read() as cur:
            cur.execute("SELECT * FROM workflow_run WHERE id = ?", (run_id,))
            row = cur.fetchone()
        if not row:
            return None
        d = dict(row)
        for src, dst in (
            ("bug_input_json", "bug_input"),
            ("context_json", "context"),
            ("loop_state_json", "loop_state"),
        ):
            d[dst] = json.loads(d[src] or "{}")
        if d.get("error_json"):
            d["error"] = json.loads(d["error_json"])
        return d

    def set_run_status(
        self,
        run_id: str,
        new_status: RunStatus,
        *,
        current_node: str | None = None,
        error: dict[str, Any] | None = None,
        finish_reason: str | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> None:
        """状态转移。非法转移抛 ``InvalidTransition``。

        终态不可再转移（``ALLOWED_RUN_TRANSITIONS`` 中 FAILED/CANCELLED 为空集）。
        """
        with self.tx() as cur:
            cur.execute("SELECT status FROM workflow_run WHERE id = ?", (run_id,))
            row = cur.fetchone()
            if not row:
                raise StoreError(f"运行实例不存在: {run_id}")
            old = RunStatus(row["status"])
            if old == new_status:
                return
            if new_status not in ALLOWED_RUN_TRANSITIONS[old]:
                raise InvalidTransition(
                    f"非法状态转移: {old.value} → {new_status.value} (run={run_id})"
                )

            now = utcnow()
            sets = ["status = ?"]
            vals: list[Any] = [new_status.value]
            if current_node is not None:
                sets.append("current_node = ?")
                vals.append(current_node)
            if error is not None:
                sets.append("error_json = ?")
                vals.append(json.dumps(error, ensure_ascii=False))
            if finish_reason is not None:
                sets.append("finish_reason = ?")
                vals.append(finish_reason)
            if new_status == RunStatus.RUNNING and old == RunStatus.PENDING:
                sets.append("started_at = ?")
                vals.append(now)
            if new_status in TERMINAL_RUN_STATUSES:
                sets.append("ended_at = ?")
                vals.append(now)
            vals.append(run_id)
            cur.execute(
                f"UPDATE workflow_run SET {', '.join(sets)} WHERE id = ?", tuple(vals)
            )
            self._append_event(
                cur,
                run_id,
                "run.status_changed",
                {"from": old.value, "to": new_status.value,
                 **(event_payload or {})},
            )

    def update_run_context(
        self,
        run_id: str,
        *,
        context: dict[str, Any] | None = None,
        loop_state: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as cur:
            if context is not None:
                cur.execute(
                    "UPDATE workflow_run SET context_json = ? WHERE id = ?",
                    (json.dumps(context, ensure_ascii=False), run_id),
                )
            if loop_state is not None:
                cur.execute(
                    "UPDATE workflow_run SET loop_state_json = ? WHERE id = ?",
                    (json.dumps(loop_state, ensure_ascii=False), run_id),
                )

    def update_run_input(self, run_id: str, bug_input: dict[str, Any]) -> None:
        """整体替换 run 的 ``bug_input``。调用方给完整对象；不接受 None。"""
        if bug_input is None:
            raise StoreError("update_run_input 不接受 None；要清空输入请显式给 {}")
        if not isinstance(bug_input, dict):
            raise StoreError(
                f"update_run_input 需要 dict，实际是 {type(bug_input).__name__}"
            )
        with self.tx() as cur:
            cur.execute(
                "UPDATE workflow_run SET bug_input_json = ? WHERE id = ?",
                (json.dumps(bug_input, ensure_ascii=False), run_id),
            )

    def list_runs(
        self, status: RunStatus | str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """按状态列 run。

        参数既接受 RunStatus 也接受原始状态字符串：Runtime 和 API 层都可能
        手里只有一个字符串，强制调用方自己 .value 是调用方的负担，也是
        ISSUE-API-1/2 的成因（多传一层 .value 反而崩）。
        """
        status_value = status.value if isinstance(status, RunStatus) else status
        with self.read() as cur:
            if status_value:
                cur.execute(
                    "SELECT * FROM workflow_run WHERE status = ?"
                    " ORDER BY created_at DESC LIMIT ?",
                    (status_value, limit),
                )
            else:
                cur.execute(
                    "SELECT * FROM workflow_run ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
            return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------ 节点

    def create_node_run(
        self,
        run_id: str,
        node_key: str,
        iteration: int = 0,
        attempt: int = 0,
        input_data: dict[str, Any] | None = None,
        status: NodeStatus = NodeStatus.PENDING,
    ) -> dict[str, Any]:
        node_run_id = new_id("nr")
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO node_run"
                " (id, run_id, node_key, iteration, attempt, status, input_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    node_run_id,
                    run_id,
                    node_key,
                    iteration,
                    attempt,
                    status.value,
                    json.dumps(input_data or {}, ensure_ascii=False),
                ),
            )
            self._append_event(
                cur,
                run_id,
                "node.entered",
                {"node_run_id": node_run_id, "attempt": attempt},
                node_key=node_key,
                iteration=iteration,
            )
        return self.get_node_run(node_run_id)  # type: ignore[return-value]

    def get_node_run(self, node_run_id: str) -> dict[str, Any] | None:
        with self.read() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (node_run_id,))
            row = cur.fetchone()
        if not row:
            return None
        return self._decode_node(row)

    @staticmethod
    def _decode_node(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for src, dst in (
            ("input_json", "input"),
            ("output_json", "output"),
            ("error_json", "error"),
            ("external_json", "external"),
        ):
            d[dst] = json.loads(d[src]) if d.get(src) else None
        return d

    def find_node_run(
        self, run_id: str, node_key: str, iteration: int | None = None
    ) -> list[dict[str, Any]]:
        with self.read() as cur:
            if iteration is None:
                cur.execute(
                    "SELECT * FROM node_run WHERE run_id = ? AND node_key = ?"
                    " ORDER BY iteration, attempt",
                    (run_id, node_key),
                )
            else:
                cur.execute(
                    "SELECT * FROM node_run WHERE run_id = ? AND node_key = ?"
                    " AND iteration = ? ORDER BY attempt",
                    (run_id, node_key, iteration),
                )
            return [self._decode_node(r) for r in cur.fetchall()]

    def list_node_runs(self, run_id: str) -> list[dict[str, Any]]:
        with self.read() as cur:
            cur.execute(
                "SELECT * FROM node_run WHERE run_id = ?"
                " ORDER BY started_at IS NULL, started_at, iteration, attempt",
                (run_id,),
            )
            return [self._decode_node(r) for r in cur.fetchall()]

    def set_node_external(
        self, node_run_id: str, external: dict[str, Any] | None
    ) -> None:
        """记录/清除后台任务句柄。句柄落库才能跨进程续跑。"""
        payload = json.dumps(external, ensure_ascii=False) if external else None
        with self.tx() as cur:
            cur.execute(
                "UPDATE node_run SET external_json = ? WHERE id = ?",
                (payload, node_run_id),
            )

    def list_external_node_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        """所有还挂着后台句柄的 RUNNING 节点，供调度器重启后接着轮询。"""
        with self.read() as cur:
            cur.execute(
                "SELECT * FROM node_run WHERE status = ? AND external_json IS NOT NULL"
                " ORDER BY started_at, id LIMIT ?",
                (NodeStatus.RUNNING.value, limit),
            )
            return [self._decode_node(r) for r in cur.fetchall()]

    def start_node(self, node_run_id: str) -> None:
        with self.tx() as cur:
            cur.execute(
                "UPDATE node_run SET status = ?, started_at = COALESCE(started_at, ?)"
                " WHERE id = ? AND status IN (?, ?)",
                (
                    NodeStatus.RUNNING.value,
                    utcnow(),
                    node_run_id,
                    NodeStatus.PENDING.value,
                    NodeStatus.FAILED.value,
                ),
            )
            if cur.rowcount == 0:
                raise StoreError(
                    f"节点无法启动（状态不是 PENDING/FAILED）: {node_run_id}"
                )

    def finish_node(
        self,
        node_run_id: str,
        status: NodeStatus,
        *,
        result: CapabilityResult | None = None,
        output: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        events: bool = True,
    ) -> None:
        if status not in (
            NodeStatus.SUCCEEDED,
            NodeStatus.FAILED,
            NodeStatus.SKIPPED,
        ):
            raise StoreError(f"finish_node 只接受终态，收到 {status}")
        with self.tx() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (node_run_id,))
            row = cur.fetchone()
            if not row:
                raise StoreError(f"节点不存在: {node_run_id}")
            started = row["started_at"]
            now = utcnow()
            duration = None
            if started:
                try:
                    t0 = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ")
                    t1 = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ")
                    duration = int((t1 - t0).total_seconds() * 1000)
                except ValueError:
                    duration = None

            payload = result.to_dict() if result else None
            out_val = output if output is not None else (
                payload["outputs"] if payload else None
            )
            err_val = error if error is not None else (
                payload["error"] if payload else None
            )

            cur.execute(
                "UPDATE node_run SET status = ?, ended_at = ?, duration_ms = ?,"
                " output_json = ?, error_json = ?,"
                " lease_owner = NULL, lease_expires_at = NULL, claim_token = NULL"
                " WHERE id = ?",
                (
                    status.value,
                    now,
                    duration,
                    json.dumps(out_val, ensure_ascii=False) if out_val is not None else None,
                    json.dumps(err_val, ensure_ascii=False) if err_val is not None else None,
                    node_run_id,
                ),
            )
            if events:
                evt = {
                    NodeStatus.SUCCEEDED: "node.succeeded",
                    NodeStatus.FAILED: "node.failed",
                    NodeStatus.SKIPPED: "node.skipped",
                }[status]
                self._append_event(
                    cur,
                    row["run_id"],
                    evt,
                    {
                        "node_run_id": node_run_id,
                        "duration_ms": duration,
                        "summary": payload["summary"] if payload else None,
                        "error": err_val,
                    },
                    node_key=row["node_key"],
                    iteration=row["iteration"],
                )

    def mark_node_skipped(
        self, node_run_id: str, reason: str, *, source: str = ""
    ) -> None:
        """跳过必须记录原因，不得静默跳过（设计文档 §4 节点 10）。

        ``source`` 用来区分「谁让它跳过的」：引擎按 ``when`` 条件自动跳过时传
        ``"when"``，人工动作走的是 ``reset_failed_node_run``（那边记
        ``superseded_kind``）。界面需要把这两种混在同一个 SKIPPED 状态里、
        但含义完全不同的情况分开讲，否则用户看到「跳过」不知道该不该补跑。
        """
        if not reason or not reason.strip():
            raise StoreError("跳过节点必须给出 reason")
        err: dict[str, Any] = {"code": "SKIPPED", "message": reason}
        if source:
            err["source"] = source
        self.finish_node(node_run_id, NodeStatus.SKIPPED, error=err)

    # ------------------------------------------------------------ Agent 租约

    def dispatch_agent_task(
        self, node_run_id: str, lease_sec: int
    ) -> None:
        """把节点置为 WAITING_AGENT，等待 Harness 拉取。"""
        with self.tx() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (node_run_id,))
            row = cur.fetchone()
            if not row:
                raise StoreError(f"节点不存在: {node_run_id}")
            if row["status"] not in (NodeStatus.PENDING.value, NodeStatus.RUNNING.value):
                raise StoreError(f"节点状态不允许派发: {row['status']}")
            cur.execute(
                "UPDATE node_run SET status = ?, started_at = COALESCE(started_at, ?)"
                " WHERE id = ?",
                (NodeStatus.WAITING_AGENT.value, utcnow(), node_run_id),
            )
            self._append_event(
                cur,
                row["run_id"],
                "agent.task_dispatched",
                {"node_run_id": node_run_id},
                node_key=row["node_key"],
                iteration=row["iteration"],
            )

    def claim_agent_task(
        self,
        worker_id: str,
        lease_sec: int,
        run_id: str | None = None,
        *,
        max_expiries: int = DEFAULT_MAX_LEASE_EXPIRIES,
    ) -> AgentTask | None:
        """原子地领取一个待办 Agent 任务。

        行为：
          1. 先把租约过期但仍处于 WAITING_AGENT 的节点回收：
             - lease_expiries 未超限 → 保持 WAITING_AGENT 可被重新领取
             - 超限 → FAILED（等待外层按重试策略处理）
          2. 选一个 WAITING_AGENT 且无有效租约的节点，写入 claim_token 返回。

        ``max_expiries`` 来自定义的 ``agent_defaults.max_lease_expiries``
        （设计 §5.3：默认 3，超过说明 Agent 侧有系统性问题，转人工）。
        原来这里硬编码 3，定义里写多少都不生效——ISSUE-LEASE-1。

        返回 None 表示当前无待办。
        """
        from ..contracts import make_idempotency_key  # 局部导入避免循环

        now = utcnow()
        with self.tx() as cur:
            # --- 步骤 1：回收过期租约
            cur.execute(
                "SELECT * FROM node_run WHERE status = ? AND lease_expires_at IS NOT NULL"
                " AND lease_expires_at <= ?",
                (NodeStatus.WAITING_AGENT.value, now),
            )
            for row in cur.fetchall():
                expiries = row["lease_expiries"] + 1
                if expiries > max_expiries:  # 连续过期上限，见设计文档 §5.3
                    cur.execute(
                        "UPDATE node_run SET status = ?, lease_expiries = ?,"
                        " lease_owner = NULL, lease_expires_at = NULL, claim_token = NULL,"
                        " error_json = ?, ended_at = ? WHERE id = ?",
                        (
                            NodeStatus.FAILED.value,
                            expiries,
                            json.dumps(
                                {"code": "LEASE_EXPIRED", "message": "租约连续过期超限"},
                                ensure_ascii=False,
                            ),
                            now,
                            row["id"],
                        ),
                    )
                    self._append_event(
                        cur,
                        row["run_id"],
                        "agent.lease_expired",
                        {"node_run_id": row["id"], "expiries": expiries, "failed": True},
                        node_key=row["node_key"],
                        iteration=row["iteration"],
                    )
                else:
                    cur.execute(
                        "UPDATE node_run SET lease_expiries = ?, lease_owner = NULL,"
                        " lease_expires_at = NULL, claim_token = NULL WHERE id = ?",
                        (expiries, row["id"]),
                    )
                    self._append_event(
                        cur,
                        row["run_id"],
                        "agent.lease_expired",
                        {"node_run_id": row["id"], "expiries": expiries, "failed": False},
                        node_key=row["node_key"],
                        iteration=row["iteration"],
                    )

            # --- 步骤 2：领取
            sql = (
                "SELECT n.* FROM node_run n"
                " JOIN workflow_run r ON r.id = n.run_id"
                " WHERE n.status = ? AND n.lease_expires_at IS NULL"
                "   AND r.status IN (?, ?)"
            )
            params: list[Any] = [
                NodeStatus.WAITING_AGENT.value,
                RunStatus.RUNNING.value,
                RunStatus.WAITING_FOR_AGENT.value,
            ]
            if run_id:
                sql += " AND n.run_id = ?"
                params.append(run_id)
            sql += " ORDER BY n.started_at IS NULL, n.started_at LIMIT 1"
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            if not row:
                return None

            token = uuid.uuid4().hex
            expires = future(lease_sec)
            cur.execute(
                "UPDATE node_run SET lease_owner = ?, lease_expires_at = ?,"
                " claim_token = ? WHERE id = ?",
                (worker_id, expires, token, row["id"]),
            )
            self._append_event(
                cur,
                row["run_id"],
                "agent.task_claimed",
                {"node_run_id": row["id"], "worker": worker_id},
                node_key=row["node_key"],
                iteration=row["iteration"],
            )

        return AgentTask(
            task_id=row["id"],
            claim_token=token,
            node_key=row["node_key"],
            iteration=row["iteration"],
            inputs=json.loads(row["input_json"] or "{}"),
            instructions="",  # 由调用方（engine）填充
            result_schema={},
            lease_expires_at=expires,
        )

    def heartbeat_agent_task(
        self, task_id: str, claim_token: str, lease_sec: int
    ) -> dict[str, Any]:
        """续租。token 不匹配或已过期则拒绝。"""
        now = utcnow()
        with self.tx() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (task_id,))
            row = cur.fetchone()
            if not row:
                raise StoreError(f"任务不存在: {task_id}")
            if row["claim_token"] != claim_token:
                raise StoreError("STALE_CLAIM: claim_token 不匹配")
            if _is_expired(row["lease_expires_at"], now):
                raise StoreError("STALE_CLAIM: 租约已过期")
            expires = future(lease_sec)
            cur.execute(
                "UPDATE node_run SET lease_expires_at = ? WHERE id = ?",
                (expires, task_id),
            )
        return {"lease_expires_at": expires}

    def find_replayed_submission(
        self, task_id: str, result: dict[str, Any]
    ) -> sqlite3.Row | None:
        """识别「同一次提交的重放」，返回当初被接受的那一行。

        背景（ISSUE-SUBMIT-IDEMPOTENT-1）：提交成功会走 ``finish_node``，把
        ``claim_token`` 和租约一起清空；此时若 MCP 侧超时后重发同一份结果，
        ``verify_claim`` 只能看到「状态已是 SUCCEEDED」进而判 STALE_CLAIM，
        调用方无从区分「服务端没收到」和「收到了但我没拿到响应」。

        判据只认「节点已成功且落盘结果与本次逐字节相同」：结果相同意味着
        重放不会改变任何状态，可以安全地幂等返回。结果不同仍是迟到提交，
        继续由 ``verify_claim`` 拒绝。
        """
        with self.read() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (task_id,))
            row = cur.fetchone()
        if not row:
            return None
        if row["status"] != NodeStatus.SUCCEEDED.value:
            return None
        try:
            stored = json.loads(row["output_json"]) if row["output_json"] else None
        except ValueError:
            return None
        if isinstance(stored, dict) and stored.get("result") == result:
            return row
        return None

    def verify_claim(self, task_id: str, claim_token: str) -> sqlite3.Row:
        """校验提交凭据。迟到提交必须拒绝（设计文档 §5.3）。"""
        with self.read() as cur:
            cur.execute("SELECT * FROM node_run WHERE id = ?", (task_id,))
            row = cur.fetchone()
        if not row:
            raise StoreError(f"任务不存在: {task_id}")
        if row["status"] != NodeStatus.WAITING_AGENT.value:
            raise StoreError(
                f"STALE_CLAIM: 节点状态为 {row['status']}，不再是待回传状态"
            )
        if row["claim_token"] != claim_token:
            raise StoreError("STALE_CLAIM: claim_token 不匹配")
        if _is_expired(row["lease_expires_at"]):
            raise StoreError("STALE_CLAIM: 租约已过期")
        return row

    # ------------------------------------------------------------ 产物

    def add_artifact(
        self,
        run_id: str,
        node_run_id: str | None,
        name: str,
        rel_path: str,
        sha256: str,
        size: int,
        mime: str | None = None,
    ) -> str:
        artifact_id = new_id("art")
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO artifact"
                " (id, run_id, node_run_id, name, rel_path, sha256, bytes, mime, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (artifact_id, run_id, node_run_id, name, rel_path, sha256, size, mime, utcnow()),
            )
            self._append_event(
                cur,
                run_id,
                "artifact.created",
                {"artifact_id": artifact_id, "name": name, "bytes": size},
            )
        return artifact_id

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        with self.read() as cur:
            cur.execute("SELECT * FROM artifact WHERE id = ?", (artifact_id,))
            row = cur.fetchone()
        return dict(row) if row else None

    def list_artifacts(
        self, run_id: str, node_run_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self.read() as cur:
            if node_run_id:
                cur.execute(
                    "SELECT * FROM artifact WHERE run_id = ? AND node_run_id = ?"
                    " ORDER BY created_at",
                    (run_id, node_run_id),
                )
            else:
                cur.execute(
                    "SELECT * FROM artifact WHERE run_id = ? ORDER BY created_at",
                    (run_id,),
                )
            return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------ 设备锁

    def acquire_device(
        self, device_id: str, run_id: str, node_run_id: str, ttl_sec: int
    ) -> bool:
        """悲观独占锁。已锁且未过期返回 False。"""
        now = utcnow()
        with self.tx() as cur:
            cur.execute("SELECT * FROM device_lock WHERE device_id = ?", (device_id,))
            row = cur.fetchone()
            if row and not _is_expired(row["expires_at"], now):
                return False
            cur.execute(
                "INSERT INTO device_lock (device_id, run_id, node_run_id, acquired_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(device_id) DO UPDATE SET"
                "   run_id = excluded.run_id, node_run_id = excluded.node_run_id,"
                "   acquired_at = excluded.acquired_at, expires_at = excluded.expires_at",
                (device_id, run_id, node_run_id, now, future(ttl_sec)),
            )
        return True

    def renew_device(self, device_id: str, run_id: str, ttl_sec: int) -> bool:
        with self.tx() as cur:
            cur.execute(
                "UPDATE device_lock SET expires_at = ? WHERE device_id = ? AND run_id = ?",
                (future(ttl_sec), device_id, run_id),
            )
            return cur.rowcount > 0

    def release_device(self, device_id: str, run_id: str) -> None:
        with self.tx() as cur:
            cur.execute(
                "DELETE FROM device_lock WHERE device_id = ? AND run_id = ?",
                (device_id, run_id),
            )

    def release_run_devices(self, run_id: str) -> None:
        with self.tx() as cur:
            cur.execute("DELETE FROM device_lock WHERE run_id = ?", (run_id,))

    def sweep_expired_locks(self) -> int:
        with self.tx() as cur:
            cur.execute("DELETE FROM device_lock WHERE expires_at <= ?", (utcnow(),))
            return cur.rowcount

    def list_device_locks(self, now: str | None = None) -> dict[str, dict[str, Any]]:
        """列出当前**有效**的设备锁快照（只读，不清理、不加锁）。

        为什么需要这个方法：能力层不得读数据库（TEAM_SPEC §3 硬规则 2），
        但「这台机器现在有没有被别的 run 占着」是能力必须知道的事实——
        否则 ``switch.configure`` 会在别人跑回归时照样下发配置。
        ``acquire_device`` 只能回答「我能不能拿到这一台」，回答不了
        「列出所有占用」，所以由引擎在构造 ``CapabilityContext`` 前查一次、
        放进只读 context，能力读快照而不碰 store。

        过期条目直接排除：那些是进程崩溃残留，``sweep_expired_locks`` 迟早会
        删掉；能力层若把过期锁当占用，一台机器会被一条死锁永久挡住。真正的
        互斥由 ``acquire_device`` 的 UPSERT 保证，快照只用于「提前告诉调用方
        该换一台」，不是安全边界。

        返回 ``{device_id: {run_id, node_run_id, acquired_at, expires_at}}``。
        空表返回 ``{}``，不是 ``None``——调用方少一个分支。
        """
        current = now or utcnow()
        with self.read() as cur:
            cur.execute(
                "SELECT device_id, run_id, node_run_id, acquired_at, expires_at"
                " FROM device_lock WHERE expires_at > ? ORDER BY device_id",
                (current,),
            )
            return {
                row["device_id"]: {
                    "run_id": row["run_id"],
                    "node_run_id": row["node_run_id"],
                    "acquired_at": row["acquired_at"],
                    "expires_at": row["expires_at"],
                }
                for row in cur.fetchall()
            }

    # ------------------------------------------------------------ 推进租约

    def acquire_run_lock(self, run_id: str, owner: str, ttl_sec: int) -> bool:
        """抢占「谁在推进这个 run」。已被别人持有且未过期返回 False。"""
        now = utcnow()
        with self.tx() as cur:
            cur.execute("SELECT * FROM run_lock WHERE run_id = ?", (run_id,))
            row = cur.fetchone()
            if row and not _is_expired(row["expires_at"], now):
                return False
            cur.execute(
                "INSERT INTO run_lock (run_id, owner, acquired_at, expires_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(run_id) DO UPDATE SET"
                "   owner = excluded.owner,"
                "   acquired_at = excluded.acquired_at,"
                "   expires_at = excluded.expires_at",
                (run_id, owner, now, future(ttl_sec)),
            )
        return True

    def renew_run_lock(self, run_id: str, owner: str, ttl_sec: int) -> bool:
        """续租。``False`` 表示锁已不在自己手里（被 sweep 或被他进程抢走）。"""
        with self.tx() as cur:
            cur.execute(
                "UPDATE run_lock SET expires_at = ? WHERE run_id = ? AND owner = ?",
                (future(ttl_sec), run_id, owner),
            )
            return cur.rowcount > 0

    def release_run_lock(self, run_id: str, owner: str) -> None:
        """只删自己持有的那把（``owner`` 不匹配就不动）。"""
        with self.tx() as cur:
            cur.execute(
                "DELETE FROM run_lock WHERE run_id = ? AND owner = ?",
                (run_id, owner),
            )

    def sweep_expired_run_locks(self) -> int:
        with self.tx() as cur:
            cur.execute("DELETE FROM run_lock WHERE expires_at <= ?", (utcnow(),))
            return cur.rowcount

    def list_run_locks(self, now: str | None = None) -> dict[str, dict[str, Any]]:
        """当前**有效**的推进租约快照（只读）。返回 ``{run_id: {...}}``。"""
        current = now or utcnow()
        with self.read() as cur:
            cur.execute(
                "SELECT run_id, owner, acquired_at, expires_at"
                " FROM run_lock WHERE expires_at > ? ORDER BY run_id",
                (current,),
            )
            return {
                row["run_id"]: {
                    "owner": row["owner"],
                    "acquired_at": row["acquired_at"],
                    "expires_at": row["expires_at"],
                }
                for row in cur.fetchall()
            }

    # ------------------------------------------------------------ 人工介入

    def add_human_action(
        self,
        run_id: str,
        node_run_id: str | None,
        action: str,
        reason: str | None = None,
        payload: dict[str, Any] | None = None,
        actor: str | None = None,
    ) -> str:
        hid = new_id("ha")
        with self.tx() as cur:
            cur.execute(
                "INSERT INTO human_action"
                " (id, run_id, node_run_id, action, reason, payload, actor, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    hid,
                    run_id,
                    node_run_id,
                    action,
                    reason,
                    json.dumps(payload or {}, ensure_ascii=False),
                    actor,
                    utcnow(),
                ),
            )
            self._append_event(
                cur,
                run_id,
                "human.action",
                {"action": action, "reason": reason, "actor": actor},
            )
        return hid

    def list_human_actions(self, run_id: str) -> list[dict[str, Any]]:
        """列某个 run 的人工动作历史（payload 已反序列化为对象）。

        与 get_run()/list_events() 保持一致：写进去时 json.dumps，读出来就该
        json.loads，否则调用方拿到的是双重编码的字符串（ISSUE-API-5）。
        """
        with self.read() as cur:
            cur.execute(
                "SELECT * FROM human_action WHERE run_id = ? ORDER BY created_at",
                (run_id,),
            )
            out: list[dict[str, Any]] = []
            for r in cur.fetchall():
                row = dict(r)
                raw = row.get("payload")
                if isinstance(raw, str) and raw:
                    try:
                        row["payload"] = json.loads(raw)
                    except json.JSONDecodeError:
                        # 历史脏数据保留原样，不吞掉也不假装解析成功
                        row["payload"] = {"_raw": raw}
                elif raw is None:
                    row["payload"] = {}
                out.append(row)
            return out

    # ------------------------------------------------------------ 人工重试

    def reset_failed_node_run(
        self, run_id: str, *, reason: str = "人工重试", kind: str = "retry"
    ) -> dict[str, Any] | None:
        """把 run 里最近一个 FAILED 节点标记为 SKIPPED，并回退执行指针。

        语义说明：node_run 的 (run_id,node_key,iteration) 允许 attempt 递增，
        所以「重试」不需要删历史——只把 status 置为 SKIPPED（不是 SUCCEEDED，
        避免门禁误读为成功），并记录被人工放弃。
        ``current_node`` 由调用方（Runtime，持有 node_order）回退到前驱节点。
        返回 {"node_run_id", "node_key", "iteration"}，没有失败节点则返回 None。

        ``reason`` 只用于事件与错误记录，区分「人工重试」与「人工跳过」两种
        都调用本方法的场景。
        """
        with self.tx() as cur:
            cur.execute(
                "SELECT * FROM node_run WHERE run_id = ? AND status = ?"
                " ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (run_id, NodeStatus.FAILED.value),
            )
            row = cur.fetchone()
            if not row:
                return None
            err = json.loads(row["error_json"] or "{}")
            err["superseded_by_human"] = True
            err["superseded_reason"] = reason
            # 人工 retry 与人工 skip 走的是同一段逻辑（都把这行置 SKIPPED），
            # 但它们在界面上是两件事：retry 的 SKIPPED 只表示「这次尝试被取代，
            # 同一节点后面还会重跑一次」，skip 的 SKIPPED 表示「这个节点被绕过、
            # 没有产出」。只靠 reason 文本区分不可靠（调用方可以自定义 reason），
            # 所以显式记一个 kind，供前端区分展示。
            err["superseded_kind"] = kind
            cur.execute(
                "UPDATE node_run SET status = ?, ended_at = ?, error_json = ? WHERE id = ?",
                (
                    NodeStatus.SKIPPED.value,
                    utcnow(),
                    json.dumps(err, ensure_ascii=False),
                    row["id"],
                ),
            )
            self._append_event(
                cur,
                run_id,
                "human.node_reset",
                {"node_run_id": row["id"], "node_key": row["node_key"],
                 "iteration": row["iteration"], "attempt": row["attempt"],
                 "reason": reason},
                node_key=row["node_key"],
                iteration=row["iteration"],
            )
        return {
            "node_run_id": row["id"],
            "node_key": row["node_key"],
            "iteration": row["iteration"],
        }

    # ------------------------------------------------------------ 恢复

    def recover_interrupted(self) -> dict[str, int]:
        """引擎启动时的崩溃恢复。

        返回 {"failed_nodes": n, "requeued_agents": n, "resumed_external": n}
        """
        now = utcnow()
        failed = requeued = resumed = 0
        with self.tx() as cur:
            # 1. RUNNING（非 Agent）且**没有后台句柄**的节点 → FAILED(interrupted)
            #    带句柄的那些不在这里判死：任务在目标机上还在跑，重启后接着轮询
            #    就行，判 FAILED 等于让人白丢 2~5 小时的编译。
            cur.execute(
                "SELECT * FROM node_run WHERE status = ? AND external_json IS NULL",
                (NodeStatus.RUNNING.value,),
            )
            for row in cur.fetchall():
                cur.execute(
                    "UPDATE node_run SET status = ?, ended_at = ?, error_json = ?"
                    " WHERE id = ?",
                    (
                        NodeStatus.FAILED.value,
                        now,
                        json.dumps(
                            {"code": "INTERRUPTED", "message": "引擎重启时节点处于 RUNNING"},
                            ensure_ascii=False,
                        ),
                        row["id"],
                    ),
                )
                failed += 1

            # 2. WAITING_AGENT 且租约过期 → 清空租约，可重新派发
            cur.execute(
                "SELECT * FROM node_run WHERE status = ? AND lease_expires_at IS NOT NULL"
                " AND lease_expires_at <= ?",
                (NodeStatus.WAITING_AGENT.value, now),
            )
            for row in cur.fetchall():
                cur.execute(
                    "UPDATE node_run SET lease_owner = NULL, lease_expires_at = NULL,"
                    " claim_token = NULL WHERE id = ?",
                    (row["id"],),
                )
                requeued += 1

            # 3. 后台节点（WAITING_FOR_EXTERNAL）分两种，不能一刀切：
            #    ① 节点带着 external 句柄：任务在目标机上还在跑，**保持**该状态，
            #       由调度器按句柄回探——拉回 RUNNING 会让引擎重跑该节点，等于
            #       再提交一份编译（ISSUE-ORPHAN-EXEC-1 的老问题）。
            #    ② 没有句柄（线程没来得及落库就崩了）：没有任何线程会回来改它，
            #       而 tick() 只扫 RUNNING，留在原地就永远不动了，只能拉回重跑。
            cur.execute(
                "SELECT id FROM workflow_run WHERE status = ? AND id NOT IN ("
                "  SELECT run_id FROM node_run WHERE external_json IS NOT NULL"
                ")",
                (RunStatus.WAITING_FOR_EXTERNAL.value,),
            )
            for row in cur.fetchall():
                cur.execute(
                    "UPDATE workflow_run SET status = ? WHERE id = ?",
                    (RunStatus.RUNNING.value, row["id"]),
                )
                self._append_event(
                    cur,
                    row["id"],
                    "run.status_changed",
                    {
                        "from": RunStatus.WAITING_FOR_EXTERNAL.value,
                        "to": RunStatus.RUNNING.value,
                        "reason": "后台节点随进程重启丢失，重新从头执行该节点",
                    },
                )
                resumed += 1

            # 4. 清理过期设备锁
            cur.execute("DELETE FROM device_lock WHERE expires_at <= ?", (now,))
            # 5. 清理过期推进租约（上一个进程崩了留下的）
            cur.execute("DELETE FROM run_lock WHERE expires_at <= ?", (now,))
        return {
            "failed_nodes": failed,
            "requeued_agents": requeued,
            "resumed_external": resumed,
        }


__all__ = [
    "InvalidTransition",
    "SCHEMA_VERSION",
    "Store",
    "StoreError",
    "future",
    "new_id",
    "utcnow",
]
