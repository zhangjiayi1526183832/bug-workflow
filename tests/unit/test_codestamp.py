"""代码版本戳：让「进程跑的是哪份代码」可查。

对应 `ISSUE-SERVICE-STALE-CODE-1`：12-04 凌晨那轮 run 的总结里连 `### 自测过程`
都没有，因为 MCP server 与 Web 控制台还是 12-02 起的进程；平台当时没有任何提示。

这里守三件事：
  1. `code_mtime > loaded_at` 判成 stale —— 反过来不能误报；
  2. 缺 git 时退化成空串，不编造 sha；
  3. `/api/health` 真的把结构化字段吐出来（前端靠它渲染标红）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bugfix import codestamp


@pytest.fixture()
def pkg(tmp_path: Path, monkeypatch):
    """把包根换成一个临时目录，避免扫真实包的 40+ 个文件。"""
    root = tmp_path / "fakepkg"
    (root / "sub").mkdir(parents=True)
    (root / "__pycache__").mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "sub" / "b.py").write_text("y = 2\n", encoding="utf-8")
    # __pycache__ 里的 .pyc 不该参与 mtime 计算
    (root / "__pycache__" / "a.cpython-311.pyc").write_bytes(b"\x00")
    monkeypatch.setattr(codestamp, "PACKAGE_ROOT", root)
    monkeypatch.setattr(codestamp, "_git_head", lambda: "abc1234")
    _reset_cache()
    yield root
    _reset_cache()


def _reset_cache() -> None:
    """清掉模块级缓存（TTL 缓存 + git head 缓存）。"""
    codestamp._CACHE = None
    codestamp._CACHE_AT = 0.0
    codestamp._HEAD = None
    codestamp._HEAD_AT = 0.0


def _age(path: Path, seconds: float) -> None:
    """把文件 mtime 挪到 `seconds` 秒前。"""
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


def test_fresh_code_is_not_stale(pkg: Path):
    _age(pkg / "a.py", 3600)
    _age(pkg / "sub" / "b.py", 3500)
    stamp = codestamp.code_stamp(recompute=True)
    assert stamp["stale"] is False
    assert stamp["git_head"] == "abc1234"
    assert codestamp.stale_reason(stamp) == ""


def test_newer_code_on_disk_is_stale(pkg: Path, monkeypatch):
    # 进程「启动」在很久以前，磁盘上有更新的 .py —— 正是事故现场
    monkeypatch.setattr(codestamp, "_LOADED_AT", time.time() - 7200)
    _age(pkg / "a.py", 3600)
    (pkg / "sub" / "b.py").write_text("y = 3\n", encoding="utf-8")  # 刚刚改过
    _reset_cache()

    stamp = codestamp.code_stamp(recompute=True)
    assert stamp["stale"] is True
    reason = codestamp.stale_reason(stamp)
    assert "旧代码" in reason
    assert "重启服务" in reason


def test_pycache_does_not_count(pkg: Path, monkeypatch):
    """只改 .pyc 不算代码更新 —— 否则编译一次就永久标红。"""
    monkeypatch.setattr(codestamp, "_LOADED_AT", time.time() - 7200)
    # .py 必须比进程「启动」更早，否则本身就该判 stale
    _age(pkg / "a.py", 10000)
    _age(pkg / "sub" / "b.py", 10000)
    (pkg / "__pycache__" / "a.cpython-311.pyc").write_bytes(b"\x01")  # 刚刚写过
    _reset_cache()

    assert codestamp.code_stamp(recompute=True)["stale"] is False


def test_git_head_absent_returns_empty(pkg: Path, monkeypatch):
    """不是 git 仓库时给空串，前端退化成 <non-git>，不能编一串 sha。"""
    monkeypatch.setattr(codestamp, "_git_head", lambda: "")
    _reset_cache()
    stamp = codestamp.code_stamp(recompute=True)
    assert stamp["git_head"] == ""
    assert "<non-git>" in codestamp.format_stamp(stamp)


def test_health_exposes_code_stamp(tmp_path: Path):
    """控制台读 /api/health 的 `code` 字段渲染版本戳。"""
    from bugfix.api.app import create_app
    from bugfix.runtime import Runtime

    defs = tmp_path / "definitions"
    defs.mkdir()
    (defs / "test_flow.yaml").write_text(
        "id: test_flow\nversion: 1\nnodes:\n  prepare:\n    type: noop\n"
        "order: [prepare]\n",
        encoding="utf-8",
    )
    runtime = Runtime(tmp_path / "api.db", defs, tmp_path / "artifacts")
    with TestClient(create_app(runtime, scheduler_interval=None)) as client:
        body = client.get("/api/health").json()

    assert body["status"] == "ok"
    assert set(body["code"]) >= {"loaded_at", "code_mtime", "git_head", "stale"}
    assert isinstance(body["code"]["stale"], bool)
    assert "code_stale_reason" in body


def test_status_turns_stale_without_restarting(pkg: Path, monkeypatch):
    """改完代码，同一个进程里 5 秒内就要变红。

    这条是实测踩出来的：第一版把 ``code_stamp()`` 缓存成无 TTL（挂在函数属性上），
    改完 .py 再查 `/api/health` 仍是 ``stale=False`` —— 版本戳于是只复述启动那一刻，
    等于没做。事故的整个要点就是「改完代码之后要知道该重启」，缓存必须过期。
    """
    monkeypatch.setattr(codestamp, "_LOADED_AT", time.time() - 7200)
    _age(pkg / "a.py", 10000)
    _age(pkg / "sub" / "b.py", 10000)
    _reset_cache()

    assert codestamp.code_stamp()["stale"] is False   # 第一次：缓存写进去

    (pkg / "a.py").write_text("x = 2\n", encoding="utf-8")  # 改了代码，进程没重启
    monkeypatch.setattr(codestamp, "_CACHE_AT", time.time() - 999)  # 模拟 TTL 到期

    stamp = codestamp.code_stamp()
    assert stamp["stale"] is True, "缓存没过期，改完代码仍显示干净"
    assert "重启服务" in codestamp.stale_reason(stamp)
