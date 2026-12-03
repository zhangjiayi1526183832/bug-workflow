"""统一的参数入口：一个 ``.env`` 文件 + 一份参数目录。

## 为什么需要这个模块

参数原来散在四个地方：``definitions/targets.local.yaml``（地址与凭据）、各
能力模块里的 ``DEFAULT_*`` 常量（超时/重试/上限）、``schemas/bug_fix_input.json``
（每次运行的输入）、以及若干处零散的 ``os.environ.get("BUGFIX_...")``（DB 路径
之类）。同一个部署要改两三个文件才能把环境配全，很容易漏。

现在：**运维参数都从 ``.env`` 读**，代码里的常量降级为「没配时的兜底值」。

## 两类参数，边界必须清楚

本模块只管**运维参数**（同一套部署里不变的东西）：机器地址、账号密码、拓扑
文件路径、仓库路径、各种超时与重试上限、产物目录。

**业务参数**（每次运行都不同的：bug_id、title、device、build_command、
verify_suite……）不属于这里，它们必须由调用方通过 ``bug_input`` 显式给出。
理由：把「这次刷哪台机器」做成环境变量兜底，最容易出的错是「调用方忘了传，
于是默默刷到了默认那台」——这正是 ISSUE-VERIFY-CRED-1 那类事故的形状。

## 使用方式

    from .envfile import env_int, env_str

    timeout = env_int("BUGFIX_DEPLOY_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)

**每次调用都读环境变量**，不要在模块级写 ``X = env_int(...)``：模块级只在
import 时求值一次，之后 ``load_env_files()`` 再改环境就不生效了，测试也没法
逐例覆盖。

## ``.env`` 的格式

只支持最朴素的 ``KEY=VALUE``：
- ``#`` 开头是注释；行尾 `` # 注释`` 也算（但引号内的 ``#`` 不算）
- 值可以用单引号或双引号包起来；不加引号时去掉首尾空白
- 不展开 ``$OTHER``、不支持多行值
- **不覆盖已存在的环境变量**（``override=False``）——命令行里 ``BUGFIX_X=1``
  优先于文件，这样临时改一个值不用动文件
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, NamedTuple

__all__ = [
    "ENV_FILENAME",
    "PARAM_SPECS",
    "ParamSpec",
    "env_bool",
    "env_float",
    "env_int",
    "env_str",
    "find_env_file",
    "load_env_file",
    "load_env_files",
    "parse_env_text",
    "targets_overlay_from_env",
    "unknown_env_keys",
]

log = logging.getLogger("bugfix.envfile")

#: 默认的 env 文件名（放仓库根）。已被 .gitignore 排除，仓库里只有 ``.env.example``。
ENV_FILENAME = ".env"


# --------------------------------------------------------------------------
# 参数目录：一处声明，三处复用（读取、校验、生成文档）
# --------------------------------------------------------------------------


class ParamSpec(NamedTuple):
    """一个可运维参数的声明。

    这份目录是「整理参数」的产物本身：新增参数时先写在这里，读取处用对应的
    ``env_*`` helper，文档由它生成，``unknown_env_keys()`` 也靠它判断拼错的键。
    """

    name: str
    kind: str  # str | int | float | bool
    default: Any
    doc: str


PARAM_SPECS: tuple[ParamSpec, ...] = (
    # ---- 部署形态 ----
    ParamSpec("BUGFIX_HOST", "str", "127.0.0.1", "HTTP 监听地址"),
    ParamSpec("BUGFIX_PORT", "int", 8080, "HTTP 监听端口"),
    ParamSpec("BUGFIX_DB", "str", "./bugfix.db", "SQLite 数据库路径"),
    ParamSpec("BUGFIX_DEFINITIONS", "str", "./definitions", "工作流定义（YAML）目录"),
    ParamSpec("BUGFIX_ARTIFACTS", "str", "./artifacts", "产物根目录"),
    ParamSpec("BUGFIX_DEFAULT_DEF", "str", "", "默认工作流定义 id；空则取目录里第一个"),
    ParamSpec("BUGFIX_SCHEDULER_INTERVAL", "float", 5.0, "后台调度心跳间隔秒；<=0 关闭"),
    ParamSpec("BUGFIX_MCP_PATH", "str", "", "MCP 挂载路径；空则不挂载（如 /mcp）"),
    ParamSpec("BUGFIX_LOG_LEVEL", "str", "info", "日志级别"),
    ParamSpec(
        "BUGFIX_REMOTE_DIR",
        "str",
        "",
        "远端落盘目录（抓包、刷机后台日志都写这里）。空 = $HOME/bugfix-logs。"
        "必须落在登录用户自己名下，不要指向 /tmp 或系统目录",
    ),
    # ---- 编译机 ----
    ParamSpec("BUGFIX_BUILD_HOST", "str", "", "编译机地址（prepare_repo/build/collect_diff）"),
    ParamSpec("BUGFIX_BUILD_USER", "str", "", "编译机登录用户"),
    ParamSpec("BUGFIX_BUILD_PORT", "int", 22, "编译机 ssh 端口"),
    ParamSpec("BUGFIX_BUILD_WORKDIR", "str", "", "编译机上的仓库目录"),
    ParamSpec("BUGFIX_BUILD_PASSWORD", "str", "", "编译机密码；留空则走公钥"),
    # ---- 被测设备 ----
    ParamSpec("BUGFIX_DEVICE_HOST", "str", "", "设备默认地址（不写 verify_host 时的回落）"),
    ParamSpec("BUGFIX_DEVICE_USER", "str", "", "设备登录用户"),
    ParamSpec("BUGFIX_DEVICE_PORT", "int", 22, "设备 ssh 端口"),
    ParamSpec("BUGFIX_DEVICE_PASSWORD", "str", "", "设备通用密码（单机型实验室只写这条）"),
    ParamSpec(
        "BUGFIX_DEVICE_LOGIN_SHELL",
        "str",
        "plain",
        "设备 login_shell：plain | login | none（PicOS 必须 plain）",
    ),
    ParamSpec(
        "BUGFIX_DEVICE_CREDENTIALS",
        "str",
        "",
        "按设备名区分的密码，逗号分隔：dut3=pw-b,dut4=pw-b",
    ),
    # ---- 资产库 ----
    ParamSpec(
        "BUGFIX_TOPOLOGY",
        "str",
        "",
        "拓扑库路径；给了它就允许 resolve_device 把设备名换成管理地址",
    ),
    ParamSpec(
        "BUGFIX_TARGETS_OVERLAY",
        "str",
        "",
        "额外的 target 覆盖文件路径（优先级高于 .env 里的 BUGFIX_BUILD_*/DEVICE_*）",
    ),
    # ---- 超时（秒）----
    ParamSpec(
        "BUGFIX_NODE_TIMEOUT_SEC",
        "int",
        1800,
        "节点默认超时；节点自己写了 timeout_sec 时以节点为准",
    ),
    ParamSpec(
        "BUGFIX_BUILD_TIMEOUT_SEC",
        "int",
        21600,
        "编译超时；s5860 从零全量编译实测 2-5 小时，给 6 小时。节点 timeout_sec 优先",
    ),
    ParamSpec(
        "BUGFIX_DEPLOY_TIMEOUT_SEC",
        "int",
        1800,
        "部署/刷机单命令超时；节点 timeout_sec 优先",
    ),
    ParamSpec("BUGFIX_NET_TIMEOUT_SEC", "int", 60, "net.* 单命令超时"),
    ParamSpec("BUGFIX_REPRO_TIMEOUT_SEC", "int", 120, "单条复现命令超时"),
    ParamSpec("BUGFIX_SWITCH_TIMEOUT_SEC", "int", 60, "switch.* 单命令超时"),
    # ---- 重试与等待 ----
    ParamSpec("BUGFIX_MAX_ATTEMPTS", "int", 2, "节点失败最大尝试次数"),
    ParamSpec("BUGFIX_BACKOFF_SEC", "str", "5,30", "重试退避秒数，逗号分隔"),
    ParamSpec("BUGFIX_AGENT_LEASE_SEC", "int", 1800, "agent 任务租约时长"),
    ParamSpec("BUGFIX_DEVICE_LOCK_TTL_SEC", "int", 1800, "设备锁 TTL"),
    ParamSpec(
        "BUGFIX_RUN_LOCK_TTL_SEC",
        "int",
        300,
        "推进租约 TTL；进程被杀后最多这么久，那个 run 就能被别的进程接手",
    ),
    ParamSpec(
        "BUGFIX_RUN_LOCK_WAIT_SEC",
        "int",
        30,
        "交付 agent 结果时最多等多久让正在推进的进程让路；等不到就报错可重试",
    ),
    ParamSpec("BUGFIX_MAX_LEASE_EXPIRIES", "int", 3, "agent 租约最多过期几次"),
    ParamSpec(
        "BUGFIX_MAX_ADVANCE_FAILURES",
        "int",
        3,
        "同一 run 连续推进失败几次后判 FAILED；设为 1 表示一次失败即认命。"
        "这不是重试次数——每次失败本身已经由调度心跳在下一轮自动重试",
    ),
    ParamSpec(
        "BUGFIX_RECONNECT_WAIT_SEC",
        "int",
        300,
        "刷机后每次探测 ssh 的间隔秒（默认 5 分钟）",
    ),
    ParamSpec("BUGFIX_RECONNECT_ATTEMPTS", "int", 6, "刷机后最多探测几次"),
    # ---- 上限 ----
    ParamSpec("BUGFIX_MAX_PICOS_COMMANDS", "int", 200, "switch.picos 单批最大命令数"),
    ParamSpec("BUGFIX_MAX_CAPTURE_SEC", "int", 1800, "抓包最长时长"),
)

#: name -> ParamSpec，避免每次线性查找
_BY_NAME: dict[str, ParamSpec] = {spec.name: spec for spec in PARAM_SPECS}


# --------------------------------------------------------------------------
# .env 解析
# --------------------------------------------------------------------------


def parse_env_text(text: str) -> dict[str, str]:
    """把 ``.env`` 文本解析成字典。不做类型转换，不碰 ``os.environ``。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, _, rest = line.partition("=")
        key = key.strip()
        if not key:
            continue
        result[key] = _parse_value(rest)
    return result


