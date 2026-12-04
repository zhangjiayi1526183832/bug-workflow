"""MCP Server：把 ``bugfix/mcp/tools.py`` 的 15 个函数注册成 MCP 工具。

设计依据：``Bug_Fix工作流_V1.1_设计补全.md`` §1.3（单进程部署）与 §7（MCP 工具接口）。

传输方式
--------
两条通道都实现了，按部署形态选用：

1. **streamable-HTTP（主用）**：§1.3 要求「uvicorn 同时托管 FastAPI 与 MCP，
   MCP 走同端口 ``/mcp``」。用 :func:`mount_mcp` 把 MCP 的 Starlette 子应用挂到
   已有 FastAPI 应用上，URL 就是 ``http://<host>:<port>/mcp``。
2. **stdio（备用）**：本地单机调试 / MCP 宿主直接拉起进程时用
   :func:`run_stdio`，也就是 ``python -m bugfix.mcp.server --transport stdio``。

工具函数是**同步**的（Runtime 是阻塞式 SQLite + 线程锁），MCP SDK 会把同步工具
放到 worker 线程执行（``mcp/server/mcpserver/utilities/func_metadata.py:164``
的 ``anyio.to_thread.run_sync``），因此不会阻塞事件循环。

错误映射
--------
``tools.py`` 抛的 ``MCPToolError`` 在这里转成 SDK 的 ``ToolError``，
最终以 ``CallToolResult(isError=True)`` + ``"<CODE>: <message>"`` 文本返回。
不用 ``MCPError``——那是 JSON-RPC 协议级错误，会让客户端拿不到工具级语义。
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import inspect
import logging
import os
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import ASGIApp

from ..envfile import env_str, load_env_files
from ..runtime import Runtime
from .tools import (
    ACTION_MAP,
    TOOL_FUNCTIONS,
    MCPToolError,
    bugfix_cancel_run,
    bugfix_claim_agent_task,
    bugfix_create_run,
    bugfix_get_logs,
    bugfix_get_pending_human,
    bugfix_get_run,
    bugfix_heartbeat,
    bugfix_list_artifacts,
    bugfix_list_runs,
    bugfix_pause_run,
    bugfix_read_artifact,
    bugfix_reload_definitions,
    bugfix_resume_run,
    bugfix_submit_agent_result,
    bugfix_submit_human_action,
)

__all__ = [
    "DEFAULT_SERVER_NAME",
    "DEFAULT_MOUNT_PATH",
    "MCP_TOOL_NAMES",
    "create_server",
    "get_mcp_app",
    "main",
    "mount_mcp",
    "run_stdio",
    "server_instructions",
]

log = logging.getLogger("bugfix.mcp.server")

#: MCP server 对外标识（客户端里显示的名字）。
DEFAULT_SERVER_NAME = "bugfix"

#: 挂在 FastAPI 上的默认路径；设计 §1.3 规定同端口 ``/mcp``。
DEFAULT_MOUNT_PATH = "/mcp"

#: 15 个工具的注册顺序（与设计 §7 一致，便于文档对照）。
TOOL_REGISTRY: dict[str, Callable[..., Any]] = {
    fn.__name__: fn for fn in TOOL_FUNCTIONS
}

MCP_TOOL_NAMES: tuple[str, ...] = tuple(TOOL_REGISTRY)


# --------------------------------------------------------------------------
# 注册
# --------------------------------------------------------------------------


def _bind_runtime(fn: Callable[..., Any], runtime: Runtime) -> Callable[..., Any]:
    """把 ``runtime`` 绑成第一个位置参数，并让 MCP 只看到设计 §7 声明的参数。

    做法：生成一个普通函数（不是 ``functools.partial``——SDK 从
    ``fn.__name__`` / ``__doc__`` / 签名生成工具元数据，partial 没有这些属性），
    再把 ``__signature__`` 换成去掉 ``runtime`` 的版本。
    这样 ``input_schema`` 里不会出现 ``runtime``，参数名与设计文档逐字一致。
    """
    sig = inspect.signature(fn)
    public = [p for name, p in sig.parameters.items() if name != "runtime"]
    public_sig = sig.replace(parameters=public)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(runtime, *args, **kwargs)
        except MCPToolError as exc:
            # 已知业务错误：原样传错误码，客户端能据此分支处理
            raise ToolError(f"{exc.code}: {exc.message}") from exc
        except Exception as exc:  # noqa: BLE001 - 兜底：不把裸异常抛给 MCP 客户端
            log.exception("工具 %s 执行失败", fn.__name__)
            raise ToolError(f"INTERNAL_ERROR: {type(exc).__name__}: {exc}") from exc

    # 顺序很重要：``wraps`` 会复制 ``__dict__``，所以 ``__signature__`` 必须最后设
    wrapper.__signature__ = public_sig  # type: ignore[attr-defined]
    return wrapper


def create_server(runtime: Runtime, *, name: str = DEFAULT_SERVER_NAME) -> MCPServer:
    """构造只含 14 个 ``bugfix_*`` 工具的 MCPServer。

    Args:
        runtime: 进程级 Runtime 单例（MCP 与 HTTP API 共享同一份状态机）。
        name: 服务标识，默认 ``bugfix``。

    Returns:
        已注册好全部工具的 ``MCPServer``。调用方负责选传输方式
        （``mount_mcp`` / ``run_stdio``）。
    """
    server: MCPServer = MCPServer(
        name=name,
        title="Bug Fix 工作流",
        description="Bug 修复工作流的运行管理、Agent 任务交接、人工介入与产物读取。",
        instructions=server_instructions(),
        version="1.1",
    )
    for tool_name, fn in TOOL_REGISTRY.items():
        server.add_tool(
            _bind_runtime(fn, runtime),
            name=tool_name,
            # 返回值统一是 dict，显式关掉 structured output：
            # SDK 会自动把 dict 序列化成 text content，比结构化 schema 更宽松，
            # 也不会因为返回值多/少一个字段就判失败。
            structured_output=False,
        )
    log.info("已注册 %d 个 MCP 工具: %s", len(TOOL_REGISTRY), ", ".join(TOOL_REGISTRY))
    return server


def server_instructions() -> str:
    """给 Harness 的总体说明（MCP ``initialize`` 时下发）。

    内容对应设计 §5：平台不主动调用 Agent，Agent 主动来领任务。
    """
    return (
        "Bug Fix 工作流平台。平台不主动调用你的 Agent：请用 bugfix_create_run 建运行，"
        "用 bugfix_claim_agent_task 拉待办任务（没有任务时返回 null，过一会儿再来），"
        "按返回的 instructions 干活，按 result_schema 用 bugfix_submit_agent_result 回传。"
        "长任务请用 bugfix_heartbeat 续租；租约过期（1800 秒）后原 claim_token 作废，"
        "提交会返回 STALE_CLAIM，任务会被别的 worker 领走。"
        "不要自己 commit/push/merge，改动留在工作区等人审查。"
    )


# --------------------------------------------------------------------------
# 传输一：streamable-HTTP（挂在 FastAPI 上，同端口 /mcp）
# --------------------------------------------------------------------------


def get_mcp_app(
    runtime: Runtime,
    *,
    path: str = "/",
    json_response: bool = True,
    stateless_http: bool = False,
    server: MCPServer | None = None,
) -> Starlette:
    """构造 MCP 的 Starlette 子应用（供 ``app.mount(...)`` 使用）。

    Args:
        runtime: Runtime 单例。
        path: 子应用**内部**的路径。默认为 ``/``——因为外层 ``mount_mcp``
            已经把它挂在 ``/mcp``，内部再用 ``/mcp`` 会变成 ``/mcp/mcp``。
        json_response: 用普通 JSON 响应而不是 SSE 流。对「一问一答」的工具调用
            更省事，Harness 侧不需要解析 SSE。
        stateless_http: 无状态模式（每个请求独立、不下发 session id）。
            多 worker 部署时需要；单进程可以保持 False 以便服务端推送。
        server: 复用已建好的 MCPServer（测试里常用）。

    Returns:
        Starlette 子应用。**必须**在宿主应用的 lifespan 里跑它的 session manager，
        否则请求会报「Task group is not initialized」。直接用 :func:`mount_mcp`
        就不用管这件事。
    """
    srv = server or create_server(runtime)
    return srv.streamable_http_app(
        streamable_http_path=path,
        json_response=json_response,
        stateless_http=stateless_http,
        # 单机部署且可能被远程 Harness 连：关掉 DNS rebinding 防护，
        # 否则非 127.0.0.1 的 Host 头会被 421 拒掉（实测行为）。
        # 安全边界由部署侧（只绑内网地址 / 前置鉴权）负责。
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )


class _ExactMCPMount:
    """把 MCP 子应用挂到**精确路径**上的 ASGI 适配器。

    为什么不用 ``app.mount(path, sub_app)``：Starlette 的 ``Mount`` 会把路径编译成
    ``<path>/{path:path}``，**匹配不到不带结尾斜杠的 ``/mcp`` 本身**（只匹配
    ``/mcp/``）。没挂静态目录时 ``Router.redirect_slashes`` 会用 307 把 ``/mcp``
    重定向到 ``/mcp/``，看起来是好的；一旦 ``create_app`` 把 ``StaticFiles`` 挂到
    ``/``（它有 ``/{path:path}`` 兜底），``POST /mcp`` 会先被静态目录吃掉并返回
    ``405 Method Not Allowed``（ISSUE-MCP-MOUNT-1 的实测现象）。

    所以这里用 ``Route(path, ...)`` 精确匹配，进入后再把 scope 的 ``path`` 改写成
    子应用内部的 ``/``，并把 ``path`` 追加到 ``root_path``——子应用生成的绝对 URL
    仍然指向 ``/mcp``。
    """

    def __init__(self, app: ASGIApp, mount_path: str) -> None:
        self.app = app
        self.mount_path = mount_path

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            scope = dict(scope)
            scope["root_path"] = scope.get("root_path", "") + self.mount_path
            scope["path"] = "/"
        await self.app(scope, receive, send)


def mount_mcp(
    app: ASGIApp,
    runtime: Runtime,
    *,
    path: str = DEFAULT_MOUNT_PATH,
    json_response: bool = True,
    stateless_http: bool = False,
) -> MCPServer:
    """把 MCP 服务挂到已有 FastAPI/Starlette 应用上（设计 §1.3 的同端口部署）。

    除了 ``app.mount(path, sub_app)``，还必须把 MCP 的 session manager 生命周期
    接到宿主的 lifespan 上——SDK 的 ``streamable_http_app()`` 只是**懒创建**
    session manager，不跑它的 ``run()`` 就会在第一个请求上抛
    「Task group is not initialized」。这里用「包装原 lifespan」的方式接入，
    不要求宿主改代码。

    Args:
        app: 宿主应用（``FastAPI`` 或 ``Starlette``）。要求它有 ``router.lifespan_context``。
        runtime: Runtime 单例。
        path: 对外路径，默认 ``/mcp``。
        json_response: 见 :func:`get_mcp_app`。
        stateless_http: 见 :func:`get_mcp_app`。

    Returns:
        建好并挂载的 ``MCPServer``（调用方可继续 ``add_tool`` 扩展）。
    """
    server = create_server(runtime)
    sub_app = get_mcp_app(
        runtime,
        path="/",
        json_response=json_response,
        stateless_http=stateless_http,
        server=server,
    )
    session_manager = server.session_manager  # 必须在 streamable_http_app() 之后取

    router = getattr(app, "router", None)
    if router is None or not hasattr(router, "lifespan_context"):
        raise TypeError("宿主应用需要有 router.lifespan_context（FastAPI / Starlette 都有）")

    previous = router.lifespan_context

    @contextlib.asynccontextmanager
    async def combined_lifespan(host_app: Any) -> AsyncIterator[Any]:
        """先跑宿主自己的 lifespan，再拉起 MCP session manager。"""
        async with previous(host_app) as state:
            async with session_manager.run():
                yield state

    router.lifespan_context = combined_lifespan
    # 用精确路径 Route 而不是 app.mount(path, ...)：Mount 的路径正则带
    # "/{path:path}"，匹配不到 /mcp 本身，会被 "/" 上的 StaticFiles 抢走。
    # 详见 _ExactMCPMount 的说明。
    router.routes.append(
        Route(path, endpoint=_ExactMCPMount(sub_app, path), methods=None)
    )
    log.info("MCP 已挂载到 %s（streamable-HTTP，json_response=%s）", path, json_response)
    return server


# --------------------------------------------------------------------------
# 传输二：stdio（本地调试 / MCP 宿主拉起子进程）
# --------------------------------------------------------------------------


def run_stdio(runtime: Runtime | None = None) -> None:
    """以 stdio 传输运行 MCP Server（阻塞直到 stdin 关闭）。

    除了 MCP 通道本身，还要起一个调度心跳：后台节点（``background: true``）
    把 run 停在 ``WAITING_FOR_EXTERNAL``，只有 ``tick()`` 会去回探。HTTP 部署
    由 FastAPI 的 lifespan 起了这个线程，stdio 没有 lifespan——不起的话
    编译编完了也没人知道，run 就永远停在那里。

    Args:
        runtime: 已建好的 Runtime；省略时用环境变量构造（见 :func:`runtime_from_env`）。
    """
    from ..api.app import DEFAULT_SCHEDULER_INTERVAL, SchedulerThread
    from ..envfile import env_float

    rt = runtime or runtime_from_env()
    # 启动自愈：上次进程留下的 RUNNING 节点判失败、过期租约回收。带后台句柄的
    # 长任务不受影响（store.recover_interrupted 会跳过它们）。
    try:
        log.info("启动恢复完成: %s", rt.recover())
    except Exception:  # 恢复失败不该让 MCP 起不来
        log.exception("启动恢复失败")
    interval = env_float("BUGFIX_SCHEDULER_INTERVAL", DEFAULT_SCHEDULER_INTERVAL)
    scheduler = SchedulerThread(rt, interval) if interval > 0 else None
    if scheduler is not None:
        scheduler.start()
    try:
        create_server(rt).run(transport="stdio")
    finally:
        if scheduler is not None:
            scheduler.stop()


def run_streamable_http(
    runtime: Runtime | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    path: str = DEFAULT_MOUNT_PATH,
) -> None:
    """以 streamable-HTTP 独立运行 MCP Server（不挂 FastAPI 时用，主要给调试/测试）。"""
    rt = runtime or runtime_from_env()
    server = create_server(rt)
    sub_app = get_mcp_app(rt, path="/", server=server)

    import uvicorn

    @contextlib.asynccontextmanager
    async def lifespan(_: Any) -> AsyncIterator[None]:
        async with server.session_manager.run():
            yield

    wrapper = Starlette(routes=[], lifespan=lifespan)
    wrapper.mount(path, sub_app)
    uvicorn.run(wrapper, host=host, port=port)


# --------------------------------------------------------------------------
# 环境装配与命令行
# --------------------------------------------------------------------------


def runtime_from_env() -> Runtime:
    """从环境变量构造 Runtime。

    环境变量与 ``bugfix/api/app.py`` 的 ``create_app_from_env`` 保持一致，
    这样同一个进程里两条通道指向同一份数据库：
    ``BUGFIX_DB`` / ``BUGFIX_DEFINITIONS`` / ``BUGFIX_ARTIFACTS`` / ``BUGFIX_DEFAULT_DEF``。
    """
    load_env_files()
    return Runtime(
        env_str("BUGFIX_DB", "./bugfix.db"),
        env_str("BUGFIX_DEFINITIONS", "./definitions"),
        env_str("BUGFIX_ARTIFACTS", "./artifacts"),
        default_definition=env_str("BUGFIX_DEFAULT_DEF") or None,
    )


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数（单测可复用，不解析真实 ``sys.argv``）。"""
    p = argparse.ArgumentParser(
        prog="python -m bugfix.mcp.server",
        description="Bug Fix 工作流的 MCP Server（streamable-HTTP 或 stdio）",
    )
    p.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="传输方式（默认 stdio；远端 Harness 用 streamable-http）",
    )
    p.add_argument("--host", default="127.0.0.1", help="streamable-http 监听地址")
    p.add_argument("--port", type=int, default=8080, help="streamable-http 监听端口")
    p.add_argument(
        "--path", default=DEFAULT_MOUNT_PATH, help="streamable-http 的路径（默认 /mcp）"
    )
    p.add_argument("--db", default=env_str("BUGFIX_DB", "./bugfix.db"))
    p.add_argument(
        "--definitions",
        default=env_str("BUGFIX_DEFINITIONS", "./definitions"),
    )
    p.add_argument(
        "--artifacts", default=env_str("BUGFIX_ARTIFACTS", "./artifacts")
    )
    p.add_argument("--default-def", default=env_str("BUGFIX_DEFAULT_DEF") or None)
    p.add_argument("--log-level", default=env_str("BUGFIX_LOG_LEVEL", "INFO"))
    return p


def main(argv: list[str] | None = None) -> int:
    """命令行入口。返回进程退出码（``python -m`` 用得上）。"""
    # 先加载 .env 再构造 parser：argparse 的 default 在 build_parser() 里就取好了，
    # 晚加载等于白配（每个 --xxx 的默认值都会回落到硬编码值）。ISSUE-ENV-PARAMS-1。
    # 先加载 .env 再构造 parser：argparse 的 default 在 build_parser() 里就取好了，
    # 晚加载等于白配（每个 --xxx 的默认值都会回落到硬编码值）。ISSUE-ENV-PARAMS-1。
    load_env_files()
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    runtime = Runtime(
        Path(args.db),
        Path(args.definitions),
        Path(args.artifacts),
        default_definition=args.default_def,
    )
    try:
        if args.transport == "stdio":
            run_stdio(runtime)
        else:
            run_streamable_http(
                runtime, host=args.host, port=args.port, path=args.path
            )
    finally:
        runtime.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工启动入口
    raise SystemExit(main())
