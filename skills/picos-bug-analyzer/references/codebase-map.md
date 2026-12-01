# PICOS 代码结构档案

> 供 Bug 分析 Skill 使用，根据 Bugzilla 组件名精准定位对应代码。

---

## 1. 仓库顶层结构

| 目录 | 说明 |
|------|------|
| `xorp/` | XORP 路由平台框架（BGP/OSPF/RIP/RIB/PIM/VRRP/MLD6IGMP/Policy） |
| `pica/` | Pica8 自研协议进程和平台服务（SIF/LCMGR/CLI/DHCP/LLDP/MSTP 等） |
| `pica/sif/` | Switch Interface — 硬件抽象层，协议配置下发到芯片的桥梁 |
| `pica/lcmgr/` | Line Card Manager — SDK 驱动层，直接操作 BCM/RTL 芯片 |
| `build/frr/` | FRRouting（BGP/OSPF/IS-IS/LDP/PIM/VRRP/BFD 的运行时实现） |
| `linux/` | Linux 内核源码（含 Pica8 补丁/模块） |
| `os-dev/` | 平台 BSP（每型号一个子目录，含驱动和安装器） |
| `sdk/` | 芯片 SDK（Memory: BCM ESW/LTSW, Realtek） |
| `ovs/` | Open vSwitch 相关（net-snmp, npb, oms） |
| `rootfs/` | 根文件系统构建（含 Kea DHCP Server） |
| `solutions/` | 解决方案（ampcon/ampcon2） |
| `external/` | 外部依赖同步 |

---

## 2. Bugzilla 组件 → 代码路径映射表

### 协议 / 特性组件

