"""运行时装配：把 Store / 定义 / Engine / 能力注册接到一起。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.3（单进程部署）。

MCP 层与 HTTP API 层都只依赖 ``Runtime``，不直接碰 Store 或 Engine。
这样两条对外通道共享同一份状态机，行为不会漂移。
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .contracts import RunStatus, WorkflowDef
from .envfile import env_int, targets_overlay_from_env
from .db.store import InvalidTransition, Store, new_id
from .engine.engine import Engine, RunOutcome, validate_schema
from .engine.redact import redact_params
from .engine.loader import (
    DefinitionError,
    load_targets_overlay,
    load_workflow_def,
)

__all__ = ["Runtime", "RuntimeError_", "InputValidationError"]

log = logging.getLogger("bugfix.runtime")

#: 这些文件名不是工作流定义，而是本地覆盖（真实地址不进仓库）。
#: 列在这里是因为 _load_definitions 用 glob("*.y*ml") 扫目录，它们会被扫到。
_OVERLAY_FILENAMES = frozenset({"targets.local.yaml", "targets.local.yml"})

#: 同一个 run 连续推进失败多少次就判它没救了。
#:
#: 为什么需要这个上限：``tick()`` 原来对 ``advance_run`` 抛出的任何异常都只
#: ``log.exception`` 然后等下一轮。这在「能力偶发超时」那类场景是对的，但对
#: ``sqlite3.IntegrityError`` 这种**不可恢复**的写库错误就是把故障变成症状：
#: run 永远停在 RUNNING，界面上只显示「运行中」，日志在被托管的子进程里没人
#: 看。依据：ISSUE-RETRY-ATTEMPT-1（run_37d58bbb9c544605 每 5 秒刷同一条栈，
#: 卡了十几分钟）。
#:
#: 取 3 而不是 1：单次失败可能是 SQLite 忙等超时之类的瞬时抖动，
#: 立刻判死会把本可自愈的 run 误杀。3 次 × 默认 5 秒心跳 = 15 秒，
#: 比对着一台卡死的 run 等下去便宜得多。
DEFAULT_MAX_ADVANCE_FAILURES = 3

#: 推进租约（``run_lock``）的默认时长与续租间隔。
#:
#: 为什么锁要「有租期」而不是「谁先占谁一直有」：进程会被杀（DSH 关掉 MCP
#: server、控制台窗口被关），没有租期的话一条死锁会让那个 run 再也推不动。
#: 有了租期，崩溃最多浪费一个 TTL。
#:
#: TTL 取 300 秒而不是几十秒：单次 ``advance`` 里可能包含一次真编译（实测
#: 数小时的那种由 build 节点自己的 timeout 管），但推进本身是「跑一个节点就
#: 返回」，不会长时间停在一次调用里；300 秒给慢节点留足余量，又不会在崩溃后
#: 让人等太久。
DEFAULT_RUN_LOCK_TTL_SEC = 300

#: 交付 agent 结果时最多等多久（秒）让正在推进的进程先跑完。
#:
#: 与推进不同：推进被跳过没关系，下一轮还会来；agent 交上来的结果丢了就没了。
#: 等不到宁可报错让调用方重试—— ``claim_token`` 没被消耗，重试是安全的。
DEFAULT_RUN_LOCK_WAIT_SEC = 30


class RuntimeError_(Exception):
    """运行时装配/调用错误。"""


class InputValidationError(RuntimeError_):
    """``bug_input`` 不满足工作流定义的 ``inputs_schema``。

    单独成类而不是复用 ``RuntimeError_``：调用方（MCP / HTTP）需要把
    「你传的输入缺字段」和「服务端装配出问题」区分开，前者改请求就能好。
    继承 ``RuntimeError_`` 是为了让现有 ``except RuntimeError_``（API 层 400）
    照旧接住，不必改动别人负责的文件。
    """


class RunLease:
    """run 级推进租约，挡住 MCP server 与 Web 控制台同时推同一个 run。"""

    def __init__(self, store: Store, run_id: str, owner: str, ttl_sec: int) -> None:
        self.store = store
        self.run_id = run_id
        self.owner = owner
        self.ttl_sec = max(1, int(ttl_sec))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: 续租失败（锁被别人拿走）时置位，供调用方判断结果是否可信
        self.lost = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._heartbeat,
            name=f"run-lease-{self.run_id}",
            daemon=True,
        )
        self._thread.start()

    def _heartbeat(self) -> None:
        interval = max(1.0, self.ttl_sec / 3.0)
        while not self._stop.wait(interval):
            try:
                ok = self.store.renew_run_lock(self.run_id, self.owner, self.ttl_sec)
            except Exception as exc:  # 心跳失败不能杀死正在推进的 run
                log.warning("run %s 续租异常: %s", self.run_id, exc)
                continue
            if not ok:
                self.lost = True
                log.warning(
                    "run %s 的推进租约已失效（被 sweep 或被 %s 抢走）",
                    self.run_id, self.owner,
                )
                try:
                    self.store.append_event(
                        self.run_id, "run.lease_lost", {"owner": self.owner}
                    )
                except Exception:
                    pass
                return

    def release(self) -> None:
        """停心跳 + 还锁。可重复调用。"""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        try:
            self.store.release_run_lock(self.run_id, self.owner)
        except Exception as exc:
            log.warning("释放 run %s 的推进租约失败: %s", self.run_id, exc)

    def __enter__(self) -> "RunLease":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.release()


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
        targets_overlay: dict[str, Any] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.definitions_dir = Path(definitions_dir)
        # 显式覆盖（含显式「不要覆盖」）。``None`` 表示按默认位置自动发现；
        # 传空 dict 表示「这次不要任何本地覆盖」——测试必须能这么说，否则
        # 开发者本机放了 targets.local.yaml 之后，用例会读到真实内网地址、
        # 而且行为随开发机而变。
        self._targets_overlay = targets_overlay
        self.artifact_root = Path(artifact_root)
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.store = Store(self.db_path)
        self.store.init_schema()
        self._defs: dict[str, tuple[WorkflowDef, str]] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        #: run_id -> 连续推进失败次数（成功一次就清零，见 ``tick()``）
        self._advance_failures: dict[str, int] = {}
        self._advance_failures_guard = threading.Lock()
        #: 本进程的推进者标识（写进 run_lock.owner，用来看「谁在推」）。
        #: 带上 pid 与短随机串：同一台机器上开两个控制台时 pid 不同，
        #: 容器里 pid 可能撞上，所以再加一段随机。人类可读优先于全局唯一
        #: ——这张表的用途是排障，不是身份认证。
        self._owner = f"pid{os.getpid()}-{uuid.uuid4().hex[:6]}"
        #: 本线程已持有的 run_id 集合（重入豁免，见 _run_lease_ctx）
        self._lease_local = threading.local()
        self._default_definition = default_definition
        self._load_definitions()

    # ------------------------------------------------------------ 定义

    def _load_definitions(self) -> None:
        """加载 definitions_dir 下所有 .yaml/.yml，并写入 workflow_def 表。"""
        if not self.definitions_dir.is_dir():
            log.warning("定义目录不存在，跳过加载: %s", self.definitions_dir)
            return
        overlay = self._load_targets_overlay()
        for p in sorted(self.definitions_dir.glob("*.y*ml")):
            # 覆盖文件本身不是定义（它只有 targets），跳过
            if p.name in _OVERLAY_FILENAMES:
                continue
            try:
                wf, raw = load_workflow_def(p, overlay=overlay)
            except DefinitionError as e:
                log.error("定义加载失败 %s: %s", p.name, e)
                continue
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            self.store.upsert_workflow_def(wf.id, wf.version, sha, raw)
            self._defs[wf.id] = (wf, raw)
            log.info("已加载定义 %s v%s (%s)", wf.id, wf.version, p.name)
        if self._defs and self._default_definition is None:
            self._default_definition = next(iter(self._defs))

    def reload_definitions(self) -> dict[str, Any]:
        """重新读盘并**整体替换**定义缓存（ISSUE-DEF-RELOAD-1）。

        不在旧 ``_defs`` 上合并：删掉的 YAML 必须跟着消失。一个能读的定义都
        没有时抛错并保留旧缓存。已在跑的 run 下一轮推进就按新定义走，但
        ``workflow_run.def_version`` 不变（那是建 run 时的事实）。
        """
        if not self.definitions_dir.is_dir():
            raise RuntimeError_(f"定义目录不存在: {self.definitions_dir}")

        overlay = self._load_targets_overlay()
        fresh: dict[str, tuple[WorkflowDef, str]] = {}
        errors: list[dict[str, str]] = []
        for p in sorted(self.definitions_dir.glob("*.y*ml")):
            if p.name in _OVERLAY_FILENAMES:
                continue
            try:
                wf, raw = load_workflow_def(p, overlay=overlay)
            except DefinitionError as e:
                # 单个文件写坏不能连累其它定义，但要如实报出来：否则「重载成功」
                # 之后行为没变，人只会怀疑重载没生效。
                errors.append({"file": p.name, "error": str(e)})
                log.error("定义加载失败 %s: %s", p.name, e)
                continue
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            self.store.upsert_workflow_def(wf.id, wf.version, sha, raw)
            fresh[wf.id] = (wf, raw)

        if not fresh:
            raise RuntimeError_(
                f"{self.definitions_dir} 里没有一个可用的定义"
                f"（失败 {len(errors)} 个）；已保留旧缓存，避免服务失去全部定义"
            )

        added = sorted(set(fresh) - set(self._defs))
        removed = sorted(set(self._defs) - set(fresh))
        changed = sorted(
            k for k in set(fresh) & set(self._defs) if fresh[k][1] != self._defs[k][1]
        )
        self._defs = fresh
        if self._default_definition not in self._defs:
            self._default_definition = next(iter(self._defs))
        log.info(
            "定义已重载: 共 %d 个（新增 %s，变更 %s，移除 %s）",
            len(fresh), added or "无", changed or "无", removed or "无",
        )
        return {
            "definitions": len(fresh),
            "added": added,
            "changed": changed,
            "removed": removed,
            "errors": errors,
        }

    def _load_targets_overlay(self) -> dict[str, Any] | None:
        """汇总所有 target 覆盖（真实内网地址不进仓库）。

        三个来源，后出现的覆盖先出现的：

        1. ``.env`` 里的 ``BUGFIX_BUILD_*`` / ``BUGFIX_DEVICE_*``（最省事的部署
           方式，改一个文件就够）；
        2. ``definitions/targets.local.yaml``（推荐，随定义目录走，能表达
           ``device_credentials`` 这类结构）；
        3. ``$BUGFIX_TARGETS_OVERLAY`` 指向的文件（容器部署时用，优先级最高）。

        可以只配其中一个，也可以配两个（例如地址放 .env、逐台密码放覆盖文件）。
        都不存在返回 ``None``——覆盖是可选的，仓库里永远是占位符也能加载。

        为什么不是「改 YAML 就行」：占位符是为了不让真实地址进公开仓库，而
        手改 YAML 后很容易跟着 commit 推出去；覆盖文件被 .gitignore 排除，
        提交前 git status 也看不见它。
        """
        if self._targets_overlay is not None:
            # 调用方明确表态了（哪怕是空 dict），就不要再去找文件或读 env。
            # 测试必须能这么说，否则开发者本机放了 .env 之后用例会连真机器。
            return self._targets_overlay or None

        sources: list[tuple[str, dict[str, Any]]] = []

        from_env = targets_overlay_from_env()
        if from_env:
            sources.append((".env 的 BUGFIX_BUILD_*/BUGFIX_DEVICE_*", from_env))

        local = self.definitions_dir / "targets.local.yaml"
        if local.is_file():
            sources.append((str(local), self._read_overlay_file(local)))

        env_path = os.environ.get("BUGFIX_TARGETS_OVERLAY")
        if env_path:
            sources.append((env_path, self._read_overlay_file(Path(env_path))))

        merged: dict[str, Any] = {}
        applied: list[str] = []
        for origin, overlay in sources:
            if not overlay:
                continue
            merged = _merge_overlays(merged, overlay, where=origin)
            applied.append(origin)
        if not merged:
            return None
        log.info("已应用 target 覆盖: %s", ", ".join(applied))
        return merged

    def _read_overlay_file(self, path: Path) -> dict[str, Any]:
        """读一个覆盖文件；配了却读不懂直接报错。

        静默忽略等于拿占位符去连设备，报错比连错机器便宜得多。
        """
        try:
            return load_targets_overlay(path)
        except DefinitionError as e:
            raise RuntimeError_(f"target 覆盖文件读取失败: {e}") from e


    def get_definition(self, def_id: str | None = None) -> WorkflowDef:
        key = def_id or self._default_definition
        if not key:
            raise RuntimeError_("没有任何已加载的工作流定义")
        if key not in self._defs:
            raise RuntimeError_(f"未找到定义 {key!r}，已加载: {sorted(self._defs)}")
        return self._defs[key][0]

    def input_schema(self, def_id: str | None = None) -> dict[str, Any]:
        """定义声明的 ``inputs_schema`` 原件，给 Web 新建表单渲染用。

        只读：不校验、不补 ``default``、不改任何状态。
        """
        return self._schema_of(self.get_definition(def_id))

    def list_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "id": wf.id,
                "version": wf.version,
                "nodes": list(wf.node_order),
                "titles": {k: n.title for k, n in wf.nodes.items() if n.title},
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

    # ------------------------------------------------------------ 推进租约

    def _acquire_run_lease(
        self, run_id: str, *, wait_sec: float = 0.0
    ) -> "RunLease | None":
        """尝试拿到这个 run 的推进权；拿不到返回 ``None``（另一进程在推）。

        默认**不等待**：拿不到说明别的进程正在推进，本进程这一轮不该重复做
        同样的事。调用方（``advance_run`` / ``start_run`` / ``tick``）把
        ``None`` 当成「稍后再说」，不是错误。

        ``wait_sec > 0`` 时轮询等一会儿。目前只有 ``submit_agent_result`` 用：
        那是**交付成果**，不是可跳过的推进——把 agent 交上来的结果丢掉比多等
        几秒贵得多。等不到就报错让调用方重试（claim_token 没被消耗，重试安全）。
        """
        ttl = self._run_lock_ttl()
        deadline = time.monotonic() + max(0.0, wait_sec)
        while True:
            if self.store.acquire_run_lock(run_id, self._owner, ttl):
                lease = RunLease(self.store, run_id, self._owner, ttl)
                lease.start()
                return lease
            if time.monotonic() >= deadline:
                existing = self.store.list_run_locks().get(run_id) or {}
                log.info(
                    "run %s 正由 %s 推进（租约到 %s），本轮跳过",
                    run_id,
                    existing.get("owner", "?"),
                    existing.get("expires_at", "?"),
                )
                return None
            time.sleep(0.2)

    @contextlib.contextmanager
    def _run_lease_ctx(self, run_id: str, *, wait_sec: float = 0.0):
        """``with`` 形式的推进租约；同线程重入直接放行，避免自己锁自己。"""
        held = getattr(self._lease_local, "held", None)
        if held is None:
            held = set()
            self._lease_local.held = held
        if run_id in held:
            yield True
            return
        lease = self._acquire_run_lease(run_id, wait_sec=wait_sec)
        if lease is None:
            yield False
            return
        held.add(run_id)
        try:
            yield True
        finally:
            held.discard(run_id)
            lease.release()

    def _run_lock_ttl(self) -> int:
        return max(1, env_int("BUGFIX_RUN_LOCK_TTL_SEC", DEFAULT_RUN_LOCK_TTL_SEC))

    def _engine(self, def_id: str | None = None) -> Engine:
        wf = self.get_definition(def_id)
        return Engine(self.store, wf, self.artifact_root)

    def poll_external_run(self, run_id: str) -> RunOutcome:
        """回探一个 WAITING_FOR_EXTERNAL 的 run。"""
        run = self._require(run_id)
        with self._lock(run_id):
            if run.get("status") != RunStatus.WAITING_FOR_EXTERNAL.value:
                return RunOutcome(run_id, run["status"], run.get("current_node") or "")
            with self._run_lease_ctx(run_id) as got:
                if not got:
                    return self._busy_outcome(run, "回探")
                eng = self._engine(run["def_id"])
                return eng.poll_external(run_id)

    def create_run(
        self, bug_input: dict[str, Any], *, def_id: str | None = None
    ) -> dict[str, Any]:
        wf = self.get_definition(def_id)
        if not isinstance(bug_input, dict):
            raise RuntimeError_("bug_input 必须是对象")
        # 先补 schema 里的 default，再校验（顺序不能反：有默认值的必填字段
        # 应当在补齐后满足 required）。补齐后写进 bug_input_json 的是「真正
        # 会被下游读到的输入」，与「调用方传了什么」不再相同——这是有意的：
        # 下游 `{{ inputs.x }}` 读的就是这一份，若默认值只算在某个节点的
        # 输出里，那些 {{ inputs.* }} 永远拿到 None（见 ISSUE-INPUT-DEFAULTS-1）。
        bug_input = self._apply_schema_defaults(wf, bug_input)
        self._validate_input(wf, bug_input)
        run = self.store.create_run(wf.id, wf.version, bug_input)
        self.store.append_event(
            run["id"],
            "run.created",
            # 打印日志要脱敏：这份 payload 是 bug_input 的完整副本
            # ，里面可能有 source_url 形式的 URL 凭据（ISSUE-CRED-IN-URL-1）。
            # 库里的 bug_input_json 保留原值（能力要用），但事件流是对外的。
            {"input": redact_params(bug_input), "def": wf.id},
        )
        return run

    # --------------------------------------------- 输入默认值（ISSUE-INPUT-DEFAULTS-1）

    def _schema_of(self, wf: WorkflowDef) -> dict[str, Any]:
        """取出定义声明的 ``inputs_schema``（内联 dict 或文件引用）。"""
        raw = wf.inputs_schema
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        schema = self._load_schema_file(wf, str(raw))
        return schema if isinstance(schema, dict) else {}

    def _apply_schema_defaults(
        self, wf: WorkflowDef, bug_input: dict[str, Any]
    ) -> dict[str, Any]:
        """按 ``inputs_schema`` 里声明的 ``default`` 补齐缺失字段。

        为什么必须在这里补，而不是靠 ``intake.normalize``：``{{ inputs.x }}``
        读的是 ``run["bug_input"]``，这份值在 ``create_run`` 之后就固定了。
        ``intake.normalize`` 补出来的默认值写在自己的节点输出
        （``context.intake.output.normalized``）里，而生产定义里**没有任何
        节点读那个输出**——12 处 ``{{ inputs.* }}`` 全部插值成 ``None``
        （``deploy_method``/``regression_suite``/``verify_suite``/``repo``/
        ``device`` 等等）。默认值只有落到 ``bug_input`` 才算真的生效。

        只补「缺失」的键：调用方显式传了 ``None`` 也不覆盖。理由——``null``
        在这套定义里有明确语义（``resolve_path`` 用它表示「没配」），把调用方
        写的 ``null`` 悄悄换成默认值，等于替他做了一个他没做的决定。

        只补第一层：嵌套默认值需要深层合并语义，而本仓 schema 目前没有任何
        嵌套 ``default``（``properties.*.default`` 只出现在顶层）。真需要时
        再按当时的用例加，不预先写一套没人验证过的合并规则。

        返回新 dict，不改入参——调用方手里的 ``bug_input`` 可能还被别处引用。
        """
        schema = self._schema_of(wf)
        props = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(props, dict) or not props:
            return dict(bug_input)

        merged = dict(bug_input)
        for key, spec in props.items():
            if key in merged:
                continue
            if not isinstance(spec, dict) or "default" not in spec:
                continue
            merged[key] = copy.deepcopy(spec["default"])
        return merged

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
        schema = self._schema_of(wf)
        if not schema:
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
            with self._run_lease_ctx(run_id) as got:
                if not got:
                    return self._busy_outcome(run, "启动")
                eng = self._engine(run["def_id"])
                return eng.start(run_id)

    def advance_run(self, run_id: str) -> RunOutcome:
        with self._lock(run_id):
            run = self._require(run_id)
            with self._run_lease_ctx(run_id) as got:
                if not got:
                    return self._busy_outcome(run, "推进")
                eng = self._engine(run["def_id"])
                return eng.advance(run_id)

    def resume_run(self, run_id: str) -> RunOutcome:
        with self._lock(run_id):
            run = self._require(run_id)
            with self._run_lease_ctx(run_id) as got:
                if not got:
                    return self._busy_outcome(run, "恢复")
                eng = self._engine(run["def_id"])
                return eng.resume(run_id)

    def _busy_outcome(self, run: dict[str, Any], what: str) -> RunOutcome:
        """另一个进程在推进这个 run：如实返回「没动」。不抛异常，否则 tick 的失败计数会把健康 run 判成 FAILED。"""
        owner = (self.store.list_run_locks().get(run["id"]) or {}).get("owner", "?")
        return RunOutcome(
            run["id"],
            run["status"],
            run.get("current_node"),
            f"{what}被跳过：该 run 正由 {owner} 推进",
        )

    def pause_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        with self._lock(run_id):
            run = self._require(run_id)
            if run.get("status") == RunStatus.WAITING_FOR_EXTERNAL.value:
                raise RuntimeError_(
                    f"run {run_id} 的节点在目标机上后台执行（{run.get('current_node') or '?'}），"
                    "暂停后恢复等于再提交一份同样的长任务；要中止请用 cancel_run"
                )
            self.store.set_run_status(
                run_id, RunStatus.PAUSED, event_payload={"reason": reason}
            )
            return self.store.get_run(run_id)  # type: ignore[return-value]

    def cancel_run(self, run_id: str, reason: str = "") -> dict[str, Any]:
        with self._lock(run_id):
            run = self._require(run_id)
            stopped: list[dict[str, Any]] = []
            if run.get("status") == RunStatus.WAITING_FOR_EXTERNAL.value:
                # 只改状态不杀进程，等于让一份两小时的编译继续占着 build/。
                try:
                    stopped = self._engine(run["def_id"]).stop_external(run_id)
                except Exception as exc:  # noqa: BLE001 - 清理失败不能挡住取消
                    log.warning("终止 run %s 的后台任务失败: %s", run_id, exc)
            self.store.release_run_devices(run_id)
            self.store.set_run_status(
                run_id,
                RunStatus.CANCELLED,
                event_payload={"reason": reason, "stopped_external": stopped},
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
            "result_schema": self._task_result_schema(run["def_id"], node),
        }

    def _task_result_schema(
        self, def_id: str, node: Any
    ) -> dict[str, Any] | None:
        """把节点声明的 ``result_schema`` 变成 Harness 能直接用的一份 schema。

        定义里写的是文件名（``schemas/analyze_result.json``），而
        ``submit_agent_result`` 校验时读的是同一个文件——所以这里必须把文件
        读成 dict 一起发出去。曾经只判 ``isinstance(..., dict)``，于是字符串
        声明全被当成「没有 schema」，领任务的一方拿到 ``result_schema: null``，
        只能照着 ``instructions`` 里的自然语言猜字段类型（实测按提示写了
        ``confidence: "high"``，提交时报 ``$.confidence: 类型应为 number``）。
        校验方手里有 schema、被校验方看不到，是最难自查的一种失败。
        """
        raw = node.result_schema
        if isinstance(raw, dict) and raw:
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                schema = self._load_schema_file(
                    self.get_definition(def_id), raw.strip()
                )
            except RuntimeError_:
                # 读不到就当没声明：与引擎侧 ``submit_agent_result`` 的
                # 「文件不存在 -> 不校验」保持一致，
                # 不在领任务这一步把失败提前成另一种形态。
                return None
            return schema or None
        return None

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
        row = self.store.find_replayed_submission(task_id, result)
        if row is None:
            row = self.store.verify_claim(task_id, claim_token)
        run_id = row["run_id"]
        with self._lock(run_id):
            run = self._require(run_id)
            # 交付成果不能跳过：等一会儿，等不到就报错让调用方重试。
            # claim_token 没有被消耗（verify_claim 只校验），重试是安全的。
            wait_sec = float(
                env_int("BUGFIX_RUN_LOCK_WAIT_SEC", DEFAULT_RUN_LOCK_WAIT_SEC)
            )
            with self._run_lease_ctx(run_id, wait_sec=wait_sec) as got:
                if not got:
                    owner = (self.store.list_run_locks().get(run_id) or {}).get(
                        "owner", "?"
                    )
                    raise RuntimeError_(
                        f"run {run_id} 正由 {owner} 推进，等待 {wait_sec:g} 秒仍未轮到；"
                        "结果未被接受，请稍后重试（claim_token 未消耗）"
                    )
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
            return env_int("BUGFIX_MAX_LEASE_EXPIRIES", 3)
        return limit if limit > 0 else env_int("BUGFIX_MAX_LEASE_EXPIRIES", 3)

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
        """人工动作：retry / skip / resume / abort / amend（修正输入后重跑）。

        ``amend`` 是设计 §7.3 里 ``provide_info`` 的落地：``payload["inputs"]``
        是 **浅合并** 的补丁（见 ``amend_inputs``）。它比 ``retry`` 多做两件事——
        先改输入，再重跑失败节点；否则「补充了信息但还是用旧参数重跑」等于没补。
        """
        self._require(run_id)
        self.store.add_human_action(run_id, None, action, reason, payload or {}, actor)
        if action == "amend":
            patch = (payload or {}).get("inputs")
            if not isinstance(patch, dict) or not patch:
                # 没给补丁 = 只是补充信息，不是改参数：照旧记审计后继续。
                # 强制要求 inputs 会把「贴一段日志供后续参考」这种正常用法变成
                # 报错，而那种用法在设计里明确包含在 provide_info 里。
                return self.resume_run(run_id)
            amended = self.amend_inputs(run_id, patch, reason=reason, actor=actor)
            # 改完输入才重跑：顺序反了就是拿旧参数又跑一遍（ISSUE-AMEND-ORDER-1
            # 记录了这个顺序为什么不能交换——真实事故里 source_url 指向不存在的
            # 文件，先重跑等于把同一个失败再演一次）。
            reset = self.store.reset_failed_node_run(run_id)
            if reset:
                self._rewind_to(run_id, reset["node_key"])
            outcome = self.resume_run(run_id)
            outcome.reason = (outcome.reason or "") + f"；已改输入字段 {amended['changed']}"
            return outcome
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
                run_id, reason=reason or "人工跳过", kind="skip"
            )
            if skipped:
                self._resume_after(run_id, skipped["node_key"])
            return self.resume_run(run_id)
        return self.resume_run(run_id)

    def amend_inputs(
        self,
        run_id: str,
        patch: dict[str, Any],
        *,
        reason: str = "",
        actor: str = "human",
    ) -> dict[str, Any]:
        """人工修正 ``bug_input`` 里的字段（浅合并），并留下审计痕迹。

        存在理由：``bug_input`` 在 ``create_run`` 之后就没有合法修改通道，而
        参数写错是很常见的事（实测：``source_url`` 指向不存在的文件名、
        ``build_command`` 用错平台）。重建 run 是唯一的替代做法，但重建会建
        **新的 worktree**，已经编了几小时的分支与缓存全部作废。

        为什么是浅合并而不是整体替换：调用方只想改一个字段（例如把
        ``source_url`` 换成真实文件名），给完整对象等于要求他把其余几十个
        字段一字不差地抄一遍，抄错的后果比不改更糟。浅合并的语义是「这些键
        用新值，其余不动」，与 ``targets`` 覆盖（ISSUE-TARGETS-OVERLAY-1）一致。

        修改前后各记一条事件（含**被改动的键名**，不含值），这样审计能回答
        「谁在什么时候把哪个字段改成了什么」，而不必依赖 human_action 的
        payload 去反推。
        """
        if not isinstance(patch, dict) or not patch:
            raise RuntimeError_("amend_inputs 需要非空的 dict 补丁")
        run = self._require(run_id)
        if run["status"] not in (
            RunStatus.WAITING_FOR_HUMAN.value,
            RunStatus.FAILED.value,
            RunStatus.PAUSED.value,
        ):
            raise InvalidTransition(
                f"run {run_id} 当前是 {run['status']}，只有等待人工/失败/暂停时"
                "才能改输入（跑到一半改参数会让同一节点前后用两套值）"
            )
        before = dict(run.get("bug_input") or {})
        after = dict(before)
        after.update(patch)
        if after == before:
            return {"run_id": run_id, "changed": [], "bug_input_keys": sorted(after)}
        changed = sorted(k for k in patch if before.get(k) != after.get(k))
        self.store.update_run_input(run_id, after)
        self.store.add_human_action(
            run_id, None, "provide_info", reason, {"amended": changed}, actor
        )
        self.store.append_event(
            run_id,
            "human.inputs_amended",
            {"changed": changed, "action": "provide_info", "reason": reason},
        )
        return {"run_id": run_id, "changed": changed, "bug_input_keys": sorted(after)}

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
        run["node_titles"] = self._node_titles(run.get("def_id"))
        run["definition_nodes"] = self._definition_nodes(run.get("def_id"))
        return run

    def _definition_nodes(self, def_id: str | None) -> list[str]:
        """定义的完整节点顺序（含还没跑到的）。

        界面靠它给未执行的节点占位：只按执行记录画的话，「还剩几步」看不出来。
        """
        entry = self._defs.get(str(def_id or ""))
        return list(entry[0].node_order) if entry else []

    def _node_titles(self, def_id: str | None) -> dict[str, str]:
        """节点键 → 给人看的中文名（定义里没写 ``title`` 的节点不出现在结果里）。

        放在读路径而不是落库：中文名是展示用的，改了定义就该马上生效，
        不该要求重跑历史 run 才看到新名字。
        """
        entry = self._defs.get(str(def_id or ""))
        if not entry:
            return {}
        wf = entry[0]
        return {k: n.title for k, n in wf.nodes.items() if n.title}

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
        """调度器一次心跳：推进所有 RUNNING 的 run，并清理过期租约。

        偶发失败下一轮重试，连续失败到上限判 FAILED——不可恢复的异常若只重试，
        run 会永远转圈且没有任何可贴给别人的错误。
        """
        self.store.sweep_expired_locks()
        outcomes: list[RunOutcome] = []
        # 后台节点带句柄的，状态停在 WAITING_FOR_EXTERNAL，下面那个 RUNNING 扫描
        # 看不见它们；不在这里回探就没人去看目标机上到底编完没有。
        for run in self.store.list_runs(status=RunStatus.WAITING_FOR_EXTERNAL, limit=50):
            run_id = run["id"]
            try:
                outcomes.append(self.poll_external_run(run_id))
            except Exception as exc:  # noqa: BLE001 - 回探失败不该把 run 判死
                log.exception("回探 run %s 的后台节点失败", run_id)
        for run in self.store.list_runs(status=RunStatus.RUNNING, limit=50):
            run_id = run["id"]
            try:
                outcomes.append(self.advance_run(run_id))
            except Exception as exc:  # noqa: BLE001 - 这里就是要兜住全部
                log.exception("推进 run %s 失败", run_id)
                self._record_advance_failure(run_id, exc)
            else:
                self._clear_advance_failures(run_id)
        return outcomes

    # ------------------------------------------------------------ 失败计数

    def _record_advance_failure(self, run_id: str, exc: BaseException) -> None:
        """记一次推进失败；连续失败到上限就把 run 判 FAILED。

        判定用的是**异常类型名 + 消息**，不是消息内容匹配：这里不做「哪些异常
        可恢复」的知识判断（那需要维护一份永远不全的清单），只数次数。次数到
        了就当它没救，把异常原文写进 ``error_json`` 与事件，至少用户能看见。
        """
        with self._advance_failures_guard:
            count = self._advance_failures.get(run_id, 0) + 1
            self._advance_failures[run_id] = count
        limit = self._max_advance_failures()
        if count < limit:
            log.warning(
                "推进 run %s 第 %d/%d 次失败，下一轮重试", run_id, count, limit
            )
            return
        detail = f"{type(exc).__name__}: {exc}"
        log.error(
            "推进 run %s 连续失败 %d 次，判定为不可恢复，置 FAILED：%s",
            run_id, count, detail,
        )
        try:
            self.store.release_run_devices(run_id)
        except Exception:  # 释放失败不能掩盖真正的失败原因
            log.exception("释放 run %s 的设备锁失败", run_id)
        try:
            self.store.set_run_status(
                run_id,
                RunStatus.FAILED,
                error={
                    "code": "ADVANCE_FAILED",
                    "message": (
                        f"后台推进连续失败 {count} 次，已停止重试：{detail}"
                    ),
                    "attempts": count,
                },
                finish_reason="advance_failed",
                event_payload={
                    "attempts": count,
                    "exception": type(exc).__name__,
                },
            )
        except Exception:  # 连置 FAILED 都失败，只能让日志留下来
            log.exception("把 run %s 置为 FAILED 失败", run_id)
        finally:
            self._clear_advance_failures(run_id)

    def _clear_advance_failures(self, run_id: str) -> None:
        with self._advance_failures_guard:
            self._advance_failures.pop(run_id, None)

    @staticmethod
    def _max_advance_failures() -> int:
        """连续失败上限（``BUGFIX_MAX_ADVANCE_FAILURES``，默认 3，最小 1）。

        每次现读，不在模块级求值——模块级常量会在 import 时定死，之后
        ``load_env_files()`` 再改 env 就不生效了（同 ISSUE-ENV-EVAL-1 的教训）。
        """
        raw = env_int("BUGFIX_MAX_ADVANCE_FAILURES", DEFAULT_MAX_ADVANCE_FAILURES)
        return max(1, int(raw))

    def close(self) -> None:
        self.store.close()


def _merge_overlays(
    base: dict[str, Any], patch: dict[str, Any], *, where: str
) -> dict[str, Any]:
    """把两份覆盖合并成一份（按 target key 逐字段，``extra`` 浅合并）。

    这里**不**校验「target 是否在定义里声明」——那是
    :func:`bugfix.engine.loader.merge_targets_overlay` 并入定义时的职责。
    两份覆盖各自可能只提到一部分 target（例如 .env 只配编译机、覆盖文件只配
    设备），在这里报未声明会误伤。
    """
    extra_keys = set(patch) - {"targets"}
    if extra_keys:
        raise RuntimeError_(
            f"{where}: 覆盖只支持 targets，不支持 {sorted(extra_keys)}"
            "（nodes/gates/loops 属于工作流逻辑，不因环境而变）"
        )
    patch_targets = patch.get("targets") or {}
    if not isinstance(patch_targets, dict):
        raise RuntimeError_(f"{where}: targets 必须是映射")

    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    out_targets = {
        k: (dict(v) if isinstance(v, dict) else v)
        for k, v in (out.get("targets") or {}).items()
    }
    for key, fields in patch_targets.items():
        if not isinstance(fields, dict):
            raise RuntimeError_(f"{where}: target {key!r} 的覆盖值必须是映射")
        current = dict(out_targets.get(key) or {})
        for name, value in fields.items():
            if name == "extra" and isinstance(value, dict):
                merged_extra = dict(current.get("extra") or {})
                merged_extra.update(value)
                current["extra"] = merged_extra
            else:
                current[name] = value
        out_targets[key] = current

    result = dict(out)
    if out_targets:
        result["targets"] = out_targets
    return result
