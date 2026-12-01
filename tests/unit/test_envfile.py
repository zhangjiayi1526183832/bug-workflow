"""环境参数层（``bugfix/envfile.py``）的回归用例。

背景：真实构建机地址、设备密码、各能力超时原本散在四个地方——``targets.local.yaml``、
各能力模块的 ``DEFAULT_*`` 常量、``schemas/bug_fix_input.json``、以及零散的
``os.environ.get``。``bugfix/envfile.py`` 把它们收成一份 ``.env``。

这里锁五件事：

1. **解析器别猜**。``.env`` 的语法有交集（``export``、引号、行尾注释），
   解析错了会得到「看起来配了、其实值里带着 ``#``」这种故障；
2. **已存在的环境变量优先**。命令行临时改一个值不该被文件覆盖；
3. **空值 = 没配**，不能把 ``BUGFIX_BUILD_HOST=`` 当成「把 host 覆盖成空字符串」，
   那会连到 ``''`` 这种地方去；
4. **覆盖结构只含配了的字段**，与 ``targets.local.yaml`` 同形状；
5. **类型化读取不抛异常**，一个手滑的 ``BUGFIX_BUILD_TIMEOUT_SEC=abc``
   不该让整条流水起不来。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from bugfix import envfile
from bugfix.envfile import (
    ENV_FILENAME,
    PARAM_SPECS,
    env_bool,
    env_float,
    env_int,
    env_int_list,
    env_str,
    find_env_file,
    load_env_file,
    load_env_files,
    parse_env_text,
    targets_overlay_from_env,
    unknown_env_keys,
)


def repo_path(rel: str) -> Path:
    """仓库内路径。用本文件的层级推，不依赖当前工作目录。"""
    return Path(__file__).resolve().parents[2] / rel


@pytest.fixture(autouse=True)
def _clean_environ(monkeypatch: pytest.MonkeyPatch):
    """每个用例从「没有任何 BUGFIX_ 变量」开始，结束时把环境还原回去。

    两个方向都要管：

    * 进来时清空——开发机上很可能真有一份 ``.env`` 或手工 export 过的值，
      不清干净断言会随机器而变；
    * 出去时还原——被测的 ``load_env_file`` 是**直接**写 ``os.environ`` 的
      （不走 ``monkeypatch.setenv``，因为它要改的是真进程环境），monkeypatch
      记录不到这种写入。不还原就会漏给后面的用例：实测漏出去以后
      ``test_frozen_fixes.py`` 有 7 条用例跟着红，而单独跑它们全绿。
    """
    saved = {k: v for k, v in os.environ.items() if k.startswith("BUGFIX_")}
    for key in list(saved):
        monkeypatch.delenv(key, raising=False)
    yield
    for key in [k for k in os.environ if k.startswith("BUGFIX_")]:
        os.environ.pop(key, None)
    os.environ.update(saved)


# ---------------------------------------------------------------- 解析器


def test_parse_plain_key_value() -> None:
    assert parse_env_text("A=1\nB=two\n") == {"A": "1", "B": "two"}


def test_parse_ignores_blank_lines_and_comments() -> None:
    text = "# 这是说明\n\nA=1\n   # 缩进的注释也算注释\nB=2\n"
    assert parse_env_text(text) == {"A": "1", "B": "2"}


def test_parse_strips_export_prefix() -> None:
    """`export FOO=1` 是从 shell 里拷来的写法，不该变成键名 `export FOO`。"""
    assert parse_env_text("export A=1\n") == {"A": "1"}


def test_parse_handles_quoted_values_with_spaces() -> None:
    text = 'A="hello world"\nB=\'single quoted\'\n'
    assert parse_env_text(text) == {"A": "hello world", "B": "single quoted"}


def test_parse_strips_trailing_comment_on_unquoted_value() -> None:
    """`A=1 # 秒` 必须得到 `1`，不能把注释一起吃进值里。"""
    assert parse_env_text("A=1 # 是秒\n") == {"A": "1"}


def test_parse_keeps_hash_inside_quotes() -> None:
    """引号里的 `#` 是值的一部分（密码里出现 # 很常见）。"""
    assert parse_env_text('A="pa#ss"\n') == {"A": "pa#ss"}


def test_parse_unterminated_quote_takes_the_rest() -> None:
    """引号没闭合时不猜：剩下的整段当值，至少不丢内容。"""
    assert parse_env_text('A="half\n') == {"A": "half"}


