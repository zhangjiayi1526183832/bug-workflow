"""产物能力：``artifact.put`` / ``artifact.get`` / ``artifact.verify``。

设计依据：`Bug_Fix工作流_V1.1_设计补全.md` §8.5；`docs/TEAM_SPEC.md` §3 规则 2。

三条边界（为什么这么设计）：

1. **能力不写数据库。**
   DB 里 artifact 表的行由引擎 `_assign_artifact_ids` 在能力返回后统一插入。
   所以 ``artifact.put`` 只负责「把字节写进 artifact_root」并返回
   ``rel_path``/``sha256``/``bytes``；``artifact_id`` 位置留空，由引擎回填
   （见 engine.py 的 `_assign_artifact_ids`）。这里如果自己 insert 一行，
   就会和引擎的回填逻辑撞车，出现两条记录。

2. **不自己拼 artifact 路径、不自己算 sha256。**
   一律走 ``BaseCapability.save_text`` / ``save_bytes``——路径规则和摘要算法
   只允许有一份实现（registry.py），否则校验时两边对不上。

3. **verify 必须真的重算摘要。**
   "记录里的 sha256 和文件里的 sha256 一致" 是门禁 §9 的基础假设。
   本能力拿记录值（params 或注入的 resolver 给）与**从磁盘重新读出的字节**
   算出的摘要比对；不一致就 failure。绝不回显记录值当结论。
"""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Any

from ..contracts import (
    CapabilityContext,
    CapabilityResult,
    EvidenceType,
)
from .registry import BaseCapability, register

__all__ = [
    "ARTIFACT_RESOLVER_KEY",
    "ArtifactGetCapability",
    "ArtifactPutCapability",
    "ArtifactVerifyCapability",
    "resolve_artifact_record",
]

#: 引擎（或测试）可以往 params 里塞这个 key，值是 ``Callable[[str], dict | None]``，
#: 用来把 artifact_id 解析成 {"rel_path", "sha256", "bytes", "mime"} 记录。
#: 为什么用注入而不是 import store：能力层不持有 DB 连接（规则 2），
#: 这样单测也不需要建库，给个 lambda 就行。
ARTIFACT_RESOLVER_KEY = "__artifact_resolver__"

#: artifact.get 读文件时允许的上限，防止一次把几个 GB 的镜像读进内存。
MAX_GET_BYTES = 32 * 1024 * 1024

_DEFAULT_MIME = "application/octet-stream"


def _safe_rel(rel_path: str) -> str:
    """规范化并校验 rel_path：必须落在 artifact_root 之内。

    引擎在 gates.verify_artifact_integrity 里有同样的防穿越检查；这里再来一次，
    是因为能力可能被别处（MCP 工具）直接调用，不能假设调用方都经过引擎。
    """
    raw = Path(str(rel_path))
    if raw.is_absolute() or ".." in raw.parts:
        raise ValueError(f"非法产物路径: {rel_path!r}")
    return raw.as_posix()


def _sha256_bytes(data: bytes) -> str:
    """重算摘要。这里的哈希是**校验用**，不是「给产物造 id」的替代——
    规则 2 禁止的是手工拼产物路径/写库，不是禁止校验时算哈希。
    """
    return hashlib.sha256(data).hexdigest()


def _guess_mime(name: str) -> str:
    guessed, _ = mimetypes.guess_type(str(name))
    return guessed or _DEFAULT_MIME