| Bugzilla Component | 主要代码路径 | 类型 | 说明 |
|---|---|---|---|
| ACL | `pica/sif/filter/` | 目录 | ACL 过滤规则配置与下发 |
| ACL | `pica/lcmgr/pica_acl_int.cc`, `pica_bcm_acl.cc` | 文件 | ACL 硬件编程（BCM FP） |
| ARP/NDP | `pica/sif/arp/` | 目录 | ARP/NDP 配置、ND RA Guard、ND Snooping |
| ARP/NDP | `pica/sif/sif_neighbor_manager.cc` | 文件 | 邻居管理核心 |
| BFD | `pica/sif/bfd/` | 目录 | BFD 配置下发到 SIF |
| BFD | `build/frr/bfdd/` | 目录 | BFD 协议运行时（FRR） |
| BGP | `xorp/bgp/` | 目录 | BGP 协议实现（XORP 框架） |
| BGP | `pica/sif/bgp/` | 目录 | BGP 配置下发到 SIF |
| BGP | `build/frr/bgpd/` | 目录 | BGP 运行时（FRR） |
| DHCP client | `pica/sif/fea/` (iftree.cc Dhcp6Client) | 文件 | DHCP Client 接口管理 |
| DHCP client | `pica/system/login_node.cc` | 文件 | dhclient 进程管理 |
| DHCP Server | `rootfs/package/kea/` | 目录 | Kea DHCP Server（ISC） |
| DHCP Server | `pica/dhcp/dhcp_server.cc` | 文件 | DHCP Server 节点 |
| Dhcp Relay | `pica/dhcp/dhcp_relay.cc` | 文件 | DHCP Relay 实现 |
| DHCP Snooping | `pica/dhcp/dhcp_snooping.cc` | 文件 | DHCPv4 Snooping |
| Dhcp6 Client | `pica/sif/fea/iftree.cc` (Dhcp6Client class) | 文件 | DHCPv6 Client |
| DHCP6 relay | `pica/dhcp6/` | 目录 | DHCPv6 进程（含 relay） |
| DHCPv6 guard | `pica/dhcp6/dhcp6_guard.cc` | 文件 | DHCPv6 Guard |
| DHCPv6 snooping | `pica/dhcp6/dhcp6_snooping.cc` | 文件 | DHCPv6 Snooping |
| ECMP | `pica/sif/routing/routing_config.cc` | 文件 | ECMP 路由配置 |
| ECMP | `build/frr/zebra/` | 目录 | ECMP 路由安装（FRR zebra） |
| ERPS | `pica/lcmgr/erps/` | 目录 | ERPS 环网保护（状态机+RAPS） |
| ERSPAN | `pica/sif/mirror/` + `sif_netlink_socket.cc` | 目录/文件 | ERSPAN 镜像（路由解析+封装） |
| Ethernet OAM | `pica/eoam/` | 目录 | 802.3ah OAM（FSM+PDU） |
| EVPN | `pica/sif/evpn/` | 目录 | EVPN 配置下发 |
| EVPN | `pica/lcmgr/evpn/` | 目录 | EVPN 硬件同步 |
| EVPN | `build/frr/bgpd/` (EVPN address family) | 目录 | EVPN 控制面（FRR BGP） |
| FDB(mac) | `pica/sif/fdb/` | 目录 | FDB 配置管理 |
| FDB(mac) | `pica/lcmgr/fdb/` | 目录 | FDB 硬件同步 |
| FDB(mac) | `pica/lcmgr/pica_l2_addr.cc` | 文件 | MAC 地址操作 |
| GRE | `pica/lcmgr/lcmgr_xovs.cc` (l2gre_tunnel) | 文件 | GRE 隧道硬件编程 |
| GRE | `pica/lcmgr/pica_bcm_sdk.cc` | 文件 | GRE BCM SDK 调用 |
| IGMP Snooping/MVR | `pica/igmpsnooping/` | 目录 | IGMP Snooping 完整实现 |
| IGMP/MLD | `xorp/mld6igmp/` | 目录 | IGMP/MLD 协议（XORP） |
| IGMP/MLD | `pica/sif/mld/` | 目录 | MLD 配置下发 |
| IP Routing | `pica/sif/routing/` | 目录 | IP 路由配置 |
| IP Routing | `xorp/rib/` | 目录 | RIB 路由信息库（XORP） |
| IP Routing | `build/frr/zebra/` | 目录 | 路由管理（FRR） |
| IPSec | — | — | **未找到独立实现**（仅 DNS RR 类型引用） |
| IS-IS | `pica/sif/isis/` | 目录 | IS-IS 配置下发 |
| IS-IS | `build/frr/isisd/` | 目录 | IS-IS 运行时（FRR） |
| LLDP | `pica/lldp/` | 目录 | LLDP 协议完整实现 |
| MacSec | `pica/lcmgr/pica_phy_plp.cc` | 文件 | MACsec PHY 初始化/Bypass |
| MacSec | `pica/dot1x/` | 目录 | 802.1X（MACsec 认证前置） |
| MLAG | `pica/sif/mlag/` | 目录 | MLAG 协议实现（邻居/状态/接口） |
| MLAG | `pica/lcmgr/mlag/` | 目录 | MLAG 硬件同步 |
| lacp | `pica/lacp/` | 目录 | LACP 协议完整实现（状态机） |
| MPLS L3VPN | `pica/sif/mpls/` | 目录 | MPLS/VPLS 配置 |
| MPLS L3VPN | `build/frr/bgpd/` (L3VPN) | 目录 | MPLS L3VPN 控制面 |
| Labeled BGP/MPLS | `pica/sif/mpls/` + `build/frr/bgpd/` | 目录 | Labeled Unicast |
| mpls ldp | `build/frr/ldpd/` | 目录 | LDP 运行时（FRR） |
| NAT | — | — | **未找到独立实现** |
| NETCONF | `pica/netconf/` | 目录 | NETCONF Server（libnetconf） |
| RESTCONF | `pica/restconf/` | 目录 | RESTCONF Server（Clixon） |
| NQM | `pica/nqm/` | 目录 | 网络质量监控（ICMP/TCP/UDP/HTTP） |
| OSPF | `xorp/ospf/` | 目录 | OSPF 协议（XORP） |
| OSPF | `pica/sif/ospf/` | 目录 | OSPF 配置下发 |
| OSPF | `build/frr/ospfd/`, `build/frr/ospf6d/` | 目录 | OSPFv2/v3 运行时（FRR） |
| PIM/PIM6/msdp | `xorp/pim/` | 目录 | PIM 协议（XORP） |
| PIM/PIM6/msdp | `pica/sif/pim/`, `pica/sif/msdp/` | 目录 | PIM/MSDP 配置下发 |
| PIM/PIM6/msdp | `build/frr/pimd/` | 目录 | PIM 运行时（FRR） |
| POE | `pica/system/poe_config.cc`, `poe_tree.cc` | 文件 | PoE 配置管理 |
| Port Mirroring | `pica/sif/mirror/` | 目录 | 端口镜像配置 |
| PTP | `meson.build` (INCLUDE_PTP flag) | 配置 | PTP 通过编译宏启用 |
| PTP | — | — | **独立代码目录未找到**（可能在 lcmgr 或外部） |
| QinQ | `pica/sif/sif_qinq_config.cc` | 文件 | QinQ 配置管理 |
| QinQ | `pica/sif/sif_dot1q_tunneling.cc` | 文件 | dot1q tunneling 实现 |
| QoS | `pica/sif/cos/` | 目录 | QoS/CoS 配置 |
| RIB | `xorp/rib/` | 目录 | RIB 路由信息库 |
| RIB | `pica/sif/rib/` | 目录 | RIB 配置下发 |
| RIP | `xorp/rip/` | 目录 | RIP 协议（XORP） |
| RIP | `pica/sif/rip/`, `pica/sif/ripng/` | 目录 | RIP/RIPng 配置下发 |
| RIP | `build/frr/ripd/`, `build/frr/ripngd/` | 目录 | RIP 运行时（FRR） |
| RMON | — | — | **未找到** |
| Route Policy | `xorp/policy/` | 目录 | 路由策略框架（XORP） |
| Route Policy | `pica/policy/` | 目录 | 路由策略 Pica8 扩展 |
| SNMP | `pica/snmp/` | 目录 | SNMP Agent（agent++/snmp++） |
| SNMP | `ovs/net-snmp/` | 目录 | Net-SNMP |
| STP/RSTP/MSTP/PVST | `pica/mstp/` | 目录 | MSTP 完整实现（含所有 STP 变体） |
| STP/RSTP/MSTP/PVST | `pica/rstp/` | 目录 | RSTP 独立实现 |
| UDLD | `pica/sif/udld/` | 目录 | UDLD 协议完整实现 |
| VRRP | `xorp/vrrp/` | 目录 | VRRP 协议（XORP） |
| VRRP | `pica/sif/vrrp_packet.cc` | 文件 | VRRP 报文处理 |
| VRRP | `build/frr/vrrpd/` | 目录 | VRRP 运行时（FRR） |
| VXLAN | `pica/sif/vxlan/` | 目录 | VXLAN 配置与管理 |