def test_parse_skips_lines_without_equals() -> None:
    assert parse_env_text("GARBAGE\nA=1\n") == {"A": "1"}


def test_parse_keeps_empty_value() -> None:
    assert parse_env_text("A=\n") == {"A": ""}


# ---------------------------------------------------------------- 加载


def test_load_env_file_sets_missing_variables(tmp_path: Path) -> None:
    p = tmp_path / ENV_FILENAME
    p.write_text("BUGFIX_BUILD_HOST=192.0.2.16\n", encoding="utf-8")
    applied = load_env_file(p)
    assert applied == {"BUGFIX_BUILD_HOST": "192.0.2.16"}
    assert os.environ["BUGFIX_BUILD_HOST"] == "192.0.2.16"


def test_load_env_file_does_not_override_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """命令行 `BUGFIX_BUILD_HOST=x python -m bugfix` 必须赢过文件。"""
    monkeypatch.setenv("BUGFIX_BUILD_HOST", "from-shell")
    p = tmp_path / ENV_FILENAME
    p.write_text("BUGFIX_BUILD_HOST=from-file\n", encoding="utf-8")
    applied = load_env_file(p)
    assert applied == {}
    assert os.environ["BUGFIX_BUILD_HOST"] == "from-shell"


def test_load_env_file_override_true_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUGFIX_BUILD_HOST", "from-shell")
    p = tmp_path / ENV_FILENAME
    p.write_text("BUGFIX_BUILD_HOST=from-file\n", encoding="utf-8")
    applied = load_env_file(p, override=True)
    assert applied == {"BUGFIX_BUILD_HOST": "from-file"}
    assert os.environ["BUGFIX_BUILD_HOST"] == "from-file"


def test_load_env_file_missing_returns_empty(tmp_path: Path) -> None:
    """env 文件是可选的，没有不是错误。"""
    assert load_env_file(tmp_path / "nope.env") == {}


def test_load_env_file_surfaces_read_errors(tmp_path: Path) -> None:
    """目录当文件传进来要报错，不能静默当成「没配」。"""
    with pytest.raises(RuntimeError, match="读取失败"):
        load_env_file(tmp_path)


# ---------------------------------------------------------------- 发现


def test_find_env_file_prefers_explicit_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "custom.env"
    explicit.write_text("", encoding="utf-8")
    (tmp_path / ENV_FILENAME).write_text("", encoding="utf-8")
    monkeypatch.setenv("BUGFIX_ENV_FILE", str(explicit))
    assert find_env_file(tmp_path) == explicit


