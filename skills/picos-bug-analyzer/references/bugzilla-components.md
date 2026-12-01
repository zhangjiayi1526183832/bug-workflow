# Bugzilla Component 列表（PICOS 产品）

以下是从 `http://10.10.50.11/bugs/enter_bug.cgi?product=PICOS` 抓取的
完整 Bugzilla Component 列表，供代码结构档案生成时参考。

## 组件分类

### 协议 / 特性组件

| Component | 说明 |
|-----------|------|
| ACL | 访问控制列表 |
| ARP/NDP | 地址解析 / 邻居发现 |
| BFD | 双向转发检测 |
| BGP | 边界网关协议 |
| DHCP client / DHCP Server / Dhcp Relay / DHCP Snooping | DHCP 系列 |
| Dhcp6 Client / DHCP6 relay / DHCPv6 guard / DHCPv6 snooping | DHCPv6 系列 |
| ECMP | 等价多路径 |
| ERPS | 以太环网保护 |
| ERSPAN | 封装远程端口镜像 |
| Ethernet OAM | 以太网运维管理 |
| EVPN | 以太网 VPN |
| FDB(mac) | MAC 地址转发表 |
| GRE | 通用路由封装 |
| IGMP Snooping/MVR / IGMP/MLD | 组播系列 |
| IP Routing / route(...) | IP 路由 |
| IPSec | IP 安全 |
| IS-IS | 中间系统到中间系统 |
| LLDP | 链路层发现协议 |
| MacSec / Media Access Control Security | MAC 安全 |
| MLAG / lacp | 多机箱链路聚合 |
| MPLS L3VPN / Labeled BGP/MPLS / mpls ldp | MPLS 系列 |
| NAT | 网络地址转换 |
| NETCONF / RESTCONF | 网络配置协议 |
| NQM | 网络质量管理 |
| OSPF | 开放最短路径优先 |
| PIM/PIM6/msdp | 协议无关组播 |
| POE | 以太网供电 |
| Port Mirroring | 端口镜像 |
| PTP | 精确时间协议 |
| QinQ / VLAN / PVLAN / Voice VLAN | VLAN 系列 |
| QoS | 服务质量 |
| RIB | 路由信息库 |
| RIP | 路由信息协议 |
| RMON | 远程网络监控 |
| Route Policy | 路由策略 |
| SNMP | 简单网络管理协议 |
| STP/RSTP/MSTP/PVST | 生成树系列 |
| UDLD | 单向链路检测 |
| VRRP | 虚拟路由冗余协议 |
| VXLAN | 虚拟扩展局域网 |

### LCMGR 组件（命令管理层）

| Component | 推测对应模块 |
|-----------|-------------|
| lcmgr_acl | ACL 命令管理 |
| lcmgr_copp | CoPP 命令管理 |
| lcmgr_crossflow | 跨流命令管理 |
| lcmgr_ctc | CTC 驱动命令管理 |
| lcmgr_l2 | 二层命令管理 |
| lcmgr_l3 | 三层命令管理 |
| lcmgr_lag | LAG 命令管理 |
| lcmgr_load-distribution | 负载分担命令管理 |
| lcmgr_mlag | MLAG 命令管理 |
| lcmgr_moniter | 监控命令管理 |
| lcmgr_mpls | MPLS 命令管理 |
| lcmgr_oam | OAM 命令管理 |
| LCMGR_others | 其它命令管理 |
| lcmgr_ovs | OVS 命令管理 |
| lcmgr_port | 端口命令管理 |
| lcmgr_ptp | PTP 命令管理 |
| lcmgr_roce | RoCE 命令管理 |
| lcmgr_rtl | RTL 驱动命令管理 |
| lcmgr_snmp | SNMP 命令管理 |
| lcmgr_stack | 堆叠命令管理 |
| lcmgr_stm | STM 命令管理 |
| lcmgr_tm | TM 命令管理 |
| lcmgr_tunnel | 隧道命令管理 |
| lcmgr_vlan | VLAN 命令管理 |

### 驱动组件

| Component | 说明 |
|-----------|------|
| driver_bcm | Broadcom 驱动 |
| driver_ctc | CTC 驱动 |
| driver_rtl | Realtek 驱动 |

### 系统组件

| Component | 说明 |
|-----------|------|
| CLI/aes256 | CLI 加密 |
| kernel | 内核相关 |
| license | 许可证 |
| ONIE/rboot/upgrade/upgrade2 | 系统升级引导 |
| Picos-V | Picos 虚拟化 |
| picos_monitor | 系统监控 |
| Self-signed certificate | 自签名证书 |
| System Build | 系统构建 |
| System Management | 系统管理 |
| System OEM | OEM 定制 |
| System Security | 系统安全 |
| Tech_support | 技术支持 |
| Document | 文档 |

### 其它

| Component | 说明 |
|-----------|------|
| AAA(radius,tacacs,ldap) | 认证授权计费 |
| AI(PFC,ECN,RoCE,DCBX,ETS,MOD,TCB...) | AI/数据中心功能 |
| Anycast Gateway | 任播网关 |
| block untagged packets | 阻止无标签报文 |
| COPP | 控制面保护 |
| Counter | 计数器 |
| ddos | DDoS 防护 |
| EEE | 节能以太网 |
| ETS | 增强传输选择 |
| Flexible | 灵活配置 |
| FRR | 自由路由 |
| gNMI | gRPC 网络管理接口 |
| GVRP/MVRP | VLAN 注册协议 |
| IP-VPN | IP VPN |
| IPFIX | IP 流信息导出 |
| IPSG | IP 源防护 |
| IPV6 | IPv6 |
| L2 trace | 二层追踪 |
| l3-interface | 三层接口 |
| loopback detection | 环回检测 |
| mac-map | MAC 映射 |
| mice-elpephant-flow | 大象流检测 |
| MTU | 最大传输单元 |
| NAC(802.1x,mab,web) | 网络准入控制 |
| nd snooping | ND 嗅探 |
| pbr(nexthop-group) | 策略路由 |
| PAM AAA authentication | PAM 认证 |
| ping | Ping |
| Port-security | 端口安全 |
| port/lag | 端口/LAG |
| Raguard | RA 防护 |
| Rate-limit | 速率限制 |
| RMON | 远程监控 |
| sflow | sFlow |
| Stacking | 堆叠 |
| stm | STM |
| storm-control | 风暴控制 |
| Uplink Failure Detection (UFD) | 上行故障检测 |
| URPF | 单播反向路径转发 |
| VPLS | 虚拟专用 LAN 服务 |
| VRF | 虚拟路由转发 |
| Wred | 加权随机早期检测 |
| xovs | 跨 OVS |
| loopbackdetection | 环回检测 |
| mlag | MLAG |
| openvswitch | Open vSwitch |
