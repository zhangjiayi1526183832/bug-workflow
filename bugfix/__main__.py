"""``python -m bugfix`` 进程入口。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.3 —— 单进程部署，
uvicorn 同时托管 FastAPI（``/api/*`` + Web UI）与 MCP Server（``/mcp``）。

本入口只负责「解析参数 → 装配 Runtime → 交给 uvicorn」，
不承载任何业务逻辑；MCP 路由由调用方按需 conftable 注入（见 ``bugfix.mcp``）。
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

from .api.app import build_runtime, create_app
from .codestamp import format_stamp, stale_reason
from .envfile import env_float, env_int, env_str, load_env_files
from .mcp.server import DEFAULT_MOUNT_PATH
from .webconsole import console_url, describe_existing, port_open

__all__ = ["build_parser", "main"]

log = logging.getLogger("bugfix")


#: 仓库根（``bugfix`` 包的上一级）。``python -m bugfix`` 可以在任意目录执行，
#: 但定义/产物目录是相对路径 —— 默认值必须能指向仓库里那份，否则从别处启动
#: 会「静默按空定义运行」，控制台 404 一片却不知原因。
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _default_path(raw: str) -> str:
    """相对路径的默认值：cwd 里没有就退回仓库根那份。

    只对「默认值」生效 —— 用户显式传了 ``--definitions`` 就按他给的算，
    不做猜测（猜错等于把配置指向别的目录）。
    """
    path = Path(raw).expanduser()
    if path.is_absolute() or path.exists():
        return raw
    candidate = _PACKAGE_ROOT / path
    return str(candidate) if candidate.exists() else raw


def _default_data_path(raw: str) -> str:
    """数据库/产物目录的相对路径**总是**落到仓库根。

    与 ``_default_path`` 不同：这两类一开始常常不存在，「cwd 里没有就退回」这条
    判据失效，结果是从 ``C:\\Users\\xxx`` 启动会在那里新建一个空库和空产物目录，
    看着服务起来了、实际看不到任何历史 run。运行数据不该跟着 cwd 到处散。
    """
    path = Path(raw).expanduser()
    return raw if path.is_absolute() else str(_PACKAGE_ROOT / path)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器（单测可复用，避免 main() 里解析真实 sys.argv）。"""
    p = argparse.ArgumentParser(
        prog="python -m bugfix",
        description="Bug Fix 工作流 —— 单进程 HTTP API + Web UI + MCP + Scheduler",
    )
    p.add_argument(
        "--host",
        default=env_str("BUGFIX_HOST", "127.0.0.1"),
        help="监听地址（对外暴露请显式改成 0.0.0.0 并自行加鉴权）",
    )
    p.add_argument("--port", type=int, default=env_int("BUGFIX_PORT", 8080), help="监听端口")
    p.add_argument(
        "--db", default=_default_data_path(env_str("BUGFIX_DB", "./bugfix.db")), help="SQLite 数据库路径"
    )
    p.add_argument(
        "--definitions",
        default=_default_path(env_str("BUGFIX_DEFINITIONS", "./definitions")),
        help="工作流定义（YAML）目录",
    )
    p.add_argument(
        "--artifacts",
        default=_default_data_path(env_str("BUGFIX_ARTIFACTS", "./artifacts")),
        help="产物根目录",
    )
    p.add_argument(
        "--default-definition",
        default=env_str("BUGFIX_DEFAULT_DEF") or None,
        help="默认工作流定义 id（缺省取定义目录中的第一个）",
    )
    p.add_argument(
        "--scheduler-interval",
        type=float,
        default=env_float("BUGFIX_SCHEDULER_INTERVAL", 5.0),
        help="后台 Scheduler 心跳间隔秒数（<=0 表示关闭）",
    )
    p.add_argument(
        "--log-level",
        default=env_str("BUGFIX_LOG_LEVEL", "info").lower(),
        choices=["critical", "error", "warning", "info", "debug", "trace"],
        help="uvicorn 日志级别（默认 info）",
    )
    p.add_argument(
        "--mcp",
        nargs="?",
        const=DEFAULT_MOUNT_PATH,
        default=env_str("BUGFIX_MCP_PATH") or None,
        metavar="PATH",
        help=(
            "把 MCP Server 挂到该路径（streamable-HTTP）。"
            f"不给值用默认 {DEFAULT_MOUNT_PATH}；"
            "整个参数缺省则不挂载（只用 /api 与 Web UI）"
        ),
    )
    return p


def main(argv: list[str] | None = None) -> int:
    """进程主入口。返回退出码而非直接 sys.exit，便于测试。"""
    # 先加载 .env 再解析参数：argparse 的 default 是在 build_parser 里取的，
    # 晚加载就白配了。已存在的环境变量优先于文件，命令行临时改值不用动文件。
    env_path = load_env_files()
    args = build_parser().parse_args(argv)
    if env_path is not None:
        log.debug("已加载 env 文件 %s", env_path)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )

    db_path = Path(args.db).expanduser()
    defs_dir = Path(args.definitions).expanduser()
    artifacts = Path(args.artifacts).expanduser()

    # 目录缺失在这里直接提示，避免 uvicorn 起来后 404 一片却不知道原因
    if not defs_dir.is_dir():
        log.warning("定义目录不存在，将按空定义运行: %s", defs_dir.resolve())

    runtime = build_runtime(db_path, defs_dir, artifacts, default_definition=args.default_definition)
    log.info(
        "启动 bugfix: db=%s definitions=%s artifacts=%s listen=%s:%d",
        runtime.db_path,
        runtime.definitions_dir,
        runtime.artifact_root,
        args.host,
        args.port,
    )
    # 打印代码版本：改了 .py 没重启时，事后至少能从日志上把时间线对上
    # （ISSUE-SERVICE-STALE-CODE-1）。stale 会以 WARNING 单独再提醒一次。
    log.info("%s", format_stamp())
    _stale_reason = stale_reason()
    if _stale_reason:
        log.warning("代码已更新但进程未重启：%s", _stale_reason)

    # 端口已被自己的旧实例占住时，直接说清楚去哪看，别让 uvicorn 抛一屏 OSError。
    if port_open(args.host, args.port):
        existing = describe_existing(args.host, args.port)
        target = console_url(args.host, args.port)
        if existing is None:
            sys.stderr.write(
                f"端口 {args.port} 已被别的程序占用（不是 bugfix 服务），换一个 --port 再试。\n"
            )
            return 2
        log.info("已经有一个 bugfix 控制台在 %s 上跑，不再重复启动", target)
        sys.stdout.write(f"已有服务：{target}\n")
        return 0

    app = create_app(
        runtime,
        scheduler_interval=args.scheduler_interval,
        close_runtime_on_shutdown=True,
        # MCP 与 /api 共享同一 Runtime、同一端口（设计 §1.3）。
        # 必须交给 create_app 在 StaticFiles 之前挂，晚挂会被 "/" 吞掉。
        mcp_path=args.mcp,
    )
    if args.mcp:
        log.info("MCP streamable-HTTP 挂载在 %s", args.mcp)

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        # 单用户本地工具，关闭 access log 噪音（业务日志走 bugfix.* logger）
        access_log=False,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