def _parse_value(raw: str) -> str:
    """解析等号右边：去引号、剥行尾注释。"""
    value = raw.strip()
    if not value:
        return ""
    quote = value[0]
    if quote in ("'", '"'):
        end = value.find(quote, 1)
        if end == -1:
            # 引号没闭合：整段当值，不去猜
            return value[1:]
        return value[1:end]
    # 没有引号：行尾 " #" 之后是注释
    hash_at = value.find(" #")
    if hash_at != -1:
        value = value[:hash_at]
    return value.strip()


def load_env_file(path: str | Path, *, override: bool = False) -> dict[str, str]:
    """读取一个 env 文件并写入 ``os.environ``，返回实际生效的键值。

    ``override=False`` 时不覆盖已存在的环境变量——命令行/父进程优先。
    文件不存在返回空 dict（env 文件本来就是可选的）。
    """
    p = Path(path)
    if not p.exists():
        return {}
    if not p.is_file():
        # 目录（或设备文件）不是「没配」：把目录路径当 env 文件传进来，
        # 静默返回空字典会让人以为「文件读了、但里面是空的」。
        raise RuntimeError(f"env 文件读取失败 {p}: 不是一个普通文件")
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        # UnicodeDecodeError 也要接住：Windows 记事本存成 GBK 的 .env 会在这里炸，
        # 报「编码不是 utf-8」比抛一串 traceback 让人去猜强。
        raise RuntimeError(f"env 文件读取失败 {p}: {e}") from e
    parsed = parse_env_text(text)
    applied: dict[str, str] = {}
    for key, value in parsed.items():
        if not override and key in os.environ:
            continue
        os.environ[key] = value
        applied[key] = value
    return applied


