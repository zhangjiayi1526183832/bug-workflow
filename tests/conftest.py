r"""全局测试隔离：把 ``BUGFIX_*`` 环境变量从开发机上摘掉。

为什么要这一层
--------------
``bugfix/envfile.py`` 的参数全部从 ``os.environ`` 读。这意味着**开发机上只要
有一份 ``.env``**（或手工 export 过 ``BUGFIX_BUILD_HOST``），跑测试时那些值就
会真的进到 `Runtime` 里：

* 本仓实测：设一个 ``BUGFIX_BUILD_HOST=192.0.2.16`` 后跑全量，**53 条用例红**
  ——都是「断言定义里还是占位符，实际已经是真地址」这类；
* 更糟的是有些用例仍然绿，因为它们只断言「调用发生了」，而环境差异让它们
  连到了别处。测试结果依赖开发机，是最难查的一类失败。

所以每个用例开始时摘掉全部 ``BUGFIX_*``，结束时还原。用例要配这些值就自己
``monkeypatch.setenv``（pytest 会用后自动还原），或者像
``tests/unit/test_envfile.py`` 那样显式测 env 行为。

注意时序：autouse 的 function 级 fixture 先于非 autouse 的 fixture 生效，
所以各用例自己的 ``monkeypatch.setenv`` 不会被这里清掉。
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _isolate_bugfix_env():
    """每个用例在「没有任何 BUGFIX_ 变量」的环境里跑。"""
    saved = {k: v for k, v in os.environ.items() if k.startswith("BUGFIX_")}
    for key in list(saved):
        del os.environ[key]
    try:
        yield
    finally:
        # 用例可能通过被测代码直接写了 os.environ（`load_env_file` 就是这么做的），
        # monkeypatch 看不到这种写入，所以自己剥一遍再还原。
        for key in [k for k in os.environ if k.startswith("BUGFIX_")]:
            del os.environ[key]
        os.environ.update(saved)


@pytest.fixture(autouse=True)
def _no_autostart_web_console(_isolate_bugfix_env):
    """测试里不许拉起真的 Web 控制台。

    ``bugfix_create_run`` 会顺手 ``ensure_web_console``——开发机上那是有用行为，
    在测试里就是「跑一遍用例在后台留一堆 uvicorn 进程、还抢 8080 端口」。
    显式关掉；要测自动拉起的用例自己 ``monkeypatch.setenv`` 打开。

    显式依赖 ``_isolate_bugfix_env``：它会删掉全部 ``BUGFIX_*``，如果本 fixture
    先跑，刚设的开关立刻被清掉，等于没关。
    """
    os.environ["BUGFIX_AUTOSTART_WEB"] = "0"
    # 默认要等端口起来（2 秒）；单测不等，假进程更等不到
    from bugfix import webconsole

    saved_wait = webconsole.DEFAULT_WAIT_SECONDS
    webconsole.DEFAULT_WAIT_SECONDS = 0.0
    try:
        yield
    finally:
        webconsole.DEFAULT_WAIT_SECONDS = saved_wait
