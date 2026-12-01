"""锁住：`python -m bugfix` 从任意目录启动都能找到仓库里那份定义与库。

`--definitions` 一类默认值是相对路径。用户从 `C:\\Users\\xxx` 执行时，
cwd 里当然没有 `definitions/`，结果是「服务起来了、控制台点进去一片空」——
不报错，也不容易想到是 cwd 的问题。库文件更隐蔽：它一开始就不存在，
「cwd 里有没有」这条判据对它无效，只会静默新建一个空库。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from bugfix import __main__ as main_mod

REPO_ROOT = Path(main_mod.__file__).resolve().parent.parent


@pytest.fixture()
def elsewhere(tmp_path, monkeypatch):
    """把 cwd 挪到一个不含 definitions/ 的空目录。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BUGFIX_DB", raising=False)
    monkeypatch.delenv("BUGFIX_DEFINITIONS", raising=False)
    monkeypatch.delenv("BUGFIX_ARTIFACTS", raising=False)
    return tmp_path


def test_definitions_default_points_at_the_repo_copy(elsewhere):
    args = main_mod.build_parser().parse_args([])
    assert Path(args.definitions).resolve() == REPO_ROOT / "definitions"


def test_database_default_never_lands_in_cwd(elsewhere):
    """库文件不存在时也要落到仓库根，否则会在当前目录静默建一个空库。"""
    args = main_mod.build_parser().parse_args([])
    assert Path(args.db).resolve() == REPO_ROOT / "bugfix.db"


def test_artifacts_default_points_at_the_repo_copy(elsewhere):
    args = main_mod.build_parser().parse_args([])
    assert Path(args.artifacts).resolve() == REPO_ROOT / "artifacts"


def test_explicit_path_is_not_rewritten(elsewhere):
    """用户显式给了路径就按他给的算 —— 猜错等于把配置指向别的目录。"""
    args = main_mod.build_parser().parse_args(
        ["--definitions", "mydefs", "--db", "mydb.sqlite3"]
    )
    assert args.definitions == "mydefs"
    assert args.db == "mydb.sqlite3"


def test_cwd_relative_paths_still_win_when_they_exist(tmp_path, monkeypatch):
    """cwd 里真有一份 definitions/ 时优先用它 —— 支持在别的目录放自己的定义。"""
    (tmp_path / "definitions").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BUGFIX_DEFINITIONS", raising=False)
    args = main_mod.build_parser().parse_args([])
    assert Path(args.definitions) == Path("definitions")


def test_env_value_is_still_honoured(elsewhere, monkeypatch):
    monkeypatch.setenv("BUGFIX_DB", "./from-env.db")
    args = main_mod.build_parser().parse_args([])
    # 相对路径仍归到仓库根：规则是「相对就当仓库根」，不是「只有默认值才管」
    assert Path(args.db) == REPO_ROOT / "from-env.db"


# ------------------------------------------------------------------ 重复启动


def test_second_start_on_the_same_port_points_at_the_running_console(elsewhere, monkeypatch):
    """端口上已经是自己的服务：别让 uvicorn 抛一屏 OSError，直接说「去哪看」。

    这条守卫在 ``main()`` 里，而 ``main()`` 会真的 ``uvicorn.run``——所以把
    「起来了吗」和「跑起来」都换掉，只留决策逻辑。
    """
    monkeypatch.setattr(main_mod, "port_open", lambda *a, **k: True)
    monkeypatch.setattr(main_mod, "describe_existing", lambda *a, **k: {"status": "ok"})
    called: list[int] = []
    monkeypatch.setattr(main_mod.uvicorn, "run", lambda *a, **k: called.append(1))

    assert main_mod.main(["--port", "8099"]) == 0
    assert called == [], "已经有一个在跑时不该再起一个"


def test_start_refuses_a_port_taken_by_another_program(elsewhere, monkeypatch):
    """端口被别的程序占住：说清楚并给非零退出码，不要静默换个端口。"""
    monkeypatch.setattr(main_mod, "port_open", lambda *a, **k: True)
    monkeypatch.setattr(main_mod, "describe_existing", lambda *a, **k: None)
    called: list[int] = []
    monkeypatch.setattr(main_mod.uvicorn, "run", lambda *a, **k: called.append(1))

    assert main_mod.main(["--port", "8099"]) == 2
    assert called == []


def test_clean_port_starts_normally(elsewhere, monkeypatch):
    monkeypatch.setattr(main_mod, "port_open", lambda *a, **k: False)
    called: list[int] = []
    monkeypatch.setattr(main_mod.uvicorn, "run", lambda *a, **k: called.append(1))

    assert main_mod.main(["--port", "8099"]) == 0
    assert called == [1]
