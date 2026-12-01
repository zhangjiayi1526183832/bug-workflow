"""设备资产库能力：``inventory.load`` / ``inventory.get`` / ``inventory.find`` /
``inventory.for_arch`` / ``inventory.validate``。

设计依据：``docs/V2_ARCH_ISOLATION_PLAN.md`` §3（``arch`` / ``topo`` 契约草案、
§3.2 决定 C「第一版只做设备列表，后续结构化到端口↔链路」、§3.4「平台只校验
一致性、不替调用方拼路径」）、``docs/TEAM_SPEC.md`` §2/§3（能力契约与 8 条硬性
规则）、``bugfix/capabilities/intake.py``（结构化输入归一化范式）。

这个模块解决的是**「机器信息在哪儿、叫什么、能不能用」**这件事。工作流里
``deploy.run`` / ``test.run`` / ``repro.run`` 都要连一台具体设备，而设备标识来自
人写的拓扑说明——人写的东西会错、会漏、会改名。如果在部署到一半才发现
``mgmt_ip`` 打错一位，代价是一次真实的配置下发。所以这里把「拓扑清单」变成
一份可校验、可查询、可快照的资产库，在**任何连接发生之前**把引用完整性钉死。

## 数据格式：YAML 优先，JSON 同等接受

拓扑由人手工编写，YAML 允许注释、少标点，改一行不会牵动整块缩进；同一份
加载器也接受 JSON，因为第二期的「图片/文档转结构化」与其它工具链输出天然是
JSON，不应该强迫中间加一道格式转换。**两者解出来是同一个 dict，之后的校验、
查询、快照完全共用一条路径**——格式只影响解码，不影响语义。文件按后缀
（``.yaml`` / ``.yml`` / ``.json``）选解码器，无后缀或其它后缀时按首个非空白
字符嗅探（``{`` / ``[`` 当 JSON，否则当 YAML）。YAML 一律走 ``yaml.safe_load``，
不使用 ``load``：拓扑是外部输入，不能允许 ``!!python/object`` 这类构造器。

## 端口引用：结构化 ``{device, port}``，不用 ``"SW1:eth1/1"``

字符串形式看起来省事，但**分隔符会和端口名本身冲突**：Junos 风格的通道化
端口就是 ``xe-0/0/0:0``，PicOS 拆分局端口也有带 ``:`` 的写法，一旦端口里出现
``:``，``"设备:端口"`` 的切分就不再唯一，而切错的结果是「校验通过但连错机器」，
比直接报错危险得多。结构化端点还让错误路径天然精确到 ``links[2].b.port``，
不需要在解析字符串后再反推字段位置。代价是手写时多几个字符，用示例文件
（``examples/lab_topology.example.yaml``）兜住即可。

## 端口简写：``ge1`` 就是 ``ge-1/1/1``

拓扑图（以及写拓扑的人）习惯用面板上的简写：``ge1``、``te24``、``xe2``。交换机
CLI 要的却是**带插槽层次的全名**：``ge-1/1/1``、``te-1/1/24``、``xe-1/1/2``。
两套写法指同一个物理口，但在字符串比较里是两个东西。如果直接把简写丢进校验
和下游命令，会出两种事故：校验报「端口未声明」（人明明写了），以及
``deploy`` / ``net.exec`` 把 ``ge1`` 原样敲进 CLI 换来 "interface not found"。

所以这里加一层显式的**端口名折叠**：

- ``port_cli_name(port)``：简写 → CLI 全名（``ge1`` → ``ge-1/1/1``）。认不出的
  写法返回 ``None``，**绝不猜**。
- ``canonical_port(port)``：两种写法折叠成同一个比较键。校验「端口是否声明」、
  「同一端口是否出现在两条链路」都按它比对，所以 ``ge5`` 与 ``ge-1/1/5`` 不会
  被当成两个口。
- 归一化后的端点带 ``port_cli``（链路里）与 ``ports_cli``（设备上），下游命令
  直接取用，不必自己再展开一遍。

折叠只对以太网家族（``ge`` / ``te`` / ``xe`` / ``et``）生效，且默认
``unit=1`` / ``slot=1``——实验室这批 1U 48 口机器确实都在这两个号上。机箱式
设备（端口在 ``ge-1/2/…``）用设备级 ``port_notation: {unit: 1, slot: 2}`` 显式
声明。没有声明就按 1/1 解释，**但一旦简写撞上全名就记 warning**，把人叫回来
确认这个假设——悄悄按 1/1 折叠，正是「校验通过却下错口」的来源。

``mgmt0``、``eth1/1`` 这类已经是完整写法的端口不参与折叠（把 ``mgmt0`` 折成
``mgmt-1/1/0`` 只会凭空造出一个不存在的名字）。

## 拓扑快照：为什么每次加载都要存

topo 会变（V2 §3.2 决定 C）。一份报告在三个月后被人翻出来问「当时到底是哪几台
机器」，只有两种答案可信：指向一个不可变的快照，或者没有答案。所以
``inventory.load`` 每次成功都 ``save_text`` 一份 ``topology_snapshot.json``，
里面带 ``topology_id``（规范化内容的 sha256）、可选的 ``version``、源文件路径与
源文件 sha256、加载时间与逐设备/逐链路明细。``version`` 是**人给的标签**，
``topology_id`` 是**内容指纹**；两者都要，因为人在 ``version`` 上是会偷懒的
（改了忘改版本号），而指纹不会撒谎。

## 错误分类（边界刻意划清）

| 错误码 | 含义 | 边界 |
| --- | --- | --- |
| ``TOPO_NOT_FOUND`` | 文件不存在、是目录、读不出来 | 「拿不到这份文档」 |
| ``TOPO_MALFORMED`` | 不是合法 YAML/JSON，或**结构/类型**不对（根不是对象、``devices`` 不是列表、设备条目不是对象、``name``/``arch`` 缺失、字段类型是 dict/list 而要求标量） | 「文档的形状不对」 |
| ``TOPO_INVALID`` | **值/引用/唯一性**问题（``arch`` 不在枚举、``mgmt_ip`` 不是合法 IPv4、设备名重复、管理地址重复、链路引用了不存在的设备、端口没在该设备 ``ports`` 里声明） | 「形状对，但内容自相矛盾」 |
| ``DEVICE_NOT_FOUND`` | 精确查不到某台设备 | 只由 ``inventory.get`` 抛 |
| ``ARCH_NOT_AVAILABLE`` | 没有任何设备满足 ``arch``（叠加 role/tags/mgmt_ip 过滤后） | 只由 ``inventory.for_arch`` 抛 |
| ``BAD_PARAMS`` | 调用方没给拓扑来源、``for_arch`` 没给 ``arch`` 等 | 参数层，不是拓扑层 |

``TOPO_MALFORMED`` 与 ``TOPO_INVALID`` 的分界必须稳定，否则调用方无法决定
「该去改格式还是改内容」。这里的分界是：**类型/缺键 → MALFORMED；值/引用 →
INVALID**。每条错误都带具体字段路径（``devices[2].mgmt_ip``），不允许只说
「拓扑无效」——人拿到「拓扑无效」只能整份重看，拿到路径才能一行改完。

## 弱校验只说 warning，不阻塞

V2 §3.4 定调「平台只校验一致性，不替调用方拼路径」。顺着这个调子，凡是
「看起来可疑但可能是真的」的一致性检查都只记 ``warnings``：机型名里的架构
暗示与 ``arch`` 不一致、同机型设备声明了不同 ``arch``、管理地址跨多个 /24
网段、同一物理端口出现在两条链路里、设备自己连自己。这些不改变 ``ok``，
因为实验室里确实存在双管理网段、临时借用的机器、以及机型字符串写错但机器
能用的历史遗留。把它们做成硬错误，只会让人学会「改不动就删拓扑」。

## 第二期：动态运行态（占用过滤已落地，其余未实现）

第一期只有静态事实：这台机器**是什么**。用户要的下一个问题是「这台机器**现在
能不能用**、是谁在用、在跑哪个任务」。其中「能不能用」已经落地（见 §2），
「被谁占着、在跑什么任务」的细粒度视图仍未实现。

### 1. 数据源必须是平台自己的 ``device_lock`` 表，不是去设备上探测

``bugfix/db/store.py`` 已有权威实现：``acquire_device`` / ``renew_device`` /
``release_device`` / ``sweep_expired_locks``，表结构见
``bugfix/db/schema.sql:111-119``（``device_lock(device_id, run_id, node_run_id,
acquired_at, expires_at)``）。理由：

- **锁是平台自己的事实，探测只是对现实的猜测。** 「有没有人在用」的正确答案
  是「谁持有租约」；去设备上 ``show users`` 或试连 ssh，得到的是「此刻有没有
  人连着」，既看不到「已抢锁但还没登录」的窗口，也分不清「另一个 run 在跑
  回归」和「同事手工登录看日志」。
- **探测有延迟和歧义。** 一次 ssh 探测要秒级，长任务里反复探测会把设备管理面
  压出噪声；探测失败既可能是「设备空闲但网络抖动」，也可能是「设备被占用但
  拒绝新会话」，无法二值化。
- **租约带过期时间，天然能表达「占用到什么时候」**（``expires_at``），这正是
  用户问的「被占用多久」。探测给不出这个。

### 2. 本能力**不直接读数据库**，靠引擎注入的只读视图

``docs/TEAM_SPEC.md`` §3 硬性规则 2「不写数据库」，读也一样：能力层只返回
``CapabilityResult``，状态由引擎注入的 ``CapabilityContext`` 或调用方传入。

**这条通道现已就绪**（lead 侧实现，``bugfix/engine/engine.py`` 在节点执行前查一次
``device_lock`` 并把结果放进 ``ctx.context["device_locks"]``，不暴露 store 句柄）。
本模块通过 ``locked_devices(ctx)`` 消费它，形态是
``{device_id: {run_id, node_run_id, acquired_at, expires_at}}``。

三条必须守住的边界（每一条都有对应用例）：

- **键只 ``strip()``、不 ``casefold()``**。引擎存键用 ``str(params["device"]).strip()``，
  单方面小写化会让「明明被占着」查成「空闲」——那是假安全，比不查更危险。
- **同 run 持锁不算冲突**。本节点自己（和同 run 前序节点）的锁也在表里，判据是
  ``entry["run_id"] != ctx.run_id``；否则节点会把自己的机器当成别人的。
- **拿不到快照时行为完全不变**。引擎外直接调用没有这个键，此时
  ``locked_devices()`` 返回空表——「不知道占用情况」不等于「都空闲」，所以降级
  行为必须是「和没有这个特性时一模一样」，而不是报错。
- **全被他人占着时报 ``ALL_LOCKED``，不是 ``ARCH_NOT_AVAILABLE``**。
  前者处置是「等别人跑完」，后者是「换架构/加机器」；混成一个码，人会去加机器
  而其实只要等十分钟。

仍未落地的动态能力（等下一次迭代）：查询「某台机器被谁占着、在跑哪个节点」的
单点视图、以及 ``device_lock`` 的历史占用统计。这两项同样只需要扩注入点，
不需要本模块碰数据库。

### 3. 「topo 图片自动转成 agent 可读信息」

可行路径有三条，按「可信度 / 成本」排序：

1. **文本优先（最可信，成本最低）**：让拓扑以 Mermaid / DOT / YAML 形式存在于
   版本库里，图片只是渲染产物。此时「图片转信息」退化成「读源文件」，走本模块
   的正常校验即可。**首选**，因为结构是权威的，不存在视觉误读。
2. **``archify`` 类工具**：把拓扑描述渲染成可探索的 HTML/图，同时也接受
   Mermaid 输入。它解决的是「给人看」，不解决「给 agent 读」；但它产出的
   Mermaid/DOT 文本可以作为上面第 1 条的中间表示。
3. **视觉模型读图后产出结构化 JSON**：把图片交给多模态模型，要求它按本模块
   的 schema 输出 ``{devices: [...], links: [...]}``，再走 ``inventory.validate``。

**红线（第 3 条必须写清）**：图片转出来的结构**必须过本模块的引用完整性校验
才能进资产库，不能直接信任模型输出**。视觉模型对端口编号（``eth1/1`` 与
``eth1/10``）、``arch`` 枚举、管理地址末位数字的误读是常态，而这些字段恰好是
「连哪台机器、下哪个架构的包」的决定项。所以第二期的正确形态是
**「模型产出 → ``inventory.validate`` → 人工确认差异 → 才落库」**，而不是
「模型产出即资产库」。本模块的 ``inventory.validate`` 就是为这个闸门准备的：
它不需要快照、不写库，只回答「这份结构能不能进库，不能的话哪一行有问题」。
"""

