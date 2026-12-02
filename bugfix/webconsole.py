"""工作流启动后自动拉起 Web 控制台（``python -m bugfix``）。

为什么需要这个模块
------------------
MCP 桥是以 **stdio** 起的子进程（``python -m bugfix.mcp.server --transport
stdio``），它只讲 MCP 协议、不监听端口。而 Web 控制台是另一个进程
（``python -m bugfix``）。没有本模块时，用户建完运行还得自己开一个终端敲命令，
否则「进度看哪里」的答案是「没地方看」。

本模块在建运行的那一刻探一下端口：没服务就后台拉起一个，已经起来了就什么都不做。
探活优先于「记一个 pid 文件」——pid 文件会和现实脱节（进程被 kill -9、
端口被别的程序占了都会让 pid 文件说谎），而 TCP 连不上就是真没起来。

被拉起的进程必须**脱离父进程**：MCP 子进程的 stdin 会因为 DSH 重连而关闭，
同生共死的子进程会跟着一起死，控制台就变成「每次都要重新开」。
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .envfile import env_bool, env_int, env_str

__all__ = [
    "ConsoleStatus",
    "autostart_enabled",
    "console_url",
    "DEFAULT_WAIT_SECONDS",
    "describe_existing",
    "ensure_web_console",
    "port_open",
]

log = logging.getLogger("bugfix.webconsole")

#: env 开关名。默认开：用户明确要求「不要我自己手动运行」。
ENV_AUTOSTART = "BUGFIX_AUTOSTART_WEB"

#: 探活超时。本机回环上用不着长超时，1 秒足够区分「有人在听」和「没人听」。
_PROBE_TIMEOUT = 0.5

#: 后台进程的日志文件（与库同目录，方便一起找）。
_LOG_NAME = "bugfix-web.log"

#: 仓库根 = ``bugfix`` 包的上一级。子进程的 cwd 必须是这里，
#: 因为 ``python -m bugfix`` 要能 import 到包。
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent

#: Windows：子进程要跳出**调用方的 job object**。
#:
#: ``DETACHED_PROCESS`` 只断开控制台，不改变 job 归属。DSH 把 MCP 子进程放进
#: 一个带 ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` 的 job 里，job 里的进程**随 job
#: 句柄关闭一起被杀** —— 于是「MCP 一退出控制台就没了」，用户看到的是「控制台
#: 老是起不来」而不是任何报错。实测：只有 ``DETACHED_PROCESS`` 时父进程退出后
#: 端口立刻沉默；加上 ``CREATE_BREAKAWAY_FROM_JOB`` 后同一个探针进程在父进程
#: 退出 3 秒后仍能应答 ``/api/health``。
#:
#: ``subprocess`` 没有导出这个名字，值取自 ``winbase.h``。
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

#: 拉起后等端口真正打开的时间。实测子进程要 1.5~3 秒才 import 完 uvicorn 起监听
#: （机器冷启动更久），2 秒会把「还没起来」误报成失败；8 秒对建运行是可以接受的成本。
DEFAULT_WAIT_SECONDS = 8.0


@dataclass
class ConsoleStatus:
    """一次「确保控制台在跑」的结果。"""

    #: 控制台地址，例如 ``http://127.0.0.1:8080``
    url: str
    #: 本次调用是否真的拉起了新进程
    started: bool
    #: 拉起前的探活结果（True = 本来就有服务）
    already_running: bool
    #: 被拉起进程的 pid；没拉起时为 None
    pid: int | None = None
    #: 后台日志路径；没拉起时为 None
    log_path: str | None = None
    #: 没拉起也没发现服务时的原因（拉起成功或本来就在跑时为空串）
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "started": self.started,
            "already_running": self.already_running,
            "pid": self.pid,
            "log_path": self.log_path,
            "reason": self.reason,
        }


def autostart_enabled() -> bool:
    """是否允许自动拉起（``BUGFIX_AUTOSTART_WEB``，默认开）。"""
    return env_bool(ENV_AUTOSTART, True)


def console_url(host: str, port: int) -> str:
    """把监听地址拼成可点的 URL。

    ``0.0.0.0`` 不是能连的地址，换成回环——用户是在本机浏览器里打开它。
    """
    shown = "127.0.0.1" if host in ("", "0.0.0.0", "::", "::0") else host
    if ":" in shown and not shown.startswith("["):
        shown = f"[{shown}]"  # IPv6 字面量要加方括号
    return f"http://{shown}:{port}"


def port_open(host: str, port: int, *, timeout: float = _PROBE_TIMEOUT) -> bool:
    """TCP 探活：有进程在监听就返回 True。

    只做 connect，不发任何字节——控制台是 GET 服务，握手成功就说明有人在听。
    """
    probe_host = "127.0.0.1" if host in ("", "0.0.0.0", "::", "::0") else host
    try:
        with socket.create_connection((probe_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tail(log_path: Path, *, limit: int = 400) -> str:
    """读日志尾巴。启动失败时它是唯一线索，没有它只能猜。"""
    try:
        data = log_path.read_bytes()[-limit:]
    except OSError:
        return "（日志不存在）"
    text = data.decode("utf-8", "replace").strip()
    return text or "（日志为空）"


def _spawn(args: list[str], *, cwd: str, log_path: Path) -> subprocess.Popen[bytes]:
    """拉起控制台并撒手。Windows 还要 BREAKAWAY：否则 DSH 的 job 关闭时连它一起杀。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "ab", buffering=0)
    try:
        # 子进程自己也别再拉起一个控制台（否则将来把 autostart 挪进 main 就是无限套娃）
        child_env = dict(os.environ, **{ENV_AUTOSTART: "0"})
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": child_env,
            "stdin": subprocess.DEVNULL,
            "stdout": handle,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if os.name == "nt":  # pragma: no cover - 平台分支
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | _CREATE_BREAKAWAY_FROM_JOB
            )
            kwargs["creationflags"] = flags
        else:  # pragma: no cover - 平台分支
            kwargs["start_new_session"] = True
        return subprocess.Popen(args, **kwargs)
    finally:
        # 句柄由子进程继承，父进程这边要立刻关掉，否则日志文件删不掉
        handle.close()