def resolve_artifact_record(
    ctx: CapabilityContext, params: dict[str, Any]
) -> tuple[dict[str, Any] | None, str]:
    """把 ``artifact_id`` 解析成产物记录。返回 (record, 错误说明)。

    解析顺序：
      1. params 里直接给了 ``rel_path``（调用方已知路径，最可靠）；
      2. params 里有注入的 resolver（引擎/测试注入）；
      3. ctx.context["artifacts"] 里按 id 查（引擎某天若把记录塞进 context 也能用）。

    都拿不到就返回 (None, 原因)。**不猜路径**——猜出来的摘要校验毫无意义。
    """
    rel = params.get("rel_path")
    if isinstance(rel, str) and rel.strip():
        record: dict[str, Any] = {"rel_path": rel.strip()}
        if params.get("sha256"):
            record["sha256"] = str(params["sha256"])
        if params.get("bytes") is not None:
            record["bytes"] = params["bytes"]
        if params.get("mime"):
            record["mime"] = str(params["mime"])
        return record, ""

    artifact_id = str(params.get("artifact_id") or "").strip()

    resolver = params.get(ARTIFACT_RESOLVER_KEY)
    if callable(resolver) and artifact_id:
        try:
            found = resolver(artifact_id)
        except KeyError:
            found = None
        if isinstance(found, dict) and found.get("rel_path"):
            return dict(found), ""

    table = ctx.context.get("artifacts") if isinstance(ctx.context, dict) else None
    if isinstance(table, dict) and artifact_id in table:
        found = table[artifact_id]
        if isinstance(found, dict) and found.get("rel_path"):
            return dict(found), ""

    if not artifact_id:
        return None, "缺少 artifact_id，也没有直接给出 rel_path"

    return (
        None,
        f"无法解析 artifact_id={artifact_id}：能力层不持有数据库连接（TEAM_SPEC §3 规则 2），"
        f"请同时传入 rel_path，或由调用方注入 {ARTIFACT_RESOLVER_KEY}",
    )


class ArtifactPutCapability(BaseCapability):
    """``artifact.put``：把文本或二进制内容写入产物库。

    in:  {name, content? | path?, evidence_type?, summary?, mime?}
    out: {artifact_id, rel_path, sha256, bytes, name, mime}

    内容来源二选一：
      * ``content``（str）——直接写文本；
      * ``path``（本地文件路径）——读文件字节后写。
    """

    name = "artifact.put"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        name = str(params.get("name") or "").strip()
        if not name:
            return CapabilityResult.failure(
                "MISSING_NAME", "artifact.put 需要 params.name（产物文件名）", retryable=False
            )

        content = params.get("content")
        path_raw = params.get("path")
        evidence_type = self._evidence_type(params.get("evidence_type"))
        summary = str(params.get("summary") or f"产物 {name}")

        if content is not None:
            if not isinstance(content, str):
                # 非字符串内容一律按二进制处理，避免 str(bytes) 把内容写成 "b'...'"
                if isinstance(content, (bytes, bytearray)):
                    ev = self.save_bytes(
                        ctx, name, bytes(content), evidence_type, summary=summary,
                        meta=self._meta(params, name),
                    )
                    return self._ok(ev, name, str(params.get("mime") or _guess_mime(name)))
                content = str(content)
            ev = self.save_text(
                ctx, name, content, evidence_type, summary=summary,
                meta=self._meta(params, name),
            )
            return self._ok(ev, name, str(params.get("mime") or _guess_mime(name)))

        if isinstance(path_raw, str) and path_raw.strip():
            src = Path(path_raw.strip())
            if not src.is_file():
                return CapabilityResult.failure(
                    "SOURCE_NOT_FOUND",
                    f"artifact.put 的源文件不存在: {src}",
                    retryable=False,
                )
            try:
                data = src.read_bytes()
            except OSError as exc:
                return CapabilityResult.failure(
                    "SOURCE_UNREADABLE", f"读取源文件失败: {exc}", retryable=False
                )
            ev = self.save_bytes(
                ctx, name, data, evidence_type, summary=summary,
                meta=self._meta(params, name),
            )
            mime = str(params.get("mime") or _guess_mime(src.name))
            return self._ok(ev, name, mime)

        return CapabilityResult.failure(
            "MISSING_CONTENT",
            "artifact.put 需要 params.content（文本）或 params.path（本地文件）之一",
            retryable=False,
        )

    @staticmethod
    def _meta(params: dict[str, Any], name: str) -> dict[str, Any]:
        meta: dict[str, Any] = {"name": name}
        if params.get("mime"):
            meta["mime"] = str(params["mime"])
        for key in ("run_id", "node_run_id", "kind"):
            if params.get(key):
                meta[key] = params[key]
        return meta

    @staticmethod
    def _evidence_type(raw: Any) -> EvidenceType:
        if raw is None:
            return EvidenceType.LOG
        text = str(raw).strip().lower()
        for member in EvidenceType:
            if member.value == text or member.name.lower() == text:
                return member
        # 认不出来时按 LOG 归档：宁可分类粗糙，也不要因为枚举拼错而丢产物
        return EvidenceType.LOG

    def _ok(self, ev, name: str, mime: str) -> CapabilityResult:
        outputs = {
            # artifact_id 留空由引擎回填（见模块 docstring 第 1 条）
            "artifact_id": "",
            "rel_path": ev.meta["rel_path"],
            "sha256": ev.meta["sha256"],
            "bytes": ev.meta["bytes"],
            "name": ev.meta["name"],
            "mime": mime,
        }
        return CapabilityResult(
            ok=True,
            summary=f"产物 {name} 已写入（{outputs['bytes']} 字节，sha256={outputs['sha256'][:12]}…）",
            outputs=outputs,
            evidence=[ev],
        )