from __future__ import annotations

import difflib
import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..contracts import CapabilityContext, CapabilityResult, EvidenceType
from ..engine.expr import ExprError, resolve_path
from .registry import BaseCapability, register

__all__ = [
    "ALL_LOCKED",
    "ARCH_ENUM",
    "ARCH_NOT_AVAILABLE",
    "BAD_PARAMS",
    "DEVICE_NOT_FOUND",
    "InventoryFindCap",
    "InventoryForArchCap",
    "InventoryGetCap",
    "InventoryLoadCap",
    "InventoryValidateCap",
    "Issue",
    "SCHEMA_ID",
    "SNAPSHOT_FILENAME",
    "TOPO_INVALID",
    "TOPO_MALFORMED",
    "TOPO_NOT_FOUND",
    "TopologyFailure",
    "canonical_port",
    "load_document",
    "locked_devices",
    "model_arch_hint",
    "normalize_topology",
    "parse_port_notation",
    "port_cli_name",
    "topology_id_of",
]

#: 架构枚举。与 ``docs/V2_ARCH_ISOLATION_PLAN.md`` §3.1 的 ``arch`` 枚举一致。
#:
#: 注意 ``x86h`` 并不是一个 CPU 指令集，而是 PicOS 的 x86 高端平台变体
#: （V2 方案 §4.1 把它与 x86 并列，是因为构建脚本按平台名分派工具链）。
#: 本模块沿用文档的枚举，但在弱校验里把 ``x86`` / ``x86h`` 都归到 x86 家族，
#: 避免把「同一个 CPU 架构的两个平台」误报成不一致。
ARCH_ENUM: tuple[str, ...] = ("x86", "x86h", "arm", "mips")

#: 规范化结构的 schema 标识，写进快照，便于以后演进时区分版本。
SCHEMA_ID = "bugfix.inventory.topology/1"

#: 快照文件名。报告要能引用「当时是哪个 topo」，名字固定才可被机器找到。
SNAPSHOT_FILENAME = "topology_snapshot.json"

#: 校验失败时落盘的问题清单（与快照分开，避免「坏拓扑也生成快照」的误解）。
ERRORS_FILENAME = "topology_errors.json"

TOPO_NOT_FOUND = "TOPO_NOT_FOUND"
TOPO_MALFORMED = "TOPO_MALFORMED"
TOPO_INVALID = "TOPO_INVALID"
DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
ARCH_NOT_AVAILABLE = "ARCH_NOT_AVAILABLE"
ALL_LOCKED = "ALL_LOCKED"
BAD_PARAMS = "BAD_PARAMS"

#: 设备条目里允许出现的键；未识别的键原样收进 ``device["extra"]`` 之外的
#: ``_unrecognized``，避免别的团队加字段时被静默丢弃（与 intake 的处理一致）。
_DEVICE_KEYS = frozenset(
    {
        "name",
        "arch",
        "model",
        "mgmt_ip",
        "console",
        "os_version",
        "role",
        "site",
        "rack",
        "u",
        "tags",
        "ports",
        "port_notation",
        "extra",
    }
)

#: 设备上的文本字段（标量一律转字符串，dict/list 报 MALFORMED）。
_DEVICE_TEXT_FIELDS = ("model", "console", "os_version", "role", "site", "rack", "u")

#: 链路端点上允许的键。
_ENDPOINT_KEYS = frozenset({"device", "port"})

#: 机型/架构弱校验用的提示词。顺序敏感：先长后短，否则 ``x86h`` 会被 ``x86`` 抢走。
_ARCH_HINTS: tuple[tuple[str, str], ...] = (
    ("x86h", "x86h"),
    ("aarch64", "arm"),
    ("arm64", "arm"),
    ("x86_64", "x86"),
    ("x86-64", "x86"),
    ("x86", "x86"),
    ("arm", "arm"),
    ("mips", "mips"),
)

#: 参与简写折叠的以太网家族前缀。
#:
#: 只收这些，是因为它们的 CLI 全名形状一致（``<家族>-<unit>/<slot>/<port>``）。
#: ``mgmt0`` / ``lo0`` / ``vlan100`` 这类是逻辑口，CLI 里就叫这个名字，折了反而
#: 造出不存在的接口名。
_ETH_FAMILIES: tuple[str, ...] = ("ge", "te", "xe", "et")

#: 简写端口：家族前缀 + 纯数字，例如 ``ge1``、``te24``、``xe2``。
#: 无插槽层次，靠设备级 ``port_notation`` 补 ``unit`` / ``slot``。
_PORT_SHORT_RE = re.compile(r"^(?P<family>[a-z]{2,3})(?P<index>\d+)$", re.IGNORECASE)

