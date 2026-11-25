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
    "save_text_artifact",
    "sha256_file",
]

#: 单条命令输出的保留上限（超出则头部+尾部保留）
MAX_CAPTURE_BYTES = 2 * 1024 * 1024
_HEAD_KEEP = 1_200_000
_TAIL_KEEP = 800_000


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


class ShellRunner:
    """在某个 target 上执行 shell 命令。

    local: 直接用 subprocess（cwd 为 workdir）。
    ssh:   用系统 ssh，命令通过 ``bash -lc`` 包装以加载环境变量。
    """

    def __init__(self, target: TargetDef, default_timeout: int = 1800) -> None:
        self.target = target
        self.default_timeout = default_timeout
        self._ssh_checked = False

    # -------------------------------------------------------------- 构建

    def _wrap(self, command: str, workdir: str | None) -> list[str]:
        """构建完整 argv。用 bash -lc 保证非交互 shell 也有 PATH。"""
        inner = f"set -o pipefail; {command}"
        if self.target.kind == "local":
            return ["bash", "-lc", inner]

        if shutil.which("ssh") is None:
            raise ExecError("找不到系统 ssh 命令，无法连接远程 target")

        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        argv += ["-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]
        if self.target.port and self.target.port != 22:
            argv += ["-p", str(self.target.port)]
        dest = self.target.host or ""
        if self.target.user:
            dest = f"{self.target.user}@{dest}"
        if not dest:
            raise ExecError(f"ssh target {self.target.key!r} 缺少 host")
        argv.append(dest)
        # 远程端同样用 bash -lc，且显式 cd（避免依赖 ~ 展开差异）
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
        effective_cmd = f"cd {shlex.quote(wd)} 2>/dev/null || exit 97; {command}" if wd else command
        argv = self._wrap(effective_cmd, wd)

        full_env = dict(os.environ)
        if env:
            full_env.update({k: str(v) for k, v in env.items()})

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