def ensure_web_console(
    runtime: Any,
    *,
    host: str | None = None,
    port: int | None = None,
    wait_seconds: float | None = None,
) -> ConsoleStatus:
    """确保 Web 控制台在跑；没跑就后台拉起一个。**永不抛异常。**

    只做兜底，判断在 :func:`_ensure_web_console`。分两层是因为调用方那时 run
    已经建好、节点已经在跑，这里抛出去只会让人以为建运行失败而去重试。
    """
    try:
        return _ensure_web_console(runtime, host=host, port=port, wait_seconds=wait_seconds)
    except Exception as exc:  # noqa: BLE001 - 契约要求这里必须吞掉
        log.warning("确保 Web 控制台时出错: %s", exc, exc_info=True)
        return ConsoleStatus(
            url=_best_effort_url(host, port),
            started=False,
            already_running=False,
            reason=f"内部错误: {type(exc).__name__}: {exc}",
        )


def _best_effort_url(host: str | None, port: int | None) -> str:
    """算一个能给用户看的地址；算不出来返回空串（兜底路径自己也不许抛）。"""
    try:
        h = host or env_str("BUGFIX_HOST", "127.0.0.1")
        p = int(port if port is not None else env_int("BUGFIX_PORT", 8080))
        return console_url(h, p)
    except Exception:  # noqa: BLE001
        return ""