def find_env_file(root: str | Path | None = None) -> Path | None:
    """按优先级找一个 env 文件。

    查找顺序：
    1. ``$BUGFIX_ENV_FILE``（显式指定，容器部署最方便）
    2. ``<root>/.env``（默认，root 缺省是当前工作目录）

    找到多个时只认第一个，且打日志说明用的是哪个——两个 env 文件同时生效
    却互不知情，排查起来很痛苦。
    """
    explicit = os.environ.get("BUGFIX_ENV_FILE")
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        # 显式指定却不存在：不能静默忽略，那等于用占位符去连机器
        raise RuntimeError(f"BUGFIX_ENV_FILE 指向的文件不存在: {p}")
    base = Path(root) if root is not None else Path.cwd()
    candidate = base / ENV_FILENAME
    if candidate.is_file():
        return candidate
    return None


def load_env_files(root: str | Path | None = None) -> Path | None:
    """发现并加载 env 文件，返回加载的路径（没找到返回 ``None``）。"""
    path = find_env_file(root)
    if path is None:
        return None
    applied = load_env_file(path)
    masked = ", ".join(sorted(applied)) if applied else "(无新增，全部已由环境提供)"
    log.info("已加载 env 文件 %s；生效项: %s", path, masked)
    return path


# --------------------------------------------------------------------------
# 类型化读取（每次调用都读 os.environ，不要在模块级缓存）
# --------------------------------------------------------------------------