def test_find_env_file_explicit_but_missing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式指定却不存在时必须报错——静默回落等于用占位符去连机器。"""
    monkeypatch.setenv("BUGFIX_ENV_FILE", str(tmp_path / "gone.env"))
    with pytest.raises(RuntimeError, match="不存在"):
        find_env_file(tmp_path)


def test_find_env_file_falls_back_to_dot_env(tmp_path: Path) -> None:
    p = tmp_path / ENV_FILENAME
    p.write_text("", encoding="utf-8")
    assert find_env_file(tmp_path) == p


def test_find_env_file_returns_none_when_absent(tmp_path: Path) -> None:
    assert find_env_file(tmp_path) is None


def test_load_env_files_returns_none_when_absent(tmp_path: Path) -> None:
    assert load_env_files(tmp_path) is None


def test_load_env_files_loads_discovered_file(tmp_path: Path) -> None:
    p = tmp_path / ENV_FILENAME
    p.write_text("BUGFIX_DEVICE_HOST=192.0.2.22\n", encoding="utf-8")
    assert load_env_files(tmp_path) == p
    assert os.environ["BUGFIX_DEVICE_HOST"] == "192.0.2.22"


# ---------------------------------------------------------------- 类型化读取


def test_env_str_falls_back_on_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_BUILD_WORKDIR", "")
    assert env_str("BUGFIX_BUILD_WORKDIR", "/srv/repo") == "/srv/repo"


def test_env_str_reads_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_BUILD_WORKDIR", "/srv/repo")
    assert env_str("BUGFIX_BUILD_WORKDIR", "/other") == "/srv/repo"


def test_env_int_reads_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_BUILD_PORT", "2222")
    assert env_int("BUGFIX_BUILD_PORT", 22) == 2222


def test_env_int_tolerates_float_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """`1800.0` 这种写法（有人当秒数随手写）应当能读。"""
    monkeypatch.setenv("BUGFIX_NODE_TIMEOUT_SEC", "1800.0")
    assert env_int("BUGFIX_NODE_TIMEOUT_SEC", 60) == 1800


def test_env_int_falls_back_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_NODE_TIMEOUT_SEC", "abc")
    assert env_int("BUGFIX_NODE_TIMEOUT_SEC", 60) == 60


def test_env_int_falls_back_on_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_NODE_TIMEOUT_SEC", "   ")
    assert env_int("BUGFIX_NODE_TIMEOUT_SEC", 60) == 60


def test_env_float_reads_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_SCHEDULER_INTERVAL", "2.5")
    assert env_float("BUGFIX_SCHEDULER_INTERVAL", 5.0) == 2.5


def test_env_float_falls_back_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_SCHEDULER_INTERVAL", "often")
    assert env_float("BUGFIX_SCHEDULER_INTERVAL", 5.0) == 5.0


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", "y"])
def test_env_bool_accepts_true_spellings(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("BUGFIX_PROBE_FLAG", raw)
    assert env_bool("BUGFIX_PROBE_FLAG", False) is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", "n"])
def test_env_bool_accepts_false_spellings(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("BUGFIX_PROBE_FLAG", raw)
    assert env_bool("BUGFIX_PROBE_FLAG", True) is False


def test_env_bool_falls_back_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_PROBE_FLAG", "maybe")
    assert env_bool("BUGFIX_PROBE_FLAG", True) is True


def test_env_int_list_parses_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_BACKOFF_SEC", "5,30")
    assert env_int_list("BUGFIX_BACKOFF_SEC", (1,)) == (5, 30)


def test_env_int_list_skips_bad_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """一项坏掉只丢那一项，不要把整组退成默认值。"""
    monkeypatch.setenv("BUGFIX_BACKOFF_SEC", "5,abc,30")
    assert env_int_list("BUGFIX_BACKOFF_SEC", (1,)) == (5, 30)


def test_env_int_list_falls_back_when_nothing_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BUGFIX_BACKOFF_SEC", "abc,def")
    assert env_int_list("BUGFIX_BACKOFF_SEC", (1, 2)) == (1, 2)


def test_env_int_list_falls_back_on_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_BACKOFF_SEC", "")
    assert env_int_list("BUGFIX_BACKOFF_SEC", (1, 2)) == (1, 2)


# ---------------------------------------------------------------- overlay 合成


def test_targets_overlay_empty_when_nothing_configured() -> None:
    assert targets_overlay_from_env() == {}


def test_targets_overlay_builds_build_target() -> None:
    os.environ["BUGFIX_BUILD_HOST"] = "192.0.2.16"
    os.environ["BUGFIX_BUILD_USER"] = "builder"
    os.environ["BUGFIX_BUILD_WORKDIR"] = "/srv/repo"
    overlay = targets_overlay_from_env()
    assert overlay == {
        "targets": {"code_linux": {"host": "192.0.2.16", "user": "builder", "workdir": "/srv/repo"}}
    }


def test_targets_overlay_skips_empty_host() -> None:
    """``BUGFIX_BUILD_HOST=`` 不能变成「把 host 覆盖成空字符串」。"""
    os.environ["BUGFIX_BUILD_HOST"] = ""
    os.environ["BUGFIX_BUILD_USER"] = "builder"
    overlay = targets_overlay_from_env()
    assert "host" not in overlay["targets"]["code_linux"]
    assert overlay["targets"]["code_linux"]["user"] == "builder"


def test_targets_overlay_puts_password_in_extra() -> None:
    os.environ["BUGFIX_DEVICE_HOST"] = "192.0.2.22"
    os.environ["BUGFIX_DEVICE_PASSWORD"] = "secret"
    overlay = targets_overlay_from_env()
    extra = overlay["targets"]["device_picos"]["extra"]
    assert extra["password"] == "secret"
    # 密码不能提到 target 顶层：那里只放 kind/host/user/port/workdir
    assert "password" not in overlay["targets"]["device_picos"]


def test_targets_overlay_parses_per_device_credentials() -> None:
    os.environ["BUGFIX_DEVICE_HOST"] = "192.0.2.22"
    os.environ["BUGFIX_DEVICE_CREDENTIALS"] = "dut3=pw-b,dut4=pw-b"
    extra = targets_overlay_from_env()["targets"]["device_picos"]["extra"]
    assert extra["device_credentials"] == {
        "dut3": {"password": "pw-b"},
        "dut4": {"password": "pw-b"},
    }


def test_targets_overlay_credentials_accept_user_colon_password() -> None:
    os.environ["BUGFIX_DEVICE_HOST"] = "192.0.2.22"
    os.environ["BUGFIX_DEVICE_CREDENTIALS"] = "dut3=root:toor"
    creds = targets_overlay_from_env()["targets"]["device_picos"]["extra"]["device_credentials"]
    assert creds == {"dut3": {"user": "root", "password": "toor"}}


def test_targets_overlay_skips_malformed_credential_item() -> None:
    """一项写错只丢那一项——少一台的密码比整个部署起不来好排查。"""
    os.environ["BUGFIX_DEVICE_HOST"] = "192.0.2.22"
    os.environ["BUGFIX_DEVICE_CREDENTIALS"] = "dut3=ok,junk,dut5=ok2"
    creds = targets_overlay_from_env()["targets"]["device_picos"]["extra"]["device_credentials"]
    assert creds == {"dut3": {"password": "ok"}, "dut5": {"password": "ok2"}}


def test_targets_overlay_keeps_login_shell_plain() -> None:
    """PicOS 设备的 login_shell 必须是 plain（见 ISSUE-EXEC-LOGIN-1）。"""
    os.environ["BUGFIX_DEVICE_HOST"] = "192.0.2.22"
    os.environ["BUGFIX_DEVICE_LOGIN_SHELL"] = "plain"
    extra = targets_overlay_from_env()["targets"]["device_picos"]["extra"]
    assert extra["login_shell"] == "plain"


# ---------------------------------------------------------------- 拼错的键


def test_unknown_env_keys_reports_typos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGFIX_DEPLY_TIMEOUT_SEC", "1")
    assert "BUGFIX_DEPLY_TIMEOUT_SEC" in unknown_env_keys()


def test_unknown_env_keys_accepts_every_catalogued_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录里每个键都配一遍，不能有一个被误报成拼错。"""
    for spec in PARAM_SPECS:
        monkeypatch.setenv(spec.name, "1")
    assert unknown_env_keys() == []


