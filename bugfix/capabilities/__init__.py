"""能力包：导入即注册。

设计依据：Bug_Fix工作流_V1.1_设计补全.md §1.9、§8。

自动发现本包下所有模块并导入，模块内的 ``register(...)`` 调用完成注册。
好处：新增能力只需丢一个文件进来，不用改这个 __init__，
避免并行开发时所有人抢同一个文件。
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from .registry import (  # noqa: F401
    BaseCapability,
    RegistryError,
    get_capability,
    list_capabilities,
    register,
)

__all__ = [
    "BaseCapability",
    "RegistryError",
    "get_capability",
    "list_capabilities",
    "load_all",
    "register",
]

log = logging.getLogger("bugfix.capabilities")

_SKIP = {"registry", "_exec"}


def load_all() -> list[str]:
    """导入本包内所有能力模块，触发注册。返回已注册能力名列表。"""
    for info in pkgutil.iter_modules(__path__):
        if info.name in _SKIP or info.name.startswith("_"):
            continue
        mod = f"{__name__}.{info.name}"
        try:
            importlib.import_module(mod)
        except Exception:  # 单个能力坏掉不影响其它能力
            log.exception("能力模块导入失败: %s", mod)
    return list_capabilities()


load_all()
