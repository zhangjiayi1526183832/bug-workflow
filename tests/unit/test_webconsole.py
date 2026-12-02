"""``bugfix/webconsole.py``：工作流启动后自动拉起 Web 控制台。

为什么值得单独测
----------------
这段代码几乎全是副作用（开 socket、起进程、写日志文件），一旦写错就是
「用户以为有控制台、其实没有」——而且没有任何报错，只是浏览器打不开。所以用
假 socket / 假 Popen 把每条判断都锁住，不真起 uvicorn。

最要紧的三条：
  1. **端口已被自己的服务占住时不许再起一个**（否则第二个进程端口冲突刷屏）。
  2. **端口被别的程序占住时必须说清楚**（否则用户对着别的服务点半天）。
  3. **拉起失败不许抛异常**（控制台起不来不该让建运行失败）。
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from bugfix import webconsole
from bugfix.webconsole import (
    ConsoleStatus,
    autostart_enabled,
    console_url,
    ensure_web_console,
    port_open,
)


class _FakeRuntime:
    """只带 ensure_web_console 会读的四个属性。"""

    def __init__(self, tmp_path: Path) -> None:
        self.db_path = tmp_path / "bugfix.db"
        self.definitions_dir = tmp_path / "definitions"
        self.artifact_root = tmp_path / "artifacts"


@pytest.fixture()
def runtime(tmp_path: Path) -> _FakeRuntime:
    rt = _FakeRuntime(tmp_path)
    rt.db_path.write_text("", encoding="utf-8")
    return rt


def _free_port() -> int:
    """取一个当前没人监听的端口，避免用例依赖固定 8080。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ------------------------------------------------------------------ 纯函数


def test_console_url_turns_wildcard_into_loopback():
    """``0.0.0.0`` 不是能连的地址，用户是拿浏览器在本机打开。"""
    assert console_url("0.0.0.0", 8080) == "http://127.0.0.1:8080"
    assert console_url("", 8080) == "http://127.0.0.1:8080"
    assert console_url("::", 8080) == "http://127.0.0.1:8080"


def test_console_url_keeps_an_explicit_host():
    assert console_url("192.0.2.9", 9000) == "http://192.0.2.9:9000"


def test_console_url_brackets_ipv6_literals():
    assert console_url("fe80::1", 8080) == "http://[fe80::1]:8080"


def test_autostart_defaults_to_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    assert autostart_enabled() is True


def test_autostart_can_be_switched_off(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(webconsole.ENV_AUTOSTART, "0")
    assert autostart_enabled() is False


def test_port_open_is_false_for_a_closed_port():
    assert port_open("127.0.0.1", _free_port()) is False


def test_port_open_is_true_for_a_listening_socket():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = int(srv.getsockname()[1])
        assert port_open("127.0.0.1", port, timeout=1.0) is True


def test_console_status_serialises_to_plain_dict():
    st = ConsoleStatus(url="http://x:1", started=True, already_running=False, pid=7)
    assert st.as_dict() == {
        "url": "http://x:1",
        "started": True,
        "already_running": False,
        "pid": 7,
        "log_path": None,
        "reason": "",
    }


# ------------------------------------------------------------------ 决策


def test_disabled_autostart_reports_why_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """关掉自动拉起时要给出原因，而不是静默什么都不做。"""
    monkeypatch.setenv(webconsole.ENV_AUTOSTART, "0")
    called: list[list[str]] = []
    monkeypatch.setattr(webconsole, "_spawn", lambda *a, **k: called.append(list(a)))

    st = ensure_web_console(runtime, host="127.0.0.1", port=_free_port())

    assert st.started is False
    assert "自动启动" in st.reason
    assert called == []


def test_existing_console_is_reused_not_duplicated(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """端口上已经是自己的服务时，绝不能再起第二个（否则端口冲突刷屏）。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: True)
    monkeypatch.setattr(webconsole, "describe_existing", lambda *a, **k: {"status": "ok"})
    called: list[list[str]] = []
    monkeypatch.setattr(webconsole, "_spawn", lambda *a, **k: called.append(list(a)))

    st = ensure_web_console(runtime, host="127.0.0.1", port=8080)

    assert st.already_running is True
    assert st.started is False
    assert st.url == "http://127.0.0.1:8080"
    assert called == []


def test_foreign_program_on_the_port_is_reported(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """端口被别的程序占住：探活成功但不是我们的服务，要说清楚。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: True)
    monkeypatch.setattr(webconsole, "describe_existing", lambda *a, **k: None)
    called: list[list[str]] = []
    monkeypatch.setattr(webconsole, "_spawn", lambda *a, **k: called.append(list(a)))

    st = ensure_web_console(runtime, host="127.0.0.1", port=8080)

    assert st.started is False
    assert st.already_running is False
    assert "别的程序" in st.reason
    assert called == []


def test_nothing_listening_spawns_one_console(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)
    seen: list[list[str]] = []

    class _Proc:
        pid = 4321

        def poll(self):
            return None

    def fake_spawn(args, *, cwd, log_path):
        seen.append(list(args))
        return _Proc()

    monkeypatch.setattr(webconsole, "_spawn", fake_spawn)

    st = ensure_web_console(runtime, host="127.0.0.1", port=8099)

    assert st.started is True
    assert st.pid == 4321
    assert st.url == "http://127.0.0.1:8099"
    assert len(seen) == 1
    argv = seen[0]
    assert argv[1:4] == ["-m", "bugfix", "--host"]
    assert "--port" in argv and "8099" in argv
    # 子进程必须指向同一份数据，否则控制台里看不到刚建的 run
    assert str(runtime.db_path) in argv
    assert str(runtime.definitions_dir) in argv
    assert str(runtime.artifact_root) in argv


def test_spawn_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """控制台起不来不该让建运行失败——只把原因带回去。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)

    def boom(*a, **k):
        raise OSError("模拟启动失败")

    monkeypatch.setattr(webconsole, "_spawn", boom)

    st = ensure_web_console(runtime, host="127.0.0.1", port=8099)

    assert st.started is False
    assert "模拟启动失败" in st.reason


def test_child_cannot_autostart_again(monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime):
    """被拉起的进程自己不许再拉一个（否则将来把 autostart 挪进 main 就是无限套娃）。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)
    captured: dict[str, object] = {}

    class _Proc:
        pid = 1

        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(webconsole.subprocess, "Popen", fake_popen)

    st = ensure_web_console(runtime, host="127.0.0.1", port=8099)
    assert st.started is True
    env = captured.get("env") or {}
    assert env.get(webconsole.ENV_AUTOSTART) == "0"
    # 日志要落在库旁边，方便和产物一起找
    log_path = Path(str(st.log_path))
    assert log_path.parent == runtime.db_path.parent


