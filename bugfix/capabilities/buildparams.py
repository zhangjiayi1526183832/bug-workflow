"""编译参数查询能力：``build.params``。

设计依据：
  - `skills/picos-build-params/SKILL.md:221`「与 bug 修复工作流（bug-workflow）对接」——
    该 skill 明确说「本 skill 的产出就是 `build_input.build_command` 那个字段的值」；
  - `Bug_Fix工作流_V1.1_设计补全.md` §1.7（命令不硬编码）。

为什么要有这个能力：
  `build_command` 是自由字符串，`schemas/bug_fix_input.json` 里没有 enum 约束，
  写错平台名（例如给 S5860 写 s3410）**不会在 create_run 时被挡下**，要等真的
  编译几小时后才炸，或者更糟——编出一个能刷、但跑在错误硬件上的包。
  平台名可查而不可猜，所以把查表这一步做成能力，让工作流能自己问一遍。

为什么不把平台表抄进本仓库：
  那张表来自 `pica8/run.sh` 与 `pica8/build.sh` 的分派逻辑，会随 pica8 版本变。
  抄一份进来就必然漂移，且漂移的方向是「安静地给出旧答案」——正是本能力要防止的事。
  所以这里**调用 skill 里的脚本**，只负责「跑它、解析 JSON、转成节点输出」。

为什么找不到 skill 时返回 ok=False 而不是给个默认值：
  猜一个平台名的代价是编译几小时产出一个不能用的包，或者刷到错误的机器上。
  查询失败就应该停下来让人补，这属于「配置缺失」而不是「运行时抖动」，
  因此 retryable=False（重试也不会让 skill 出现）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from .registry import BaseCapability, register

__all__ = ["BuildParamsCapability"]

#: skill 目录名。技能本身装在用户级目录（``~/.agents/skills``），不在本仓库里。
_SKILL_NAME = "picos-build-params"
_SCRIPT_NAME = "lookup_model.py"

#: 调用查表脚本的超时。它只读内置表，正常几十毫秒；给 60 秒是给慢盘/杀毒留余量。
DEFAULT_TIMEOUT_SEC = 60


def _skill_candidates() -> list[Path]:
    """按优先级列出可能的 skill 目录。

    顺序：显式环境变量 → ``~/.agents/skills`` → ``$DSH_HOME/skills``。
    显式变量放最前，是为了在 skill 装在别处（CI、共享盘）时不用改代码。
    """
    roots: list[Path] = []
    explicit = os.environ.get("BUGFIX_SKILLS_DIR", "").strip()
    if explicit:
        roots.append(Path(explicit))
    home = Path.home()
    roots.append(home / ".agents" / "skills")
    dsh_home = os.environ.get("DSH_HOME", "").strip()
    if dsh_home:
        roots.append(Path(dsh_home) / "skills")
    return [root / _SKILL_NAME for root in roots]


def _find_script() -> tuple[Path | None, list[str]]:
    """找到 ``lookup_model.py``。返回 (路径或 None, 试过的路径列表)。"""
    tried: list[str] = []
    for base in _skill_candidates():
        candidate = base / "scripts" / _SCRIPT_NAME
        tried.append(str(candidate))
        if candidate.is_file():
            return candidate, tried
    return None, tried


def _looks_like_json(text: str) -> bool:
    """文本是不是一个 JSON 对象。

    为什么需要它：`lookup_model.py` 在「型号查不到」时**以退出码 1 结束，但同时
    打出一份完整合法的 JSON**（`{"resolved": false, "reason": ...}`）。只看退出码
    会把「查过了，没这个型号」误判成「脚本坏了」，而这两件事的处置完全相反：
    前者要人去补型号，后者要人去修环境。
    """
    stripped = text.strip()
    if not stripped.startswith("{"):
        return False
    try:
        json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return True


def _pick_python() -> str:
    """挑一个能跑脚本的解释器。

    优先用当前进程的解释器：技能脚本是纯标准库，当前解释器一定能跑，
    且不受目标机上 python3 版本差异影响。
    """
    import sys

    return sys.executable or shutil.which("python3") or "python3"


class BuildParamsCapability(BaseCapability):
    """``build.params``：按型号/平台名查出 ``build_command`` 与派生值。

    in:
        model   str  型号（如 ``S5860-48XMG-U``）
        platform str 平台名（``build.sh`` 的第一个参数，如 ``s5860``）
                     两者给一个即可；**同时给时 platform 优先** —— 平台名是
                     直接对着 build.sh 的那个维度，型号还要再映射一层，
                     用户显式写了平台名就没有理由绕回型号去猜。
        json    bool 是否要求原始 JSON（默认 True）

    out:
        resolved    bool  是否查到
        platform    str   平台名（resolved 为真时）
        build_command      str   ``./build.sh <platform>``，可直接填 build_command
        build_artifact_globs list[str] 产物 glob
        run_sh      dict  run.sh 参数与镜像名
        build_sh    dict  build.sh 派生值（arch/product/cross_compile/...）
        artifact    str  产物相对路径模板
        raw         dict 脚本原始输出（排障用）
        reason      str  查不到时的原因（脚本原文）
        candidates  list 查不到时的候选
        hint        str  查不到时的下一步建议
    """

    name = "build.params"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        # platform 优先：它是直接对着 build.sh 的那个维度，型号还要再映射一层。
        # 两者都给了时，用用户显式写的平台名，不绕回型号去猜。
        token = params.get("platform") or params.get("model")
        token_s = str(token).strip() if token is not None else ""
        if not token_s:
            return CapabilityResult.failure(
                "MISSING_PARAM",
                "build.params 需要 params.platform（平台名）或 params.model（型号）",
                retryable=False,
            )

        script, tried = _find_script()
        if script is None:
            return CapabilityResult.failure(
                "SKILL_NOT_FOUND",
                "找不到 picos-build-params skill 里的 "
                f"{_SCRIPT_NAME}；试过：{', '.join(tried) or '（无候选目录）'}。"
                "平台名可查而不可猜，这里不提供默认值。"
                "安装该 skill 或用 BUGFIX_SKILLS_DIR 指向 skills 根目录。",
                retryable=False,
                tried_paths=tried,
            )

        cmd = [_pick_python(), str(script), token_s, "--json"]
        ctx.log_info(f"[build.params] $ {' '.join(cmd)}")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=DEFAULT_TIMEOUT_SEC,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return CapabilityResult.failure(
                "SKILL_EXEC_FAILED",
                f"执行查表脚本失败：{exc}",
                retryable=False,
                script=str(script),
                command=cmd,
            )

        # Windows 上脚本输出是 GBK 或 UTF-8（看控制台代码页），两种都试。
        out_bytes = proc.stdout or b""
        text = ""
        for encoding in ("utf-8", "gbk", "cp936"):
            try:
                text = out_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = out_bytes.decode("utf-8", errors="replace")

        if proc.returncode != 0 and not _looks_like_json(text):
            return CapabilityResult.failure(
                "SKILL_EXEC_FAILED",
                f"查表脚本退出码 {proc.returncode}：{text[:800] or (proc.stderr or b'').decode('utf-8', 'replace')[:800]}",
                retryable=False,
                script=str(script),
                exit_code=proc.returncode,
            )

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            ref = self.save_text(
                ctx,
                "build_params_raw.txt",
                text[:200_000],
                EvidenceType.LOG,
                name="build.params 原始输出",
            )
            return CapabilityResult.failure(
                "SKILL_OUTPUT_INVALID",
                f"查表脚本输出不是 JSON：{exc}（exit={proc.returncode}）",
                retryable=False,
                script=str(script),
                evidence_refs=[ref],
            )

        resolved = bool(data.get("resolved"))
        if not resolved:
            # 查不到就判失败，不是「跑通但没答案」。
            #
            # 这个节点的目的是产出 build_command。查不到时它一个字段也交不出来，
            # 下游 build 节点只会拿着 None 报一句「缺少 build_command」——那句话
            # 离真正的原因（型号不在表里）隔了整整一个节点，人会去查 build 能力
            # 的代码而不是改输入。停在这里，把候选与建议一并交出，才是诚实映射。
            # retryable=False：再查一百次表里也不会长出这个型号。
            return CapabilityResult.failure(
                "PLATFORM_NOT_FOUND",
                f"{data.get('input', token_s)} 查不到对应的 build.sh 平台名："
                f"{data.get('reason') or '（脚本未给原因）'}",
                retryable=False,
                input=data.get("input", token_s),
                reason=data.get("reason") or "",
                candidates=data.get("candidates") or [],
                hint=data.get("hint") or "",
                script=str(script),
            )

        platform = str(data.get("platform") or "").strip()
        build_command = data.get("build_command") or (
            f"./build.sh {platform}" if platform else ""
        )
        build_globs = ["build/*.bin"]
        outputs: dict[str, Any] = {
            "input": data.get("input", token_s),
            "resolved": True,
            "platform": platform,
            # 这个字段就是 build_command 的取值（skill SKILL.md:221 的约定）
            "build_command": build_command,
            "build_artifact_globs": build_globs,
            "run_sh": data.get("run_sh") or {},
            "build_sh": data.get("build_sh") or {},
            "artifact": data.get("artifact") or "",
            "basis": data.get("basis") or "",
            "raw": data,
            # 供节点 `input_from: build_resolved` 写回 run inputs 用。
            #
            # 只把这两项掏出来，不整份写回：outputs 里还有 raw（整张表）、
            # run_sh/build_sh（派生值），全塞进 bug_input 会让后面每个节点
            # 的 scope 都背着几百行没人读的数据，也让 `{{ inputs }}` 的
            # 快照变得难以核对。
            "build_resolved": {
                "build_command": build_command,
                "build_artifact_globs": build_globs,
            },
        }
        summary = f"{outputs['input']} → 平台 {platform}，编译命令 {build_command}"
        if outputs.get("artifact"):
            summary += f"，产物 {outputs['artifact']}"

        return CapabilityResult(ok=True, summary=summary, outputs=outputs)


register(BuildParamsCapability())
