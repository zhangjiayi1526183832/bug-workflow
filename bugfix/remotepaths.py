"""远端落盘位置的唯一出处：一律落在登录用户的个人目录，绝不碰 ``/tmp``。

为什么要有这个模块
------------------
平台会在**远端主机**上写两类文件：

1. 设备上抓的 pcap（``net.capture``）；
2. 刷机命令的后台日志（``deploy`` 把 ``upgrade`` 包成 nohup 提交）。

两处早先各自硬编码了 ``/tmp/...``。这在一个共享的实验室服务器上是错的：

* ``/tmp`` 是系统级目录，多个人、多个 run 共用一个名字会互相覆盖；
* ``/tmp`` 常被 tmpfs 或独立分区限制，大 pcap 会占用别人的临时空间；
* 系统清理任务会删 ``/tmp`` 里的东西，证据可能在审查前就消失；
* 出问题时要人去 ``/tmp`` 翻，那是**所有人的**垃圾堆。

所以规则只有一条：**写远端文件就落在 ``$HOME`` 下面**。谁执行就落谁家，
天然按人隔离，也不影响整台服务器。

为什么先「准备目录」再拿绝对路径
--------------------------------
默认目录写成 ``$HOME/bugfix-logs`` 而不是绝对路径，是因为平台不硬编码环境
（TEAM_SPEC 硬性规则 4）：同一能力在编译机上由构建账号执行、在交换机上由
``admin`` 执行，写死绝对路径必然有一边是错的。

但 ``$HOME`` 这种写法有个陷阱：``shlex.quote()`` 会加**单引号**，而单引号
抑制展开——``'$HOME/x'`` 会变成一个名字就叫 ``$HOME`` 的相对目录。读文件
（``ShellRunner.read_file`` 内部用 ``shlex.quote``）、``rm -f``、重定向全都
会踩到它，而故障表现是「文件不存在」而不是「变量没展开」，极难排查。

所以这里一次把两件事都做掉：``prepare()`` 在远端执行
``mkdir -p "$dir" && cd "$dir" && pwd``，**建好目录并回传绝对路径**。之后的
读、删、重定向都用这个绝对路径，与 ``shlex.quote`` 天然兼容，日志与证据里
记下的也是真实路径而不是带变量的写法。
"""

from __future__ import annotations

import re
from typing import Any

from .envfile import env_str

__all__ = [
    "DEFAULT_REMOTE_DIR",
    "REMOTE_DIR_ENV",
    "prepare",
    "quote",
    "remote_dir",
    "remote_file",
    "validate_name",
]

#: 覆盖远端落盘目录的环境变量。
REMOTE_DIR_ENV = "BUGFIX_REMOTE_DIR"

#: 默认值：登录用户家目录下的 ``bugfix-logs``。
#:
#: 用 ``$HOME`` 而不是 ``~``：``~`` 只在**词首且不加引号**时才展开，一旦被
#: 引号包住就变成字面量 ``~``；``$HOME`` 在双引号里照样展开。两者差异很隐蔽，
#: 统一用 ``$HOME``。
DEFAULT_REMOTE_DIR = "$HOME/bugfix-logs"

#: 文件名允许的字符。远端路径要与 shell 打交道，名字里出现空格/引号/分号时
#: 转义规则会依赖上下文，直接拒掉比事后排查便宜。
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def remote_dir() -> str:
    """远端落盘目录的**逻辑**写法（可能含 ``$HOME``）。

    可由 ``BUGFIX_REMOTE_DIR`` 覆盖。写成函数而不是模块级常量：模块级只在
    import 时求值一次，之后 ``load_env_files()`` 再改环境就不生效，测试也没法
    逐例覆盖。
    """
    raw = env_str(REMOTE_DIR_ENV, "").strip()
    if not raw:
        return DEFAULT_REMOTE_DIR
    # 用户写 "~" 或 "~/xxx" 时换成 $HOME：入参习惯难改，但这两种写法被引号
    # 包住就不会展开，直接透传等于造一个名叫 "~" 的目录。
    if raw == "~":
        return "$HOME"
    if raw.startswith("~/"):
        raw = "$HOME/" + raw[2:]
    return raw.rstrip("/") or DEFAULT_REMOTE_DIR


def validate_name(name: str) -> str:
    """校验文件名。不合法直接抛，不做「猜他想要什么」的修正。"""
    if not _NAME_RE.match(name or ""):
        raise ValueError(
            f"远端文件名 {name!r} 只允许字母数字与 . _ -，且不能以符号开头"
        )
    return name


def remote_file(name: str) -> str:
    """拼出一个远端文件的逻辑路径，如 ``$HOME/bugfix-logs/cap.pcap``。

    只在 ``prepare()`` 之前使用；拿到绝对目录后应改用
    ``f"{abs_dir}/{name}"``，不要再用逻辑路径去 ``shlex.quote``。
    """
    return f"{remote_dir().rstrip('/')}/{validate_name(name)}"


def quote(path: str) -> str:
    """把**逻辑**路径包成双引号串，保留 ``$HOME`` 展开。

    刻意不用 ``shlex.quote``：它产出单引号，``$HOME`` 会变成字面量。
    仅用于 ``prepare()`` 内部那条命令。
    """
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def prepare(runner: Any, *, timeout: int = 60) -> tuple[str, str]:
    """在远端建好落盘目录并返回它的**绝对路径**。

    返回 ``(absolute_dir, error)``：成功时 ``error`` 为空串；失败时
    ``absolute_dir`` 为空串、``error`` 是给人看的原因。

    失败**不抛异常**：调用方（``net.capture`` / ``deploy``）要按自己的能力
    语义决定是整体失败还是仅跳过——例如刷机没日志位置就不该继续，而抓包
    本来就可能被跳过。

    命令写成连在一起的一串而不是分两条：``mkdir`` 与 ``pwd`` 必须看同一个
    目录，分两次调用中间可能被别的 run 改掉 cwd 语义。``cd`` 后用 ``pwd``
    而不是 ``echo``，是因为 ``cd`` 只认真实目录、``pwd`` 回的是规范化后的
    绝对路径（``$HOME`` 展开、去掉 ``..``）。
    """
    logical = remote_dir()
    command = f"mkdir -p {quote(logical)} && cd {quote(logical)} && pwd"
    try:
        result = runner.run(command, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 执行通道异常同样要变成可读原因
        return "", f"准备远端目录 {logical} 时执行通道报错：{exc}"
    if not result.ok:
        return "", (
            f"准备远端目录 {logical} 失败：exit={result.exit_code} "
            f"{result.tail(300)}"
        )
    lines = [ln.strip() for ln in (result.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return "", f"准备远端目录 {logical} 失败：命令成功但没有回显路径"
    path = lines[-1]
    if not path.startswith("/"):
        # 不是绝对路径说明 cd 没生效（例如目录被删或权限不足），
        # 后续用它拼出来的路径会落到谁也不知道的地方，宁可直接失败。
        return "", f"准备远端目录 {logical} 失败：回显的路径不是绝对路径：{path!r}"
    return path, ""
