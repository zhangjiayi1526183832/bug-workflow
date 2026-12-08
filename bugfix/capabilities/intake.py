"""输入归一化能力：``intake.normalize``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §8 前置说明、V1 §3（平台不接 Bugzilla）、
`schemas/bug_fix_input.json`（Harness 提交的结构）、`examples/bug_input_22012.json`（样例）。

这个能力是整个工作流的**第一道闸门**，它存在的理由：

  V1 §3 把「取 Bugzilla 信息」交给 Harness 的既有 Skill 完成，平台只接收结果。
  也就是说平台拿到的 bug_input 是**外部提交**的，字段可能缺、类型可能错。
  如果等到 `analyze` 节点或 `git.prepare_workspace` 才发现 bug_id 是空的，
  那时已经建了 worktree、烧了 Token，返工代价高。

  所以在入口处一次性校验「缺了它后面一定跑不动」的字段，并补上安全默认值。
  注意：**不补业务语义字段**。component / severity / version 这些缺了，
  报告里就该写「缺失：需补充」，不能编一个 "unknown" 糊过去。
"""

from __future__ import annotations

import json
from typing import Any

from ..contracts import CapabilityResult, CapabilityContext, EvidenceType
from .git import ARCHITECTURES as _ARCHES
from .registry import BaseCapability, register

__all__ = ["IntakeNormalizeCapability"]

#: 必填字段（与 schemas/bug_fix_input.json 的 required 一致）。
_REQUIRED = ("bug_id", "title")

#: 会进报告但要能容忍缺失的字段——列在这里是为了在 normalized 里统一补 None，
#: 让下游模板的 `or '缺失'` 分支能稳定命中（而不是撞上 Undefined）。
_OPTIONAL_STRINGS = (
    "description",
    "product",
    "component",
    "severity",
    "priority",
    "version",
    "status",
    "reporter",
    "assignee",
    "repo",
    # 目标架构：决定去哪个代码目录编（一架构一份代码，见 git.py 的
    # _resolve_repo / docs/V2_ARCH_ISOLATION_PLAN.md §4.1）。
    "arch",
    "base_ref",
    # 同一 bug 反复跑时复用的 worktree 名（如 "21422-v1"）；不传则按 run_id
    # 每次新建一棵树，等于丢掉 pica8 那 7.6G 的 build/ 缓存。
    "workspace_key",
    # 工作区形态（auto/worktree/inplace）。pica8 必须 inplace，见
    # docs/V2_ARCH_ISOLATION_PLAN.md §5.1。
    "workspace_mode",
    "device",
    "build_command",
    "verify_suite",
    "regression_suite",
)

#: 部署方式默认值：schemas/bug_fix_input.json 里 default 就是 tftp。
_DEFAULT_DEPLOY_METHOD = "tftp"


def _flatten_normalized(normalized: dict[str, Any]) -> dict[str, Any]:
    """把 ``normalized`` 摊平成「可以直接当 run inputs 用」的一份。

    ``normalized`` 里放了一个 ``_unrecognized`` 子树装 schema 之外、但调用方
    确实会传的字段（topology / source_url / deploy_dest / device_host …）。
    把整份 ``normalized`` 写回 inputs，``_unrecognized`` 里的东西就掉进了子键，
    ``{{ inputs.topology }}`` 会插值成 None。

    这里保持 ``_unrecognized`` 在 ``normalized`` 里（证据文件与既有消费方都按
    那个形状读），只在写回 inputs 时摊平一份。未识别字段放后面覆盖同名键：
    它们不在 known 集合里，理论上不会重名；真重名时以调用方原值为准更安全。
    """
    extra = normalized.get("_unrecognized") or {}
    flat = {k: v for k, v in normalized.items() if k != "_unrecognized"}
    if isinstance(extra, dict):
        flat.update(extra)
    return flat


def _as_text(value: Any) -> str | None:
    """把标量转成去空白的字符串；空值返回 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, bool):
        # bool 是 int 的子类，但对 ID/版本号来说 True 一定不是想要的
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    return str(value).strip() or None


def _as_comments(value: Any) -> list[str]:
    """评论规范化：容忍单条字符串、列表、以及 {text|body} 形态的 dict。

    Bugzilla 取出来的评论在 Harness 侧可能被整理成任意形态；
    这里只做「尽量不丢内容」，不猜顺序（顺序应由 Harness 保证，见 schema 注释
    "按时间正序"）。
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, dict):
        for key in ("text", "body", "comment", "content"):
            if value.get(key):
                text = str(value[key]).strip()
                return [text] if text else []
        return []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_as_comments(item))
        return out
    text = str(value).strip()
    return [text] if text else []