#: 已是 CLI 全名的端口：``ge-1/1/1``。用于判断「这个口不用折叠」。
_PORT_CLI_RE = re.compile(
    r"^(?P<family>[a-z]{2,3})-(?P<unit>\d+)/(?P<slot>\d+)/(?P<index>\d+)$",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------
# 错误与诊断
# --------------------------------------------------------------------------


class TopologyFailure(Exception):
    """拓扑层面的一次性失败，携带错误码与结构化明细。

    用异常而不是返回值，是为了让「加载 → 校验 → 查询」这条链上的每个能力
    都不必在中间层反复判空；异常只在能力边界被捕获并转成 ``CapabilityResult``
    （TEAM_SPEC §3.5：不吞异常，但要转成结构化失败）。
    """

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def to_result(self) -> CapabilityResult:
        # retryable 恒为 False：拓扑写错不会因为重试而变对，重试只会浪费一次
        # 真实的下发/连接窗口。
        #
        # 注意：summary 直接取 message。``CapabilityResult.failure`` 没有
        # ``summary`` 形参（多传的会进 details），所以这里传 message 即可。
        return CapabilityResult.failure(
            self.code,
            self.message,
            retryable=False,
            **self.details,
        )


@dataclass(frozen=True)
class Issue:
    """一条校验问题。

    ``path`` 是**可定位到具体字段的路径**（``devices[2].mgmt_ip``）。这是本模块
    对使用者最重要的输出：没有路径的「拓扑无效」等于让人从头再读一遍。
    """

    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


#: warning 用固定 code ``WARN`` 与 error 区分；两者结构相同，便于一起落盘。
WARN_CODE = "WARN"


def _warn(path: str, message: str) -> Issue:
    return Issue(WARN_CODE, path, message)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _text(value: Any) -> tuple[str | None, bool]:
    """把标量规范化成去空白文本；返回 ``(文本, 是否可接受)``。

    ``bool`` 是 ``int`` 的子类，先判掉，否则 ``True`` 会变成 ``"1"`` 这种
    让人莫名其妙的字段值。
    """
    if value is None:
        return None, True
    if isinstance(value, str):
        text = value.strip()
        return (text or None), True
    if isinstance(value, bool):
        return ("true" if value else "false"), True
    if isinstance(value, (int, float)):
        return str(value), True
    return None, False


def _as_list(value: Any) -> tuple[list[str] | None, bool]:
    """把 ``tags`` / ``ports`` 规范化成字符串列表。

    容忍单个字符串（``tags: dut``）——手写 YAML 时很常见，硬要求列表只会
    逼人写方括号。dict 属于「结构不对」，返回不可接受。
    """
    if value is None:
        return [], True
    if isinstance(value, str):
        text = value.strip()
        return ([text] if text else []), True
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            text, ok = _text(item)
            if not ok or text is None:
                return None, False
            out.append(text)
        return out, True
    return None, False


def model_arch_hint(model: str | None) -> str | None:
    """从机型字符串里猜架构，仅用于弱校验（返回 ``None`` 表示看不出）。"""
    if not model:
        return None
    lowered = model.lower()
    for token, arch in _ARCH_HINTS:
        if token in lowered:
            return arch
    return None


def parse_port_notation(raw: Any) -> dict[str, int]:
    """解析设备级 ``port_notation``（``unit`` / ``slot``），缺省 1/1。

    这两个号决定「面板简写的第 N 个口落在哪个插槽」。1U 固定盒式设备都是
    ``ge-1/1/N``，但机箱式的第一块板卡可能在 slot 2；补不上这两个号，简写
    就没有唯一解。全部缺省成 1，是为了让最常见的那批机器不写也能用。
    """
    notation = {"unit": 1, "slot": 1}
    if raw is None:
        return notation
    if not isinstance(raw, dict):
        return notation
    for key in ("unit", "slot"):
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value > 0:
            notation[key] = value
    return notation


def port_cli_name(port: str, notation: dict[str, int] | None = None) -> str | None:
    """把面板简写展开成 CLI 全名；**认不出就返回 ``None``，不猜**。

    ``ge1`` → ``ge-1/1/1``，``te24`` → ``te-1/1/24``。已经是全名
    （``ge-1/1/1``）的原样返回，避免二次折叠。非以太网家族（``mgmt0``、
    ``eth1/1``、``vlan100``）一律返回 ``None``——它们不需要折叠，调用方据此
    判断「这不是简写」。
    """
    text = port.strip()
    if not text:
        return None
    full = _PORT_CLI_RE.match(text)
    if full:
        return text
    short = _PORT_SHORT_RE.match(text)
    if not short:
        return None
    family = short.group("family").lower()
    if family not in _ETH_FAMILIES:
        return None
    base = notation or {"unit": 1, "slot": 1}
    return f"{family}-{base['unit']}/{base['slot']}/{int(short.group('index'))}"


def canonical_port(port: str, notation: dict[str, int] | None = None) -> str:
    """折叠成比较键：``ge5`` 与 ``ge-1/1/5`` 必须相等。

    校验「端口是否声明」和「同一口是否被两条链路占用」都按这个键比对。不用
    它的话，拓扑里写简写、设备 ``ports`` 里写全名会被误判成「未声明端口」，
    而人明明写的是同一个口。

    折叠不了的口（``mgmt0``）退化成小写去空白后的原样文本，保证比较仍然稳定。
    """
    cli = port_cli_name(port, notation)
    if cli is None:
        return port.strip().casefold()
    return cli.casefold()


def topology_id_of(topology: dict[str, Any]) -> str:
    """规范化内容的 sha256。

    用 ``sort_keys=True`` + 紧凑分隔符，保证「同内容不同书写顺序」得到同一个
    指纹——否则 YAML 里挪一行设备顺序就会让指纹乱跳，快照也就失去比对意义。
    """
    canonical = json.dumps(
        topology, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# --------------------------------------------------------------------------
# 解码：文件 / 内联 dict → Python 对象
# --------------------------------------------------------------------------


def _decode(text: str, fmt: str, label: str) -> Any:
    if fmt == "json":
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise TopologyFailure(
                TOPO_MALFORMED,
                f"JSON 解析失败（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}",
                source=label,
            ) from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"（第 {mark.line + 1} 行第 {mark.column + 1} 列）" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise TopologyFailure(
            TOPO_MALFORMED, f"YAML 解析失败{where}：{problem}", source=label
        ) from exc


def _detect_format(path: Path, text: str) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "json"
    if suffix in (".yaml", ".yml"):
        return "yaml"
    # 无后缀/其它后缀：按首个非空白字符嗅探。JSON 一定是对象或数组开头，
    # YAML 也可能是，但那种情况下用 yaml 解也不会错（YAML 是 JSON 的超集）。
    head = text.lstrip()[:1]
    return "json" if head in ("{", "[") else "yaml"


def load_document(path: Path) -> tuple[Any, dict[str, Any]]:
    """读文件并解码，返回 ``(原始对象, 源信息)``。

    源信息（路径 / sha256 / 格式）会进快照：报告要能回答「这份资产库是从哪个
    文件、哪一版加载的」。
    """
    if not path.exists():
        raise TopologyFailure(
            TOPO_NOT_FOUND,
            f"拓扑文件不存在: {path}；需要补充：确认路径，或由调用方把拓扑内容"
            f"直接以 dict 传入 params.topology",
            source=str(path),
        )
    if not path.is_file():
        raise TopologyFailure(
            TOPO_NOT_FOUND, f"拓扑路径不是文件: {path}", source=str(path)
        )
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise TopologyFailure(
            TOPO_NOT_FOUND, f"拓扑文件无法读取: {path}（{exc}）", source=str(path)
        ) from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TopologyFailure(
            TOPO_MALFORMED,
            f"拓扑文件不是 UTF-8 文本: {path}（字节偏移 {exc.start}）",
            source=str(path),
        ) from exc

    fmt = _detect_format(path, text)
    document = _decode(text, fmt, str(path))
    return document, {
        "kind": "file",
        "path": str(path),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "format": fmt,
        "bytes": len(raw_bytes),
    }


def _prescan_links(raw: Any, issues: list[Issue]) -> None:
    """在 ``devices`` 解析失败时，也尽量对 ``links`` 给出结构级诊断。

    单独抽出来是因为：``devices`` 整个不是列表时，如果直接返回，使用者就
    看不到「链路也写错了」，需要来回两轮。
    """
    if not isinstance(raw, dict):
        return
    links = raw.get("links")
    if links is None:
        return
    if not isinstance(links, list):
        issues.append(
            Issue(TOPO_MALFORMED, "links", f"links 必须是列表，实际是 {type(links).__name__}")
        )
        return
    for idx, link in enumerate(links):
        if not isinstance(link, dict):
            issues.append(
                Issue(
                    TOPO_MALFORMED,
                    f"links[{idx}]",
                    f"链路条目必须是对象，实际是 {type(link).__name__}",
                )
            )


# --------------------------------------------------------------------------
# 归一化 + 校验
# --------------------------------------------------------------------------


def _parse_device(
    item: Any, idx: int, issues: list[Issue]
) -> dict[str, Any] | None:
    path = f"devices[{idx}]"
    if not isinstance(item, dict):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                path,
                f"设备条目必须是对象，实际是 {type(item).__name__}；"
                f"字符串列表形式（V2 §3.1 的占位写法）请先转成结构化设备",
            )
        )
        return None

    name, name_ok = _text(item.get("name"))
    if not name_ok:
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.name", "name 必须是字符串，不能是对象或列表")
        )
        return None
    if not name:
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.name", "设备必须提供非空 name（设备标识）")
        )
        return None

    arch, arch_ok = _text(item.get("arch"))
    if not arch_ok:
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.arch", "arch 必须是字符串，不能是对象或列表")
        )
        return None
    if not arch:
        issues.append(
            Issue(
                TOPO_MALFORMED,
                f"{path}.arch",
                f"设备 {name!r} 缺少 arch；需要补充：x86/x86h/arm/mips 之一",
            )
        )
        return None
    if arch not in ARCH_ENUM:
        issues.append(
            Issue(
                TOPO_INVALID,
                f"{path}.arch",
                f"arch {arch!r} 不在 {list(ARCH_ENUM)} 中",
            )
        )

    device: dict[str, Any] = {"name": name, "arch": arch}

    for field in _DEVICE_TEXT_FIELDS:
        value, ok = _text(item.get(field))
        if not ok:
            issues.append(
                Issue(
                    TOPO_MALFORMED,
                    f"{path}.{field}",
                    f"{field} 必须是标量文本，不能是 {type(item.get(field)).__name__}",
                )
            )
            continue
        device[field] = value

    tags, tags_ok = _as_list(item.get("tags"))
    if not tags_ok:
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.tags", "tags 必须是字符串或字符串列表")
        )
        tags = []
    device["tags"] = tags

    ports, ports_ok = _as_list(item.get("ports"))
    if not ports_ok:
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.ports", "ports 必须是字符串或字符串列表")
        )
        ports = []
    device["ports"] = ports

    # 面板简写靠这两个号才能唯一展开（见模块 docstring「端口简写」一节）。
    # 声明了却不是对象属于「形状不对」，按本模块的边界规则报 MALFORMED；
    # 干脆不写则走 1/1 缺省，不算错——绝大多数 1U 机器确实不用写。
    raw_notation = item.get("port_notation")
    if raw_notation is not None and not isinstance(raw_notation, dict):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                f"{path}.port_notation",
                "port_notation 必须是对象（例如 {unit: 1, slot: 1}）",
            )
        )
        raw_notation = None
    notation = parse_port_notation(raw_notation)
    device["port_notation"] = dict(notation)
    # 记住「人有没有显式声明过」：没声明就只能按 1/1 假设，而假设需要一条
    # warning 让人知道（见 _weak_checks 第 6 条）。
    device["port_notation_declared"] = raw_notation is not None
    # 逐口展开一次并缓存：下游（链接端点、deploy 命令）直接取用，不必各自
    # 重算，也避免两处折叠规则漂移。
    device["ports_cli"] = {
        port: (port_cli_name(port, notation) or port) for port in ports
    }

    extra = item.get("extra")
    if extra is not None and not isinstance(extra, dict):
        issues.append(
            Issue(TOPO_MALFORMED, f"{path}.extra", "extra 必须是对象（映射）")
        )
        extra = None
    device["extra"] = dict(extra or {})

    unknown = {k: v for k, v in item.items() if k not in _DEVICE_KEYS}
    if unknown:
        # 别的团队可能加了自定义键（例如 ``serial``）。保留但不参与校验，
        # 与 schema 的 additionalProperties: true 精神一致。
        device["_unrecognized"] = unknown

    # 管理地址：格式与唯一性都是硬校验（§3 要求）。IPv6 暂不支持，明确说清楚，
    # 不要让人猜「为什么我的地址不合法」。
    mgmt_ip, ip_ok = _text(item.get("mgmt_ip"))
    if not ip_ok:
        issues.append(
            Issue(
                TOPO_MALFORMED,
                f"{path}.mgmt_ip",
                "mgmt_ip 必须是字符串，不能是对象或列表",
            )
        )
        device["mgmt_ip"] = None
    elif mgmt_ip is None:
        device["mgmt_ip"] = None
    else:
        try:
            parsed = ipaddress.ip_address(mgmt_ip)
        except ValueError:
            issues.append(
                Issue(
                    TOPO_INVALID,
                    f"{path}.mgmt_ip",
                    f"不是合法 IPv4: {mgmt_ip!r}",
                )
            )
            device["mgmt_ip"] = mgmt_ip
        else:
            if parsed.version != 4:
                issues.append(
                    Issue(
                        TOPO_INVALID,
                        f"{path}.mgmt_ip",
                        f"目前只接受 IPv4 管理地址，收到 IPv6: {mgmt_ip!r}",
                    )
                )
            device["mgmt_ip"] = mgmt_ip

    return device


