"""参数脱敏：写进数据库之前把「凭据类」参数抹掉。

为什么需要这一层
================

引擎在节点开跑时会把**插值后的完整 params** 写进 ``node_run.input_json``
（``engine.py`` 的 ``create_node_run(...)`` 调用），而这个字段会经
``Runtime.get_run`` → ``GET /api/runs/{run_id}`` 原样返回给调用方。
也就是说：**任何写进节点参数的密码，都会以明文躺在数据库里、并以明文出现在
HTTP 响应里**。

这不是假设。2026-11-26 实测：给一个能力节点传 ``scp_password``，
``node_run.input`` 就是 ``{"scp_password": "SUPERSECRET123"}``，
``GET /api/runs/<id>`` 无任何鉴权头也能拿到同一串明文。

设计文档 ``Bug_Fix工作流_V1_需求与设计说明.md:311-312`` 明确要求
「凭据不得明文写入普通 YAML、任务日志或报告」。写进 DB 再经 API 返回，
比写进 YAML 更糟——YAML 至少还在仓库里能 review。

为什么在引擎侧做、而不是只让能力自己小心
========================================

能力自己 ``redact`` 只能保护**它自己写出的证据**（``switch.py`` 的
``_exec_and_report(redact=...)`` 就是干这个），救不了 ``input_json``——
那是引擎写的，走的是另一条数据出口。所以必须由写这个字段的一侧负责。

脱敏是**单向防御**：抹掉的值不参与执行。能力真正用的 params 是引擎在
``_run_capability`` 里**重新插值**得到的那一份，与这里落库的副本是两个对象，
所以抹掉不会让命令少一个参数。

URL 里的凭据单独处理
====================

只按键名判敏感会漏掉一整类真泄漏：**凭据写在 URL 的 userinfo 里**。
``source_url: "sftp://alice:hunter2@host/pkg.bin"`` 这个键名完全无辜，
值里却带着明文密码。这类字段在真实使用里很常见（部署源、制品库、
镜像仓库），而 ``redact.py`` 原先对它零防护。

2026-12-01 实测：``run_37d58bbb9c544605`` 的 ``bug_input_json`` 与
``node_run.input_json`` 都能查到 ``userinfo`` 形式的明文口令，
键名是 ``source_url``。所以现在对**所有字符串值**额外做一次
URL 凭据替换（见 :data:`URL_CREDENTIAL_PATTERN`）。

已知局限
========

1. 键名只认「像凭据的字段名」，URL 只认 ``scheme://user:pass@`` 形式。
   除此之外拼在字符串里的口令（例如 ``commands: ["user admin password hunter2"]``）
   仍然看不出来——扫「什么算口令」需要语义判断，那件事本模块不做。
2. 只处理节点参数（``node_run.input_json``）。``workflow_run.bug_input_json``
   不在此处理——那里若放凭据，跑起来后能力就读不到了（它靠这份数据插值）。
   正确做法是凭据走节点参数或环境变量，不要走 ``bug_input``。
   （注：``bug_input`` 里的 URL 凭据泄漏是另一个问题，见
   ``ISSUE-CRED-IN-URL-1``；那里的修法是调用方别把口令写进 URL，
   不是在这里抹掉——抹掉 ``bug_input`` 会让下游拿不到真实地址。）
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "REDACTED",
    "SENSITIVE_KEY_PATTERN",
    "URL_CREDENTIAL_PATTERN",
    "is_sensitive_key",
    "redact_params",
    "redact_text",
    "redacted_keys",
]

#: 被抹掉的位置显示成什么。用固定三字符而不是空串，是为了让看记录的人
#: 一眼知道「这里原本有个值，但被有意隐藏了」，而不是以为参数没传。
REDACTED = "***"

#: 判定「键名像凭据」的正则。**故意宽一点**：多抹一个 `timeout_token`
#: 只会让排查时少看到一个无关值，漏抹一个密码则是真泄漏——这两个错误的
#: 代价不对称，所以往「宁可多抹」的方向偏。
SENSITIVE_KEY_PATTERN = re.compile(
    r"(?:"
    r"password|passwd|passphrase"
    r"|secret"
    r"|token"
    r"|api[_-]?key"
    r"|access[_-]?key"
    r"|private[_-]?key"
    r"|credential"
    r")",
    re.IGNORECASE,
)


def is_sensitive_key(name: Any) -> bool:
    """键名是否像凭据。非字符串键一律 False（它们不可能是凭据字段）。"""
    if not isinstance(name, str):
        return False
    return bool(SENSITIVE_KEY_PATTERN.search(name))


#: URL 里的 ``user:password@`` 段；无口令的 ``ssh://git@host/x`` 不会误伤。
URL_CREDENTIAL_PATTERN = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@]+):(?!\*{3}@)[^\s/@]+@"
)


def redact_text(text: str) -> str:
    """把 URL userinfo 里的口令换成 ``***``。只做这一件事，不猜「像不像密码」。"""
    if not isinstance(text, str) or "://" not in text:
        return text
    return URL_CREDENTIAL_PATTERN.sub(lambda m: f"{m.group(1)}:{REDACTED}@", text)


def redact_params(value: Any, *, _depth: int = 0) -> Any:
    """返回脱敏后的**副本**，不修改入参。

    递归处理 dict/list（参数里嵌套一层 ``steps: [{...}]`` 很常见），
    命中敏感键名的值整体替换成 :data:`REDACTED`——不管是字符串、数字还是
    嵌套结构，都不再下探（下探没有意义，反正整个值不会保留）。

    ``max_depth`` 保护：参数理论上可以是任意 JSON，环状引用在 JSON 里
    不存在，但把深度限死能避免病态输入把栈打爆。

    字符串叶子还会再过一遍 :func:`redact_text`，把 URL userinfo 里的
    口令抹掉（键名对了但值里带凭据的那类泄漏）。
    """
    if _depth > 32:
        return value
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            if is_sensitive_key(k):
                out[k] = REDACTED
            else:
                out[k] = redact_params(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_params(v, _depth=_depth + 1) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redacted_keys(value: Any, *, _depth: int = 0) -> list[str]:
    """列出被脱敏的键路径（用 ``.`` 连接），供日志说明「抹了什么」。

    为什么要单独给一个函数：只把值换成 ``***`` 的话，排查时看到一堆星号
    根本不知道原来是哪些字段。把路径记进 run 日志，既能解释「为什么参数
    和我给的不一样」，又不需要把值本身写出来。

    路径里的列表下标用 ``[i]``，例如 ``steps[2].password``。

    键名不像凭据、但值里含 URL 口令的字段也会列出来（路径后加 ``(url)``），
    否则日志会说「本次没抹任何东西」而库里其实被改过——那种不一致比不抹更难查。
    """
    found: list[str] = []
    if _depth > 32:
        return found
    if isinstance(value, dict):
        for k, v in value.items():
            if is_sensitive_key(k):
                found.append(str(k))
            else:
                found.extend(f"{k}{_join(p)}" for p in redacted_keys(v, _depth=_depth + 1))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            found.extend(f"[{i}]{_join(p)}" for p in redacted_keys(v, _depth=_depth + 1))
    elif isinstance(value, str) and redact_text(value) != value:
        found.append("(url)")
    return found


def _join(path: str) -> str:
    """把子路径接到 ``[i]`` 后面：``Password`` → ``.Password``，``[0].x`` → ``[0].x``。"""
    return path if path.startswith("[") else ("." + path if path else "")
