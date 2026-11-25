"""能力注册表与实现基类。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.9、§8。

约定：每个能力模块在导入时调用 ``register(SomeCapability())``。
引擎只通过 ``get_capability(name)`` 查找，不认识具体实现。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..contracts import (
    Capability,
    CapabilityContext,
    CapabilityResult,
    EvidenceRef,
    EvidenceType,
)

__all__ = [
    "BaseCapability",
    "RegistryError",
    "get_capability",
    "list_capabilities",
    "register",
]


class RegistryError(Exception):
    """能力查找失败。"""


_REGISTRY: dict[str, Capability] = {}


def register(cap: Capability) -> None:
    if not getattr(cap, "name", None):
        raise RegistryError(f"能力缺少 name 属性: {cap!r}")
    if cap.name in _REGISTRY and type(_REGISTRY[cap.name]) is not type(cap):
        raise RegistryError(
            f"能力 {cap.name!r} 被重复注册为不同类型: "
            f"{type(_REGISTRY[cap.name]).__name__} vs {type(cap).__name__}"
        )
    _REGISTRY[cap.name] = cap


def get_capability(name: str) -> Capability:
    if name not in _REGISTRY:
        raise RegistryError(
            f"未注册的能力 {name!r}。已注册: {sorted(_REGISTRY)}"
        )
    return _REGISTRY[name]


def list_capabilities() -> list[str]:
    return sorted(_REGISTRY)


class BaseCapability:
    """能力实现基类，提供 artifact 落盘与证据构造的样板代码。

    子类必须设置 ``name``，并实现 ``run``。
    """

    name: str = ""
    #: 该能力需要的 target key（None 表示不绑定 target）
    target_key: str | None = None

    # ------------------------------------------------------------ 工具

    def save_text(
        self,
        ctx: CapabilityContext,
        name: str,
        content: str,
        evidence_type: EvidenceType,
        summary: str = "",
        meta: dict[str, Any] | None = None,
    ) -> EvidenceRef:
        """把文本写成 artifact 并返回证据引用。

        注意：这里只写文件 + 返回引用；入库由引擎统一做
        （能力不得直接写数据库，见 contracts.CapabilityContext 约定）。
        为了让引擎能入库，我们在 meta 里带上 rel_path/sha256/bytes。
        """
        rel = f"artifacts/{ctx.run_id}/{ctx.node_run_id}/{_safe(name)}"
        path = ctx.artifact_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.replace("\r\n", "\n").encode("utf-8")
        path.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        return EvidenceRef(
            type=evidence_type,
            artifact_id="",  # 由引擎回填
            summary=summary,
            meta={
                "rel_path": rel,
                "sha256": sha,
                "bytes": len(data),
                "name": _safe(name),
                **(meta or {}),
            },
        )

    def save_bytes(
        self,
        ctx: CapabilityContext,
        name: str,
        data: bytes,
        evidence_type: EvidenceType,
        summary: str = "",
        meta: dict[str, Any] | None = None,
    ) -> EvidenceRef:
        rel = f"artifacts/{ctx.run_id}/{ctx.node_run_id}/{_safe(name)}"
        path = ctx.artifact_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        return EvidenceRef(
            type=evidence_type,
            artifact_id="",
            summary=summary,
            meta={
                "rel_path": rel,
                "sha256": sha,
                "bytes": len(data),
                "name": _safe(name),
                **(meta or {}),
            },
        )

    # ------------------------------------------------------------ 入口

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        raise NotImplementedError


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name) or "artifact"