def _as_str_list(value: Any) -> list[str]:
    """字符串列表规范化（build_artifact_globs / repro_config 等）。"""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                out.append(text)
        return out
    text = str(value).strip()
    return [text] if text else []


class IntakeNormalizeCapability(BaseCapability):
    """``intake.normalize``：校验并规范化 Harness 提交的 bug_input。

    in:
        bug    dict  原始 bug_input（YAML 里传 ``{{ inputs }}``）
              也接受 params.input / params.bug_input / 直接摊平的字段

    out:
        normalized   dict  规范化后的输入（下游可直接用）
        warnings     list[str]  非致命问题（例如 component 缺失）
        missing      list[str]  必填缺失项（此时 ok=False）
        bug_id / title / component / severity / priority / version / device
                     str|None  常用字段的平铺副本（方便节点参数直接引用）
        defaults_applied list[str]  本次补了哪些默认值
    """

    name = "intake.normalize"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        raw = params.get("bug")
        if raw is None:
            raw = params.get("input")
        if raw is None:
            raw = params.get("bug_input")
        if raw is None:
            # 也允许调用方把字段直接摊在 params 上（例如手工重放某节点）
            raw = {
                k: v
                for k, v in params.items()
                if not k.startswith("__") and k not in ("target",)
            }

        if isinstance(raw, str):
            # 有人把 JSON 当字符串传进来：尽力解析，解析不了就明确报错
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                return CapabilityResult.failure(
                    "BAD_INPUT",
                    f"params.bug 是字符串但不是合法 JSON: {exc}",
                    retryable=False,
                )
            raw = parsed

        if not isinstance(raw, dict):
            return CapabilityResult.failure(
                "BAD_INPUT",
                f"params.bug 必须是 dict（bug_input），实际是 {type(raw).__name__}",
                retryable=False,
            )

        normalized: dict[str, Any] = {}
        warnings: list[str] = []
        defaults_applied: list[str] = []

        # ---- 必填
        missing: list[str] = []
        for field in _REQUIRED:
            value = _as_text(raw.get(field))
            if value is None:
                missing.append(field)
            else:
                normalized[field] = value

        # bug_id 额外做「像不像缺陷号」的检查：不是致命错（有些团队用 UUID），
        # 但要在 warnings 里留下痕迹。
        bug_id = normalized.get("bug_id")
        if bug_id and not bug_id.replace("-", "").isalnum():
            warnings.append(f"bug_id={bug_id!r} 含非字母数字字符，请确认是否为缺陷号")

        if missing:
            return CapabilityResult.failure(
                "MISSING_REQUIRED_FIELD",
                f"bug_input 缺少必填字段: {', '.join(missing)}；"
                f"需要补充：由 Harness 侧补齐后再提交（schema: schemas/bug_fix_input.json）",
                retryable=False,
                missing=missing,
                normalized=normalized,
            )

        # ---- 可选字符串（补 None，让模板的 `or '缺失'` 稳定命中）
        for field in _OPTIONAL_STRINGS:
            value = _as_text(raw.get(field))
            normalized[field] = value
            if value is None and field in ("component", "version", "device"):
                warnings.append(
                    f"{field} 缺失；需要补充：由 Harness 从 Bugzilla/实验室清单补上，"
                    f"报告对应位置将标注缺失"
                )

        # ---- 列表字段
        comments = _as_comments(raw.get("comments"))
        normalized["comments"] = comments

        globs = _as_str_list(raw.get("build_artifact_globs"))
        normalized["build_artifact_globs"] = globs

        repro_config = _as_str_list(raw.get("repro_config"))
        normalized["repro_config"] = repro_config

        # ---- 默认值（只补「不补就一定跑不动」的，不补业务语义）
        deploy_method = _as_text(raw.get("deploy_method"))
        if deploy_method is None:
            deploy_method = _DEFAULT_DEPLOY_METHOD
            defaults_applied.append(f"deploy_method={deploy_method}")
        normalized["deploy_method"] = deploy_method

        # 回归套件不设默认值：平台没有「套件名 → 命令」的映射表，凭空填
        # "smoke" 只会让 test.run 把它当命令下发、拿 exit 127 回来，错因
        # 指向「环境里没有 smoke 这个程序」而不是「你没配回归命令」。
        # 缺省时保持 None，由 test.run 报 MISSING_SUITE（见 ISSUE-SUITE-ALIAS-1）。
        regression_suite = _as_text(raw.get("regression_suite"))
        normalized["regression_suite"] = regression_suite

        extra = raw.get("extra")
        normalized["extra"] = dict(extra) if isinstance(extra, dict) else {}

        # ---- 保留所有未识别的字段：Harness 可能加了自定义键，
        #      平台不认识但不该丢（schema 是 additionalProperties: true）。
        known = (
            set(_REQUIRED)
            | set(_OPTIONAL_STRINGS)
            | {
                "comments",
                "build_artifact_globs",
                "repro_config",
                "deploy_method",
                "extra",
                "regression_suite",
            }
        )
        unknown = {k: v for k, v in raw.items() if k not in known}
        if unknown:
            normalized["_unrecognized"] = unknown

        # ---- 关键前置检查：没有 repo 也没有 arch 时 git.prepare_workspace 一定
        #      失败，提前警告比等到 prepare_repo 节点失败更好定位。
        arch = _as_text(normalized.get("arch"))
        if arch is not None:
            arch = arch.strip().lower()
            normalized["arch"] = arch
            if arch not in _ARCHES:
                # 不判失败：target.extra.repo_by_arch 由本地配置决定，平台不知道
                # 那边配了哪些键；但拼错的枚举值一定查不到目录，得先说一声。
                warnings.append(
                    f"arch={arch!r} 不在已知架构 {list(_ARCHES)} 里；"
                    "prepare_repo 会在 repo_by_arch 里查不到而失败"
                )
        if not normalized.get("repo") and not arch:
            warnings.append(
                "repo 与 arch 都缺失；需要补充：prepare_repo 节点会失败，"
                "请在 bug_input 里指定 arch（推荐，平台按架构选目录）或 repo"
            )
        if not normalized.get("build_command"):
            warnings.append(
                "build_command 缺失；需要补充：build 节点会因缺少构建命令而失败（设计 §1.7）"
            )

        outputs = {
            "normalized": normalized,
            # 可直接写回 run inputs 的那一份：normalized 摊平 + 未识别字段回填。
            #
            # 为什么要单独给一份，而不是让引擎把 normalized 整个替换进去：
            # normalized 把 schema 之外但 Harness 会传的字段（topology /
            # source_url / deploy_dest / device_host / upgrade_cmd / expect_version
            # / deploy_verify_cmd）收进了 `_unrecognized` 子树。整份替换会让
            # `inputs.topology` 变成 None，resolve_device 直接跳过、后续部署参数
            # 全空——比"没归一"更糟。摊平后的这份才是 inputs 应有的样子。
            #
            # 反过来也不能"只补缺失键"：类型归一（comments 容忍 str/dict/list、
            # build_artifact_globs 容忍单串）的结果就在 normalized 里，只补缺失
            # 等于让错类型的值继续流到下游。
            "normalized_inputs": _flatten_normalized(normalized),
            "warnings": warnings,
            "missing": [],
            "defaults_applied": defaults_applied,
            # 常用字段平铺一份，方便 YAML 里写 `{{ nodes.intake.output.bug_id }}`
            "bug_id": normalized["bug_id"],
            "title": normalized["title"],
            "component": normalized.get("component"),
            "severity": normalized.get("severity"),
            "priority": normalized.get("priority"),
            "version": normalized.get("version"),
            "device": normalized.get("device"),
            "repo": normalized.get("repo"),
            "arch": normalized.get("arch"),
            "base_ref": normalized.get("base_ref"),
            "deploy_method": normalized["deploy_method"],
        }

        # 归一化结果落盘：报告与人工复核都要能追溯到「平台收到的原始输入」
        ev = self.save_text(
            ctx,
            "bug_input_normalized.json",
            json.dumps(outputs, ensure_ascii=False, indent=2) + "\n",
            EvidenceType.LOG,
            summary=f"归一化 bug_input（#{normalized['bug_id']}）",
            meta={"bug_id": normalized["bug_id"]},
        )
        outputs["input_artifact"] = ev.meta["rel_path"]

        summary = f"已归一化 bug #{normalized['bug_id']}：{normalized['title']}"
        if defaults_applied:
            summary += f"；补齐默认值 {', '.join(defaults_applied)}"
        if warnings:
            summary += f"；{len(warnings)} 项待补充（见 outputs.warnings）"

        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


register(IntakeNormalizeCapability())