def test_child_that_dies_immediately_is_reported_not_claimed_as_started(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """进程可能秒退（找不到包/依赖缺失），而错误只落在日志里。

    只看「Popen 返回了对象」就报「已启动」，用户会对着一个打不开的地址等半天。
    """
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)
    monkeypatch.setattr(webconsole, "DEFAULT_WAIT_SECONDS", 0.6)

    log_holder: dict[str, Path] = {}

    class _Dead:
        pid = 11

        def poll(self):
            return 1  # 已经退出了

    def fake_spawn(args, *, cwd, log_path):
        Path(log_path).write_bytes(b"No module named bugfix\n")
        log_holder["p"] = Path(log_path)
        return _Dead()

    monkeypatch.setattr(webconsole, "_spawn", fake_spawn)

    st = ensure_web_console(runtime, host="127.0.0.1", port=_free_port())

    assert st.started is False
    assert "No module named bugfix" in st.reason, st.reason


def test_wait_for_nothing_costs_nothing(monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime):
    """默认等待可以被调用方压到 0（建运行不该被启动拖慢）。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)

    class _P:
        pid = 5

        def poll(self):
            return None

    monkeypatch.setattr(webconsole, "_spawn", lambda *a, **k: _P())

    st = ensure_web_console(runtime, host="127.0.0.1", port=8099, wait_seconds=0.0)
    assert st.started is True


# ------------------------------------------------- 跳出调用方的 job object


@pytest.mark.skipif(webconsole.os.name != "nt", reason="job object 是 Windows 概念")
def test_child_breaks_away_from_the_callers_job(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """被拉起的控制台必须能活过调用方进程。

    ``DETACHED_PROCESS`` 只断开控制台，**不改变 job 归属**：DSH 把 MCP 子进程放
    在带 ``KILL_ON_JOB_CLOSE`` 的 job 里，job 一关里面所有进程一起死，于是
    「MCP 退出 → 控制台消失」，而用户看到的只是「控制台又没了」。加
    ``CREATE_BREAKAWAY_FROM_JOB`` 才是真的脱离。
    """
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)
    monkeypatch.setattr(webconsole, "port_open", lambda *a, **k: False)
    captured: dict[str, object] = {}

    class _Proc:
        pid = 7

        def poll(self):
            return None

    def fake_popen(args, **kwargs):
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(webconsole.subprocess, "Popen", fake_popen)
    st = ensure_web_console(runtime, host="127.0.0.1", port=8099, wait_seconds=0.0)
    assert st.started is True
    flags = int(captured.get("creationflags") or 0)
    assert flags & webconsole._CREATE_BREAKAWAY_FROM_JOB


# ------------------------------------------------- 「不抛异常」是契约


def test_broken_environment_never_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """环境变量写错不该让 ``bugfix_create_run`` 报错。

    真实的痛点是顺序：run 已经建好、节点已经在跑，调用方却只收到一个工具错误，
    完全不知道运行其实成功了。这里让取环境变量的函数直接炸，验证错误只体现在
    ``reason`` 里。
    """

    def boom(*_a, **_k):
        raise ValueError("BUGFIX_PORT 不是整数")

    monkeypatch.setattr(webconsole, "env_int", boom)
    st = ensure_web_console(runtime)
    assert isinstance(st, ConsoleStatus)
    assert st.started is False
    assert "ValueError" in st.reason and "BUGFIX_PORT" in st.reason
    # 连地址都算不出来时给空串，而不是再抛一次
    assert st.url == ""


def test_port_probe_failure_never_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, runtime: _FakeRuntime
):
    """探活本身抛异常也要吞掉——它在内层 try 之外。"""
    monkeypatch.delenv(webconsole.ENV_AUTOSTART, raising=False)

    def boom(*_a, **_k):
        raise OSError("socket 用完了")

    monkeypatch.setattr(webconsole, "port_open", boom)
    st = ensure_web_console(runtime, host="127.0.0.1", port=8099)
    assert st.started is False
    assert "OSError" in st.reason
    # 地址已经算出来了，就该给出来——用户至少能自己去开一眼
    assert st.url == "http://127.0.0.1:8099"