def _ensure_web_console(
    runtime: Any,
    *,
    host: str | None = None,
    port: int | None = None,
    wait_seconds: float | None = None,
) -> ConsoleStatus:
    """确保 Web 控制台在跑；没跑就后台拉起一个。

    Args:
        runtime: Runtime 实例，用来取库、定义目录、产物目录——子进程必须和它
            指向同一份数据，否则控制台里看不到刚建的运行。
        host / port: 覆盖监听地址，缺省读 ``BUGFIX_HOST`` / ``BUGFIX_PORT``。
        wait_seconds: 拉起后最多等多久确认端口真的开了。默认不等——建运行的
            请求不该被控制台启动拖慢，前端轮询自己会重连。

    Returns:
        :class:`ConsoleStatus`。**这个函数不抛异常**：控制台起不来不该让建运行
        失败，调用方拿到 ``reason`` 自行决定要不要提示用户。
    """
    # 默认值在函数体里取，不在签名里绑死 —— 签名里的默认值在 def 那一刻就固定了，
    # 之后改模块常量对已定义的函数无效（测试也就无法把它调成 0）。
    if wait_seconds is None:
        wait_seconds = DEFAULT_WAIT_SECONDS

    listen_host = host or env_str("BUGFIX_HOST", "127.0.0.1")
    listen_port = int(port if port is not None else env_int("BUGFIX_PORT", 8080))
    url = console_url(listen_host, listen_port)

    if not autostart_enabled():
        return ConsoleStatus(
            url=url, started=False, already_running=False, reason="已关闭自动启动（BUGFIX_AUTOSTART_WEB=0）"
        )

    if port_open(listen_host, listen_port):
        health = describe_existing(listen_host, listen_port)
        if health is None:
            return ConsoleStatus(
                url=url,
                started=False,
                already_running=False,
                reason=f"端口 {listen_port} 被别的程序占用（不是 bugfix 服务）",
            )
        return ConsoleStatus(url=url, started=False, already_running=True)

    db_path = Path(str(getattr(runtime, "db_path", "./bugfix.db")))
    try:
        argv = [
            sys.executable,
            "-m",
            "bugfix",
            "--host",
            listen_host,
            "--port",
            str(listen_port),
            "--db",
            str(db_path),
            "--definitions",
            str(getattr(runtime, "definitions_dir", "./definitions")),
            "--artifacts",
            str(getattr(runtime, "artifact_root", "./artifacts")),
        ]
        # cwd 必须是仓库根：`python -m bugfix` 要在那里才 import 得到包。
        # 别拿库文件所在目录顶替——库可以在任意位置（命令行传进来的），
        # 从那种目录起子进程会 ModuleNotFoundError，而错误只落在日志里。
        log_path = db_path.resolve().parent / _LOG_NAME
        proc = _spawn(argv, cwd=str(_PACKAGE_ROOT), log_path=log_path)
    except Exception as exc:  # noqa: BLE001 - 拉不起来也不该连累建运行
        log.warning("自动拉起 Web 控制台失败: %s", exc)
        return ConsoleStatus(url=url, started=False, already_running=False, reason=f"拉起失败: {exc}")

    log.info("已自动拉起 Web 控制台 pid=%s url=%s", proc.pid, url)

    # 起来了不等于起来了：进程可能秒退（找不到包、端口被占、依赖缺失），
    # 而错误只落在日志里、不留任何别的痕迹。等一小会儿确认端口真的开了，
    # 没开就把日志尾巴带回 reason —— 否则用户拿到一个「已启动」的假报告。
    if wait_seconds > 0:
        import time

        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if port_open(listen_host, listen_port, timeout=0.2):
                return ConsoleStatus(
                    url=url, started=True, already_running=False, pid=proc.pid, log_path=str(log_path)
                )
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        return ConsoleStatus(
            url=url,
            started=False,
            already_running=False,
            pid=proc.pid,
            log_path=str(log_path),
            reason="进程已拉起但端口没开起来: " + _tail(log_path),
        )

    return ConsoleStatus(
        url=url, started=True, already_running=False, pid=proc.pid, log_path=str(log_path)
    )


def describe_existing(host: str, port: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
    """端口上已经有一个 bugfix 服务时返回它的 ``/api/health``，否则 None。

    用来区分两种「端口被占」：是自己的旧实例（直接告诉用户地址就行）还是别的程序
    （要说清楚，否则用户会对着别的服务点半天）。只看 ``/api/health`` 的返回形状，
    不看状态码——非 200 也算「不是我们」。
    """
    import json
    import urllib.error
    import urllib.request

    probe_host = "127.0.0.1" if host in ("", "0.0.0.0", "::", "::0") else host
    url = f"http://{probe_host}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return None
    return payload