def _parse_endpoint(
    link: dict[str, Any],
    side: str,
    idx: int,
    issues: list[Issue],
) -> dict[str, str] | None:
    base = f"links[{idx}].{side}"
    raw = link.get(side)
    if raw is None:
        issues.append(
            Issue(
                TOPO_MALFORMED,
                base,
                f"链路缺少 {side} 端点；需要补充：{{{side}: {{device, port}}}}",
            )
        )
        return None
    if isinstance(raw, str):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                base,
                f"端点不接受字符串形式 {raw!r}；请写成 {{device: ..., port: ...}}"
                f"（理由：端口名本身可能含 ':'，见模块 docstring）",
            )
        )
        return None
    if not isinstance(raw, dict):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                base,
                f"端点必须是对象，实际是 {type(raw).__name__}",
            )
        )
        return None

    unknown = {k: v for k, v in raw.items() if k not in _ENDPOINT_KEYS}
    if unknown:
        issues.append(
            Issue(
                TOPO_MALFORMED,
                base,
                f"端点只接受 device/port，多出: {sorted(unknown)}",
            )
        )

    device, device_ok = _text(raw.get("device"))
    if not device_ok or not device:
        issues.append(
            Issue(TOPO_MALFORMED, f"{base}.device", "端点必须提供非空字符串 device")
        )
        return None
    port, port_ok = _text(raw.get("port"))
    if not port_ok or not port:
        issues.append(
            Issue(TOPO_MALFORMED, f"{base}.port", "端点必须提供非空字符串 port")
        )
        return None
    return {"device": device, "port": port}


def _check_endpoint_ref(
    endpoint: dict[str, str],
    side: str,
    idx: int,
    devices: dict[str, dict[str, Any]],
    issues: list[Issue],
) -> None:
    device_name = endpoint["device"]
    port = endpoint["port"]
    path = f"links[{idx}].{side}"
    device = devices.get(device_name)
    if device is None:
        issues.append(
            Issue(
                TOPO_INVALID,
                f"{path}.device",
                f"引用的设备 {device_name!r} 不存在（已声明: {sorted(devices)}）",
            )
        )
        return
    declared = device.get("ports") or []
    notation = device.get("port_notation") or {"unit": 1, "slot": 1}
    # 简写先展开成 CLI 全名再放进端点：下游 deploy/net.exec 要敲的就是这个
    # 名字，让它自己再展开一次等于把折叠规则复制到第二个地方，早晚漂移。
    endpoint["port_cli"] = port_cli_name(port, notation) or port
    if not declared:
        # 没有端口清单就没有可校验的地面真值。这里选择报错而不是放过：
        # 「放过」等于把「端口写错」伪装成合法，而端口写错会导致连错口。
        issues.append(
            Issue(
                TOPO_INVALID,
                f"{path}.port",
                f"设备 {device_name!r} 未声明 ports，无法确认端口 {port!r}；"
                f"需要补充：在该设备的 ports 里列出物理端口",
            )
        )
        return
    # 按折叠后的比较键比对，而不是字面量：拓扑写 ``ge5``、设备 ports 写
    # ``ge-1/1/5`` 时它们是同一个物理口，字面量比较会误报「未声明」。
    declared_keys = {canonical_port(item, notation) for item in declared}
    if canonical_port(port, notation) not in declared_keys:
        issues.append(
            Issue(
                TOPO_INVALID,
                f"{path}.port",
                f"端口 {port!r} 未在设备 {device_name!r} 的 ports 中声明"
                f"（已声明: {declared}）",
            )
        )


def normalize_topology(
    raw: Any,
) -> tuple[dict[str, Any] | None, list[Issue], list[Issue]]:
    """把原始文档规范化成标准结构，同时产出错误与警告。

    返回 ``(topology | None, errors, warnings)``。只要 ``errors`` 非空，
    ``topology`` 必然是 ``None``——**不存在「带着错误还能用」的半成品**，
    否则调用方会在某个没校验到的字段上出错。
    """
    issues: list[Issue] = []
    warnings: list[Issue] = []

    if not isinstance(raw, dict):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                "$",
                f"拓扑根必须是对象（映射），实际是 {type(raw).__name__}；"
                f"空文件也会落到这里",
            )
        )
        return None, issues, warnings

    devices_raw = raw.get("devices")
    if devices_raw is None:
        issues.append(
            Issue(
                TOPO_MALFORMED,
                "devices",
                "缺少 devices 列表；需要补充：至少一台设备（name + arch）",
            )
        )
        _prescan_links(raw, issues)
        return None, issues, warnings
    if not isinstance(devices_raw, list):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                "devices",
                f"devices 必须是列表，实际是 {type(devices_raw).__name__}",
            )
        )
        _prescan_links(raw, issues)
        return None, issues, warnings
    if not devices_raw:
        issues.append(Issue(TOPO_INVALID, "devices", "devices 不能为空列表"))

    devices: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    first_seen: dict[str, int] = {}

    for idx, item in enumerate(devices_raw):
        device = _parse_device(item, idx, issues)
        if device is None:
            continue
        name = device["name"]
        if name in devices:
            issues.append(
                Issue(
                    TOPO_INVALID,
                    f"devices[{idx}].name",
                    f"设备名 {name!r} 重复（首次出现在 devices[{first_seen[name]}]）",
                )
            )
            continue
        first_seen[name] = idx
        devices[name] = device
        ordered.append(device)

    # 管理地址唯一性：两台机器同一个管理地址意味着至少一次连错。
    #
    # 错误路径用**原始下标**（first_seen）而不是 ``ordered`` 的下标：前者才是
    # 用户打开文件数得到的行号位置。前面的条目解析失败被跳过时两者会错位，
    # 报错指到错误的设备比不报错更糟。
    ip_owner: dict[str, str] = {}
    for device in ordered:
        ip = device.get("mgmt_ip")
        if not ip:
            continue
        idx = first_seen[device["name"]]
        if ip in ip_owner:
            issues.append(
                Issue(
                    TOPO_INVALID,
                    f"devices[{idx}].mgmt_ip",
                    f"管理地址 {ip} 与设备 {ip_owner[ip]!r} 重复",
                )
            )
        else:
            ip_owner[ip] = device["name"]

    # ---- 链路
    links_raw = raw.get("links")
    links: list[dict[str, Any]] = []
    if links_raw is None:
        links_raw = []
    elif not isinstance(links_raw, list):
        issues.append(
            Issue(
                TOPO_MALFORMED,
                "links",
                f"links 必须是列表，实际是 {type(links_raw).__name__}",
            )
        )
        links_raw = []

    used_ports: dict[tuple[str, str], int] = {}
    for idx, item in enumerate(links_raw):
        path = f"links[{idx}]"
        if not isinstance(item, dict):
            issues.append(
                Issue(
                    TOPO_MALFORMED,
                    path,
                    f"链路条目必须是对象，实际是 {type(item).__name__}；"
                    f"V2 §3.2 决定 C 的自由文本占位请先转成结构化链路",
                )
            )
            continue

        left = _parse_endpoint(item, "a", idx, issues)
        right = _parse_endpoint(item, "b", idx, issues)
        if left is None or right is None:
            continue

        _check_endpoint_ref(left, "a", idx, devices, issues)
        _check_endpoint_ref(right, "b", idx, devices, issues)

        for side, endpoint in (("a", left), ("b", right)):
            # 同一口用简写、另一条链路用全名时也得算「同一个口」，
            # 所以键用折叠后的形态，不用字面量。
            peer = devices.get(endpoint["device"]) or {}
            key = (
                endpoint["device"],
                canonical_port(
                    endpoint["port"],
                    peer.get("port_notation") or {"unit": 1, "slot": 1},
                ),
            )
            if key in used_ports:
                warnings.append(
                    _warn(
                        f"{path}.{side}",
                        f"端口 {endpoint['device']}:{endpoint['port']} 已在 "
                        f"links[{used_ports[key]}] 使用；一个物理端口同时出现在两条"
                        f"链路里通常是复制粘贴造成的",
                    )
                )
            else:
                used_ports[key] = idx

        if left["device"] == right["device"]:
            warnings.append(
                _warn(
                    path,
                    f"链路两端是同一台设备 {left['device']!r}（自环）；"
                    f"若为堆叠/内部跳线可忽略",
                )
            )

        link: dict[str, Any] = {"a": left, "b": right}
        for field in ("speed", "media", "note"):
            value, ok = _text(item.get(field))
            if not ok:
                issues.append(
                    Issue(
                        TOPO_MALFORMED,
                        f"{path}.{field}",
                        f"{field} 必须是标量文本，不能是 "
                        f"{type(item.get(field)).__name__}",
                    )
                )
                continue
            link[field] = value
        unknown = {k: v for k, v in item.items() if k not in ("a", "b", "speed", "media", "note")}
        if unknown:
            link["_unrecognized"] = unknown
        links.append(link)

    # ---- 弱校验（只记 warning，不改变 ok）
    warnings.extend(_weak_checks(ordered, links, first_seen))

    # ---- 顶层元信息
    name, name_ok = _text(raw.get("name"))
    if not name_ok:
        issues.append(Issue(TOPO_MALFORMED, "name", "name 必须是标量文本"))
        name = None
    version, version_ok = _text(raw.get("version"))
    if not version_ok:
        issues.append(Issue(TOPO_MALFORMED, "version", "version 必须是标量文本"))
        version = None
    notes, notes_ok = _text(raw.get("notes"))
    if not notes_ok:
        issues.append(Issue(TOPO_MALFORMED, "notes", "notes 必须是标量文本"))
        notes = None

    meta = raw.get("meta")
    if meta is not None and not isinstance(meta, dict):
        issues.append(Issue(TOPO_MALFORMED, "meta", "meta 必须是对象（映射）"))
        meta = None

    if issues:
        return None, issues, warnings

    topology = {
        "schema": SCHEMA_ID,
        "name": name,
        "version": version,
        "notes": notes,
        "devices": ordered,
        "links": links,
        "meta": dict(meta or {}),
    }
    known_top = {"schema", "name", "version", "notes", "devices", "links", "meta"}
    unknown_top = {k: v for k, v in raw.items() if k not in known_top}
    if unknown_top:
        topology["_unrecognized"] = unknown_top
    return topology, [], warnings


