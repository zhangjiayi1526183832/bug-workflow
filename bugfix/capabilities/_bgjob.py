"""后台任务的提交与回探：把长命令丢到目标机自己跑，句柄持久化后可跨进程接回。

为什么需要这一层
----------------
``background: true`` 的第一版是进程内 daemon 线程：run 转
``WAITING_FOR_EXTERNAL`` 让出推进租约，编译在子进程里同步跑。这解决了
「一次 MCP 调用等满 2~5 小时」，但没解决「进程一重启就得从头再编一遍」——
线程随进程消失，``recover_interrupted`` 只能把 run 拉回 RUNNING 重跑。

这一层把「跑」交给目标机的 shell（``setsid nohup ... &``），平台只留下一个
**句柄**：日志、退出码、pid 三个文件路径。句柄写进 ``node_run.external_json``，
重启后按句柄回探：任务照旧在跑就继续等，跑完了就收结果。

与 ``deploy`` 刷机后台化同源
---------------------------
``deploy._detach_upgrade`` 已经用同样的形状提交刷机（``setsid nohup bash -c ... </dev/null &``）。
两条硬约束照抄过来：``</dev/null`` 不能省（后台进程继承 ssh 的 stdin 时 sshd
不返回），``setsid`` 让进程脱离会话（ssh 断开不会被 SIGHUP）。区别是这里多写
pid 与退出码文件——刷机是「断开即成功」，编译必须拿到真实 exit code，还得
判断「进程没了但没写退出码」这种不可知情形。
"""

from __future__ import annotations

import shlex
from typing import Any

from ..remotepaths import validate_name

__all__ = [
    "JOB_MARK",
    "job_paths",
    "start_job",
    "probe_job",
    "read_log_tail",
]

#: 提交成功的回显标记。平台据此确认这条命令确实被 shell 接下了。
JOB_MARK = "__bugfix_job_started__"

#: 回探命令的三个回显标记。
_DONE_MARK = "__bugfix_job_done__"
_ALIVE_MARK = "__bugfix_job_alive__"
_GONE_MARK = "__bugfix_job_gone__"


def job_paths(base_dir: str, job_name: str) -> dict[str, str]:
    """返回 ``{"log"/"exit"/"pid"}`` 三个**绝对**路径。"""
    root = base_dir.rstrip("/")
    name = validate_name(job_name)
    return {
        "log": f"{root}/{name}.log",
        "exit": f"{root}/{name}.exit",
        "pid": f"{root}/{name}.pid",
    }


def _script(commands: list[str], *, workdir: str | None, paths: dict[str, str]) -> str:
    """串起多步命令：先落 pid，任一失败立即落退出码并退出，全成功落 0。

    全部用 ``__bugfix_rc`` / ``$$`` 这种双下划线变量名在**独立的 bash -c 进程**
    里求值：外层是 ``bash -lc``，拼串时的 ``$?`` 会被提前展开（WSL 启动器更会
    把任何 ``$NAME`` 吃掉，见 ISSUE-EXEC-WSL-EXITCODE-1）。
    """
    lines = [f"printf '%s\\n' $$ > {shlex.quote(paths['pid'])}"]
    if workdir:
        lines.append(f"cd {shlex.quote(workdir)} 2>/dev/null || exit 97")
    for command in commands:
        lines.append(command)
        lines.append(
            "__bugfix_rc=$?; if [ $__bugfix_rc -ne 0 ]; then "
            f"printf '%s\\n' $__bugfix_rc > {shlex.quote(paths['exit'])}; "
            "exit $__bugfix_rc; fi"
        )
    lines.append(f"printf '%s\\n' 0 > {shlex.quote(paths['exit'])}")
    return "\n".join(lines)


def start_job(
    runner: Any,
    *,
    commands: list[str],
    workdir: str | None,
    base_dir: str,
    job_name: str,
    timeout: int = 120,
) -> tuple[dict[str, Any], str]:
    """提交后台任务，返回 ``(handle, error)``。失败不抛异常。

    ``handle`` 是要落库的东西：三个文件路径 + ``workdir`` / ``commands``，
    重启后回探与收结果都用它。
    """
    paths = job_paths(base_dir, job_name)
    script = _script(commands, workdir=workdir, paths=paths)
    wrapper = (
        f"setsid nohup bash -c {shlex.quote(script)} </dev/null "
        f">{shlex.quote(paths['log'])} 2>&1 & echo {JOB_MARK}"
    )
    try:
        result = runner.run(wrapper, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 执行通道异常同样要变成可读原因
        return {}, f"提交后台编译时执行通道报错：{exc}"
    if not result.ok:
        return {}, f"提交后台编译失败：exit={result.exit_code} {result.tail(500)}"
    if JOB_MARK not in (result.stdout or ""):
        # shell 没回显标记，等于没确认提交成功；宁可报错也不要静默等一个
        # 可能根本没起来的任务。
        return {}, f"后台编译提交后没有回显标记：{(result.stdout or '')[-300:]}"
    return {
        "log_path": paths["log"],
        "exit_path": paths["exit"],
        "pid_path": paths["pid"],
        "workdir": workdir,
        "commands": list(commands),
    }, ""


def probe_job(runner: Any, handle: dict[str, Any], *, timeout: int = 60) -> dict[str, Any]:
    """回探一次，返回 ``{"state": done|running|gone|unknown, "exit_code": int|None}``。

    ``gone`` 与 ``unknown`` 必须分开：进程没了又没有退出码文件，说明它被
    SIGKILL 或设备重启掐了——结果是**不可知**的，不能算成功也不能算普通失败。
    ``unknown`` 表示这次没探到（连不上、命令失败），调用方应当继续等。
    """
    exit_path = str(handle.get("exit_path") or "")
    pid_path = str(handle.get("pid_path") or "")
    if not exit_path or not pid_path:
        return {"state": "unknown"}
    command = (
        f"if [ -f {shlex.quote(exit_path)} ]; then echo {_DONE_MARK}; "
        f"cat {shlex.quote(exit_path)}; "
        f"elif [ -f {shlex.quote(pid_path)} ] && "
        f"kill -0 $(cat {shlex.quote(pid_path)}) 2>/dev/null; then echo {_ALIVE_MARK}; "
        f"else echo {_GONE_MARK}; fi"
    )
    try:
        result = runner.run(command, timeout=timeout)
    except Exception:  # noqa: BLE001 - 连不上就是不知道，不能当成结束
        return {"state": "unknown"}
    if not result.ok:
        return {"state": "unknown"}
    text = result.stdout or ""
    if _DONE_MARK in text:
        for line in text.split(_DONE_MARK, 1)[1].splitlines():
            line = line.strip()
            if line:
                try:
                    return {"state": "done", "exit_code": int(line)}
                except ValueError:
                    return {"state": "unknown"}
        return {"state": "unknown"}
    if _ALIVE_MARK in text:
        return {"state": "running"}
    if _GONE_MARK in text:
        return {"state": "gone"}
    return {"state": "unknown"}


def read_log_tail(runner: Any, log_path: str, *, limit: int = 200_000) -> str:
    """读日志尾部。失败返回空串——收结果不能因为读不到日志就丢掉退出码。"""
    if not log_path:
        return ""
    try:
        result = runner.run(
            f"tail -c {int(limit)} {shlex.quote(log_path)} 2>/dev/null", timeout=120
        )
    except Exception:  # noqa: BLE001
        return ""
    if not result.ok:
        return ""
    return result.stdout or ""