def test_unknown_env_keys_allows_bootstrap_and_transport_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引导键与传输层内部键合法（它们不归参数目录管）。"""
    monkeypatch.setenv("BUGFIX_ENV_FILE", "/tmp/x.env")
    monkeypatch.setenv("BUGFIX_ASKPASS_SECRET", "pw")
    monkeypatch.setenv("BUGFIX_SCP_PASS", "pw")
    assert unknown_env_keys() == []


def test_unknown_env_keys_flags_per_device_password_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``BUGFIX_DEVICE_PASSWORD_DUT3`` 不生效（读的是 CREDENTIALS），必须报出来。

    悄悄忽略它，用户会以为「某台设备的密码已经配好了」，然后连上去认证失败。
    """
    monkeypatch.setenv("BUGFIX_DEVICE_PASSWORD_DUT3", "secret")
    assert unknown_env_keys() == ["BUGFIX_DEVICE_PASSWORD_DUT3"]


# ---------------------------------------------------------------- 参数目录自检


def test_every_spec_has_a_doc_and_a_known_kind() -> None:
    for spec in PARAM_SPECS:
        assert spec.doc, f"{spec.name} 缺说明，生成 .env.example 时会是空白"
        assert spec.kind in {"str", "int", "float", "bool"}, (
            f"{spec.name} 的 kind={spec.kind!r} 不在支持范围"
        )


def test_every_spec_name_is_unique_and_prefixed() -> None:
    names = [s.name for s in PARAM_SPECS]
    assert len(names) == len(set(names))
    assert all(n.startswith("BUGFIX_") for n in names)


def test_spec_defaults_match_their_declared_kind() -> None:
    """默认值写错类型时，生成的 .env.example 会写下 `KEY=True` 这种值。"""
    for spec in PARAM_SPECS:
        if spec.kind == "int":
            assert isinstance(spec.default, int) and not isinstance(spec.default, bool), spec.name
        elif spec.kind == "float":
            assert isinstance(spec.default, (int, float)), spec.name
        elif spec.kind == "bool":
            assert isinstance(spec.default, bool), spec.name
        else:
            assert isinstance(spec.default, str), spec.name


def test_env_example_lists_every_catalogued_key() -> None:
    """``.env.example`` 是给人照着填的，缺一个键就等于没这个参数。"""
    example = repo_path(".env.example")
    if not example.is_file():  # 打包/子集环境下不强制
        pytest.skip(".env.example 不在仓库根")
    text = example.read_text(encoding="utf-8")
    missing = [s.name for s in PARAM_SPECS if f"{s.name}=" not in text]
    assert not missing, f".env.example 缺这些键: {missing}"