def _weak_checks(
    devices: list[dict[str, Any]],
    links: list[dict[str, Any]],
    first_seen: dict[str, int] | None = None,
) -> list[Issue]:
    """一致性弱校验。

    全部只产出 warning：V2 §3.4 定调「平台只校验一致性」，而实验室里确实存在
    双管理网段、借调机器、机型字符串写错但机器能用。把可疑当错误会让人
    直接删掉这些字段，反而丢信息。

    ``first_seen`` 把设备名映射回**原始 devices 下标**，保证 warning 里的
    ``devices[i]`` 与用户打开文件数到的位置一致（中间有解析失败的条目时，
    列表下标会错位）。
    """
    warnings: list[Issue] = []
    index_of = first_seen or {}
    arch_of: dict[str, str] = {d["name"]: d["arch"] for d in devices}

    def original_index(device: dict[str, Any], fallback: int) -> int:
        return index_of.get(device["name"], fallback)

    # 1) 机型名里的架构暗示 vs 声明的 arch
    for fallback_idx, device in enumerate(devices):
        hint = model_arch_hint(device.get("model"))
        if hint is None:
            continue
        # x86 与 x86h 同属 x86 家族，不互相拆台（避免把平台变体误报成不一致）。
        same_family = {hint, device["arch"]} <= {"x86", "x86h"}
        if hint != device["arch"] and not same_family:
            warnings.append(
                _warn(
                    f"devices[{original_index(device, fallback_idx)}].arch",
                    f"机型 {device.get('model')!r} 提示架构 {hint!r}，"
                    f"但声明的是 {device['arch']!r}；请确认镜像架构",
                )
            )

    # 2) 同机型声明不同 arch：arch 是机型的属性，同型号出现两种架构必有笔误
    by_model: dict[str, str] = {}
    for fallback_idx, device in enumerate(devices):
        model = device.get("model")
        if not model:
            continue
        prev_name = by_model.get(model)
        if prev_name is None:
            by_model[model] = device["name"]
            continue
        prev_arch = arch_of[prev_name]
        if prev_arch != device["arch"]:
            if {prev_arch, device["arch"]} <= {"x86", "x86h"}:
                continue
            warnings.append(
                _warn(
                    f"devices[{original_index(device, fallback_idx)}].arch",
                    f"与同机型设备 {prev_name!r}"
                    f"（devices[{index_of.get(prev_name, -1)}]）的 arch "
                    f"{prev_arch!r} 不一致（机型 {model!r}）；"
                    f"同型号通常只有一种架构",
                )
            )

    # 3) 管理地址跨多个 /24：可能是带内/带外双网段，也可能是末位写错
    networks: dict[str, list[str]] = {}
    for device in devices:
        ip = device.get("mgmt_ip")
        if not ip:
            continue
        try:
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
        except ValueError:
            continue
        networks.setdefault(str(net), []).append(device["name"])
    if len(networks) > 1:
        detail = "；".join(f"{net}（{len(names)} 台）" for net, names in networks.items())
        warnings.append(
            _warn(
                "devices[*].mgmt_ip",
                f"管理地址跨多个 /24 网段: {detail}。若为带内/带外双网段可忽略，"
                f"否则请检查是否有地址写错",
            )
        )

    # 4) 没有管理地址的设备：不算错误（可能只有 console），但要提示它不能
    #    作为 ssh/tftp 目标被 deploy/test 选中。
    for fallback_idx, device in enumerate(devices):
        if not device.get("mgmt_ip"):
            warnings.append(
                _warn(
                    f"devices[{original_index(device, fallback_idx)}].mgmt_ip",
                    f"设备 {device['name']!r} 没有 mgmt_ip；无法作为 deploy/test 的 "
                    f"ssh 目标（若只有 console 接入属正常）",
                )
            )

    # 5) 同一台设备的 ports 里，两种写法折叠成同一个口。
    #    ``ge5`` 与 ``ge-1/1/5`` 是同一个物理口：要么是重复抄写，要么是
    #    port_notation 猜错了。两种都该看一眼，但都不阻塞——真机上重复列出
    #    同一个口不影响任何下游动作。
    for fallback_idx, device in enumerate(devices):
        notation = device.get("port_notation") or {"unit": 1, "slot": 1}
        seen: dict[str, str] = {}
        for port in device.get("ports") or []:
            key = canonical_port(port, notation)
            prev = seen.get(key)
            if prev is not None and prev != port:
                warnings.append(
                    _warn(
                        f"devices[{original_index(device, fallback_idx)}].ports",
                        f"端口 {prev!r} 与 {port!r} 折叠后是同一个口"
                        f"（{port_cli_name(port, notation) or port}）；"
                        f"确认 port_notation 与端口写法是否一致",
                    )
                )
            seen.setdefault(key, port)

    # 6) 用了简写但没写 port_notation：折叠默认按 unit=1 / slot=1。
    #    1U 固定盒式设备确实都在这两个号上，所以只提示一次总账，不逐台刷屏；
    #    机箱式设备（板卡在 slot 2）必须显式声明，否则会把口折错。
    assumed = [
        device["name"]
        for device in devices
        if not device.get("port_notation_declared")
        and any(
            _PORT_SHORT_RE.match(port) and port_cli_name(port) is not None
            for port in (device.get("ports") or [])
        )
    ]
    if assumed:
        warnings.append(
            _warn(
                "devices[*].port_notation",
                f"以下设备用了面板简写但未声明 port_notation，按 unit=1/slot=1 "
                f"展开（1U 设备可忽略，机箱式设备请显式声明）: {assumed}",
            )
        )

    return warnings


# --------------------------------------------------------------------------
# 来源解析 + 加载（capability 共用）
# --------------------------------------------------------------------------


def _resolve_source(params: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """决定拓扑从哪儿来：内联文档优先，其次文件路径。

    支持多个键名是为了迁就调用方（YAML 节点参数里可能写 ``topology`` /
    ``topo_path`` / ``path``）。键名不统一是并行开发里最廉价的兼容层，
    比要求所有人改 YAML 便宜。

    **内联值不是 dict 时不能落到 BAD_PARAMS**：调用方明明给了来源，只是给错了
    形状（例如把设备列表直接当 ``topology`` 传）。那种情况必须让
    ``normalize_topology`` 去报 ``TOPO_MALFORMED``（路径 ``$``），否则错误码会
    把「你传了个列表」说成「你没传」，指错方向。
    """
    inline_keys = ("topology", "topo", "document", "topology_document")
    for key in inline_keys:
        if key not in params:
            continue
        value = params[key]
        if value is None:
            continue
        if isinstance(value, dict):
            return value, {"kind": "inline", "path": None, "sha256": None, "format": "dict"}
        if isinstance(value, str):
            # 同一个键既接受内联文档也接受路径；字符串一律按路径处理。
            text = value.strip()
            if text:
                return load_document(Path(text))
            continue
        # list / int / bool 等：原样交给归一化层报 MALFORMED（$: 根必须是对象）
        return value, {"kind": "inline", "path": None, "sha256": None, "format": "raw"}

    path_keys = ("topology_path", "topo_path", "path", "source", "file")
    for key in path_keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return load_document(Path(value.strip()))

    raise TopologyFailure(
        BAD_PARAMS,
        "没有拓扑来源；需要补充：params.topology（dict 内联）或 "
        "params.topology_path（YAML/JSON 文件路径）",
        accepted_keys=["topology", "topology_path", "topo_path", "path"],
    )


def _prepare(
    params: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str], str]:
    """加载 + 校验，返回 ``(topology, source, warnings, topology_id)``。

    失败一律抛 ``TopologyFailure``：调用方不必区分「读失败」和「校验失败」，
    错误的 ``code`` 已经写清楚了。
    """
    raw, source = _resolve_source(params)

    topology, errors, warnings = normalize_topology(raw)
    source = dict(source)
    source["topology_id"] = topology_id_of(topology) if topology else None
    if errors or topology is None:
        # 同一份输入里可能既有结构错也有取值错；以「更严重的」那个为错误码，
        # 因为修完结构之前，取值错误没有意义。
        codes = {issue.code for issue in errors}
        code = TOPO_MALFORMED if TOPO_MALFORMED in codes else TOPO_INVALID
        first = errors[0] if errors else Issue(TOPO_INVALID, "$", "拓扑无法规范化")
        raise TopologyFailure(
            code,
            f"拓扑校验失败：{len(errors)} 处问题（首个：{first}）",
            errors=[issue.to_dict() for issue in errors],
            warnings=[str(w) for w in warnings],
            source=source,
        )

    tid = topology_id_of(topology)
    source["topology_id"] = tid
    return topology, source, [str(w) for w in warnings], tid


def _by_arch(topology: dict[str, Any]) -> dict[str, int]:
    counts = {arch: 0 for arch in ARCH_ENUM}
    for device in topology["devices"]:
        arch = device.get("arch")
        counts[arch] = counts.get(arch, 0) + 1
    return counts