---

## 3. 关键入口点和 Makefile 位置

### 3.1 构建系统

| 位置 | 说明 |
|------|------|
| `Makefile` (根目录) | 顶层 Makefile（autotools） |
| `meson.build` (根目录) | Meson 构建主入口（**当前主构建系统**） |
| `xorp/meson.build` | XORP 子系统构建 |
| `pica/meson.build` | Pica 子系统构建 |
| `build_frr.sh` | FRR 编译脚本 |
| `build-xorplus` | XorPlus 编译脚本 |
| `build.sh` / `run-build` | 整体构建入口脚本 |
| `Dockerfile` | Docker 构建环境 |

### 3.2 各子系统主入口文件

| 进程名 | 入口文件 | 说明 |
|--------|----------|------|
| pica_sif | `pica/sif/pica_sif.cc` | Switch Interface 主进程 |
| pica_lcmgr | `pica/lcmgr/main.cc` | Line Card Manager |
| pica_mstp | `pica/mstp/mstp_main.cc` | MSTP 进程 |
| pica_rstp | `pica/rstp/rstp_main.cc` | RSTP 进程 |
| pica_lacp | `pica/lacp/main.cc` | LACP 进程 |
| pica_lldp | `pica/lldp/pica_lldp.cc` | LLDP 进程 |
| pica_dhcp | `pica/dhcp/dhcp_main.cc` | DHCP 进程 |
| pica_dhcp6 | `pica/dhcp6/dhcp6_main.cc` | DHCPv6 进程 |
| pica_eoam | `pica/eoam/main.cc` | Ethernet OAM 进程 |
| pica_nqm | `pica/nqm/nqm_main.cc` | NQM 进程 |
| pica_netconf | `pica/netconf/netconf_server.cc` | NETCONF 进程 |
| pica_restconf | `pica/restconf/pica_restconf.cc` | RESTCONF 进程 |
| pica_login | `pica/system/login_main.cc` | 系统管理进程 |
| pica_igmpsnooping | `pica/igmpsnooping/pica_igmpsnooping.cc` | IGMP Snooping 进程 |
| pica_sh | `pica/cli/picash_main.cc` | CLI Shell |
| pica_dot1x | `pica/dot1x/dot1x_main.cc` | 802.1X 进程 |

### 3.3 测试目录

| 位置 | 说明 |
|------|------|
| `xorp/tests/` | XORP 框架测试 |
| `pica/lcmgr/test/` | lcmgr API 测试 |
| `pica/test_tools/` | Pica 测试工具 |
| `os-dev/driver_utest/` | 驱动单元测试 |
| `os-dev/test/` | OS 层测试 |
| `build/frr/tests/` | FRR 测试 |
| 各模块 `tools/` 子目录 | CLI 模板/测试工具（如 `pica/dhcp/tools/`） |

---

## 4. 协议实现模式

### 4.1 新协议实现框架

每个协议进程遵循统一模式：

```
pica/<protocol>/
├── <proto>_main.cc          # 进程入口，注册到 XRL Router
├── <proto>_node.cc/.hh      # 协议核心节点（业务逻辑）
├── <proto>_module.h         # 模块 ID 定义
├── xrl_<proto>_target.cc/.hh  # XRL 接口实现（接收 CLI 配置）
├── profile_vars.cc/.hh      # 调试/Profile 变量
├── tools/                   # CLI 模板文件
├── Makefile.am              # Autotools 构建
└── meson.build              # Meson 构建
```