def test_generated_docs_are_up_to_date() -> None:
    """``.env.example`` / ``docs/CONFIG.md`` 必须与 ``PARAM_SPECS`` 一致。

    这两份东西是生成的，但改参数的人很容易只改 ``envfile.py`` 就跑。不锁住的话
    漂移要等到部署时才发现（「明明写进模板了，怎么不生效」—— 因为代码读的是
    另一个键名）。这里调脚本的 ``--check`` 模式，把「忘了重新生成」变成红灯。
    """
    script = repo_path("tools/gen_env_docs.py")
    if not script.is_file():
        pytest.skip("tools/gen_env_docs.py 不在仓库里")
    result = subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=str(repo_path("")),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, (
        "生成物与 PARAM_SPECS 不一致，请跑 `python tools/gen_env_docs.py`。\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


# ---------------------------------------------------------------- 与 Runtime 合流


DEMO_YAML = """\
id: env_demo
version: 1
nodes:
  only:
    type: noop
    next: null
order: [only]
targets:
  code_linux:
    kind: ssh
    host: build-host.example.internal
    user: dev
  device_picos:
    kind: ssh
    host: dut.example.internal
    user: admin
    extra:
      login_shell: plain
"""


def _demo_definitions(tmp_path: Path) -> Path:
    """自己搭一个只有占位符的定义目录。

    不能直接指向仓库的 ``definitions/``：开发机上的 ``targets.local.yaml``
    会盖过 env，断言就变成「看这台机器有没有配过覆盖文件」。
    """
    defs = tmp_path / "defs"
    defs.mkdir()
    (defs / "env_demo.yaml").write_text(DEMO_YAML, encoding="utf-8")
    return defs


def test_runtime_merges_env_overlay_into_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：只配 env（不写 targets.local.yaml）也能把真实地址带进定义。"""
    from bugfix.runtime import Runtime

    monkeypatch.setenv("BUGFIX_BUILD_HOST", "192.0.2.16")
    monkeypatch.setenv("BUGFIX_BUILD_USER", "builder")
    rt = Runtime(
        str(tmp_path / "rt.db"), str(_demo_definitions(tmp_path)), str(tmp_path / "arts")
    )
    try:
        wf = rt.get_definition("env_demo")
        assert wf.targets["code_linux"].host == "192.0.2.16"
        assert wf.targets["code_linux"].user == "builder"
        # 没配的 target 保持占位符
        assert wf.targets["device_picos"].host == "dut.example.internal"
    finally:
        rt.close()


def test_runtime_explicit_overlay_argument_beats_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``targets_overlay={}`` 是「明确不要覆盖」，测试靠它隔离开发机的 .env。"""
    from bugfix.runtime import Runtime

    monkeypatch.setenv("BUGFIX_BUILD_HOST", "192.0.2.16")
    rt = Runtime(
        str(tmp_path / "rt.db"),
        str(_demo_definitions(tmp_path)),
        str(tmp_path / "arts"),
        targets_overlay={},
    )
    try:
        wf = rt.get_definition("env_demo")
        assert wf.targets["code_linux"].host == "build-host.example.internal"
    finally:
        rt.close()


def test_runtime_env_overlay_can_be_completed_by_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """地址放 .env、逐台密码放覆盖文件——两个来源要能叠加而不是互相顶掉。"""
    from bugfix.runtime import Runtime

    monkeypatch.setenv("BUGFIX_DEVICE_HOST", "192.0.2.22")
    defs = _demo_definitions(tmp_path)
    (defs / "targets.local.yaml").write_text(
        "targets:\n"
        "  device_picos:\n"
        "    extra:\n"
        "      device_credentials:\n"
        "        dut3:\n"
        "          password: pw-b\n",
        encoding="utf-8",
    )
    rt = Runtime(str(tmp_path / "rt.db"), str(defs), str(tmp_path / "arts"))
    try:
        wf = rt.get_definition("env_demo")
        target = wf.targets["device_picos"]
        assert target.host == "192.0.2.22", ".env 给的地址不能被覆盖文件清掉"
        extra = target.extra
        assert extra["device_credentials"] == {"dut3": {"password": "pw-b"}}
        assert extra["login_shell"] == "plain", "定义里的 extra 不能被覆盖丢字段"
    finally:
        rt.close()