def _snapshot_payload(
    topology: dict[str, Any],
    source: dict[str, Any],
    warnings: list[str],
    topology_id: str,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA_ID,
        "topology_id": topology_id,
        "version": topology.get("version"),
        "name": topology.get("name"),
        "loaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "device_count": len(topology["devices"]),
        "link_count": len(topology["links"]),
        "by_arch": _by_arch(topology),
        "warnings": warnings,
        "topology": topology,
    }


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _device_index(topology: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {device["name"]: device for device in topology["devices"]}


def _links_of(topology: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [
        link
        for link in topology["links"]
        if link["a"]["device"] == name or link["b"]["device"] == name
    ]


def _neighbors(
    topology: dict[str, Any], name: str
) -> list[dict[str, Any]]:
    """把「经过这台设备的链路」翻成对端视角，方便 agent 直接读。

    agent 关心的是「我这台机器对端是谁、在哪个口」，而不是拓扑里 a/b 谁写的
    在前。所以这里统一按「本端 / 对端」输出。
    """
    out: list[dict[str, Any]] = []
    for link in _links_of(topology, name):
        left, right = link["a"], link["b"]
        if left["device"] == name:
            local, peer = left, right
        elif right["device"] == name:
            local, peer = right, left
        else:
            continue
        out.append(
            {
                "local_port": local["port"],
                # 简写在这里就展开成 CLI 全名，agent 拿到即可直接拼命令。
                "local_port_cli": local.get("port_cli") or local["port"],
                "peer_device": peer["device"],
                "peer_port": peer["port"],
                "peer_port_cli": peer.get("port_cli") or peer["port"],
                "speed": link.get("speed"),
                "media": link.get("media"),
                "note": link.get("note"),
            }
        )
    return out


def _canonical_key(value: str) -> str:
    return value.strip().casefold()


def _access_mode(device: dict[str, Any]) -> str:
    """设备声明的可达方式，缺省按 ``ssh`` 处理。

    为什么缺省是 ssh 而不是「未知就排除」：``access`` 是本轮新加的字段，
    既有拓扑文件里一台都没有。把缺省设成「不可用」会让所有老拓扑一夜之间
    挑不到机器——那是把「补字段」变成了「必须立刻全量补」。

    可接受的值：``ssh``（默认）、``console``（只能串口）、``none``（都不可用）。
    未知值按原样返回并**不当成 ssh**，由调用方在 filtered_out 里看到它。
    """
    extra = device.get("extra")
    if not isinstance(extra, dict):
        return "ssh"
    raw = extra.get("access")
    if raw is None:
        return "ssh"
    return str(raw).strip().lower() or "ssh"


def _is_available(device: dict[str, Any]) -> bool:
    """设备是否参与自动选机，缺省 ``True``。

    与 :func:`_access_mode` 的分工——这是两个不同的问题，混在一个字段里会写错数据：

    - ``extra.access`` 回答「**能不能**连上、用什么连」：``ssh`` / ``console`` / ``none``。
      它是**事实**，设备是 ssh 可达的就该写 ``ssh``，不该因为「最近不稳定」而改写成
      ``console``——那等于在资产库里留一条假事实，下一个人按它去找串口线会找不到。
    - ``extra.available`` 回答「**要不要**拿它跑自动化」：``true`` / ``false``。
      它是**策略**，随人的决定变，和设备本身的能力无关。

    缺省 ``true`` 的理由同 ``_access_mode``：``available`` 是新字段，老拓扑一台都没有，
    缺省设成 false 会让所有老拓扑一夜之间挑不到机器。

    取值为 ``false`` 时**不区分写法**（``false``/``no``/``0``/``off`` 都算不可用），
    但只有明确的 Python 布尔 ``False`` 与这些字符串算数，其余值（含 ``None``、
    无法解析的字符串）按可用处理——宁可多选一台，也不要因为写错一个值让整批机器消失。
    """
    extra = device.get("extra")
    if not isinstance(extra, dict):
        return True
    raw = extra.get("available")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"false", "no", "0", "off", "disabled"}


def locked_devices(ctx: CapabilityContext) -> dict[str, dict[str, Any]]:
    """从引擎注入的只读占用视图里取出「被**其他 run** 占着」的设备。

    数据来源是 ``ctx.context["device_locks"]``——由引擎在节点执行前查一次
    ``device_lock`` 表后注入，本能力不碰数据库（TEAM_SPEC §3 硬性规则 2）。
    引擎已按 ``expires_at > now`` 排除了过期条目，这里**不再判断过期**：
    重复判断只会引入「两个地方各自算时间、边界不一致」的第二套真相。

    为什么键只 ``strip()``、**不** ``casefold()``：
        引擎侧存键的规则是 ``str(params["device"]).strip()``——只去首尾空白，
        不改大小写。本模块若单方面小写化，引擎存 ``DUT2`` 而我按 ``dut2`` 查就
        永远查不到，结果是「明明被占着却报告空闲」——这比不查更危险，因为它
        给出的是**假安全**。设备名的唯一权威来源是 ``devices[].name``；大小写
        不一致属于数据错误，应该由拓扑校验抓出来，不该靠能力层猜。

    同 run 持锁不算冲突：本节点自己（乃至同一 run 的前序节点）持有的锁也在
    这张表里，判据是 ``entry["run_id"] != ctx.run_id``。

    返回 ``{设备名: {"run_id", "node_run_id", "expires_at"}}``；没有快照
    （能力在引擎外被直接调用）时返回空字典，**不报错**——拿不到占用视图只说明
    「不知道占用情况」，不等于「所有机器都空闲」，所以调用方的降级行为必须与
    没有这个特性时完全一致。
    """
    raw = ctx.context.get("device_locks") if isinstance(ctx.context, dict) else None
    if not isinstance(raw, dict):
        return {}

    own_run = ctx.run_id
    out: dict[str, dict[str, Any]] = {}
    for name, entry in raw.items():
        if not isinstance(name, str):
            continue
        if not isinstance(entry, dict):
            # 形状不对的条目不猜：忽略它，等价于「这台设备没有占用信息」。
            continue
        holder = entry.get("run_id")
        # 没有 run_id 时按「被别人占着」处理（保守）：我们知道有把锁，但不知道
        # 是谁的，此时挑这台机器有真实的双跑风险。
        if holder is not None and holder == own_run:
            continue
        out[name.strip()] = {
            "run_id": holder,
            "node_run_id": entry.get("node_run_id"),
            "expires_at": entry.get("expires_at"),
        }
    return out


# --------------------------------------------------------------------------
# 能力实现
# --------------------------------------------------------------------------


class _InventoryBase(BaseCapability):
    """五个能力的公共部分：加载 + 失败落盘 + 证据落盘。

    证据落盘的取舍：即使是纯查询，也把结果写成 JSON 证据。``contracts.py``
    约定「成功路径必须至少有一条 evidence」，且 TEAM_SPEC §3.1 要求结论有出处
    ——查询结论同样要能被复核（三个月后有人问「当时为什么选了这台机器」）。
    代价是每次查询多一个几 KB 的 artifact，这个代价远低于「结论无出处」。
    """

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        raise NotImplementedError

    # -------------------------------------------------------------- 工具

    def _fail_with_evidence(
        self,
        ctx: CapabilityContext,
        failure: TopologyFailure,
        filename: str = ERRORS_FILENAME,
    ) -> CapabilityResult:
        """把 ``TopologyFailure`` 转成结果，并尽量把明细落盘。

        校验失败也留证据：坏拓扑本身就是需要被复盘的输入。落盘失败时退回
        纯结构化错误——不能因为写不了 artifact 就把真正的拓扑问题盖掉，
        但也不能静默（TEAM_SPEC §3.5），所以显式记一条 warn 日志。
        """
        payload = {
            "code": failure.code,
            "message": failure.message,
            "details": failure.details,
        }
        result = failure.to_result()
        try:
            ev = self.save_text(
                ctx,
                filename,
                _dump(payload),
                EvidenceType.LOG,
                summary=f"拓扑校验失败（{failure.code}）",
                meta={"code": failure.code},
            )
        except OSError:
            ctx.log_warn(f"拓扑错误清单落盘失败，仅返回结构化错误: {filename}")
            return result
        result.evidence = [ev]
        return result

    def _prepare_or_failure(
        self,
        ctx: CapabilityContext,
        params: dict[str, Any],
        *,
        filename: str = ERRORS_FILENAME,
    ) -> tuple[dict[str, Any], dict[str, Any], list[str], str] | CapabilityResult:
        """加载 + 校验；成功返回四元组，失败返回已经带证据的 ``CapabilityResult``。

        用返回值而不是异常在能力层传播，是因为每个能力的 ``run`` 都要么把
        失败原样返回、要么继续用四元组——异常只在内层表达「这条链走不下去了」。
        """
        try:
            return _prepare(params)
        except TopologyFailure as failure:
            return self._fail_with_evidence(ctx, failure, filename=filename)


class InventoryLoadCap(_InventoryBase):
    """``inventory.load``：加载 + 校验 + 落拓扑快照。

    in:
        topology / topology_path / topo_path / path
            拓扑来源。dict 表示内联文档，str 表示文件路径。
        snapshot_name  str  可选，快照文件名（默认 ``topology_snapshot.json``）

    out:
        topology_id  str   规范化内容 sha256（内容指纹，不受书写顺序影响）
        version      str|None  人给的版本标签（V2 §3.2 决定 C）
        name / device_count / link_count / by_arch
        devices / links    规范化后的完整结构（下游可直接引用）
        warnings     list[str]  非致命一致性问题
        snapshot     str   快照 artifact 相对路径
        source       dict  来源（path/sha256/format/kind）

    为什么快照只在这里落、查询能力不落：查询是「读快照的替代品」，如果每次
    查询都生成一份快照，报告里就会出现多个互相矛盾的「当前拓扑」。快照的
    语义是「这个 run 用的是这一版」，一个 run 里只该由加载节点钉一次。
    """

    name = "inventory.load"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        prepared = self._prepare_or_failure(ctx, params)
        if isinstance(prepared, CapabilityResult):
            return prepared
        topology, source, warnings, tid = prepared

        snapshot_name = str(params.get("snapshot_name") or SNAPSHOT_FILENAME)
        payload = _snapshot_payload(topology, source, warnings, tid)
        ev = self.save_text(
            ctx,
            snapshot_name,
            _dump(payload),
            EvidenceType.LOG,
            summary=(
                f"拓扑快照 {topology.get('version') or tid[:12]}："
                f"{len(topology['devices'])} 台设备 / {len(topology['links'])} 条链路"
            ),
            meta={
                "topology_id": tid,
                "version": topology.get("version"),
                "device_count": len(topology["devices"]),
                "link_count": len(topology["links"]),
            },
        )

        outputs = {
            "topology_id": tid,
            "version": topology.get("version"),
            "name": topology.get("name"),
            "device_count": len(topology["devices"]),
            "link_count": len(topology["links"]),
            "by_arch": _by_arch(topology),
            "devices": topology["devices"],
            "links": topology["links"],
            "warnings": warnings,
            "snapshot": ev.meta["rel_path"],
            "snapshot_sha256": ev.meta["sha256"],
            "source": source,
        }
        summary = (
            f"已加载拓扑 {topology.get('name') or topology.get('version') or tid[:12]}："
            f"{outputs['device_count']} 台设备 / {outputs['link_count']} 条链路"
        )
        if warnings:
            summary += f"；{len(warnings)} 项提示（见 outputs.warnings）"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


class InventoryValidateCap(_InventoryBase):
    """``inventory.validate``：只校验，不落快照。

    存在的理由是第二期的「图片 → 结构化」闸门：模型/工具产出的结构必须先过
    这一关才能进资产库。它输出**全部**错误路径，调用方可以逐条让模型改，
    而不是重生成一整份。

    out:
        valid        bool
        errors       list[{code,path,message}]
        warnings     list[str]
        topology_id  str|None   仅当 valid 时有值
        device_count / link_count / by_arch
    """

    name = "inventory.validate"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        prepared = self._prepare_or_failure(
            ctx, params, filename="topology_validation_report.json"
        )
        if isinstance(prepared, CapabilityResult):
            return prepared
        topology, source, warnings, tid = prepared

        report = {
            "valid": True,
            "topology_id": tid,
            "version": topology.get("version"),
            "device_count": len(topology["devices"]),
            "link_count": len(topology["links"]),
            "by_arch": _by_arch(topology),
            "errors": [],
            "warnings": warnings,
            "source": source,
        }
        ev = self.save_text(
            ctx,
            "topology_validation_report.json",
            _dump(report),
            EvidenceType.LOG,
            summary=f"拓扑校验通过（{report['device_count']} 台设备）",
            meta={"topology_id": tid, "valid": True},
        )
        outputs = dict(report)
        outputs["report"] = ev.meta["rel_path"]
        summary = (
            f"拓扑校验通过：{report['device_count']} 台设备 / "
            f"{report['link_count']} 条链路"
        )
        if warnings:
            summary += f"；{len(warnings)} 项提示"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


class InventoryGetCap(_InventoryBase):
    """``inventory.get``：按设备名精确查一台设备。

    in:
        name    str  设备标识（必填，精确匹配，区分大小写）
        fields  list[str]  可选。按路径取字段，复用 ``engine.expr.resolve_path``
               的语法，例如 ``device.mgmt_ip`` / ``device.tags`` /
               ``devices.0.arch``。不给 ``inputs.`` 前缀时自动补上。

    out:
        found        bool  （失败时不出现在 outputs 里，走 DEVICE_NOT_FOUND）
        device       dict  规范化后的设备条目
        links        list  该设备参与的全部链路
        neighbors    list  对端视角的连接关系（local_port/peer_device/...）
        selected     dict  按 fields 取到的值（路径 → 值）
        missing_fields list[str]  取不到的路径（不报错，只是没有值）
        name / mgmt_ip / arch / model / access / available
            常用字段的顶层副本，供节点参数直接引用（见下面「稳定接口」）

    查不到时返回 ``DEVICE_NOT_FOUND``，details 里带 ``known_names`` 与
    ``suggestion``（difflib 最近邻）。设备改名是常见事故，给一个候选比让人
    去翻拓扑省事。
    """

    name = "inventory.get"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        prepared = self._prepare_or_failure(
            ctx, params, filename="topology_validation_report.json"
        )
        if isinstance(prepared, CapabilityResult):
            return prepared
        topology, _source, warnings, tid = prepared

        name_raw, name_ok = _text(params.get("name") or params.get("device"))
        if not name_ok or not name_raw:
            return CapabilityResult.failure(
                BAD_PARAMS,
                "inventory.get 需要 params.name（设备标识）",
                retryable=False,
            )

        devices = _device_index(topology)
        device = devices.get(name_raw)
        if device is None:
            known = sorted(devices)
            return CapabilityResult.failure(
                DEVICE_NOT_FOUND,
                f"拓扑里没有设备 {name_raw!r}（已声明 {len(known)} 台）",
                retryable=False,
                name=name_raw,
                known_names=known,
                suggestion=difflib.get_close_matches(name_raw, known, n=1),
            )

        fields = params.get("fields") or params.get("select") or []
        if isinstance(fields, str):
            fields = [fields]
        scope = {
            "inputs": {
                "device": device,
                "devices": topology["devices"],
                "topology": {"devices": topology["devices"], "links": topology["links"]},
            }
        }
        selected: dict[str, Any] = {}
        missing: list[str] = []
        for field in fields:
            if not isinstance(field, str) or not field.strip():
                continue
            path = field.strip()
            if not path.startswith("inputs."):
                path = f"inputs.{path}"
            try:
                value = resolve_path(path, scope)
            except ExprError:
                # 路径语法错误（例如根命名空间写错）不该让整次查询失败：
                # 记录为取不到，同时说明原因。
                missing.append(f"{path}（路径语法不合法）")
                continue
            if value is None:
                missing.append(path)
            else:
                selected[field.strip()] = value

        neighbors = _neighbors(topology, name_raw)
        links = _links_of(topology, name_raw)
        result_payload = {
            "topology_id": tid,
            "version": topology.get("version"),
            "device": device,
            "links": links,
            "neighbors": neighbors,
            "selected": selected,
            "missing_fields": missing,
            "warnings": warnings,
        }
        ev = self.save_text(
            ctx,
            "device_view.json",
            _dump(result_payload),
            EvidenceType.LOG,
            summary=(
                f"设备 {name_raw}（{device.get('arch')}"
                f"{'/' + device['model'] if device.get('model') else ''}）"
            ),
            meta={"topology_id": tid, "device": name_raw},
        )

        outputs = dict(result_payload)
        outputs["found"] = True
        outputs["view"] = ev.meta["rel_path"]
        # 常用字段提到顶层。下游要在节点参数里写
        # ``{{ nodes.resolve_device.output.mgmt_ip }}``，如果只在
        # ``device.mgmt_ip`` / ``selected`` 里，每个引用点都得记住嵌套层级，
        # 而且 ``selected`` 的键取决于调用方传了什么 fields（不稳定）。
        # 顶层这四个是本模块承诺的稳定接口，``device`` 全量仍保留。
        outputs["name"] = device["name"]
        outputs["mgmt_ip"] = device.get("mgmt_ip")
        outputs["arch"] = device.get("arch")
        outputs["model"] = device.get("model")
        outputs["access"] = _access_mode(device)
        outputs["available"] = _is_available(device)
        summary = f"设备 {name_raw}: arch={device.get('arch')}"
        if device.get("model"):
            summary += f", model={device['model']}"
        if device.get("mgmt_ip"):
            summary += f", mgmt_ip={device['mgmt_ip']}"
        if neighbors:
            summary += f"；{len(neighbors)} 条链路到 {len({n['peer_device'] for n in neighbors})} 台对端"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


class InventoryFindCap(_InventoryBase):
    """``inventory.find``：按 arch / model / tags / role / site / rack 过滤。

    in:
        arch    str        精确匹配（枚举之一）
        model   str        精确匹配（忽略大小写）
        tags    list[str]  全部包含（AND）。实验室里「找同时是 dut 和 10g 的机器」
                           是常见诉求，所以默认 AND。
        tags_any list[str] 任一包含（OR）。需要「A 或 B」时用这个。
        role / site / rack 精确匹配（忽略大小写）
        limit   int        返回上限，默认 50（防止把整库塞进上下文）
        offset  int        跳过前 N 台（与 limit 配合分页），默认 0

    out:
        count     int  本次返回数
        total     int  满足条件的总数（分页前）
        devices   list
        filter    dict 回显规范化后的过滤条件（便于报告说明「按什么查的」）
        warnings  list

    **零结果不是错误**：列表查询的合法答案就是空列表，所以 ``ok=True``、
    ``count=0``。需要「必须有命中」的调用方应该用 ``inventory.get``（精确查）
    或 ``inventory.for_arch``（要一台可用的）。把空列表做成错误会让
    ``{{ nodes.inventory.output.devices }}`` 这类下游模板失去意义。
    """

    name = "inventory.find"

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        prepared = self._prepare_or_failure(
            ctx, params, filename="topology_validation_report.json"
        )
        if isinstance(prepared, CapabilityResult):
            return prepared
        topology, _source, warnings, tid = prepared

        arch_filter, arch_ok = _text(params.get("arch"))
        if not arch_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.arch 必须是字符串", retryable=False
            )
        model_filter, model_ok = _text(params.get("model"))
        if not model_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.model 必须是字符串", retryable=False
            )
        role_filter, role_ok = _text(params.get("role"))
        if not role_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.role 必须是字符串", retryable=False
            )
        site_filter, site_ok = _text(params.get("site"))
        if not site_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.site 必须是字符串", retryable=False
            )
        rack_filter, rack_ok = _text(params.get("rack"))
        if not rack_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.rack 必须是字符串", retryable=False
            )

        tags_all, tags_ok = _as_list(params.get("tags"))
        if not tags_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.tags 必须是字符串或字符串列表", retryable=False
            )
        tags_any, tags_any_ok = _as_list(params.get("tags_any"))
        if not tags_any_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.tags_any 必须是字符串或字符串列表", retryable=False
            )

        limit = _positive_int(params.get("limit"), default=50)
        offset = _non_negative_int(params.get("offset"), default=0)

        matched: list[dict[str, Any]] = []
        for device in topology["devices"]:
            if arch_filter and device.get("arch") != arch_filter:
                continue
            if model_filter and _canonical_key(device.get("model") or "") != _canonical_key(
                model_filter
            ):
                continue
            if role_filter and _canonical_key(device.get("role") or "") != _canonical_key(
                role_filter
            ):
                continue
            if site_filter and _canonical_key(device.get("site") or "") != _canonical_key(
                site_filter
            ):
                continue
            if rack_filter and _canonical_key(device.get("rack") or "") != _canonical_key(
                rack_filter
            ):
                continue
            device_tags = {_canonical_key(t) for t in device.get("tags") or []}
            if tags_all and not {_canonical_key(t) for t in tags_all} <= device_tags:
                continue
            if tags_any and not ({_canonical_key(t) for t in tags_any} & device_tags):
                continue
            matched.append(device)

        total = len(matched)
        page = matched[offset : offset + limit]
        filter_echo = {
            "arch": arch_filter,
            "model": model_filter,
            "tags": tags_all,
            "tags_any": tags_any,
            "role": role_filter,
            "site": site_filter,
            "rack": rack_filter,
            "limit": limit,
            "offset": offset,
        }
        payload = {
            "topology_id": tid,
            "version": topology.get("version"),
            "count": len(page),
            "total": total,
            "devices": page,
            "filter": filter_echo,
            "warnings": warnings,
        }
        ev = self.save_text(
            ctx,
            "query_result.json",
            _dump(payload),
            EvidenceType.LOG,
            summary=f"设备查询命中 {total} 台（返回 {len(page)} 台）",
            meta={"topology_id": tid, "total": total},
        )
        outputs = dict(payload)
        outputs["query"] = ev.meta["rel_path"]

        parts = [f"{key}={value}" for key, value in filter_echo.items() if value]
        summary = f"设备查询命中 {total} 台"
        if parts:
            summary += "（" + ", ".join(parts) + "）"
        if total > len(page):
            summary += f"；本次返回 {len(page)} 台（offset={offset}, limit={limit}）"
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


