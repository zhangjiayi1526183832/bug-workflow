"""部署能力：``deploy.run``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.10（部署 0 次重试）、§8.3。

为什么部署失败 ``retryable=False``：
  §1.10 的重试矩阵给编译留了重试，但部署是 0 次。原因是风险不对称——
  编译重试最坏是多花几分钟 CPU；部署重试最坏是对一台真机重复刷镜像/重启协议进程，
  可能把设备留在半刷状态。所以失败一律交回人工，由人判断设备当前状态。

为什么部署完必须跑 verify_cmd：
  「scp 成功」只证明文件拷过去了，不证明设备在跑新版本。§8.3 因此要求
  ``verify_cmd`` + 版本比对：只有从设备自己读回来的版本字符串对得上，
  才算部署成功。没有 verify_cmd 的部署不被认为是成功的部署。
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from ._exec import ExecResult, ShellRunner
from .registry import BaseCapability, register

__all__ = ["DeployRunCapability"]

DEFAULT_TIMEOUT_SEC = 1800

#: 支持的部署方式。§8.3 原文：tftp|scp|usb。
#: ``manual`` 来自 schemas/bug_fix_input.json 的 deploy_method 枚举——那种情况下
#: 平台不执行任何命令，只把节点停在「需要人工部署」，并显式报失败（见 run()）。
_METHODS = ("scp", "tftp", "usb", "local", "manual")

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py）。
_EXIT_WORKDIR_MISSING = 97


class _NoTarget(RuntimeError):
    """既没有注入 runner，也没有 target——无法执行外部命令。"""


def _resolve_runner(
    ctx: CapabilityContext, params: dict[str, Any], default_timeout: int
) -> ShellRunner:
    injected = params.get("__runner__")
    if injected is not None:
        return injected  # type: ignore[return-value]
    target = ctx.context.get("target")
    if target is None:
        raise _NoTarget()
    return ShellRunner(target, default_timeout=default_timeout)


def _resolve_timeout(params: dict[str, Any], default: int = DEFAULT_TIMEOUT_SEC) -> int:
    raw = params.get("timeout_sec")
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _first_source(params: dict[str, Any]) -> str | None:
    """从 build 节点的 artifacts 里取要部署的产物路径。

    build 输出的 artifacts 是 ``[{path,size,sha256}, ...]``（见 build.py）。
    这里按出现顺序取第一个真实文件路径；也接受直接把路径字符串传进来。
    """
    for key in ("source", "artifact_path", "image"):
        raw = params.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()

    raw_art = params.get("artifact")
    if raw_art is None:
        raw_art = params.get("artifacts")
    if isinstance(raw_art, str) and raw_art.strip():
        return raw_art.strip()
    if isinstance(raw_art, (list, tuple)):
        for item in raw_art:
            if isinstance(item, dict):
                path = item.get("path")
                if isinstance(path, str) and path.strip():
                    return path.strip()
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _build_command(params: dict[str, Any], method: str, source: str) -> tuple[str | None, str]:
    """按部署方式拼出命令。返回 (command, 说明)。

    命令里的每段都可被 params 覆盖——能力不硬编码环境（TEAM_SPEC §3 规则 4）。
    ``command`` 给了就直接用，完全跳过拼接，给特殊设备留出口。
    """
    explicit = params.get("command")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip(), "使用 params.command（调用方自定义部署命令）"

    dest = str(params.get("dest") or params.get("remote_path") or "").strip()
    host = str(params.get("device_host") or params.get("host") or "").strip()
    user = str(params.get("device_user") or params.get("user") or "").strip()

    if method == "scp":
        if not host:
            return None, "scp 部署需要 params.device_host（或 params.host）"
        if not dest:
            return None, "scp 部署需要 params.dest（设备上的目标路径）"
        target = f"{user}@{host}:{dest}" if user else f"{host}:{dest}"
        opts = "-o BatchMode=yes -o StrictHostKeyChecking=no"
        port = params.get("device_port") or params.get("port")
        if port:
            opts += f" -P {int(port)}"
        return f"scp {opts} {shlex.quote(source)} {shlex.quote(target)}", "scp 拷贝到设备"

    if method == "tftp":
        if not host:
            return None, "tftp 部署需要 params.device_host（TFTP 服务器地址）"
        remote_name = str(params.get("dest") or params.get("remote_path") or "").strip("/")
        url = f"tftp://{host}/{remote_name}" if remote_name else f"tftp://{host}/"
        # curl 的 tftp 上传比手写 tftp 客户端更可控（超时/退出码明确）
        return (
            f"curl -sS --fail --tftp-blksize 512 -T {shlex.quote(source)} {shlex.quote(url)}",
            "tftp 上传到设备",
        )

    if method == "usb":
        if not dest:
            return None, "usb 部署需要 params.dest（U 盘挂载点或目标目录）"
        return f"cp -f {shlex.quote(source)} {shlex.quote(dest)}", "拷贝到 U 盘挂载点"

    if method == "local":
        if not dest:
            return None, "local 部署需要 params.dest（本地目标路径）"
        return f"cp -f {shlex.quote(source)} {shlex.quote(dest)}", "本地拷贝"

    if method == "manual":
        # 手工部署：平台不执行命令。走到这里说明没人给 command，
        # 属于「配置上声明了要人工，但流程却指望能力把事做完」——
        # 明确报错，而不是伪造一次成功。
        return None, (
            "method=manual 表示该设备必须人工刷机；平台不执行部署命令。"
            "请在人工完成部署后，用 params.command + params.verify_cmd 重新驱动本节点，"
            "或直接带 verify_cmd 走校验"
        )

    return None, f"未知部署方式 {method!r}，支持 {', '.join(_METHODS)}"


class DeployRunCapability(BaseCapability):
    """``deploy.run``：把构建产物部署到设备，并用 verify_cmd 回读版本。

    in:
        device        str  设备标识（必填，进报告与证据）
        artifact      list|str  build 输出的产物（取第一个为部署源）
        source        str  直接指定部署源文件路径（覆盖 artifact）
        method        str  scp|tftp|usb|local（默认 scp）
        device_host / device_user / device_port / dest  连接与目标路径
        command       str  完全自定义部署命令（最高优先级）
        verify_cmd    str  部署后回读版本的命令（必填，否则判定为无法确认）
        expect_version str 期望版本子串；给出则必须出现在 verify 输出里
        timeout_sec   int  单步超时（默认 1800）

    out:
        status            "success" | "failed"
        device            str
        deployed_version  str  从 verify_cmd 输出里提取的版本行
        expected_version  str | None
        verify_output     str
        verify_exit_code  int
        log_artifact_id   str
        log_sha256        str
        deploy_command    str
        duration_sec      float
        method            str
    """

    name = "deploy.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        device = str(params.get("device") or "").strip()
        if not device:
            return CapabilityResult.failure(
                "MISSING_DEVICE", "deploy.run 需要 params.device（设备标识）", retryable=False
            )

        method = str(params.get("method") or "scp").strip().lower()
        if method not in _METHODS:
            return CapabilityResult.failure(
                "UNSUPPORTED_METHOD",
                f"不支持的部署方式 {method!r}；支持 {', '.join(_METHODS)}",
                retryable=False,
            )

        source = _first_source(params)
        command, note = _build_command(params, method, source or "")
        if command is None:
            return CapabilityResult.failure(
                "MISSING_DEPLOY_PARAM",
                f"{note}；部署参数必须由节点参数提供，不能在能力里硬编码",
                retryable=False,
                device=device,
                method=method,
            )
        if source is None and "params.command" not in note:
            return CapabilityResult.failure(
                "MISSING_ARTIFACT",
                "deploy.run 没有可部署的产物：请传入 build 节点的 artifacts 或 params.source",
                retryable=False,
                device=device,
            )

        timeout = _resolve_timeout(params)
        workdir = params.get("workdir") or ctx.workdir
        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        logs: list[str] = [f"# deploy.run device={device} method={method}", f"# {note}"]

        # ---- 1) 执行部署
        ctx.log_info(f"[deploy] $ {command}")
        try:
            dep = runner.run(
                command, timeout=timeout, workdir=str(workdir) if workdir else None
            )
        except FileNotFoundError as exc:
            return CapabilityResult.failure(
                "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
            )
        logs.append(f"$ {command}")
        logs.append(dep.combined().strip())
        logs.append(f"[deploy exit {dep.exit_code}]")

        if dep.exit_code == _EXIT_WORKDIR_MISSING:
            return CapabilityResult.failure(
                "WORKDIR_MISSING",
                f"部署工作目录不存在: {workdir}",
                retryable=False,
                device=device,
            )
        if not dep.ok:
            # §1.10：部署 0 次重试，直接交人工。
            log_ev = self._save_log(ctx, logs, device, "failed", dep.exit_code)
            return CapabilityResult.failure(
                "DEPLOY_FAILED",
                f"部署到 {device} 失败（exit={dep.exit_code}）：{dep.tail(3000)}",
                retryable=False,
                exit_code=dep.exit_code,
                status="failed",
                device=device,
                deployed_version="",
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
                duration_sec=round(dep.duration_ms / 1000.0, 3),
            )

        # ---- 2) 部署后回读版本（没有这一步就不算部署成功）
        verify_cmd = params.get("verify_cmd")
        if not (isinstance(verify_cmd, str) and verify_cmd.strip()):
            log_ev = self._save_log(ctx, logs, device, "unverified", 0)
            return CapabilityResult.failure(
                "MISSING_VERIFY_CMD",
                "deploy.run 缺少 params.verify_cmd：不做部署后校验就无法确认设备"
                "真的在跑新版本（设计 §8.3），因此本次部署不能判为成功",
                retryable=False,
                status="unverified",
                device=device,
                deployed_version="",
                verify_output="",
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        ctx.log_info(f"[deploy] $ {verify_cmd}")
        try:
            ver = runner.run(
                str(verify_cmd).strip(),
                timeout=min(timeout, 600),
                workdir=str(workdir) if workdir else None,
            )
        except FileNotFoundError as exc:
            return CapabilityResult.failure(
                "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
            )

        verify_output = ver.combined().strip()
        logs.append(f"$ {verify_cmd}")
        logs.append(verify_output)
        logs.append(f"[verify exit {ver.exit_code}]")

        expect = params.get("expect_version") or params.get("deployed_version")
        expect_s = str(expect).strip() if expect not in (None, "") else None
        deployed_version = self._extract_version(verify_output, expect_s)

        if not ver.ok:
            log_ev = self._save_log(ctx, logs, device, "verify_failed", ver.exit_code)
            return CapabilityResult.failure(
                "DEPLOY_VERIFY_FAILED",
                f"部署后校验命令失败（exit={ver.exit_code}）：{verify_output[-3000:]}",
                retryable=False,
                exit_code=ver.exit_code,
                status="verify_failed",
                device=device,
                deployed_version=deployed_version,
                expected_version=expect_s,
                verify_output=verify_output,
                verify_exit_code=ver.exit_code,
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        if expect_s and expect_s not in verify_output:
            log_ev = self._save_log(ctx, logs, device, "version_mismatch", 0)
            return CapabilityResult.failure(
                "VERSION_MISMATCH",
                f"设备 {device} 回读的版本不含期望值 {expect_s!r}：{verify_output[-2000:]}",
                retryable=False,
                status="version_mismatch",
                device=device,
                deployed_version=deployed_version,
                expected_version=expect_s,
                verify_output=verify_output,
                verify_exit_code=ver.exit_code,
                log_artifact_id=log_ev.meta["rel_path"],
                log_sha256=log_ev.meta["sha256"],
                deploy_command=command,
                method=method,
            )

        log_ev = self._save_log(ctx, logs, device, "success", 0)
        outputs = {
            "status": "success",
            "device": device,
            "deployed_version": deployed_version,
            "expected_version": expect_s,
            "verify_output": verify_output,
            "verify_exit_code": ver.exit_code,
            "log_artifact_id": log_ev.meta["rel_path"],
            "log_sha256": log_ev.meta["sha256"],
            "deploy_command": command,
            "method": method,
            "source": source,
            "duration_sec": round((dep.duration_ms + ver.duration_ms) / 1000.0, 3),
        }
        summary = f"部署到 {device} 成功"
        if deployed_version:
            summary += f"，设备回读版本含 {deployed_version}"
        return CapabilityResult(ok=True, summary=summary, outputs=outputs, evidence=[log_ev])

    # ---------------------------------------------------------------- helpers

    def _save_log(
        self,
        ctx: CapabilityContext,
        lines: list[str],
        device: str,
        status: str,
        exit_code: int | None,
    ):
        text = "\n".join(str(line) for line in lines) + "\n"
        return self.save_text(
            ctx,
            "deploy.log",
            text,
            EvidenceType.LOG,
            summary=f"部署日志（device={device}, status={status}）",
            meta={"device": device, "status": status, "exit_code": exit_code},
        )

    @staticmethod
    def _extract_version(verify_output: str, expect: str | None) -> str:
        """从 verify 输出里提取版本行。

        优先：包含期望版本的那一行（最贴近「部署上去的是哪个版本」）。
        其次：含 version / 版本 / image 关键字的第一行。
        都没有则返回空串——不猜、不编造。
        """
        lines = [ln.strip() for ln in verify_output.splitlines() if ln.strip()]
        if expect:
            for line in lines:
                if expect in line:
                    return line
        lowered = ("version", "版本", "image", "firmware", "build")
        for line in lines:
            if any(k in line.lower() for k in lowered):
                return line
        return ""


register(DeployRunCapability())
