# 代码结构档案生成提示词

将此提示词发给有代码仓库访问权限的 AI agent。

---

分析当前代码仓库的整体结构，产出一份代码结构档案。这份档案将供一个
bug 分析 skill 使用，帮助它根据 Bugzilla 组件名精准定位到对应代码。

## 已知的 Bugzilla 组件列表

以下是 Bugzilla 中 PICOS 产品的完整组件列表。请对每个组件，
在代码仓库中搜索匹配的目录或文件：

### 协议 / 特性组件（仅此部分）
ACL, ARP/NDP, BFD, BGP, DHCP client, DHCP Server, Dhcp Relay,
DHCP Snooping, Dhcp6 Client, DHCP6 relay, DHCPv6 guard, DHCPv6 snooping,
ECMP, ERPS, ERSPAN, Ethernet OAM, EVPN, FDB(mac), GRE,
IGMP Snooping/MVR, IGMP/MLD, IP Routing, IPSec, IS-IS,
LLDP, MacSec, MLAG, lacp, MPLS L3VPN, Labeled BGP/MPLS, mpls ldp,
NAT, NETCONF, RESTCONF, NQM, OSPF, PIM/PIM6/msdp, POE,
Port Mirroring, PTP, QinQ, QoS, RIB, RIP, RMON, Route Policy,
SNMP, STP/RSTP/MSTP/PVST, UDLD, VRRP, VXLAN

---

## 输出要求

### 1. 组件 → 代码路径映射表

对以上每个 Bugzilla 组件，搜索匹配的代码路径。格式：

```
| Bugzilla Component | 代码路径 | 类型 | 说明 |
| lcmgr_rtl | src/lcmgr/rtl/ | 目录 | RTL 驱动命令管理 |
| BGP | src/protocols/bgp/ | 目录 | BGP 协议实现 |
| driver_bcm | src/drivers/bcm/ | 目录 | Broadcom 驱动 |
| kernel | linux/ | 目录 | 内核补丁/模块 |
| System Management | src/sysmgmt/ | 目录 | 系统管理 |
```

### 2. 关键入口点和 Makefile 位置

列出：
- 主 Makefile / CMakeLists.txt 位置
- 各子系统的主要入口文件
- 测试目录位置和命名规则

### 3. 协议实现模式

- 如何实现一个新协议（通用框架/模板文件）
- 协议状态机在哪个文件中定义
- 协议报文收发入口在哪里
- 协议配置如何从 CLI 下发生效
- 平台能力/capability 如何判断某协议是否支持

### 4. 命名约定

- 源文件扩展名和语言
- 函数/变量命名风格
- 配置文件格式

---

## 输出要求
- 只输出结构信息，不分析代码逻辑
- 表格形式优先
- 每个未匹配到的组件标注"未找到"
- 总长度控制在 500 行以内