class InventoryForArchCap(_InventoryBase):
    """``inventory.for_arch``：按架构挑一台可用的设备（V2 的「用哪些机器」）。

    in:
        arch            str   必填，x86/x86h/arm/mips 之一。**故意不给默认值**：
                             架构决定下发哪个镜像，猜错等于把 arm 包刷到 x86 上，
                             这类错误不该由「一个贴心的默认值」制造。
        require_mgmt_ip bool   默认 True。要求设备**既要有管理地址、又要能 ssh**
                              才参与挑选——两者缺一都不能作为 ssh/tftp 目标。
                              ``extra.access`` 不是 ssh（如 ``console``）时记
                              ``no_ssh``，没有 ``mgmt_ip`` 时记 ``no_mgmt_ip``；
                              「地址配了但只有串口通」是真机里真实存在的情况
                              （lab 的 dut1），只看 mgmt_ip 会选出来再在 deploy
                              阶段超时。设为 False 表示「只需要 console」，两条
                              判据都不生效。
        role            str   只在这些 role 里挑（忽略大小写）
        tags            list[str] 全部包含（AND）
        prefer_tags     list[str] 同等条件下优先（加权，不排除）
        exclude_devices list[str] 额外排除名单（忽略大小写）。**这一条不是
                              「已支持动态占用」的替代品**：动态占用有独立来源
                              （见下），这里是给调用方传「我知道它今天不能用」
                              的最后手段——例如刚发现某台机器网线松了。
                              两者独立生效，都记进 ``filtered_out``。

    out:
        arch / device / candidates / count / reason
        reason 说明「为什么是这台」——排序依据必须可复核，否则等于随机
        locked_out  被其他 run 占用而排除的设备与占用者（``{设备: {run_id,
                    node_run_id, expires_at}}``）。报告要能回答「为什么没选它」，
                    而「被占着」和「架构不对」是两种完全不同的答案。

    动态占用（第二期已落地）：
        引擎在 ``ctx.context["device_locks"]`` 注入只读占用快照，本能力据此把
        **被其他 run 占着**的设备排除。三条边界：
        1. 同 run 持锁不算冲突——本节点（或同 run 前序节点）自己持的锁是正常的；
        2. 拿不到快照（引擎外直接调用）时行为与没有这个特性时完全一致，不报错；
        3. 全部候选都被他人占着时抛 ``ALL_LOCKED``，**不是** ``ARCH_NOT_AVAILABLE``。
           前者处置是「等别人跑完」，后者是「换架构/加机器」，混为一谈会让人
           去加机器而其实只要等十分钟。

    排序依据（确定性，同分按名字）：
      1. tags 含 ``build-host``（专用编译/验证机优先）；
      2. role 是 build / build-host / ci；
      3. 命中 ``prefer_tags``；
      4. 有 ``os_version``（能对版本比对的机器更可用）；
      5. 名字升序（保证两次调用选到同一台，报告可复现）。
    """

    name = "inventory.for_arch"

    #: role 里表示「这是台专门用来编译/验证的机器」的值。
    _BUILD_ROLES = frozenset({"build", "build-host", "build_host", "ci", "builder"})

    def run(self, ctx: CapabilityContext, params: dict[str, Any]) -> CapabilityResult:
        prepared = self._prepare_or_failure(
            ctx, params, filename="topology_validation_report.json"
        )
        if isinstance(prepared, CapabilityResult):
            return prepared
        topology, _source, warnings, tid = prepared

        arch, arch_ok = _text(params.get("arch") or params.get("target_arch"))
        if not arch_ok or not arch:
            return CapabilityResult.failure(
                BAD_PARAMS,
                "inventory.for_arch 需要 params.arch（x86/x86h/arm/mips 之一）；"
                "不提供默认值，避免选错镜像架构",
                retryable=False,
                arch_enum=list(ARCH_ENUM),
            )
        if arch not in ARCH_ENUM:
            return CapabilityResult.failure(
                BAD_PARAMS,
                f"params.arch {arch!r} 不在 {list(ARCH_ENUM)} 中",
                retryable=False,
                arch=arch,
                arch_enum=list(ARCH_ENUM),
            )

        require_ip = params.get("require_mgmt_ip", True)
        if not isinstance(require_ip, bool):
            return CapabilityResult.failure(
                BAD_PARAMS, "params.require_mgmt_ip 必须是 bool", retryable=False
            )

        role_filter, role_ok = _text(params.get("role"))
        if not role_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.role 必须是字符串", retryable=False
            )
        tags_all, tags_ok = _as_list(params.get("tags"))
        if not tags_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.tags 必须是字符串或字符串列表", retryable=False
            )
        prefer_tags, prefer_ok = _as_list(params.get("prefer_tags"))
        if not prefer_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.prefer_tags 必须是字符串或字符串列表",
                retryable=False,
            )
        exclude, exclude_ok = _as_list(params.get("exclude_devices"))
        if not exclude_ok:
            return CapabilityResult.failure(
                BAD_PARAMS, "params.exclude_devices 必须是字符串或字符串列表",
                retryable=False,
            )
        excluded = {_canonical_key(name) for name in exclude}

        # 引擎注入的占用快照：键是引擎存的原文（只 strip），不 fold。
        locked = locked_devices(ctx)

        available_arches = sorted({d["arch"] for d in topology["devices"]})
        candidates = [
            device
            for device in topology["devices"]
            if device.get("arch") == arch
        ]
        # 逐层过滤，同时记住「为什么被筛掉」，用于说明最后为什么挑不到。
        filtered = []
        dropped: dict[str, int] = {}
        locked_out: dict[str, dict[str, Any]] = {}
        for device in candidates:
            reason = None
            if _canonical_key(device["name"]) in excluded:
                reason = "exclude_devices"
            elif device["name"].strip() in locked:
                # 只 strip、逐字比较：见 locked_devices() 的说明。
                reason = "locked"
                locked_out[device["name"]] = dict(locked[device["name"].strip()])
            elif require_ip and not device.get("mgmt_ip"):
                reason = "no_mgmt_ip"
            elif require_ip and _access_mode(device) != "ssh":
                # 「有 mgmt_ip」不等于「能 ssh 上去」。真机里存在地址配了但只有
                # console 通的情况（当前 lab 的 dut1 就是），只看 mgmt_ip 会把它
                # 当 ssh 目标选出来，然后在 deploy 阶段超时。access 是拓扑自己
                # 声明的可达方式，比地址是否为空更权威。
                reason = "no_ssh"
            elif not _is_available(device):
                # 「能 ssh」不等于「允许自动化用」。设备可能因为最近不稳定、
                # 在修硬件、或临时借给别人而被人工标记停用，但它的 access 事实
                # 仍然是 ssh。把它写成 access: console 会让资产库记住一条错事实。
                #
                # 这一条**不**受 require_mgmt_ip 控制：require_mgmt_ip=false 表示
                # 「我只要一台机器，串口也行」，说的是**可达方式**的偏好；而
                # available=false 说的是「这台不许跑自动化」，与可达方式无关。
                # 把停用的机器选给调用方，等于让它在几十秒后才因为超时失败。
                reason = "unavailable"
            elif role_filter and _canonical_key(device.get("role") or "") != _canonical_key(
                role_filter
            ):
                reason = "role"
            else:
                device_tags = {_canonical_key(t) for t in device.get("tags") or []}
                if tags_all and not {_canonical_key(t) for t in tags_all} <= device_tags:
                    reason = "tags"
            if reason is None:
                filtered.append(device)
            else:
                dropped[reason] = dropped.get(reason, 0) + 1

        if not filtered:
            # 「有机器但都被别人占着」与「这个架构压根没有机器」是两种完全不同的
            # 处境：前者等别人跑完就行，后者得换架构或加机器。混成一个错误码，
            # 人就会去加机器。所以只要排除原因里有 locked，就单独报 ALL_LOCKED。
            if locked_out:
                return CapabilityResult.failure(
                    ALL_LOCKED,
                    f"arch={arch!r} 匹配 {len(candidates)} 台设备，其中 "
                    f"{len(locked_out)} 台正被其他 run 占用，其余 "
                    f"{len(candidates) - len(locked_out)} 台被其他条件排除；"
                    "当前没有可用设备，等占用释放后重试",
                    retryable=False,
                    arch=arch,
                    arch_enum=list(ARCH_ENUM),
                    available_arches=available_arches,
                    candidate_count=len(candidates),
                    locked_count=len(locked_out),
                    locked_out=locked_out,
                    filtered_out=dropped,
                )
            return CapabilityResult.failure(
                ARCH_NOT_AVAILABLE,
                f"没有可用于 arch={arch!r} 的设备"
                f"（该架构候选 {len(candidates)} 台，过滤后 0 台）",
                retryable=False,
                arch=arch,
                arch_enum=list(ARCH_ENUM),
                available_arches=available_arches,
                candidate_count=len(candidates),
                filtered_out=dropped,
            )

        prefer_set = {_canonical_key(t) for t in prefer_tags}

        def score(device: dict[str, Any]) -> tuple[int, str]:
            tags = {_canonical_key(t) for t in device.get("tags") or []}
            value = 0
            if "build-host" in tags:
                value += 8
            if _canonical_key(device.get("role") or "") in self._BUILD_ROLES:
                value += 4
            if prefer_set and prefer_set <= tags:
                value += 2
            if device.get("os_version"):
                value += 1
            # 负数让「分数高的排前面」，第二项保证同分按名字升序（确定性）。
            return (-value, device["name"])

        ranked = sorted(filtered, key=score)
        chosen = ranked[0]

        chosen_tags = {_canonical_key(t) for t in chosen.get("tags") or []}
        reasons: list[str] = [f"arch 匹配 {arch!r}"]
        if "build-host" in chosen_tags:
            reasons.append("tags 含 build-host")
        if _canonical_key(chosen.get("role") or "") in self._BUILD_ROLES:
            reasons.append(f"role={chosen.get('role')}")
        if prefer_set and prefer_set <= chosen_tags:
            reasons.append(f"命中 prefer_tags {prefer_tags}")
        if chosen.get("os_version"):
            reasons.append(f"有 os_version={chosen['os_version']}")
        reasons.append(f"在 {len(filtered)} 台候选中按确定性排序取第一")

        payload = {
            "topology_id": tid,
            "version": topology.get("version"),
            "arch": arch,
            "device": chosen,
            "candidates": ranked,
            "count": len(ranked),
            "reason": "；".join(reasons),
            "excluded": sorted(excluded),
            "filtered_out": dropped,
            "locked_out": locked_out,
            "warnings": warnings,
        }
        ev = self.save_text(
            ctx,
            "arch_selection.json",
            _dump(payload),
            EvidenceType.LOG,
            summary=f"arch={arch} 选中 {chosen['name']}",
            meta={"topology_id": tid, "arch": arch, "device": chosen["name"]},
        )
        outputs = dict(payload)
        outputs["selection"] = ev.meta["rel_path"]
        summary = (
            f"arch={arch} 选中设备 {chosen['name']}（{len(ranked)} 台候选）："
            f"{payload['reason']}"
        )
        return CapabilityResult(
            ok=True, summary=summary, outputs=outputs, evidence=[ev], exit_code=0
        )


def _positive_int(value: Any, *, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _non_negative_int(value: Any, *, default: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


register(InventoryLoadCap())
register(InventoryValidateCap())
register(InventoryGetCap())
register(InventoryFindCap())
register(InventoryForArchCap())