class ArtifactGetCapability(BaseCapability):
    """``artifact.get``：按 id（或 rel_path）取回产物内容。

    in:  {artifact_id, rel_path?, max_bytes?}
    out: {path, rel_path, sha256, bytes, mime, content?}

    为什么同时回 ``content``（文本）和 ``path``：
      小文本调用方通常直接想看内容；二进制（镜像/补丁）只给路径更安全。
      超过 ``max_bytes``（或超过 MAX_GET_BYTES）时只给路径与元数据，并在
      summary 里明说「内容未内联」，避免调用方以为拿到了全部字节。
    """

    name = "artifact.get"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        record, why = resolve_artifact_record(ctx, params)
        if record is None:
            return CapabilityResult.failure("ARTIFACT_UNRESOLVED", why, retryable=False)

        try:
            rel = _safe_rel(record["rel_path"])
        except ValueError as exc:
            return CapabilityResult.failure("ARTIFACT_PATH_INVALID", str(exc), retryable=False)

        full = Path(ctx.artifact_dir) / rel
        if not full.is_file():
            return CapabilityResult.failure(
                "ARTIFACT_MISSING",
                f"产物文件不存在于磁盘: {rel}（artifact_root={ctx.artifact_dir}）",
                retryable=False,
                rel_path=rel,
            )

        try:
            size = full.stat().st_size
        except OSError as exc:
            return CapabilityResult.failure(
                "ARTIFACT_STAT_FAILED", f"读取产物元信息失败: {exc}", retryable=False
            )

        try:
            limit = int(params.get("max_bytes") or MAX_GET_BYTES)
        except (TypeError, ValueError):
            limit = MAX_GET_BYTES

        try:
            data = full.read_bytes()
        except OSError as exc:
            return CapabilityResult.failure(
                "ARTIFACT_UNREADABLE", f"读取产物失败: {exc}", retryable=False
            )

        actual_sha = _sha256_bytes(data)
        mime = str(record.get("mime") or _guess_mime(rel))
        outputs: dict[str, Any] = {
            "path": str(full),
            "rel_path": rel,
            "sha256": actual_sha,
            "recorded_sha256": record.get("sha256") or "",
            "bytes": len(data),
            "mime": mime,
            "inlined": len(data) <= limit,
        }
        if outputs["inlined"]:
            try:
                outputs["content"] = data.decode("utf-8")
                outputs["encoding"] = "utf-8"
            except UnicodeDecodeError:
                # 二进制内容绝不硬 decode：那会把镜像写成一堆 �，掩盖真实字节
                outputs["inlined"] = False
                outputs["encoding"] = None

        summary = f"取回产物 {rel}（{size} 字节）"
        if not outputs["inlined"]:
            summary += "；体积超过内联上限或非文本，仅返回路径与摘要"

        recorded = outputs["recorded_sha256"]
        if recorded and recorded != actual_sha:
            # 取回时就发现摘要不符：这是严重信号（产物被改/被覆盖），
            # 不能悄悄返回内容让调用方以为没问题。
            return CapabilityResult.failure(
                "ARTIFACT_CORRUPTED",
                f"产物 {rel} 摘要与记录不符：记录 {recorded[:12]}… 实际 {actual_sha[:12]}…",
                retryable=False,
                **outputs,
            )

        return CapabilityResult(ok=True, summary=summary, outputs=outputs)