### 4.2 协议状态机

- MSTP: `pica/mstp/mstp_sm_*.cc` (bdm/pim/ppm/prs/prt/prx/pst/pti/ptx/tcm)
- LACP: `pica/lacp/ad_sm.cc`
- RSTP: `pica/rstp/rstp_state_machine.cc`
- Ethernet OAM: `pica/eoam/eoam_fsm.cpp`
- ERPS: `pica/lcmgr/erps/erps_ring.cc`
- 802.1X: `pica/dot1x/dot1x_state_machine.cc`

### 4.3 协议报文收发入口

- **收包**: `pica/sif/sif_packet_manager.cc` — 所有协议报文的统一收包分发
- **发包**: 各协议通过 XRL 调用 `pica/lcmgr/pica_tx.cc` 发送
- **芯片收包**: `pica/lcmgr/pica_rx.cc` — 从 SDK 接收报文并上送

### 4.4 配置从 CLI 下发生效的路径

```
CLI (pica/cli) 
  → rtrmgr (xorp/rtrmgr/) 解析配置模板
    → XRL IPC 调用
      → 协议进程 xrl_*_target.cc 接收
        → *_node.cc 处理业务逻辑
          → SIF (pica/sif/) 配置下发
            → lcmgr XRL → SDK 硬件编程
```

- CLI 模板文件位于各模块的 `tools/` 子目录
- 配置管理器: `xorp/rtrmgr/`
- SIF 配置事务: `pica/sif/sifconfig_transaction.cc`

### 4.5 平台能力/Capability 判断

- 编译宏: `meson.build` 中 `cdata.set('INCLUDE_PTP', 1)` 等
- 平台选项: `meson.options` 中 `with-*` 选项
- 运行时 Profile: `profile_vars.cc` (各进程均有)
- 硬件能力: `pica/lcmgr/pica_module_scan.cc` — 扫描芯片模块能力
- SDK 抽象: `pica/lcmgr/pica_sdk_base.hh` — SDK 基类，各芯片继承实现

---

## 5. 命名约定

### 5.1 源文件

| 扩展名 | 语言 | 使用场景 |
|--------|------|----------|
| `.cc` / `.hh` | C++ | 主要代码（Pica8 自研） |
| `.cpp` / `.h` | C++ | 部分旧代码（如 eoam） |
| `.c` / `.h` | C | SDK 接口、内核模块、FRR |

### 5.2 函数/变量命名风格

| 层次 | 风格 | 示例 |
|------|------|------|
| Pica8 C++ | snake_case 类名 + snake_case 方法 | `SifNetlinkSocket::handle_mirror_erspan_update()` |
| XORP 框架 | CamelCase 类 + snake_case 方法 | `XrlBgpTargetBase::handle_bgp_0_3_add_peer()` |
| lcmgr C API | `ctype_pica_` 前缀 | `ctype_pica_add_l2gre_tunnel_initiator()` |
| lcmgr 内部 | `pica_` 前缀 | `pica_add_l2gre_tunnel_initiator()` |
| SDK 类 | `Pica` + 芯片名 + `Sdk` | `PicaBcmSdk`, `PicaDummySdk` |
| XRL 接口 | `xrl_<module>_target.cc` | 统一命名 |
| 模块 ID | `<MODULE>_MODULE_H` | `LCMGR_MODULE_H`, `DHCP_MODULE_H` |

### 5.3 配置文件格式

| 类型 | 格式 | 位置 |
|------|------|------|
| CLI 模板 | XORP template 格式 | `*/tools/*.tp` |
| 构建配置 | Meson + Autotools | `meson.build`, `Makefile.am` |
| 平台配置 | C++ 数组 | `pica/lcmgr/vendor/` |
| YANG 模型 | YANG | `pica/restconf/clixon/yang/` |
| NETCONF 模块 | XML Schema | `pica/netconf/modules/` |

---

## 6. 关键架构说明

### 进程间通信 (IPC)

- **XRL (XORP Resource Locator)**: 所有进程间通信的核心机制
- 接口定义: `xorp/xrl/interfaces/`
- 目标实现: 各模块 `xrl_*_target.cc`
- 客户端: `xorp/xrl/targets/`

### 硬件抽象层次

```
协议进程 → SIF (pica/sif/) → lcmgr (pica/lcmgr/) → SDK (sdk/)
                                    ↓
                            pica_bcm_sdk.cc (BCM)
                            pica_mvl_sdk.cc (Marvell)  
                            pica_dummy_sdk.cc (虚拟)
```

### FRR 集成

- FRR 通过 FPM (Forwarding Plane Manager) 与 SIF 通信
- 入口: `pica/sif/frr/frr_fpm_srv.cc`
- Netlink 消息解析: `pica/sif/frr/fpm_netlink.cc`
