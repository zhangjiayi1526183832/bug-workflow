"""命令执行基座：local / ssh 两种 target。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.6、§8。

关键决策：
  - 用系统 ``ssh`` 而不是 paramiko。理由：复用 ``~/.ssh/config`` 里的
    Host/User/IdentityFile/ProxyJump，平台**不存任何凭据**（§9 要求）。
  - 命令统一走 ``set -o pipefail`` + 超时，避免半失败被当成功。
  - 所有 stdout/stderr 都落盘成 artifact，超长内容截断但保留头尾。

本模块只负责「把命令跑起来、把输出收集好」，不理解业务语义。
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts import TargetDef

__all__ = [
    "ExecError",
    "ExecResult",
    "ShellRunner",
    "artifact_rel_path",
    "node_timeout_sec",
    "save_text_artifact",
    "sha256_file",
]

#: 单条命令输出的保留上限（超出则头部+尾部保留）
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
_HEAD_KEEP = 1_200_000
_TAIL_KEEP = 800_000

#: 本地执行要用的 shell。见 ISSUE-EXEC-ARGV-1。
#:
#: 为什么不能直接写 ``"bash"``：Windows 的 ``CreateProcess`` 在搜不到绝对路径时
#: 按「app 目录 → 当前目录 → System32 → Windows → PATH」的顺序找可执行文件，
#: 而 ``C:\\Windows\\System32`` 排在 PATH 前面，于是裸 ``"bash"`` 命中的是
#: **WSL 启动器** ``C:\\Windows\\System32\\bash.exe``，不是 PATH 里那个 MSYS bash。
#: 那个启动器会把 argv 里的 ``$NAME`` 按父进程环境**预先展开一遍**再交给 WSL
#: 里的 bash，于是脚本里的 ``$X``、``for i in``、``$?`` 全都失真：变量变成空串、
#: 循环体只跑一次、``set -o pipefail; echo $?`` 直接报语法错。
#:
#: 更糟的是它**不改变退出码**（仍然是 0），所以「命令没跑对」会被当成成功——
#: 这正是平台最不能容忍的失败模式（见 docs/ISSUES.md 的 ISSUE-EXEC-ARGV-1）。
#:
#: 修法是**解析出绝对路径**再启动，绕开 CreateProcess 的搜索顺序。解析不到时
#: 回落到裸名（Linux/macOS 上本来就正常工作，只有 Windows 有这个问题）。
_LOCAL_SHELL: str | None = None


#: 已知的「真 bash」位置，``shutil.which`` 命中启动器时按序回退。
_COMMON_BASH_PATHS = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)


def _is_wsl_launcher(path: str | None) -> bool:
    """``path`` 是不是 WSL 启动器 ``%SystemRoot%\\System32\\bash.exe``。"""
    if not path:
        return False
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    if p.name.lower() != "bash.exe":
        return False
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    try:
        return p.parent == (Path(root) / "System32").resolve()
    except OSError:
        return False


def _resolve_local_shell() -> str:
    """解析本地 shell 的绝对路径；找不到真 bash 就报错，不静默退化。

    ``%SystemRoot%\\System32\\bash.exe`` 是 WSL 启动器：它按父进程环境预展开
    ``$__bugfix_rc``，包装器里的 ``exit $__bugfix_rc`` 变成 ``exit ``，127 被抹成 0
    （ISSUE-EXEC-WSL-EXITCODE-1）。宁可起不来，也不能报「成功了」。

    顺序：``BUGFIX_LOCAL_SHELL`` → ``shutil.which("bash")`` → Git for Windows 常见位置。
    """
    global _LOCAL_SHELL
    if _LOCAL_SHELL is not None:
        return _LOCAL_SHELL

    forced = os.environ.get("BUGFIX_LOCAL_SHELL")
    if forced:
        if _is_wsl_launcher(forced):
            raise ExecError(
                f"BUGFIX_LOCAL_SHELL={forced!r} 指向 WSL 启动器，它会把 "
                "$__bugfix_rc 预展开成空串，退出码 127 静默变 0"
                "（ISSUE-EXEC-WSL-EXITCODE-1）。请改成真 bash，例如 "
                r"C:\Program Files\Git\bin\bash.exe"
            )
        _LOCAL_SHELL = forced
        return _LOCAL_SHELL

    for cand in (shutil.which("bash"), *_COMMON_BASH_PATHS):
        if not cand or _is_wsl_launcher(cand):
            continue
        if Path(cand).is_file():
            _LOCAL_SHELL = cand
            return _LOCAL_SHELL

    raise ExecError(
        "找不到可用的 bash（PATH 上只有 WSL 启动器或什么都没有）。"
        "装 Git for Windows，或用 BUGFIX_LOCAL_SHELL 指向真 bash 的绝对路径。"
        "拒绝回退到裸 'bash'：那会命中 WSL 启动器并把非零退出码抹成 0"
        "（ISSUE-EXEC-WSL-EXITCODE-1）"
    )


#: 子进程不该继承的解释器环境变量：MCP server 跑在 uv 的 3.12 里，继承下去的
#: ``PYTHONHOME`` 会让用户的 3.15 加载 3.12 的 ``Lib/re`` 报 SRE module mismatch
#: （ISSUE-EXEC-PYTHONHOME-1）。``env -u`` 对 WSL 无效，只能从 env 字典里剔。
_ENV_STRIP_EXACT = ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP")
_ENV_STRIP_PREFIXES = ("UV_INTERNAL__",)


def _sanitized_env() -> dict[str, str]:
    """父进程环境的副本，剔除会把子进程解释器带沟里的变量。"""
    env = dict(os.environ)
    for name in _ENV_STRIP_EXACT:
        env.pop(name, None)
    for name in [k for k in env if k.startswith(_ENV_STRIP_PREFIXES)]:
        env.pop(name, None)
    return env


#: askpass 脚本回读密码时用的环境变量名。密码**只存在于子进程环境**里，
#: 不写进脚本文件、不进 argv、不进 ExecResult、不落库。见 ISSUE-EXEC-PASSWORD-1。
_ASKPASS_ENV = "BUGFIX_ASKPASS_SECRET"

#: askpass 脚本内容。Windows 必须给 ``.bat``：``CreateProcessW`` 起不来 ``.sh``
#: （实测 ``ssh_askpass: posix_spawnp: No such file or directory``）。
_ASKPASS_BAT = "@echo off\r\necho %" + _ASKPASS_ENV + "%\r\n"
_ASKPASS_SH = "#!/bin/sh\nprintf '%s\\n' \"$" + _ASKPASS_ENV + "\"\n"

#: 输出边界标记。见 ISSUE-GIT-MOTD-1。
#:
#: ``bash -lc`` 会加载 ``/etc/profile``，而有的机器（本仓实测的编译机）在 profile
#: 里打印 MOTD。MOTD 混进 stdout 之后，任何「取第一行」的解析器都会拿到
#: ``System information as of time: ...`` 而不是命令的答案——``git rev-parse``
#: 就是这样把 MOTD 当成 commit SHA 的。``git diff`` 更糟：补丁正文前面多了
#: 一段 MOTD，落盘的文件已经不能直接 ``git apply``。
#:
#: 修法不是逐个解析器去猜「哪一行才是答案」（猜错就静默取到垃圾），而是在
#: 执行层把命令**夹在两个标记之间**，``run()`` 只保留标记之间的内容。这样
#: 上游看到的 stdout 就是命令自己的 stdout，与登录 shell 打了多少 banner 无关。
#:
#: ``login_shell="none"`` 不适用：那种模式下命令原样交给对端 CLI，没有 shell
#: 可以执行 ``printf``。
_BEGIN_MARK = "@@BUGFIX-OUTPUT-BEGIN@@"
_END_MARK = "@@BUGFIX-OUTPUT-END@@"


def _wrap_with_marks(command: str) -> str:
    """把命令夹在起止标记之间，并原样透传退出码。

    ``command`` 末尾的空白（含换行）必须去掉：包装是
    ``printf ...; {command}; __bugfix_rc=$?; ...``，若命令本身以换行结尾，
    拼出来就是 ``... echo done\n; __bugfix_rc=$?``，``;`` 落在行首是
    **语法错误**（``syntax error near unexpected token ';'``，rc=2）。

    这个坑只在「多行脚本」上出现，而多行脚本恰恰是最常见的形式（能力里用
    三引号拼的 shell 片段天然以换行结尾）。症状是整条命令以 rc=2 失败，
    报错文本只有 bash 那一行，看不出是被包装器改坏的。
    """
    body = command.rstrip()
    return (
        f"printf '%s\\n' {_BEGIN_MARK!r}; "
        f"{body}; "
        "__bugfix_rc=$?; "
        f"printf '%s\\n' {_END_MARK!r}; "
        "exit $__bugfix_rc"
    )


def _strip_marks(text: str) -> str:
    """只保留起止标记之间的内容；没有标记时原样返回。"""
    start = text.find(_BEGIN_MARK)
    if start < 0:
        return text
    body = text[start + len(_BEGIN_MARK) :]
    # 标记后面跟的那个换行是 printf 加的，不属于命令输出
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    end = body.find(_END_MARK)
    if end >= 0:
        # 结束标记前没有 printf 附加的换行（printf 是在标记之后才输出换行），
        # 所以这里**不能**再剥尾换行——那会把命令自己的尾换行吃掉，
        # 让 `echo out` 与 `printf out` 变得无法区分。
        body = body[:end]
    return body


class ExecError(Exception):
    """执行基础设施错误（连不上、命令不存在等）。"""


@dataclass
class ExecResult:
    """命令执行结果。``timed_out`` 与 ``exit_code`` 分开，避免把超时当普通失败。"""

    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    truncated: bool = False
    target_key: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "truncated": self.truncated,
            "target_key": self.target_key,
        }

    def combined(self) -> str:
        out = self.stdout
        if self.stderr:
            out += ("\n" if out and not out.endswith("\n") else "") + self.stderr
        return out

    def tail(self, n: int = 4000) -> str:
        s = self.combined()
        return s if len(s) <= n else "…(省略 " + str(len(s) - n) + " 字符)…\n" + s[-n:]


def _truncate(s: str) -> tuple[str, bool]:
    if len(s) <= MAX_CAPTURE_BYTES:
        return s, False
    return (
        s[:_HEAD_KEEP]
        + f"\n\n…[输出被截断，共 {len(s)} 字符，省略中间部分]…\n\n"
        + s[-_TAIL_KEEP:],
        True,
    )


def node_timeout_sec(params: dict[str, Any], default: int) -> int:
    """取节点级时间预算。

    引擎按 ``node.timeout_sec`` 建 runner（``ShellRunner.default_timeout``），
    能力层若只看自己的 env 常量，workflow 里写的 ``timeout_sec`` 就完全无效
    （ISSUE-BUILD-NODE-BUDGET-1）。显式 ``params.timeout_sec`` 仍由调用方优先处理。
    """
    runner = params.get("__runner__")
    value = getattr(runner, "default_timeout", None)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return default


#: ``TargetDef.extra["login_shell"]`` 的三种取值。见 ISSUE-EXEC-LOGIN-1。
LOGIN_SHELL_LOGIN = "login"
LOGIN_SHELL_PLAIN = "plain"
LOGIN_SHELL_NONE = "none"
LOGIN_SHELLS = (LOGIN_SHELL_LOGIN, LOGIN_SHELL_PLAIN, LOGIN_SHELL_NONE)


class ShellRunner:
    """在某个 target 上执行 shell 命令。

    local: 直接用 subprocess（cwd 为 workdir）。
    ssh:   用系统 ssh，命令的包装方式由 ``extra["login_shell"]`` 决定：

    * ``"login"``（默认）：``bash -lc``，走 ``/etc/profile`` 加载环境变量。
      编译服务器依赖这一行为（交叉编译链 PATH、MOTD）。
    * ``"plain"``：``bash -c``，**不读 profile**。PicOS 交换机的
      ``/etc/profile.d/picos.sh`` 在检测到 ``xorp_defaultcli=true`` 时会直接
      exec ``/pica/bin/pica_sh`` 然后退出，导致后面真正的命令永远不执行、
      而 ssh 仍返回 0（ISSUE-EXEC-LOGIN-1）。这类设备必须走 plain。
    * ``"none"``：原样下发，完全不加 bash 包装。用于登录 shell 本身就是
      ``pica_sh`` 的账号（例如 ``guest``）——那样连 ``bash -c`` 都跑不起来。
      此模式没有 ``set -o pipefail``。

    为什么用开关而不是把默认改成 ``bash -c``：拿一个不确定的构建环境去换
    一个确定的设备故障，代价不对等；而且编译服务器 ``/etc/profile.d/pica8.sh``
    装的也是同款钩子，哪天装了 ``xorp_rtrmgr`` 就会同样中招。
    """

    def __init__(self, target: TargetDef, default_timeout: int = 1800) -> None:
        self.target = target
        self.default_timeout = default_timeout
        self._ssh_checked = False
        extra = getattr(target, "extra", None) or {}
        raw_mode = str(extra.get("login_shell") or LOGIN_SHELL_LOGIN).strip().lower()
        if raw_mode not in LOGIN_SHELLS:
            raise ExecError(
                f"target {target.key!r} 的 extra.login_shell={raw_mode!r} 非法，"
                f"只能是 {' / '.join(LOGIN_SHELLS)}"
            )
        if raw_mode == LOGIN_SHELL_NONE and target.kind == "local":
            raise ExecError(
                f"target {target.key!r} 是 local 类型，login_shell='none' 不可用："
                "本地执行必须经过一个 shell 才能把命令交给进程"
            )
        self.login_shell = raw_mode

        # ---- 密码登录（ISSUE-EXEC-PASSWORD-1）
        # 设计原文（§1.6）要求平台不存凭据、优先复用 ~/.ssh；但实验室里
        # 设备/编译机常常只有密码、且不方便改 authorized_keys。这里提供一条
        # **显式的**密码通道：密码只从 target.extra 读，只写进子进程环境变量，
        # askpass 脚本本身不含明文，ExecResult 里也不出现。
        raw_pw = extra.get("password") or extra.get("ssh_password")
        self.password = str(raw_pw) if raw_pw not in (None, "") else ""
        self._askpass_dir: Path | None = None
        self._askpass_path: Path | None = None
        if self.password and target.kind == "local":
            raise ExecError(
                f"target {target.key!r} 是 local 类型，不需要 extra.password"
            )

    # -------------------------------------------------------- askpass 脚本

    def _ensure_askpass(self) -> Path:
        """准备一个只读密码变量的 askpass 脚本，返回其路径（缓存复用）。

        为什么落临时文件而不是每次新建：``ssh`` 会对同一连接复用 askpass，
        但一条命令一次 run；用固定目录可避免同一个 run 里堆积几十个小文件。
        进程退出时不主动清理（临时目录由系统回收），因为 ``ShellRunner`` 的
        生命周期与 run 一致，提前删会让并发的 ssh 找不到脚本。
        """
        if self._askpass_path is not None:
            return self._askpass_path
        import tempfile

        d = Path(tempfile.mkdtemp(prefix="bugfix-askpass-"))
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        if os.name == "nt":
            p = d / "askpass.bat"
            p.write_bytes(_ASKPASS_BAT.encode("utf-8"))
        else:
            p = d / "askpass.sh"
            p.write_bytes(_ASKPASS_SH.encode("utf-8"))
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
        self._askpass_dir = d
        self._askpass_path = p
        return p

    def _password_env(self) -> dict[str, str]:
        """密码通道要注入子进程的环境变量。没有密码时返回空 dict。"""
        if not self.password:
            return {}
        askpass = self._ensure_askpass()
        return {
            # ssh 只在「没有 tty 且设置了这些变量」时才调用 askpass
            "SSH_ASKPASS": str(askpass),
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": os.environ.get("DISPLAY") or ":0",
            _ASKPASS_ENV: self.password,
        }

    # -------------------------------------------------------------- 构建

    def _wrap(self, command: str, workdir: str | None) -> list[str]:
        """构建完整 argv。包装方式见类 docstring 的三种 ``login_shell``。"""
        inner = f"set -o pipefail; {_wrap_with_marks(command)}"

        if self.target.kind == "local":
            shell = _resolve_local_shell()
            if self.login_shell == LOGIN_SHELL_PLAIN:
                return [shell, "-c", inner]
            return [shell, "-lc", inner]

        if shutil.which("ssh") is None:
            raise ExecError("找不到系统 ssh 命令，无法连接远程 target")

        argv = ["ssh", "-o", "ConnectTimeout=15"]
        # BatchMode=yes 会**禁掉一切交互认证**（包括 askpass），所以只要配了
        # 密码就必须显式关掉它并限定认证方式，否则密码通道根本不生效。
        if self.password:
            argv += [
                "-o", "BatchMode=no",
                "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", "PubkeyAuthentication=no",
                "-o", "NumberOfPasswordPrompts=1",
                # 第一次连未知主机时接受并记住，避免交互式确认卡死
                "-o", "StrictHostKeyChecking=accept-new",
            ]
        else:
            argv += ["-o", "BatchMode=yes"]
        argv += ["-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]
        if self.target.port and self.target.port != 22:
            argv += ["-p", str(self.target.port)]
        dest = self.target.host or ""
        if self.target.user:
            dest = f"{self.target.user}@{dest}"
        if not dest:
            raise ExecError(f"ssh target {self.target.key!r} 缺少 host")
        argv.append(dest)
        # 远程端加显式 bash 包装，避免依赖 ~ 展开差异与默认 shell。
        if self.login_shell == LOGIN_SHELL_PLAIN:
            remote = f"bash -c {shlex.quote(inner)}"
        elif self.login_shell == LOGIN_SHELL_NONE:
            remote = command
        else:
            remote = f"bash -lc {shlex.quote(inner)}"
        argv.append(remote)
        return argv

    # -------------------------------------------------------------- 执行

    def run(
        self,
        command: str,
        *,
        timeout: int | None = None,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
        check_ssh: bool = True,
    ) -> ExecResult:
        """执行命令。不抛业务异常，超时/非零退出都体现在返回值里。"""
        wd = workdir or self.target.workdir
        if wd and self.login_shell != LOGIN_SHELL_NONE:
            effective_cmd = f"cd {shlex.quote(wd)} 2>/dev/null || exit 97; {command}"
        else:
            # login_shell="none" 意味着对端不经过任何 shell，`cd ... || exit 97`
            # 会被对端的自有解析器当成非法输入（PicOS CLI 会报 unknown command）。
            # 此时 workdir 只能由调用方在命令里自己表达。
            effective_cmd = command
        argv = self._wrap(effective_cmd, wd)

        full_env = _sanitized_env()
        if env:
            full_env.update({k: str(v) for k, v in env.items()})
        # 密码只在这里进子进程环境；不进 argv、不进 ExecResult
        full_env.update(self._password_env())

        started = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout or self.default_timeout,
                env=full_env,
                encoding="utf-8",
                errors="replace",
                # Windows 上创建新进程组，便于超时后清理
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt"
                    else 0
                ),
            )
            out, err, code = proc.stdout or "", proc.stderr or "", proc.returncode
        except subprocess.TimeoutExpired as e:
            timed_out = True
            out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = (e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
            err += f"\n[命令超时，超过 {timeout or self.default_timeout}s 被终止]"
            code = 124
        except FileNotFoundError as e:
            raise ExecError(f"无法启动命令: {e}") from e

        duration = int((time.monotonic() - started) * 1000)
        # 剥掉登录 shell 的 banner/MOTD：只保留标记之间的内容（ISSUE-GIT-MOTD-1）
        out = _strip_marks(out)
        out, t1 = _truncate(out)
        err, t2 = _truncate(err)
        return ExecResult(
            command=effective_cmd,
            exit_code=code,
            stdout=out,
            stderr=err,
            duration_ms=duration,
            timed_out=timed_out,
            truncated=t1 or t2,
            target_key=self.target.key,
        )

    def check_connectivity(self, timeout: int = 20) -> ExecResult:
        """探测 target 是否可用。ssh 会真正跑一次 echo。"""
        return self.run("echo __bugfix_ok__", timeout=timeout)

    # -------------------------------------------------------------- 文件传输

    def read_file(self, remote_path: str, timeout: int = 120) -> bytes:
        """读文件内容。通过 base64 保证二进制安全。返回解码后的字节。"""
        cmd = f"base64 -w0 {shlex.quote(remote_path)} 2>/dev/null || base64 {shlex.quote(remote_path)}"
        r = self.run(cmd, timeout=timeout)
        if not r.ok:
            raise ExecError(f"读取远程文件失败 {remote_path}: {r.tail(500)}")
        import base64

        return base64.b64decode("".join(r.stdout.split()))

    def put_file(self, local: Path, remote_path: str, timeout: int = 300) -> None:
        """上传文件。local target 直接复制；ssh 用 base64 流式写入（不依赖 scp）。"""
        if self.target.kind == "local":
            dest = Path(remote_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local, dest)
            return
        import base64

        payload = base64.b64encode(local.read_bytes()).decode("ascii")
        cmd = (
            f"mkdir -p $(dirname {shlex.quote(remote_path)}) && "
            f"printf %s {shlex.quote(payload)} | base64 -d > {shlex.quote(remote_path)}"
        )
        r = self.run(cmd, timeout=timeout)
        if not r.ok:
            raise ExecError(f"上传文件失败 {remote_path}: {r.tail(500)}")

    def get_file(self, remote_path: str, local: Path, timeout: int = 300) -> None:
        data = self.read_file(remote_path, timeout=timeout)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)


# --------------------------------------------------------------------------
# artifact 落盘
# --------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_rel_path(run_id: str, node_run_id: str, name: str) -> str:
    """``artifacts/<run_id>/<node_run_id>/<name>``，见设计文档 §1.7。"""
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)
    return f"artifacts/{run_id}/{node_run_id}/{safe}"


def save_text_artifact(
    artifact_root: Path, run_id: str, node_run_id: str, name: str, content: str
) -> tuple[str, str, int]:
    """写文本 artifact。返回 (rel_path, sha256, bytes)。"""
    rel = artifact_rel_path(run_id, node_run_id, name)
    path = artifact_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    # 统一换行，避免 Windows/Linux 差异导致 sha 不一致
    data = content.replace("\r\n", "\n").encode("utf-8")
    path.write_bytes(data)
    return rel, hashlib.sha256(data).hexdigest(), len(data)