def env_str(name: str, default: str = "") -> str:
    """读字符串。空字符串视为「没配」，回落 default。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw


def env_int(name: str, default: int) -> int:
    """读整数。解析失败回落 default 并告警——不因为一个手滑的值让整条流水挂掉。"""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        log.warning("%s=%r 不是数字，用默认值 %s", name, raw, default)
        return default


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("%s=%r 不是数字，用默认值 %s", name, raw, default)
        return default


_TRUE = frozenset({"1", "true", "yes", "on", "y"})
_FALSE = frozenset({"0", "false", "no", "off", "n"})


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    token = raw.strip().lower()
    if token in _TRUE:
        return True
    if token in _FALSE:
        return False
    log.warning("%s=%r 不是布尔值，用默认值 %s", name, raw, default)
    return default


def env_int_list(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    """读逗号分隔的整数列表（``BUGFIX_BACKOFF_SEC=5,30``）。"""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    parts: list[int] = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            parts.append(int(float(chunk)))
        except (TypeError, ValueError):
            log.warning("%s=%r 里有非数字项，整项忽略", name, chunk)
    return tuple(parts) if parts else default


# --------------------------------------------------------------------------
# 从 env 生成 targets 覆盖
# --------------------------------------------------------------------------


def targets_overlay_from_env() -> dict[str, Any]:
    """把 ``BUGFIX_BUILD_*`` / ``BUGFIX_DEVICE_*`` 拼成 target 覆盖结构。

    返回的形状与 ``targets.local.yaml`` 完全一致，所以可以直接喂给
    ``Runtime(targets_overlay=...)`` 或 ``load_workflow_def(overlay=...)``。

    只输出**配了值**的字段：没配 ``BUGFIX_BUILD_HOST`` 就不产生
    ``code_linux`` 那一项，定义里的占位符继续生效。这一点很重要——空字符串
    如果当成「覆盖成空」，会把 host 清掉，然后连到 ````
    这种地方去。

    ``BUGFIX_DEVICE_CREDENTIALS`` 解析成 ``{"dut3": {"password": "..."}}``，
    格式与 ``extra.device_credentials`` 一致。
    """
    targets: dict[str, Any] = {}

    build: dict[str, Any] = {}
    build_extra: dict[str, Any] = {}
    if (v := env_str("BUGFIX_BUILD_HOST")):
        build["host"] = v
    if (v := env_str("BUGFIX_BUILD_USER")):
        build["user"] = v
    if (v := os.environ.get("BUGFIX_BUILD_PORT")):
        build["port"] = env_int("BUGFIX_BUILD_PORT", 22)
    if (v := env_str("BUGFIX_BUILD_WORKDIR")):
        build["workdir"] = v
    if (v := os.environ.get("BUGFIX_BUILD_PASSWORD")):
        build_extra["password"] = v
    if build_extra:
        build["extra"] = build_extra
    if build:
        targets["code_linux"] = build

    device: dict[str, Any] = {}
    device_extra: dict[str, Any] = {}
    if (v := env_str("BUGFIX_DEVICE_HOST")):
        device["host"] = v
    if (v := env_str("BUGFIX_DEVICE_USER")):
        device["user"] = v
    if (v := os.environ.get("BUGFIX_DEVICE_PORT")):
        device["port"] = env_int("BUGFIX_DEVICE_PORT", 22)
    if (v := env_str("BUGFIX_DEVICE_LOGIN_SHELL")):
        device_extra["login_shell"] = v
    if (v := os.environ.get("BUGFIX_DEVICE_PASSWORD")):
        device_extra["password"] = v
    if (v := env_str("BUGFIX_DEVICE_CREDENTIALS")):
        creds = _parse_credentials(v)
        if creds:
            device_extra["device_credentials"] = creds
    if device_extra:
        device["extra"] = device_extra
    if device:
        targets["device_picos"] = device

    return {"targets": targets} if targets else {}


def _parse_credentials(raw: str) -> dict[str, dict[str, str]]:
    """解析 ``dut3=pw-b,dut4=pw-b``。

    也接受 ``dut3=admin:pw-b`` 这种带用户名的写法——有些实验室设备账号
    并不统一。格式错了只跳过那一项并告警，不整批失败（少一台的凭据，比整个
    部署起不来好排查）。
    """
    creds: dict[str, dict[str, str]] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, sep, value = chunk.partition("=")
        name = name.strip()
        if not sep or not name:
            log.warning("BUGFIX_DEVICE_CREDENTIALS 里的 %r 不是 name=password，已忽略", chunk)
            continue
        value = value.strip()
        if ":" in value:
            user, _, password = value.partition(":")
            patch = {"user": user.strip(), "password": password.strip()}
        else:
            patch = {"password": value}
        creds[name] = patch
    return creds


def unknown_env_keys() -> list[str]:
    """列出环境里看着像本平台的键、但不在参数目录里的。

    用途：拼错 ``BUGFIX_DEPLY_TIMEOUT_SEC`` 时，没有任何代码读它，配置会静默
    不生效。启动时告警一次，比事后对着「为什么超时还是 1800」查半天划算。
    """
    known = set(_BY_NAME)
    # 这几个不在目录里但合法：
    #   BUGFIX_ENV_FILE      —— 引导用，指定 env 文件本身的位置；
    #   BUGFIX_ASKPASS_SECRET / BUGFIX_SCP_PASS —— 传输层内部使用，只注入子进程，
    #   正常不会出现在本进程环境里，但用户 ssh 进来手工调试时可能带进来。
    known.update({"BUGFIX_ENV_FILE", "BUGFIX_ASKPASS_SECRET", "BUGFIX_SCP_PASS"})
    # 注意：``BUGFIX_DEVICE_PASSWORD_DUT3`` 这种「按设备展开」的写法不生效
    # （读的是 BUGFIX_DEVICE_CREDENTIALS），必须照实报出来——把它当合法而
    # 悄悄忽略，用户会以为已经配好了某台设备的密码。
    return sorted(k for k in os.environ if k.startswith("BUGFIX_") and k not in known)
