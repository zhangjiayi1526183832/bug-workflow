"""测试执行能力：``test.run``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §8.4（verdict 三值）、§9（门禁）。

本能力存在的全部理由，就是产出那个三值 ``verdict``：

  * ``pass``          —— 有证据证明被测行为正确（退出码 0 **且** 能解析出测试结果）
  * ``fail``          —— 有证据证明某条用例失败（退出码非 0 **且** 能指出失败用例）
  * ``undetermined``  —— 命令跑完了，但我们无法从输出里确立上面两者之一

为什么要单独一个 ``undetermined``：
  门禁（gates.py）只认 ``verdict == "pass"``。如果这里把「超时」「输出看不懂」
  也报成 pass，门禁就会把一次根本没验证过的改动放进待审查状态——这正是
  V1 §9 要防的事故。同理也不能一律报 fail：那会让环境抖动（例如 ssh 掉线）
  看起来像代码有 bug。

  所以本模块的在判定上采取「举证责任在 pass 一侧」：
  默认 undetermined，只有拿到明确证据才升级成 pass / fail。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
    Verdict,
)
from ._exec import ExecResult, ShellRunner, node_timeout_sec
from .registry import BaseCapability, register

__all__ = ["TestRunCapability"]

DEFAULT_TIMEOUT_SEC = 1800

#: ShellRunner 在 workdir 不存在时用 exit 97 表示（见 _exec.py）。
_EXIT_WORKDIR_MISSING = 97

#: 退出码 124 = ShellRunner 的超时约定（见 _exec.py）。
_EXIT_TIMEOUT = 124

# ---- 输出解析：不同测试框架的汇总行格式 --------------------------------

#: pytest: "=== 1 failed, 3 passed, 1 skipped in 0.12s ==="
_RE_PYTEST_SUMMARY = re.compile(
    r"(?:(?P<failed>\d+)\s+failed)?[,\s]*"
    r"(?:(?P<passed>\d+)\s+passed)?[,\s]*"
    r"(?:(?P<skipped>\d+)\s+skipped)?[,\s]*"
    r"(?:(?P<error>\d+)\s+error)?[,\s]*"
    r"(?:(?P<xfailed>\d+)\s+xfailed)?",
)

#: pytest 用例失败行: "FAILED tests/test_x.py::test_y - assert ..."
_RE_PYTEST_FAILED_CASE = re.compile(r"^FAILED\s+(?P<name>\S+)(?:\s+-\s+(?P<reason>.*))?$")

#: pytest 用例通过/跳过行（-v 或 --tb=no 时出现）
_RE_PYTEST_CASE_VERBOSE = re.compile(
    r"^(?P<name>\S+::\S+)\s+(?P<state>PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b"
)

#: TCL / 厂商脚本常见的用例行: "CASE 12: PASS" / "TC_12 ...... FAIL" / "case foo -> pass"
_RE_TCL_CASE = re.compile(
    r"(?P<name>(?:CASE|TC|case|test|TEST)[\w\-.:/ ]*?)\s*(?:\.{2,}|:|=|->)\s*"
    r"(?P<state>PASS|FAIL|SKIP|PASSED|FAILED|SKIPPED|通过|失败)\b",
    re.IGNORECASE,
)

#: 通用汇总: "Total: 10, Passed: 8, Failed: 2, Skipped: 0" 或 "8 passed, 2 failed"
_RE_GENERIC_SUMMARY = re.compile(
    r"(?:total|用例总数)\D{0,4}(?P<total>\d+).{0,40}?"
    r"(?:pass|通过)\D{0,4}(?P<passed>\d+)",
    re.IGNORECASE | re.DOTALL,
)
_RE_GENERIC_FAILED = re.compile(
    r"(?:fail|失败)\D{0,4}(?P<failed>\d+)", re.IGNORECASE
)
_RE_GENERIC_SKIPPED = re.compile(
    r"(?:skip|跳过)\D{0,4}(?P<skipped>\d+)", re.IGNORECASE
)

#: 明确的「什么都没有」信号：命令跑完了，但输出里没有任何判定信息。
_EMPTY_OUTPUT_HINTS = (
    "command not found",
    "no such file or directory",
    "permission denied",
    "connection refused",
    "connection timed out",
    "could not resolve host",
    "502 bad gateway",
)

_OK_STATES = {"PASS", "PASSED", "通过"}
_FAIL_STATES = {"FAIL", "FAILED", "失败"}
_SKIP_STATES = {"SKIP", "SKIPPED"}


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
    default = node_timeout_sec(params, default)
    raw = params.get("timeout_sec")
    if raw in (None, ""):
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _as_command(suite: Any) -> list[str]:
    """suite 可以是字符串或列表；列表表示顺序执行的多个套件。"""
    if suite is None:
        return []
    if isinstance(suite, str):
        text = suite.strip()
        return [text] if text else []
    if isinstance(suite, (list, tuple)):
        return [str(s).strip() for s in suite if str(s).strip()]
    return [str(suite).strip()]


def parse_pytest_summary(text: str) -> dict[str, Any] | None:
    """解析 pytest 末段汇总行。返回 None 表示这不是 pytest 输出。

    只看最后 40 行：汇总永远在末尾，而正文里的 "1 failed" 可能是用例名的一部分。
    """
    tail_lines = text.strip().splitlines()[-40:]
    for line in reversed(tail_lines):
        stripped = line.strip().strip("= ")
        if not stripped:
            continue
        if "passed" not in stripped and "failed" not in stripped and "error" not in stripped:
            continue
        m = _RE_PYTEST_SUMMARY.search(stripped)
        if not m:
            continue
        counts = {
            key: int(m.group(key))
            for key in ("failed", "passed", "skipped", "error", "xfailed")
            if m.group(key)
        }
        if not counts:
            continue
        return {
            "framework": "pytest",
            "passed": counts.get("passed", 0),
            "failed": counts.get("failed", 0) + counts.get("error", 0) + counts.get("xfailed", 0),
            "skipped": counts.get("skipped", 0),
            "total": sum(counts.values()),
        }
    return None


def parse_pytest_cases(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """提取 pytest 的失败/跳过用例明细。"""
    failed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        m = _RE_PYTEST_FAILED_CASE.match(line)
        if m:
            failed.append({"name": m.group("name"), "reason": (m.group("reason") or "").strip()})
            continue
        m = _RE_PYTEST_CASE_VERBOSE.match(line)
        if m:
            state = m.group("state")
            entry = {"name": m.group("name"), "reason": ""}
            if state in ("FAILED", "ERROR", "XPASS"):
                failed.append(entry)
            elif state in ("SKIPPED", "XFAIL"):
                skipped.append(entry)
    return failed, skipped


def parse_case_lines(text: str) -> dict[str, Any] | None:
    """解析 TCL / 通用「用例行」格式。

    line 级扫描而不是整段正则：用例行可能几百条，逐行匹配不会误把
    跨行文本拼成一个荒唐的匹配。
    """
    failed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    passed = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _RE_TCL_CASE.search(line)
        if not m:
            continue
        state = m.group("state").upper()
        name = m.group("name").strip()
        if state in _OK_STATES:
            passed += 1
        elif state in _FAIL_STATES:
            failed.append({"name": name, "reason": line[:300]})
        elif state in _SKIP_STATES:
            skipped.append({"name": name, "reason": line[:300]})
    if passed == 0 and not failed and not skipped:
        return None
    return {
        "framework": "case-lines",
        "passed": passed,
        "failed": len(failed),
        "skipped": len(skipped),
        "total": passed + len(failed) + len(skipped),
        "failed_cases": failed,
        "skipped_cases": skipped,
    }


def parse_generic_counts(text: str) -> dict[str, Any] | None:
    """兜底：从自由文本里抓 Total/Passed/Failed 计数。"""
    m_total = _RE_GENERIC_SUMMARY.search(text)
    m_failed = _RE_GENERIC_FAILED.search(text)
    if not m_total and not m_failed:
        return None
    passed = int(m_total.group("passed")) if m_total else 0
    total = int(m_total.group("total")) if m_total else 0
    failed = int(m_failed.group("failed")) if m_failed else 0
    m_skip = _RE_GENERIC_SKIPPED.search(text)
    skipped = int(m_skip.group("skipped")) if m_skip else 0
    if total == 0:
        total = passed + failed + skipped
    if total == 0 and failed == 0:
        return None
    return {
        "framework": "generic",
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "total": total,
        "failed_cases": [],
        "skipped_cases": [],
    }


#: 用例脚本里用来标记「过程节点」的行格式：``[prepare] ...`` / ``[state] ...``。
#: 与用例名相关的 ``PASS CASE`` / ``FAIL CASE`` 行一起构成自测过程。
_RE_TAGGED_STEP = re.compile(r"^\[(?P<tag>[A-Za-z][\w .-]{0,20})\]\s*(?P<text>.+)$")
_RE_CASE_RESULT = re.compile(r"^(?P<verdict>PASS|FAIL|SKIP)\s+CASE\s+(?P<text>.+)$")

#: 设备会话块的分隔符。用例脚本把真实交换机交互原样夹在中间，
#: 报告里要的是这一段（提示符 + 敲的命令 + 设备回显），不是脚本自己的摘要。
_RE_SESSION_BEGIN = re.compile(r"^=+\s*CLI SESSION\s+(?P<dev>\S+)\s*=+$")
_RE_SESSION_END = re.compile(r"^=+\s*END CLI SESSION\s*=+$")

#: 设备提示符。没有显式会话标记时靠它兜底切块——老脚本（lab.py 的早期版本）
#: 并不打印 ``===== CLI SESSION =====``，但设备回显里本来就带着提示符，
#: 用 ``admin@dut3> show ...`` 这种行当锚点一样能还原出「敲了什么、回了什么」。
#: ISSUE-REPORT-STEPS-2：不能要求每个写脚本的人先学会打标记才看得到自测过程。
#: ``rest`` 是提示符后面的内容（通常是敲的命令），空提示符时为空串。
_RE_DEVICE_PROMPT = re.compile(r"^admin@(?P<dev>[^\s>#]+)\s*[>#](?P<rest>.*)$")

#: 脚本自己打的段落行（``[prepare]`` / ``[PASS] R1a`` 等）。兜底切块时遇到它
#: 说明本段设备交互已经结束，后面的内容归下一条步骤。
_RE_SCRIPT_LINE = re.compile(r"^\[[A-Za-z]")

#: 结果汇总行（``Total: 5, Passed: 5`` / ``VERDICT: PASS``）。同样作为切块终点。
_RE_SUMMARY_LINE = re.compile(r"^(?:Total|VERDICT)\b")

#: 自测过程最多保留多少步。报告只放「重要操作过程」，
#: 全量 test.log 已经作为产物单独留存，这里只取骨架。
_MAX_STEPS = 40
#: 单行最长字符数。show 输出的一整行常有几百字符，截断避免报告被单行撑爆。
_MAX_STEP_CHARS = 240
#: 单个设备会话最多保留多少行。铺配置时一条命令一行，整段照搬会把报告淹掉。
_MAX_SESSION_LINES = 60


def _collapse_blank_lines(lines: list[str]) -> list[str]:
    """收拾设备回显里的空行。

    两个层次：

    1. 连续空行压成一个（真正的分节停顿保留一处）；
    2. **空行占比超过三分之一时全部删掉**。终端回显每行以 ``\\r\\n`` 结尾，按行切开后
       变成「内容 / 空行 / 内容 / 空行」——一个 30 行的 show 撑成 60 行，报告里
       全是空白，读者要滚很久才看到 ``Physical link is Down``。这种整齐相间的
       空行是传输产物，不是设备排版；真正的分段空行不会占到三分之一。
    """
    out: list[str] = []
    for line in lines:
        if not line.strip() and out and not out[-1].strip():
            continue
        out.append(line)
    if out:
        blanks = sum(1 for line in out if not line.strip())
        if blanks * 3 > len(out):
            out = [line for line in out if line.strip()]
    # 去掉段首段尾的空行
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out


def _session_has_output(body: list[str]) -> bool:
    """这段会话里是否已经出现过「设备回显」（提示符之外的非空行）。

    ``admin@dut3# set vlans ...`` 只有命令没有回显；``show ...`` 后面跟着表格
    才算有了结果。用它决定下一条提示符要不要另起一段：配置命令连成一段，
    show 结果各自成段。
    """
    for line in body:
        stripped = line.strip()
        if not stripped:
            continue
        prompt = _RE_DEVICE_PROMPT.match(stripped)
        if prompt:
            continue  # 提示符行（含后面跟的命令）不算回显
        return True
    return False


def _has_session_content(body: list[str]) -> bool:
    """这段会话里除了空提示符，还有没有别的东西。

    设备在命令之间会补打空提示符（``admin@dut4# `` 后跟空行），把它单独渲染成
    一个代码块只有一行提示符，读者得不到任何信息。

    注意「提示符后面跟着命令」算**有内容**：``admin@dut3# set vlans ...`` 这行
    本身就是「敲了什么」的证据，不能因为它以提示符开头就丢掉——铺配置的日志
    里几乎每一行都是这种形态，误判会把整段验证过程清空。
    """
    for line in body:
        stripped = line.strip()
        if not stripped:
            continue
        prompt = _RE_DEVICE_PROMPT.match(stripped)
        if prompt and not prompt.group("rest").strip():
            continue  # 纯提示符，无命令无回显
        return True
    return False


def extract_steps(text: str, *, limit: int = _MAX_STEPS) -> list[dict[str, str]]:
    """从用例脚本输出里抽出「自测过程」步骤序列。

    抽出来的东西按重要性排：

    * **设备会话原文**（kind=``session``，额外带 ``device``）——用户要的就是
      「在交换机上面输入输出的那些」。两种来源，优先用前者：
      1. 脚本显式打的 ``===== CLI SESSION <设备> =====`` / ``===== END CLI SESSION =====``
         分隔符之间的内容；
      2. 没有分隔符时退回**提示符兜底**：以 ``admin@<设备>[>#]`` 为锚点切段。
         用户实际在跑的老脚本（``lab.py`` 早期版本）从不打印分隔符，日志里只有
         提示符——要求每个脚本作者先学会打标记才看得到自测过程，这功能对他们
         等于不存在（ISSUE-REPORT-STEPS-2）。
    * ``[prepare]/[state]/[trigger]`` 这类带方括号标签的脚本说明行；
    * ``PASS CASE`` / ``FAIL CASE`` 判定行。

    为什么在能力层抽而不是让报告去读 test.log：报告能力（report.summary）
    只拿得到节点 outputs，读文件会引入 artifact 路径耦合与脱敏风险；
    而步骤本来就是测试能力的产出语义之一（做了什么 → 看到什么）。

    抽不到任何步骤时返回空列表——**不是错误**：用例脚本可能压根不连设备
    （例如直接跑 pytest），这时报告里那一节会说明缺什么、怎么补，
    不能因此让节点失败或把结论降级。
    """
    steps: list[dict[str, str]] = []
    lines = text.splitlines()
    # 老脚本不打 ``===== CLI SESSION =====``，但设备回显自带提示符。有标记就按标记切，
    # 没标记才退回提示符切——两者同时启用会把手打标记的日志切成双份。
    use_prompt = not any(_RE_SESSION_BEGIN.match(l.strip()) for l in lines)
    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.strip()

        begin = _RE_SESSION_BEGIN.match(line)
        if begin:
            dev = begin.group("dev")
            body: list[str] = []
            i += 1
            while i < len(lines) and not _RE_SESSION_END.match(lines[i].strip()):
                body.append(lines[i].rstrip())
                if len(body) >= _MAX_SESSION_LINES:
                    body.append(f"（会话超过 {_MAX_SESSION_LINES} 行，已截断，完整内容见 test.log）")
                    while i < len(lines) and not _RE_SESSION_END.match(lines[i].strip()):
                        i += 1
                    break
                i += 1
            i += 1  # 跳过 END 行
            steps.append(
                {
                    "kind": "session",
                    "device": dev,
                    "text": "\n".join(_collapse_blank_lines(body)),
                }
            )
        elif use_prompt and _RE_DEVICE_PROMPT.match(raw):
            # 无标记模式：从这条提示符开始收。切段规则——**只有当前段里已经出现过
            # 设备回显**时，下一条提示符才另起一段。连续几条 set 命令（每条只有
            # 命令回显、没有输出）会归在同一段里，否则铺 20 条配置就是 20 个碎块；
            # 而 ``show ...`` 拿到输出后，下一条命令自然另起一段。
            dev = _RE_DEVICE_PROMPT.match(raw).group("dev")
            body = [raw.rstrip()]
            i += 1
            while i < len(lines):
                cur = lines[i]
                cur_stripped = cur.strip()
                if _RE_SCRIPT_LINE.match(cur_stripped) or _RE_SUMMARY_LINE.match(cur_stripped):
                    break
                prompt = _RE_DEVICE_PROMPT.match(cur)
                if prompt:
                    if prompt.group("dev") != dev:
                        break
                    if _session_has_output(body):
                        break
                body.append(cur.rstrip())
                i += 1
                if len(body) >= _MAX_SESSION_LINES:
                    body.append(f"（会话超过 {_MAX_SESSION_LINES} 行，已截断，完整内容见 test.log）")
                    # 跳到本段结束（脚本行 / 汇总行 / 换设备），让下一轮从干净处开始
                    while i < len(lines):
                        nxt = lines[i].strip()
                        if _RE_SCRIPT_LINE.match(nxt) or _RE_SUMMARY_LINE.match(nxt):
                            break
                        nxt_prompt = _RE_DEVICE_PROMPT.match(lines[i])
                        if nxt_prompt and nxt_prompt.group("dev") != dev:
                            break
                        i += 1
                    break
            # 设备在两条命令之间会补打一个空提示符。单独成段的空提示符
            # （既没敲命令也没回显）不记录，否则报告里全是只有一行的代码块。
            if _has_session_content(body):
                steps.append(
                    {
                        "kind": "session",
                        "device": dev,
                        "text": "\n".join(_collapse_blank_lines(body)),
                    }
                )
        else:
            if line:
                m = _RE_TAGGED_STEP.match(line)
                if m:
                    body_text = m.group("text").strip()
                    steps.append(
                        {
                            "kind": m.group("tag").strip().lower(),
                            "text": body_text[:_MAX_STEP_CHARS],
                        }
                    )
                else:
                    m = _RE_CASE_RESULT.match(line)
                    if m:
                        steps.append(
                            {
                                "kind": m.group("verdict").lower(),
                                "text": ("CASE " + m.group("text")).strip()[:_MAX_STEP_CHARS],
                            }
                        )
            i += 1

        if len(steps) >= limit:
            steps.append({"kind": "truncated", "text": f"（过程记录超过 {limit} 步，已截断）"})
            break
    return steps


def analyse_output(text: str) -> dict[str, Any] | None:
    """按「越具体越优先」的顺序尝试各解析器。全部失败返回 None。"""
    if not text.strip():
        return None

    summary = parse_pytest_summary(text)
    if summary:
        failed_cases, skipped_cases = parse_pytest_cases(text)
        # 汇总说 1 failed 但抓不到 FAILED 行时，用占位条目保持计数一致，
        # 同时在 reason 里说清楚「只拿到计数、没拿到用例名」。
        if summary["failed"] and not failed_cases:
            failed_cases = [
                {"name": f"<unknown-{i + 1}>", "reason": "汇总行报告失败，但未捕获用例名"}
                for i in range(summary["failed"])
            ]
        if summary["skipped"] and not skipped_cases:
            skipped_cases = []
        summary["failed_cases"] = failed_cases
        summary["skipped_cases"] = skipped_cases
        return summary

    lines = parse_case_lines(text)
    if lines:
        return lines

    return parse_generic_counts(text)


class TestRunCapability(BaseCapability):
    """``test.run``：执行测试套件，产出三值 verdict 与结构化用例统计。

    in:
        suite          str | list[str]  测试命令（必填）
        device         str  被测设备标识（进报告与证据 meta）
        expect         str  期望行为（来自 analysis.expected_behavior），仅记录
        timeout_sec    int  超时（默认 1800）
        workdir        str  执行目录
        env            dict 追加环境变量
        report_path    str  若测试框架把报告写到文件，这里给路径，读回来一起解析
        min_passed     int  通过判定的最低通过数（默认 1）；防止「0 用例全绿」被当 pass

    out:
        verdict        "pass" | "fail" | "undetermined"
        total/passed/failed/skipped  int
        failed_cases   list[{name, reason}]
        skipped_cases  list[{name, reason}]
        log_artifact_id / report_artifact_id  str
        exit_code      int | None
        reason         str  判定理由（给门禁失败时人看）
        framework      str | None
    """

    name = "test.run"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        commands = _as_command(params.get("suite") or params.get("command"))
        if not commands:
            return CapabilityResult.failure(
                "MISSING_SUITE",
                "test.run 需要 params.suite（测试命令）；命令必须来自节点参数（§1.7）",
                retryable=False,
            )

        device = str(params.get("device") or "").strip()
        expect = str(params.get("expect") or "").strip()
        timeout = _resolve_timeout(params)
        workdir = params.get("workdir") or ctx.workdir
        env_raw = params.get("env") or {}
        env = (
            {str(k): str(v) for k, v in env_raw.items() if v is not None}
            if isinstance(env_raw, dict)
            else {}
        )
        try:
            min_passed = int(params.get("min_passed") or 1)
        except (TypeError, ValueError):
            min_passed = 1

        try:
            runner = _resolve_runner(ctx, params, timeout)
        except _NoTarget:
            return CapabilityResult.failure(
                "NO_TARGET", "没有可用执行目标（既无 __runner__ 也无 target）", retryable=False
            )

        results: list[ExecResult] = []
        for command in commands:
            ctx.log_info(f"[test] $ {command}  (timeout={timeout}s)")
            try:
                r = runner.run(
                    command,
                    timeout=timeout,
                    workdir=str(workdir) if workdir else None,
                    env=env or None,
                )
            except FileNotFoundError as exc:
                return CapabilityResult.failure(
                    "SHELL_UNAVAILABLE", f"目标机无法启动 shell: {exc}", retryable=False
                )
            results.append(r)
            if r.exit_code == _EXIT_WORKDIR_MISSING:
                return CapabilityResult.failure(
                    "WORKDIR_MISSING",
                    f"测试执行目录不存在: {workdir}",
                    retryable=False,
                    device=device,
                )
            if r.timed_out or not r.ok:
                break  # 后面的套件依赖前面成功，继续跑只会放大噪声

        combined = "\n".join(r.combined() for r in results)
        combined = combined + "\n"

        # 有些框架把报告写到文件里，stdout 只有一句「report written to ...」
        extra_text = self._read_report_file(ctx, runner, params, timeout)
        if extra_text:
            combined += "\n" + extra_text

        log_ev = self.save_text(
            ctx,
            "test.log",
            combined,
            EvidenceType.LOG,
            summary=f"测试日志（{len(results)} 条命令）",
            meta={"device": device, "suite": commands},
        )
        evidence = [log_ev]

        # 测试报告单独一份 TEST_REPORT 证据：门禁 required_evidence_types 里有它。
        raw_report = {
            "device": device,
            "suite": commands,
            "expect": expect or None,
            "exit_codes": [r.exit_code for r in results],
            "timed_out": any(r.timed_out for r in results),
            "output_tail": combined[-4000:],
        }
        parsed = analyse_output(combined)
        if parsed:
            raw_report.update(
                {
                    "framework": parsed.get("framework"),
                    "total": parsed.get("total"),
                    "passed": parsed.get("passed"),
                    "failed": parsed.get("failed"),
                    "skipped": parsed.get("skipped"),
                    "failed_cases": parsed.get("failed_cases", []),
                    "skipped_cases": parsed.get("skipped_cases", []),
                }
            )
        report_ev = self.save_text(
            ctx,
            "test_report.json",
            json.dumps(raw_report, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.TEST_REPORT,
            summary="测试结果结构化归档",
            meta={"device": device, "parsed": bool(parsed)},
        )
        evidence.append(report_ev)

        verdict, reason = self._decide(parsed, results, combined, min_passed=min_passed)
        last_exit = results[-1].exit_code if results else None

        outputs: dict[str, Any] = {
            "verdict": verdict.value,
            "reason": reason,
            "device": device,
            "expect": expect or None,
            "suite": commands,
            "total": (parsed or {}).get("total", 0),
            "passed": (parsed or {}).get("passed", 0),
            "failed": (parsed or {}).get("failed", 0),
            "skipped": (parsed or {}).get("skipped", 0),
            "failed_cases": (parsed or {}).get("failed_cases", []),
            "skipped_cases": (parsed or {}).get("skipped_cases", []),
            "framework": (parsed or {}).get("framework"),
            "log_artifact_id": log_ev.meta["rel_path"],
            "report_artifact_id": report_ev.meta["rel_path"],
            "exit_code": last_exit,
            "timed_out": any(r.timed_out for r in results),
            "duration_sec": round(sum(r.duration_ms for r in results) / 1000.0, 3),
            # 自测过程（初始状态 / 下了什么命令 / show 到什么）。报告第五节要它。
            "steps": extract_steps(combined),
        }

        summary = f"verdict={verdict.value}：{reason}"
        if parsed:
            summary += (
                f"（共 {outputs['total']} 例，通过 {outputs['passed']}，"
                f"失败 {outputs['failed']}，跳过 {outputs['skipped']}）"
            )

        # 这里一律返回 ok=True，判定结论只放在 outputs["verdict"] 里。理由有三条：
        #   1) engine.py:441 只在 `result.ok and exit_code in (None, 0)` 时才进
        #      _check_attached_gate()；若 fail/undetermined 返回 failure()，门禁会被
        #      整个跳过——gate.evaluated 不落库、报告 sha256 不复算，verify_fix /
        #      regression 两个门禁形同虚设，这是安全侧绝对不能接受的。
        #   2) failure() 没有 outputs 形参，结论只能塞进 error.details，
        #      下游 {{ nodes.verify_fix.output.verdict }} 和报告模板都取不到。
        #   3) 设计 §9.1 的门禁第一重校验就是读 node_output["verdict"] != "pass"，
        #      说明 verdict 必须从节点输出读 —— 即能力本身要「执行成功」，
        #      由门禁层去判 pass / fail / undetermined（§8.4：undetermined 等同失败）。
        # exit_code 传 None：它表示「本能力自身是否执行成功」，而不是被测命令的退出码；
        # 被测命令的真实退出码完整保存在 outputs["exit_code"] 里，不丢信息。
        return CapabilityResult(
            ok=True,
            summary=summary,
            outputs=outputs,
            evidence=evidence,
            exit_code=None,
        )

    # ---------------------------------------------------------------- helpers

    def _read_report_file(
        self,
        ctx: CapabilityContext,
        runner: ShellRunner,
        params: dict[str, Any],
        timeout: int,
    ) -> str:
        """把 params.report_path 指向的报告读回来（最多 512KB）。

        读不到不算致命：有些框架压根不写文件，这时 stdout 已经够用。
        但要把失败原因记到节点日志里，避免「以为解析了报告，其实没有」。
        """
        path = params.get("report_path")
        if not (isinstance(path, str) and path.strip()):
            return ""
        try:
            data = runner.read_file(path.strip(), timeout=min(timeout, 120))
        except Exception as exc:  # noqa: BLE001 - 具体类型由 _exec 决定，统一降级
            ctx.log_warn(f"[test] 读取报告文件 {path} 失败: {exc}")
            return ""
        text = data.decode("utf-8", errors="replace")
        return text[: 512 * 1024]

    @staticmethod
    def _decide(
        parsed: dict[str, Any] | None,
        results: list[ExecResult],
        combined: str,
        *,
        min_passed: int,
    ) -> tuple[Verdict, str]:
        """举证责任在 pass 一侧的判定函数。

        返回值永远是 (Verdict, reason)，reason 必须说得出「凭什么这么判」——
        门禁失败时人第一眼看的就是这句话（§3 规则 1）。
        """
        if not results:
            return Verdict.UNDETERMINED, "没有执行任何测试命令，无从判定"

        timed_out = next((r for r in results if r.timed_out), None)
        if timed_out is not None:
            # 超时意味着「不知道」而不是「失败」：可能有部分用例已经跑过。
            return (
                Verdict.UNDETERMINED,
                f"测试命令超时（timeout 后被杀，exit={timed_out.exit_code}），"
                f"无法确认被测行为是否正确",
            )

        all_ok = all(r.ok for r in results)
        last = results[-1]

        if parsed is None:
            lowered = combined.lower()
            hint = next((h for h in _EMPTY_OUTPUT_HINTS if h in lowered), None)
            detail = f"输出提示 {hint!r}，" if hint else ""
            return (
                Verdict.UNDETERMINED,
                f"{detail}命令退出码 {last.exit_code}，但输出里解析不出任何测试结果"
                f"（没有汇总行、没有用例行）；不能据此判 pass 或 fail",
            )

        total = int(parsed.get("total") or 0)
        passed = int(parsed.get("passed") or 0)
        failed = int(parsed.get("failed") or 0)
        failed_cases = parsed.get("failed_cases") or []

        if all_ok and failed == 0 and passed >= max(min_passed, 1) and total > 0:
            return (
                Verdict.PASS,
                f"命令退出码 0，解析到 {passed} 条通过用例（共 {total} 例，0 失败）",
            )

        if (not all_ok) and failed > 0:
            names = ", ".join(str(c.get("name", "?")) for c in failed_cases[:5])
            more = "" if len(failed_cases) <= 5 else f" 等 {len(failed_cases)} 条"
            return (
                Verdict.FAIL,
                f"命令退出码 {last.exit_code}，且定位到 {failed} 条失败用例：{names}{more}",
            )

        if all_ok and failed == 0 and total == 0:
            return (
                Verdict.UNDETERMINED,
                "命令退出码 0，但解析结果显示 0 条用例——没有执行任何断言，不能判 pass",
            )

        if all_ok and passed < max(min_passed, 1):
            return (
                Verdict.UNDETERMINED,
                f"命令退出码 0，但通过用例数 {passed} 低于要求的下限 {min_passed}",
            )

        if (not all_ok) and failed == 0:
            # 典型：命令写错/环境缺依赖（exit=2），用例根本没跑起来。
            return (
                Verdict.UNDETERMINED,
                f"命令退出码 {last.exit_code}，但输出里没有失败用例——"
                f"更像是命令或环境问题，无法归因为被测代码缺陷",
            )

        return (
            Verdict.UNDETERMINED,
            f"退出码 {last.exit_code}，通过 {passed}/失败 {failed}/共 {total}，"
            f"证据不足以判定",
        )


register(TestRunCapability())
