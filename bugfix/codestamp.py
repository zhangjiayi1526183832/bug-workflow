"""代码版本戳：让「进程跑的是哪份代码」这件事可查、可核对。

## 为什么需要这个模块

`ISSUE-SERVICE-STALE-CODE-1` 是真实事故：12-03 提交了两版「第五节给出自测过程」，
12-04 凌晨跑的 run 生成的总结里连 `### 自测过程` 标题都没有。查进程启动时间才发现
MCP server 与 Web 控制台都是 12-02 起的，从没重启——Python 只在 import 时读一次
`.py`，之后改磁盘上的文件不会生效，而平台**没有任何提示**。

后果不只是「用旧代码跑了一次」：run 的产物（`test.log`、`test_report.json`）和报告
都是旧进程写的，事后看产物只能确认「当时没输出 steps」，分不清是「代码没这么写」
还是「进程没重启」。那次是靠 `git log` 时间与进程 `StartTime` 交叉比对才定位的。

## 两个时间点，缺一不可

* ``loaded_at``：本模块被 import 的时刻，近似等于进程启动时刻。
* ``code_mtime``：`bugfix/` 下所有 `.py` 的**最大** mtime，即「磁盘上这份代码有多新」。

``code_mtime > loaded_at`` 就意味着磁盘上有比进程更新的代码 —— 进程跑的是旧逻辑。
这个判断不依赖 git（部署目录可能不是 git 仓库），也不需要额外依赖。

## 为什么不自动重载

自动 reload 要处理「正在跑的 run 不能被打断」（引擎同步跑在 Web 控制台进程里），
代价大且容易引入新故障。这里只做**暴露**：启动时打一行日志、`/api/health` 里给
结构化字段、控制台页脚显示。发现不一致由人决定何时重启。
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "code_stamp",
    "format_stamp",
    "stale_reason",
    "PACKAGE_ROOT",
]

#: ``bugfix`` 包的目录（本文件所在目录）。
PACKAGE_ROOT = Path(__file__).resolve().parent

#: 本模块 import 的时刻 —— 之后不再变化，用来和磁盘 mtime 比。
_LOADED_AT = time.time()

#: 缓存。**必须带 TTL**：控制台每 5 秒轮询一次 `/api/health`，缓存一旦永久驻留，
#: 页面上「代码已更新未重启」就永远不会亮 —— 而人要看的恰恰是「改完代码之后」。
#: 实测踩过：把 `code_stamp()` 缓存成无 TTL，改完 .py 再查仍是 stale=False。
_CACHE: dict[str, Any] | None = None
_CACHE_AT = 0.0
_CACHE_TTL = 5.0

#: git head 单独用更长的 TTL：它要起子进程，5 秒一次对每 5 秒轮询的页面太贵。
_HEAD: str | None = None
_HEAD_AT = 0.0
_HEAD_TTL = 60.0


def _iter_py(root: Path):
    """遍历包内 ``.py``，跳过 ``__pycache__``。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if name.endswith(".py"):
                yield Path(dirpath) / name


def _code_mtime(root: Path) -> float:
    newest = 0.0
    for path in _iter_py(root):
        try:
            mtime = path.stat().st_mtime
        except OSError:  # 文件在遍历途中被删/无权限：跳过，不让它把版本戳搞崩
            continue
        newest = max(newest, mtime)
    return newest


def _git_head() -> str:
    """仓库 HEAD 短 sha；不是 git 仓库或没有 git 时返回空串（不编造）。

    带 60s 缓存：控制台每 5 秒轮询，每轮都 fork 一个 ``git`` 太浪费；
    HEAD 变化本来也不需要秒级可见（真正要秒级的是 mtime 那个比对）。
    """
    global _HEAD, _HEAD_AT
    now = time.time()
    if _HEAD is not None and now - _HEAD_AT < _HEAD_TTL:
        return _HEAD
    head = ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(PACKAGE_ROOT.parent), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0:
            head = (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        head = ""
    _HEAD, _HEAD_AT = head, now
    return head


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


def code_stamp(*, recompute: bool = False) -> dict[str, Any]:
    """进程启动时刻的代码 vs 磁盘上的代码。

    ``recompute=True`` 时绕过 TTL 重新扫一遍磁盘 mtime（进程运行中被改文件时用得上），
    但 ``loaded_at`` 永远是本模块 import 的时刻，不随之变化。

    默认路径也**只缓存 5 秒**：控制台的版本戳必须能在「刚改完代码」时立刻变红，
    否则这个功能就只是在复述启动那一刻，等于没做。
    """
    global _CACHE, _CACHE_AT
    now = time.time()
    if _CACHE is not None and not recompute and now - _CACHE_AT < _CACHE_TTL:
        return dict(_CACHE)

    mtime = _code_mtime(PACKAGE_ROOT)
    stamp: dict[str, Any] = {
        "loaded_at": _iso(_LOADED_AT),
        "loaded_at_ts": round(_LOADED_AT, 3),
        "code_mtime": _iso(mtime) if mtime else "",
        "code_mtime_ts": round(mtime, 3),
        "git_head": _git_head(),
        "package_root": str(PACKAGE_ROOT),
        "stale": mtime > _LOADED_AT,
    }
    _CACHE, _CACHE_AT = stamp, now
    return dict(stamp)


def stale_reason(stamp: dict[str, Any] | None = None) -> str:
    """进程跑的是旧代码时，给一句能直接贴进报告的说明；否则返回空串。"""
    st = stamp or code_stamp()
    if not st.get("stale"):
        return ""
    return (
        f"进程加载的代码早于磁盘上的代码（进程 {st['loaded_at']}，"
        f"磁盘最新 {st['code_mtime']}）——本次运行的产物由旧代码产生，"
        "重启服务后重跑才能拿到新逻辑的结果"
    )


def format_stamp(stamp: dict[str, Any] | None = None) -> str:
    """一行日志用的摘要。"""
    st = stamp or code_stamp()
    head = st.get("git_head") or "<non-git>"
    tail = ""
    if st.get("stale"):
        tail = f"  ⚠ 磁盘代码更新（{st['code_mtime']}），当前进程仍在跑旧逻辑"
    return (
        f"代码版本：HEAD={head} 进程启动={st['loaded_at']} "
        f"代码mtime={st['code_mtime']}{tail}"
    )
