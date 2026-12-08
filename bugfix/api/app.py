"""HTTP API + 静态页托管。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.3（单进程部署）、§1.12（静态页 + 原生 fetch）。

分层约定：本模块**只**依赖 ``Runtime``（以及只读的 ``Store`` 查询方法），
与 MCP 层共享同一份状态机，不重复实现业务规则。

对外三块内容：
  1. ``/api/*`` REST 接口：运行实例的增删改查、日志增量、产物下载、人工介入；
  2. 挂载在 ``/`` 的单文件 Web UI（``static/index.html``）；
  3. 进程内后台 Scheduler 线程，周期性调用 ``runtime.tick()``
     （推进 RUNNING 的 run + 清理过期设备锁/租约）。

路由顺序很重要：所有 ``/api`` 路由先注册，最后才 mount 静态目录，
否则 StaticFiles 会抢先吃掉 ``/api`` 前缀。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import mimetypes
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..contracts import TERMINAL_RUN_STATUSES, RunStatus
from ..codestamp import code_stamp, stale_reason
from ..engine.redact import redact_params
from ..envfile import env_float, env_str, load_env_files, unknown_env_keys
from ..db.store import InvalidTransition, StoreError
from ..runtime import Runtime, RuntimeError_

__all__ = [
    "ACTION_MAP",
    "DEFAULT_SCHEDULER_INTERVAL",
    "SchedulerThread",
    "build_runtime",
    "collect_human_history",
    "collect_pending_human",
    "create_app",
    "create_app_from_env",
]

log = logging.getLogger("bugfix.api")

#: 默认调度心跳间隔（秒）。设计 §1.3 要求 Scheduler 与 API 同进程。
DEFAULT_SCHEDULER_INTERVAL = 5.0

#: 静态页目录（与 app.py 同级的 static/）。
STATIC_DIR = Path(__file__).resolve().parent / "static"

#: §7.3 的人工动作枚举 → Runtime.submit_human_action 的 action。
#:
#: Runtime（冻结）只认 resume / retry / abort 三种，映射取舍：
#:   approve      → resume  人工放行，继续跑
#:   reject       → abort   人工否决，终止该 run（V1 无「已驳回」状态）
#:   provide_info → amend   改输入（payload.inputs 浅合并）后重跑失败节点
#:   skip_node    → skip    把失败节点置 SKIPPED，从它的后继继续
#:   retry_node   → retry   重跑当前失败节点
ACTION_MAP: dict[str, str] = {
    "approve": "resume",
    "reject": "abort",
    "provide_info": "amend",
    "skip_node": "skip",
    "retry_node": "retry",
}

#: 视为纯文本的产物后缀，用于给出可读的 Content-Type。
_TEXT_SUFFIXES = {
    ".log", ".txt", ".md", ".json", ".yaml", ".yml",
    ".diff", ".patch", ".csv", ".xml", ".html", ".py", ".ini", ".cfg", ".conf",
}


# --------------------------------------------------------------------------
# 请求/响应模型
# --------------------------------------------------------------------------


class CreateRunBody(BaseModel):
    """创建运行实例的请求体。"""

    bug_input: dict[str, Any] = Field(default_factory=dict, description="规范化后的 Bug 输入")
    def_id: str | None = Field(default=None, description="工作流定义 id，缺省用默认定义")


class HumanActionBody(BaseModel):
    """人工介入请求体，action 枚举见 §7.3。"""

    action: str = Field(..., description="approve/reject/provide_info/skip_node/retry_node")
    reason: str = Field(default="", description="人工说明，进审计日志")
    payload: dict[str, Any] | None = Field(
        default=None,
        description="补充信息；provide_info 时 payload.inputs 是要改的字段（浅合并）",
    )


# --------------------------------------------------------------------------
# Runtime 构造入口
# --------------------------------------------------------------------------


def build_runtime(
    db_path: str | Path,
    definitions_dir: str | Path,
    artifact_root: str | Path,
    *,
    default_definition: str | None = None,
) -> Runtime:
    """从参数构造 Runtime。测试与 ``python -m bugfix`` 共用这一条路径。"""
    return Runtime(
        db_path,
        definitions_dir,
        artifact_root,
        default_definition=default_definition,
    )


def create_app_from_env(*, env_root: str | Path | None = None) -> FastAPI:
    """从 ``.env`` + 环境变量构造 app，供 ``uvicorn --factory`` 使用。

    参数全部走 :mod:`bugfix.envfile`，见那里的 ``PARAM_SPECS`` 目录。先加载
    ``.env``（已存在的环境变量优先，命令行临时改值不用动文件），再取值。
    """
    load_env_files(env_root)
    _warn_unknown_env_keys("bugfix.api")
    runtime = build_runtime(
        env_str("BUGFIX_DB", "./bugfix.db"),
        env_str("BUGFIX_DEFINITIONS", "./definitions"),
        env_str("BUGFIX_ARTIFACTS", "./artifacts"),
        default_definition=env_str("BUGFIX_DEFAULT_DEF") or None,
    )
    interval = env_float("BUGFIX_SCHEDULER_INTERVAL", DEFAULT_SCHEDULER_INTERVAL)
    mcp_path = env_str("BUGFIX_MCP_PATH") or None
    return create_app(runtime, scheduler_interval=interval, mcp_path=mcp_path)


def _warn_unknown_env_keys(who: str) -> None:
    """启动时提示拼错的 ``BUGFIX_*``：拼错的键没有代码读，配置静默不生效。"""
    unknown = unknown_env_keys()
    if unknown:
        log.warning("%s: 这些 BUGFIX_* 变量没有对应的读取点，可能是拼错: %s", who, unknown)


# --------------------------------------------------------------------------
# 后台调度线程
# --------------------------------------------------------------------------


class SchedulerThread(threading.Thread):
    """周期性调用 ``runtime.tick()`` 的后台线程。

    为什么用线程而不是 asyncio 任务：推进 run 会同步执行能力
    （可能阻塞几分钟，见 engine 顶部注释），放进事件循环会卡住整个 HTTP 服务。
    线程 + ``Event.wait`` 让 shutdown 能立刻打断等待并干净退出。
    """

    def __init__(self, runtime: Runtime, interval: float) -> None:
        super().__init__(name="bugfix-scheduler", daemon=True)
        self._runtime = runtime
        self._interval = max(0.05, float(interval))
        # 注意：属性名不能叫 _stop —— threading.Thread 内部有同名方法
        # （join() 结束时会调 self._stop()），覆盖它会报
        # TypeError: 'Event' object is not callable。这里用 _stop_event。
        self._stop_event = threading.Event()

    def run(self) -> None:  # pragma: no cover - 线程体，靠集成测试覆盖
        log.info("调度线程启动，间隔 %.2fs", self._interval)
        while not self._stop_event.wait(self._interval):
            try:
                self._runtime.tick()
            except Exception:  # 单次调度失败不能打死线程
                log.exception("调度心跳失败")
        log.info("调度线程退出")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=timeout)


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def _outcome_dict(outcome: Any) -> dict[str, Any] | None:
    if outcome is None:
        return None
    if dataclasses.is_dataclass(outcome):
        return dataclasses.asdict(outcome)
    return {"value": str(outcome)}


def _brief_run(runtime: Any, run: dict[str, Any]) -> dict[str, Any]:
    """列表用的 run 视图。

    直接回 store 的原始行会让前端踩两个坑：``bug_input`` 藏在
    ``bug_input_json`` 这个字符串列里、``node_titles`` 压根没有 —— 结果就是列表
    上「(无 bug 输入)」和英文节点键名。这里统一补成前端能直接用的形状。
    """
    out = dict(run)
    raw = out.pop("bug_input_json", None)
    if "bug_input" not in out:
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
        else:
            parsed = raw if isinstance(raw, dict) else {}
        out["bug_input"] = parsed if isinstance(parsed, dict) else {}
    # 整份 out 脱敏：context_json / loop_state_json / error_json 同样带副本
    titles = getattr(runtime, "_node_titles", None)
    out["node_titles"] = titles(out.get("def_id")) if callable(titles) else {}
    #: 界面该显示成「当前节点」的那一个；``current_node`` 是已完成的节点
    out["active_node"] = _active_node_key(runtime, out)
    # 以前只有 MCP 的 _run_brief 补，HTTP 侧恒为 null（ISSUE-ACTIVE-NODE-1）
    out["current_node_title"] = (out["node_titles"] or {}).get(out.get("current_node") or "", "")
    #: run 级墙钟耗时；与节点 duration_ms 之和的差额就是「在等人/等 agent」的空档
    out["elapsed_ms"] = _elapsed_ms(out)
    _annotate_skip_kinds(out)
    # ``node_runs`` 是调用方为了算 active_node 临时挂上来的（见 list_runs 端点），
    # 列表每行都带整份节点行会让 50 条 run 的响应多出几百 KB，而前端一行只用
    # ``active_node``。要节点明细走 ``GET /api/runs/{id}``。
    out.pop("node_runs", None)
    return redact_params(out)


def _annotate_skip_kinds(run: dict[str, Any]) -> None:
    """给每条 SKIPPED 的 node_run 补 ``skip_kind``，就地修改。

    同一个 SKIPPED 在库里其实有三种来源，含义差很多，界面必须分开讲：

    - ``when``：节点的 ``when`` 条件为假，引擎自己跳过的。**真没执行**，
      这次 run 根本不需要它（比如分析结论是「不需要复现」时的 reproduce 节点）。
    - ``human_skip``：人工 ``skip_node`` 绕过失败的节点。**真没跑成功**，
      后继是从「没有这个节点的产出」的状态继续的，需要人知道。
    - ``superseded_retry``：人工 ``retry_node`` 时把这行历史置 SKIPPED。
      **不是跳过**——同一个节点后面还会有新的一次尝试，界面上不该算作「被跳过」。

    第三种最容易误读：用户看到 verify 节点标着「跳过」，实际上它后面重跑成功了。
    前端要按这里给出的值换文案和颜色，而不是统统显示「跳过」。
    """
    for row in run.get("node_runs") or []:
        if not isinstance(row, dict) or row.get("status") != "SKIPPED":
            continue
        err = row.get("error")
        err = err if isinstance(err, dict) else {}
        kind = err.get("superseded_kind")
        if kind == "retry" or (err.get("superseded_by_human") and kind != "skip"):
            row["skip_kind"] = "superseded_retry"
        elif kind == "skip":
            row["skip_kind"] = "human_skip"
        elif err.get("source") == "when" or str(err.get("message") or "").startswith("when 条件为假"):
            row["skip_kind"] = "when"
        else:
            row["skip_kind"] = ""


def _active_node_key(runtime: Any, run: dict[str, Any]) -> str:
    """「正在跑或正在等」的节点键。``current_node`` 是已执行完的节点，直接显示会把游标当进度。"""
    rows = run.get("node_runs") or []
    for row in reversed(rows):
        if row.get("status") in ("RUNNING", "WAITING_AGENT"):
            return row.get("node_key") or ""
    if run.get("status") != "WAITING_FOR_AGENT":
        return ""
    order = []
    try:
        order = list(runtime._definition_nodes(run.get("def_id")) or [])
    except Exception:  # noqa: BLE001 - 定义读不到时退回空，界面用 current_node
        order = []
    current = run.get("current_node") or ""
    if current in order:
        nxt = order.index(current) + 1
        return order[nxt] if nxt < len(order) else ""
    return order[0] if order and not current else ""


#: 库里所有时间列的格式（``bugfix.db.store.utcnow``，秒精度带 Z）。
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

#: 还需要补节点行的 run 状态：只有非终态的 run 才有「正在跑/正在等」的节点，
#: 终态 run 的 ``active_node`` 恒为空，白查一次库不值当（列表上限 200 条）。
_NON_TERMINAL: frozenset[str] = frozenset(
    s.value for s in RunStatus if s not in TERMINAL_RUN_STATUSES
)


def _parse_ts(raw: Any) -> datetime | None:
    """解析库里的时间列。认不出就返 None，不让一条脏数据打挂整个列表。"""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.strptime(raw, _TS_FMT)
    except ValueError:
        return None


def _elapsed_ms(run: dict[str, Any], now: datetime | None = None) -> int | None:
    """run 级墙钟耗时（毫秒）。没开始返 None；没结束就记到此刻。

    节点 ``duration_ms`` 之和永远小于这个数：run 停在等人工、等 agent 的空档
    不属于任何一个节点，而界面上之前没有任何地方显示这段差值，于是
    「agent 跑了一整天、节点加起来才几小时」看起来像统计错了
    （ISSUE-RUN-ELAPSED-1）。两个数并排给出，差额自解释。
    """
    started = _parse_ts(run.get("started_at"))
    if started is None:
        return None
    ended = _parse_ts(run.get("ended_at"))
    if ended is None:
        ended = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return max(0, int((ended - started).total_seconds() * 1000))


def _require_run(runtime: Runtime, run_id: str) -> dict[str, Any]:
    run = runtime.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"运行实例不存在: {run_id}")
    return run


def collect_pending_human(runtime: Runtime, run_id: str | None = None) -> list[dict[str, Any]]:
    """收集「当前正在等人工处理」的动作。

    语义由 ``Runtime.pending_human()`` 定义（只看 WAITING_FOR_HUMAN 的 run，
    两条分支都带 ``run_id`` 键）。看历史动作用 ``Runtime.list_human_actions()``。
    ``payload`` 已由 Store 层反序列化成对象，这里不再二次解码。
    """
    return [dict(r) for r in runtime.pending_human(run_id)]


def collect_human_history(runtime: Runtime, run_id: str) -> list[dict[str, Any]]:
    """收集某个 run 的人工动作历史（含已处理的）。"""
    return [dict(r) for r in runtime.list_human_actions(run_id)]


def _parse_status(value: str | None) -> RunStatus | None:
    if value is None or value == "":
        return None
    try:
        return RunStatus(value.upper())
    except ValueError:
        allowed = ", ".join(s.value for s in RunStatus)
        raise HTTPException(
            status_code=400, detail=f"非法状态 {value!r}，允许 {allowed}"
        ) from None


def _artifact_path(artifact_root: Path, rel_path: str) -> Path:
    """把 ``rel_path`` 解析成 artifact_root 内的真实路径。

    目录穿越防护（硬性要求）：拒绝绝对路径、``..`` 段，以及 resolve 之后
    逃出 root 的符号链接/拼接结果。任何一条不满足都直接 4xx，不读文件。
    """
    if not rel_path or not isinstance(rel_path, str):
        raise HTTPException(status_code=400, detail="产物相对路径为空")
    raw = Path(rel_path.replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts:
        raise HTTPException(status_code=400, detail="产物路径非法（含绝对路径或 ..）")
    root = artifact_root.resolve()
    try:
        target = (root / raw).resolve(strict=False)
    except OSError as e:  # pragma: no cover - 极端路径
        raise HTTPException(status_code=400, detail=f"产物路径无法解析: {e}") from e
    if not target.is_relative_to(root):
        raise HTTPException(status_code=403, detail="产物路径越界，拒绝访问")
    return target


def _media_type(name: str, mime: str | None) -> str:
    if mime:
        return mime
    suffix = Path(name).suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        if suffix == ".json":
            return "application/json; charset=utf-8"
        if suffix == ".md":
            return "text/markdown; charset=utf-8"
        if suffix in (".yaml", ".yml"):
            return "application/yaml; charset=utf-8"
        return "text/plain; charset=utf-8"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


# --------------------------------------------------------------------------
# 应用工厂
# --------------------------------------------------------------------------


def create_app(
    runtime: Runtime,
    *,
    scheduler_interval: float | None = DEFAULT_SCHEDULER_INTERVAL,
    close_runtime_on_shutdown: bool = True,
    static_dir: str | Path | None = None,
    mcp_path: str | None = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    :param runtime: 已装配好的 Runtime（测试注入点）。
    :param scheduler_interval: 后台 tick 间隔秒数；``None`` 或 ``<=0`` 表示不起线程
        （单测里关掉，避免调度线程干扰状态断言）。
    :param close_runtime_on_shutdown: lifespan 退出时是否关闭 Runtime。
        进程入口用它做优雅收尾；测试里保留默认行为即可。
    :param static_dir: 静态页目录，默认 ``bugfix/api/static``。
    :param mcp_path: 非空则在该路径挂载 MCP Server（streamable-HTTP）。
        为了跟 ``/api`` 和 Web UI 同端口共存（设计 §1.3），必须在
        ``StaticFiles`` 挂到 ``/`` 之前完成挂载，所以由本函数负责。
    """

    static_root = Path(static_dir) if static_dir else STATIC_DIR
    scheduler: SchedulerThread | None = None
    scheduler_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Iterator[None]:
        nonlocal scheduler
        # 启动自愈：把上次进程遗留的 RUNNING 节点标失败、回收过期租约
        try:
            stats = runtime.recover()
            log.info("启动恢复完成: %s", stats)
        except Exception:  # 恢复失败不应阻止服务起来（至少 health 可用）
            log.exception("启动恢复失败")
        if scheduler_interval is not None and scheduler_interval > 0:
            with scheduler_lock:
                scheduler = SchedulerThread(runtime, scheduler_interval)
                _app.state.scheduler = scheduler
                scheduler.start()
        try:
            yield
        finally:
            with scheduler_lock:
                if scheduler is not None:
                    scheduler.stop()
                    scheduler = None
                _app.state.scheduler = None
            if close_runtime_on_shutdown:
                try:
                    runtime.close()
                except Exception:  # pragma: no cover - 关闭失败只记日志
                    log.exception("Runtime 关闭失败")

    app = FastAPI(
        title="Bug Fix 工作流",
        version="1.1",
        description="Bug 修复工作流的 HTTP API（MCP 与 Web UI 共享同一 Runtime）",
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.scheduler_interval = scheduler_interval

    # ---------------------------------------------------------------- 异常映射

    @app.exception_handler(RuntimeError_)
    async def _runtime_error(_req: Request, exc: RuntimeError_) -> JSONResponse:
        # Runtime 的异常绝大多数是「找不到」，细节放 detail 里便于排查
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(InvalidTransition)
    async def _invalid_transition(_req: Request, exc: InvalidTransition) -> JSONResponse:
        # store 抛出的消息本身已带「非法状态转移: ...」前缀，别再套一层
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(StoreError)
    async def _store_error(_req: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": f"存储层拒绝: {exc}"})

    # ---------------------------------------------------------------- 健康检查

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        defs = []
        try:
            defs = runtime.list_definitions()
        except Exception:  # 定义为空时不算不健康
            log.exception("读取定义清单失败")
        return {
            "status": "ok",
            "definitions": len(defs),
            "runs_running": len(runtime.store.list_runs(status=RunStatus.RUNNING, limit=50)),
            "pending_human": len(collect_pending_human(runtime)),
            "db_path": str(runtime.db_path),
            "artifact_root": str(runtime.artifact_root),
            "scheduler_interval": app.state.scheduler_interval,
            # 进程加载的代码 vs 磁盘上的代码。stale=True 表示改了 .py 没重启，
            # 此时产生的报告是旧逻辑写的（ISSUE-SERVICE-STALE-CODE-1）。
            "code": code_stamp(),
            "code_stale_reason": stale_reason(),
        }

    # ---------------------------------------------------------------- 运行列表/创建

    @app.get("/api/runs")
    def list_runs(
        status: str | None = Query(default=None, description="按状态过滤，空表示全部"),
        limit: int = Query(default=20, ge=1, le=200),
    ) -> dict[str, Any]:
        st = _parse_status(status)
        runs = runtime.store.list_runs(status=st, limit=limit)
        views = []
        for r in runs:
            # 列表行里本来没有 ``node_runs``，``_active_node_key`` 于是永远拿不到
            # 「正在跑/正在等」的节点，一律退回 current_node（= 已跑完的那一步）。
            # 用户看到的就是「agent 明明在干活，列表写着我上一步」。只在需要时查，
            # 且 ``_brief_run`` 算完会把它抹掉（ISSUE-ACTIVE-NODE-1）。
            if r.get("status") in _NON_TERMINAL:
                r["node_runs"] = runtime.store.list_node_runs(r["id"])
            views.append(_brief_run(runtime, r))
        return {"runs": views, "count": len(views)}

    @app.post("/api/runs", status_code=201)
    def create_run(body: CreateRunBody) -> dict[str, Any]:
        try:
            run = runtime.create_run(body.bug_input, def_id=body.def_id)
        except RuntimeError_ as e:
            # 定义不存在属于请求问题，不是 404
            raise HTTPException(status_code=400, detail=str(e)) from e
        return run

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = _require_run(runtime, run_id)
        # 补下载地址，前端不用自己拼
        for art in run.get("artifacts") or []:
            art["download_url"] = f"/api/runs/{run_id}/artifacts/{art['id']}"
        run["active_node"] = _active_node_key(runtime, run)
        run["elapsed_ms"] = _elapsed_ms(run)
        # 与列表同一个键，调用方不必两套形状（ISSUE-ACTIVE-NODE-1）
        run["current_node_title"] = (run.get("node_titles") or {}).get(
            run.get("current_node") or "", ""
        )
        # 同上：详情与列表必须用同一套脱敏，否则「列表看不到、点进去就看到了」。
        # ``bug_input_json`` 是同一份数据的字符串副本，不 pop 掉等于脱敏白做
        # （2026-12-01 实测：只抹 ``bug_input`` 时明文仍从这一列原样返回）。
        run.pop("bug_input_json", None)
        # 整份脱敏而不是逐字段：实测发现
        # ``context``、``node_runs[].input``/``output`` 以及 ``input_json``/``output_json``
        # 这四类副本里都能有同一串明文，
        # 只抹其中一处等于没抹。
        # 凭据：ISSUE-CRED-IN-URL-1。
        _annotate_skip_kinds(run)
        return redact_params(run)

    # ---------------------------------------------------------------- 生命周期控制

    @app.post("/api/runs/{run_id}/start")
    def start_run(run_id: str) -> dict[str, Any]:
        _require_run(runtime, run_id)
        outcome = runtime.start_run(run_id)
        return {"outcome": _outcome_dict(outcome), "run": _require_run(runtime, run_id)}

    @app.post("/api/runs/{run_id}/pause")
    def pause_run(run_id: str, reason: str = Query(default="")) -> dict[str, Any]:
        _require_run(runtime, run_id)
        run = runtime.pause_run(run_id, reason=reason)
        return {"run": run}

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str) -> dict[str, Any]:
        _require_run(runtime, run_id)
        outcome = runtime.resume_run(run_id)
        return {"outcome": _outcome_dict(outcome), "run": _require_run(runtime, run_id)}

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str, reason: str = Query(default="")) -> dict[str, Any]:
        _require_run(runtime, run_id)
        run = runtime.cancel_run(run_id, reason=reason)
        return {"run": run}

    # ---------------------------------------------------------------- 日志增量

    @app.get("/api/runs/{run_id}/logs")
    def get_logs(
        run_id: str,
        since_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        _require_run(runtime, run_id)
        data = runtime.get_logs(run_id, since_seq=since_seq, limit=limit)
        # 按读再脱一遍：写入端已经脱敏的事件不需要，
        # 但历史事件是写入时定格的：修好之前写下的
        # ``run.created`` 里就有明文。出口再抹一遍才能管住老库。
        # 依据：ISSUE-CRED-IN-URL-1（2026-12-01 实测：只改写入端时
        # ``seq 2 run.created`` 仍从 /logs 原样返回）。
        events = redact_params(data.get("events") or [])
        cursor = int(data.get("cursor") or since_seq)
        return {
            "events": events,
            "cursor": cursor,
            # 显式给出「下次从哪开始」：空结果时前端不至于把游标归零而重复拉取
            "next_since_seq": cursor,
            "count": len(events),
        }

    # ---------------------------------------------------------------- 产物

    @app.get("/api/runs/{run_id}/artifacts")
    def list_artifacts(run_id: str) -> dict[str, Any]:
        run = _require_run(runtime, run_id)
        arts = run.get("artifacts") or []
        for art in arts:
            art["download_url"] = f"/api/runs/{run_id}/artifacts/{art['id']}"
        return {"run_id": run_id, "artifacts": arts, "count": len(arts)}

    @app.get("/api/runs/{run_id}/artifacts/{artifact_id}")
    def download_artifact(run_id: str, artifact_id: str) -> FileResponse:
        _require_run(runtime, run_id)
        art = runtime.store.get_artifact(artifact_id)
        if not art or art.get("run_id") != run_id:
            raise HTTPException(status_code=404, detail=f"产物不存在: {artifact_id}")
        path = _artifact_path(runtime.artifact_root, str(art.get("rel_path") or ""))
        if not path.is_file():
            raise HTTPException(
                status_code=404, detail=f"产物文件缺失（记录存在但磁盘上没有）: {art.get('rel_path')}"
            )
        return FileResponse(
            path,
            media_type=_media_type(art.get("name") or path.name, art.get("mime")),
            filename=art.get("name") or path.name,
        )

    # ---------------------------------------------------------------- 人工介入

    @app.get("/api/pending-human")
    def pending_human(
        run_id: str | None = Query(default=None),
        include_history: bool = Query(
            default=False,
            description="配合 run_id 使用：true 时返回该 run 的全部 human_action "
            "历史（含已处理），默认只返回当前仍在等待人工的条目",
        ),
    ) -> dict[str, Any]:
        # 语义：runtime.pending_human() 只覆盖 WAITING_FOR_HUMAN 的 run；
        # 要看历史动作必须走 runtime.list_human_actions()（见 docs/ISSUES.md ISSUE-API-3）。
        # include_history 只在指定了 run_id 时有意义：全局查询天然只含待处理项。
        if include_history and run_id:
            raw = collect_human_history(runtime, run_id)
        else:
            raw = collect_pending_human(runtime, run_id)
            include_history = False

        items: list[dict[str, Any]] = []
        for it in raw:
            rid = it.get("run_id") or run_id
            if not rid:
                continue
            it["run_id"] = rid
            run = runtime.store.get_run(rid)
            if run is None:
                continue
            waiting = run["status"] == RunStatus.WAITING_FOR_HUMAN.value
            if not waiting and not include_history:
                continue
            it["run_status"] = run["status"]
            it["current_node"] = run["current_node"]
            it["actions"] = sorted(ACTION_MAP)
            items.append(it)
        return {"items": items, "count": len(items)}

    @app.post("/api/runs/{run_id}/human-action")
    def human_action(run_id: str, body: HumanActionBody) -> dict[str, Any]:
        run = _require_run(runtime, run_id)
        action = body.action.strip().lower()
        if action not in ACTION_MAP:
            raise HTTPException(
                status_code=400,
                detail=f"非法 action {body.action!r}，允许 {sorted(ACTION_MAP)}",
            )
        mapped = ACTION_MAP[action]
        payload = dict(body.payload or {})
        # 保留调用方原始枚举，审计时能看出是 approve 还是 provide_info
        payload["_requested_action"] = action

        # §9.4：WAITING_FOR_REVIEW 下的 approve 只记动作，不改状态名（V1 无「已批准」状态）
        if action == "approve" and run["status"] == RunStatus.WAITING_FOR_REVIEW.value:
            runtime.store.add_human_action(
                run_id, None, "approve", body.reason, payload, "human"
            )
            return {
                "requested_action": action,
                "mapped_action": "record_only",
                "outcome": None,
                "run": _require_run(runtime, run_id),
            }

        outcome = runtime.submit_human_action(
            run_id, mapped, reason=body.reason, payload=payload, actor="human"
        )
        return {
            "requested_action": action,
            "mapped_action": mapped,
            "outcome": _outcome_dict(outcome),
            "run": _require_run(runtime, run_id),
        }

    # ---------------------------------------------------------------- 元信息

    @app.get("/api/capabilities")
    def capabilities() -> dict[str, Any]:
        from ..capabilities import list_capabilities  # 延迟导入，避免与能力层循环依赖

        names = list_capabilities()
        return {"capabilities": names, "count": len(names)}

    @app.get("/api/definitions")
    def definitions() -> dict[str, Any]:
        defs = runtime.list_definitions()
        return {"definitions": defs, "count": len(defs)}

    @app.get("/api/input-schema")
    def input_schema(def_id: str | None = Query(default=None)) -> dict[str, Any]:
        """工作流定义的 ``inputs_schema`` 原件，供新建运行表单渲染（ISSUE-API-SCHEMA-1）。

        没有定义 ``inputs_schema`` 时返回空对象，前端回落到 JSON 文本框。
        """
        try:
            schema = runtime.input_schema(def_id)
        except RuntimeError_ as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return {"def_id": def_id or "", "schema": schema, "has_schema": bool(schema)}

    @app.post("/api/definitions/reload")
    def reload_definitions() -> dict[str, Any]:
        """改了 YAML 不想重启进程时用（ISSUE-DEF-RELOAD-1）。

        重启会打断正在跑的 run，而改一个 ``bindings`` 表达式是很日常的动作。
        重载只换内存缓存，不动数据库里的 run 与 node_run。
        """
        try:
            report = runtime.reload_definitions()
        except RuntimeError_ as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        report["definitions_detail"] = runtime.list_definitions()
        return report

    # ---------------------------------------------------------------- MCP 挂载
    # 必须在 StaticFiles 之前：Starlette 按注册顺序匹配，挂到 "/" 的 StaticFiles
    # 会拦下 /mcp 的 POST（实测返回 405 Method Not Allowed）。
    # 延迟导入避免 api ↔ mcp 的模块级循环依赖。
    if mcp_path:
        from ..mcp.server import mount_mcp

        mount_mcp(app, runtime, path=mcp_path)

    # ---------------------------------------------------------------- 静态页
    # 必须放在所有 /api 路由之后：Starlette 按注册顺序匹配，
    # 否则挂载在 "/" 的 StaticFiles 会先吃掉 /api 前缀。

    if static_root.is_dir():
        app.mount("/", StaticFiles(directory=str(static_root), html=True), name="static")
    else:  # pragma: no cover - 部署缺目录时的兜底提示
        log.warning("静态页目录不存在，Web UI 不可用: %s", static_root)

    return app