class ArtifactVerifyCapability(BaseCapability):
    """``artifact.verify``：重算 sha256，与记录比对。

    in:  {artifact_id, rel_path?, sha256?}
    out: {ok, actual_sha256, expected_sha256, rel_path, bytes, size_matches}

    判定：
      * 文件不存在 → failure(ARTIFACT_MISSING)
      * 重算摘要 != 记录摘要 → failure(ARTIFACT_CORRUPTED)，ok=False
      * 记录里带了 bytes 且与实际大小不符 → failure(ARTIFACT_SIZE_MISMATCH)
      * 记录里没有 sha256 → failure(ARTIFACT_NO_RECORD)：没记录就无从校验，
        不能因为「文件读得出来」就判 ok（那是把未知当通过）。
    """

    name = "artifact.verify"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        record, why = resolve_artifact_record(ctx, params)
        if record is None:
            return CapabilityResult.failure("ARTIFACT_UNRESOLVED", why, retryable=False)

        try:
            rel = _safe_rel(record["rel_path"])
        except ValueError as exc:
            return CapabilityResult.failure("ARTIFACT_PATH_INVALID", str(exc), retryable=False)

        expected = str(record.get("sha256") or "").strip().lower()
        if not expected:
            return CapabilityResult.failure(
                "ARTIFACT_NO_RECORD",
                f"产物 {rel} 没有记录 sha256，无法校验完整性；"
                f"请传入 params.sha256 或让引擎回填记录",
                retryable=False,
                rel_path=rel,
            )

        full = Path(ctx.artifact_dir) / rel
        if not full.is_file():
            return CapabilityResult.failure(
                "ARTIFACT_MISSING",
                f"产物文件不存在: {rel}（artifact_root={ctx.artifact_dir}）",
                retryable=False,
                rel_path=rel,
                expected_sha256=expected,
            )

        try:
            data = full.read_bytes()
        except OSError as exc:
            return CapabilityResult.failure(
                "ARTIFACT_UNREADABLE", f"读取产物失败: {exc}", retryable=False
            )

        actual = _sha256_bytes(data)
        outputs: dict[str, Any] = {
            "ok": actual == expected,
            "actual_sha256": actual,
            "expected_sha256": expected,
            "rel_path": rel,
            "bytes": len(data),
            "size_matches": True,
        }

        recorded_bytes = record.get("bytes")
        if recorded_bytes is not None:
            try:
                want = int(recorded_bytes)
            except (TypeError, ValueError):
                want = None
            if want is not None and want != len(data):
                outputs["size_matches"] = False
                return CapabilityResult.failure(
                    "ARTIFACT_SIZE_MISMATCH",
                    f"产物 {rel} 大小与记录不符：记录 {want} 字节，实际 {len(data)} 字节",
                    retryable=False,
                    **outputs,
                )

        if actual != expected:
            return CapabilityResult.failure(
                "ARTIFACT_CORRUPTED",
                f"产物 {rel} 摘要不符：记录 {expected[:12]}…，重算 {actual[:12]}…",
                retryable=False,
                **outputs,
            )

        return CapabilityResult(
            ok=True,
            summary=f"产物 {rel} 校验通过（sha256={actual[:12]}…，{len(data)} 字节）",
            outputs=outputs,
        )


register(ArtifactPutCapability())
register(ArtifactGetCapability())
register(ArtifactVerifyCapability())
