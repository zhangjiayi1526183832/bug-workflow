"""编译能力：``build.run``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §1.7（命令不硬编码）、§1.10（编译失败可重试）、§8.2。

为什么命令必须来自 params：
  §1.7 明确「同一套工作流要能跑不同仓库」。把 ``make``/``cmake`` 写死在能力里，
  换一个仓库就得改代码。所以这里只负责「执行 + 收集日志 + 收集产物」，
  命令本身由 definitions/bug_fix.yaml 的节点参数（最终来自 bug_input.build_command）提供。

为什么编译失败 retryable=True：
  §1.10 的重试矩阵里编译允许重试——编译失败常常是环境抖动（依赖没拉下来、
  并发构建抢锁），重试有意义。而部署 0 次重试（见 deploy.py），因为重试部署
  等于在设备上重复刷镜像，风险不对称。

为什么不把二进制产物本体搬进 artifact 库：
  产物可能几百 MB，逐个 read_file 传回来既慢又可能撑爆 inline 限制。
  这里只记录「路径 / 大小 / sha256」（sha256 用目标机上的 sha256sum 算，
  不是本进程重算字节），产物仍留在目标机上，日志本体才是要归档的证据。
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

__all__ = ["BuildRunCapability"]

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py）。单独区分，
#: 是为了让「路径配错」和「编译报错」不要混成一个 BUILD_FAILED。
_EXIT_WORKDIR_MISSING = 97

DEFAULT_TIMEOUT_SEC = 3600

# 产物收集脚本的输出行标记。脚本用 printf 在每行前打这个前缀，
# 解析器只认带前缀的行——SSH 走 bash -lc（login shell），远端 /etc/profile
# 会先往 stdout 打登录 banner，里面像 "System load:<TAB>2.29" 这种行自带
# tab，会被按 tab 拆行的解析逻辑误收成 artifact。真机实测（192.0.2.16）
# 一次收集返回 11 条，其中 10 条是 banner 垃圾。见 ISSUE-BUILD-MOTD-1。
_ARTIFACT_MARK = "@@ART@@"


class _NoTarget(RuntimeError):
    """既没有注入 runner，也没有 target——无法执行外部命令。"""


def _resolve_runner(
    ctx: CapabilityContext, params: dict[str, Any], default_timeout: int
) -> ShellRunner:
    """取引擎注入的 runner；拿不到就按 ctx.context['target'] 自建（TEAM_SPEC §2.3）。"""
    injected = params.get("__runner__")
    if injected is not None:
        return injected  # type: ignore[return-value]
    target = ctx.context.get("target")
    if target is None:
        raise _NoTarget()
    return ShellRunner(target, default_timeout=default_timeout)


def _resolve_timeout(params: dict[str, Any], default: int = DEFAULT_TIMEOUT_SEC) -> int:
    """timeout 必须显式给到每条外部命令（TEAM_SPEC §3 规则 6）。

    设计 §8.2 的字段名是 timeout_sec；新数据要整型，这里同时容忍 "1800" 这类字符串
    （YAML 模板插值后可能变成字符串）。
    """
    raw = params.get("timeout_sec")
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _as_command_list(command: Any) -> list[str]:
    """规范化命令输入。

    允许两种形态：字符串（原样交给 shell）与列表（逐条顺序执行）。
    §1.7 只要求「可配置」，没规定形态；列表形态让「先 configure 再 make」这种
    多步构建不必在 YAML 里写成一长串 ``&&``。
    """
    if command is None:
        return []
    if isinstance(command, str):
        text = command.strip()
        return [text] if text else []
    if isinstance(command, (list, tuple)):
        return [str(c).strip() for c in command if str(c).strip()]
    return [str(command).strip()]


def _as_glob_list(raw: Any) -> list[str]:
    """产物 glob 规范化：容忍字符串 / 逗号分隔字符串 / 列表。"""
    if not raw:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(p).strip() for p in raw if str(p).strip()]
    return [str(raw).strip()]


def _summarise_run(results: list[ExecResult]) -> str:
    """把多步执行的尾部日志拼起来，用于失败时给人看。"""
    chunks: list[str] = []
    for r in results:
        chunks.append(f"$ {r.command}")
        tail = r.tail(2000).strip()
        if tail:
            chunks.append(tail)
        chunks.append(f"[exit {r.exit_code}]")
    return "\n".join(chunks)


class BuildRunCapability(BaseCapability):
    """``build.run``：在目标机上执行构建命令，归档日志与产物清单。

    in:
        workdir        str  构建目录（通常来自 nodes.prepare_repo.output.workdir）
        command        str | list[str]  构建命令，必须由上游参数给（§1.7）
        timeout_sec    int  单步超时（默认 3600）
        env            dict 追加环境变量（叠加在目标机环境之上）
        artifact_globs str | list[str] 构建产物 glob，用于产出 artifacts[]
        skip_if_no_op  bool 命令为空时是否直接成功（默认 False，空命令算配置错误）

    out:
        status           "success" | "failed" | "timeout"
        exit_code        int | None
        log_artifact_id  str  日志 artifact 的 rel_path（引擎随后回填 DB id）
        log_sha256       str
        artifacts        list[{path, size, sha256, mtime}]  产物在目标机上的位置
        duration_sec     float
        steps            list[{command, exit_code, timed_out, duration_ms}]
        stdout_tail      str
    """

    name = "build.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        commands = _as_command_list(params.get("command"))
        if not commands:
            if params.get("skip_if_no_op"):
                # 显式允许「这个仓库不需要编译」的场景，但必须由调用方声明，
                # 不能让空命令默默变成成功（那是吞异常，违反 §3 规则 5）。
                return CapabilityResult(
                    ok=True,
                    summary="未提供构建命令（skip_if_no_op=true），跳过编译",
                    outputs={
                        "status": "skipped",
                        "exit_code": None,
                        "log_artifact_id": "",
                        "artifacts": [],
                        "duration_sec": 0.0,
                        "steps": [],
                    },
                )
            return CapabilityResult.failure(
                "MISSING_COMMAND",
                "build.run 缺少 params.command；构建命令必须来自节点参数（设计 §1.7），"
                "不允许在能力内硬编码",
                retryable=False,
            )

        workdir = params.get("workdir") or ctx.workdir
        timeout = _resolve_timeout(params)
        env_raw = params.get("env") or {}
        env: dict[str, str] = {}
        if isinstance(env_raw, dict):
            env = {str(k): str(v) for k, v in env_raw.items() if v is not None}

        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        results: list[ExecResult] = []
        status = "success"
        # 构建的真实退出码。成功时是 0，不能留 None：
        # 门禁的 accept_when 会写 ``nodes.build.output.exit_code == 0``，
        # 若成功回 None 这条条件恒为假，门禁永远过不去。
        # （原实现叫 failed_exit，只在失败分支赋值，成功时输出 None —— 真实缺陷。）
        build_exit: int | None = 0

        for command in commands:
            ctx.log_info(f"[build] $ {command}  (cwd={workdir or '<default>'}, timeout={timeout}s)")
            try:
                r = runner.run(
                    command,
                    timeout=timeout,
                    workdir=str(workdir) if workdir else None,
                    env=env or None,
                )
            except FileNotFoundError as exc:
                # 目标机连 bash 都没有：这是环境问题，重试无意义
                return CapabilityResult.failure(
                    "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
                )
            results.append(r)

            if r.exit_code == _EXIT_WORKDIR_MISSING:
                return CapabilityResult.failure(
                    "WORKDIR_MISSING",
                    f"构建目录不存在: {workdir}；请确认 prepare_repo 节点的 workdir 是否正确",
                    retryable=False,
                    workdir=str(workdir) if workdir else None,
                    steps=[self._step(r) for r in results],
                )
            if r.timed_out:
                status = "timeout"
                build_exit = r.exit_code
                break
            if not r.ok:
                status = "failed"
                build_exit = r.exit_code
                break

        duration_sec = round(sum(r.duration_ms for r in results) / 1000.0, 3)
        log_text = _summarise_run(results) + "\n"

        # 日志无论成败都落盘：失败时的 tail 是唯一的诊断依据（§3 规则 1）。
        log_ev = self.save_text(
            ctx,
            "build.log",
            log_text,
            EvidenceType.LOG,
            summary=f"构建日志（status={status}）",
            meta={"status": status, "exit_code": build_exit},
        )

        artifacts = self._collect_artifacts(
            ctx, runner, workdir, _as_glob_list(params.get("artifact_globs")),
            timeout=min(timeout, 300),
        )

        outputs: dict[str, Any] = {
            "status": status,
            "exit_code": build_exit,
            "log_artifact_id": log_ev.meta["rel_path"],
            "log_sha256": log_ev.meta["sha256"],
            "artifacts": artifacts,
            "artifact_count": len(artifacts),
            "duration_sec": duration_sec,
            "steps": [self._step(r) for r in results],
            "stdout_tail": results[-1].tail(2000) if results else "",
            "workdir": str(workdir) if workdir else None,
            "command": commands,
        }

        if status != "success":
            # §1.10：编译失败可重试（环境抖动居多）。
            code = "BUILD_TIMEOUT" if status == "timeout" else "BUILD_FAILED"
            # 注意：outputs 里已经带 "exit_code"，这里不能再显式传 exit_code=，
            # 否则 failure() 会收到重复关键字参数而抛 TypeError。
            return CapabilityResult.failure(
                code,
                f"构建{'超时' if status == 'timeout' else '失败'}"
                f"（exit={build_exit}）：{results[-1].tail(3000) if results else '<无输出>'}",
                retryable=True,
                **outputs,
            )

        summary = f"构建成功（{len(results)} 步，{duration_sec}s，{len(artifacts)} 个产物）"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[log_ev], exit_code=0
        )

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _step(r: ExecResult) -> dict[str, Any]:
        return {
            "command": r.command,
            "exit_code": r.exit_code,
            "timed_out": r.timed_out,
            "duration_ms": r.duration_ms,
            "truncated": r.truncated,
        }

    def _collect_artifacts(
        self,
        ctx: CapabilityContext,
        runner: ShellRunner,
        workdir: Any,
        globs: list[str],
        *,
        timeout: int,
    ) -> list[dict[str, Any]]:
        """在目标机上展开 glob，返回 {path,size,sha256}。

        为什么用 ``stat`` + ``sha256sum`` 而不是把文件读回来：
        产物可能很大，读回本进程再算哈希既慢又占内存；目标机上算一次即可。
        sha256sum 缺失时降级为 sha256=""，不编造摘要（§3 规则 1）。
        """
        if not globs or not workdir:
            return []

        # 单个 shell 循环完成展开：避免 glob 过大时产生 N 次 SSH 往返。
        #
        # 为什么用 ``compgen -G`` 而不是 ``for f in <pattern>``：
        # pattern 必须过 shlex.quote（用户给的模式里可能带空格或分号，裸拼进
        # 脚本就是命令注入）。但引号一旦进入 ``for f in`` 的列表，就会抑制
        # glob 展开——``for f in '*.bin'`` 只得到字面量 ``*.bin``，
        # ``[ -f "*.bin" ]`` 恒假，脚本静默输出空清单（exit 仍是 0，
        # 失败被当成「没有产物」吞掉）。
        # 因此引号只包住「交给 compgen 的模式参数」，展开交给 compgen；
        # 它每个匹配输出一行，再由 ``while IFS= read -r`` 逐行读，
        # 文件名里的空格因此不会被当成分隔符（不能用 ``for f in $(...)``，
        # 那会按 IFS 拆词）。
        #
        # 一个 pattern 都没命中时 compgen 返回非 0，``|| true`` 兜住它，
        # 避免整个脚本失败——空清单是合法结果，不该记成收集失败。
        #
        # 同一文件被多个 pattern 命中时会重复输出（与旧实现语义一致：
        # 旧代码的 ``[ -f ]`` 也不去重）。保留重复而不加 seen 集合，是因为
        # 去重需要额外的临时文件或关联数组，而 artifacts[] 只用于清单展示
        # 与 deploy 取 path，重复项不产生副作用；为去重扩大改动面不划算。
        pattern_args = " ".join(shlex.quote(g) for g in globs)
        script = (
            f"for pat in {pattern_args}; do\n"
            "  while IFS= read -r f || [ -n \"$f\" ]; do\n"
            "    [ -f \"$f\" ] || continue\n"
            '    sz=$(wc -c <"$f" 2>/dev/null | tr -d " ")\n'
            '    mt=$(date -r "$f" +%s 2>/dev/null || echo "")\n'
            "    if command -v sha256sum >/dev/null 2>&1; then\n"
            '      sh=$(sha256sum "$f" | cut -d" " -f1)\n'
            "    else\n"
            '      sh=""\n'
            "    fi\n"
            '    printf "@@ART@@%s\\t%s\\t%s\\t%s\\n" "$f" "$sz" "$sh" "$mt"\n'
            '  done < <(compgen -G "$pat" || true)\n'
            "done"
        )
        try:
            r = runner.run(script, timeout=timeout, workdir=str(workdir))
        except FileNotFoundError:
            return []
        if not r.ok and r.exit_code != 0:
            # 产物收集失败不推翻构建结论，但要在日志里说明，避免悄悄少报产物。
            ctx.log_warn(
                f"[build] 产物收集失败 exit={r.exit_code}: {r.tail(300)}"
            )
            return []

        found: list[dict[str, Any]] = []
        for line in r.stdout.splitlines():
            # 只认本脚本自己的输出行，见 _ARTIFACT_MARK 的注释。
            if not line.startswith(_ARTIFACT_MARK):
                continue
            line = line[len(_ARTIFACT_MARK):]
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            path = parts[0].strip()
            if not path:
                continue
            size_raw = parts[1].strip()
            entry: dict[str, Any] = {
                # §8.2 的 artifacts 契约是 [{name, artifact_id, sha256}]；
                # 这里额外给 path/size，因为产物留在目标机上，没有 artifact_id
                # （我们不把二进制搬进本机产物库，理由见模块 docstring），
                # 下游 deploy.run 需要 path 才能部署。
                "name": path.rsplit("/", 1)[-1],
                "path": path,
                "artifact_id": "",
                "size": int(size_raw) if size_raw.isdigit() else None,
                "sha256": parts[2].strip() if len(parts) > 2 else "",
            }
            if len(parts) > 3 and parts[3].strip():
                entry["mtime"] = parts[3].strip()
            found.append(entry)
        return found


register(BuildRunCapability())
