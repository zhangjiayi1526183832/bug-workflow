# PicOS CLI 快速参考

官方文档: https://pica8-fs.atlassian.net/wiki/spaces/PicOS45/overview

## CLI 模式

| 模式 | 提示符 | 进入方式 | 退出方式 |
|------|--------|----------|----------|
| 原生模式 | `admin@PICOS>` | 登录后默认 | — |
| 配置模式 | `admin@PICOS#` | `configure` | `exit`（无未提交配置）/ `exit discard`（有未提交配置，丢弃后退出） |

- **原生模式**：`show` / `clear` 命令直接执行，无需任何前缀
- **配置模式**：`set` / `delete` / `commit` 下发和提交配置；`show` / `clear` 命令需加 `run` 前缀（唯一例外：`show | display set` 不加 run）

---

## 常用 Show 命令（原生模式，直接执行无需前缀）

```bash
show version
show interface brief
show interface gigabit-ethernet <port> brief
show vlans
show spanning-tree
show spanning-tree pvst interface vlan <vlan-id>
show lacp interfaces
show running-config
show mac-address
show lldp neighbors
show route
```

## 配置模式下的 Show / Clear 命令

```bash
# 唯一例外：不需要 run 前缀
show | display set          # 查看所有生效配置（set 格式）

# 其他所有 show / clear 命令必须加 run
run show vlans
run show interface brief
run show spanning-tree pvst interface vlan <id>
run clear spanning-tree detected-protocols
```

---

## 配置模式常用命令模板

### VLAN（含三层接口，show vlans 才会显示）

```bash
# 第一步：创建 VLAN 并关联三层接口名称
set vlans vlan-id <id> l3-interface <l3-name>   # 例：set vlans vlan-id 20 l3-interface vlan20

# 第二步：将物理端口 native vlan 设置为该 VLAN
set interface gigabit-ethernet <port> family ethernet-switching native-vlan-id <vlan-id>

# 第三步：配置三层接口 IP 地址
set l3-interface vlan-interface <l3-name> address <ip> prefix-length <len>

# 仅创建二层 VLAN（show vlans 不显示，但配置已生效）
set vlans vlan-id <id>

# 删除 VLAN
delete vlans vlan-id <id>
```

### 接口 - Access 端口

```bash
set interface gigabit-ethernet <port> family ethernet-switching port-mode access
set interface gigabit-ethernet <port> family ethernet-switching native-vlan-id <vlan-id>
```

### 接口 - Trunk 端口

```bash
set interface gigabit-ethernet <port> family ethernet-switching port-mode trunk
set interface gigabit-ethernet <port> family ethernet-switching vlan members <vlan-id>
set interface gigabit-ethernet <port> family ethernet-switching native-vlan-id <native-vlan>
```

### 接口启用/禁用

```bash
set interface gigabit-ethernet <port> management enable
set interface gigabit-ethernet <port> management disable
```

### LAG（链路聚合）

```bash
set interface gigabit-ethernet <port> ether-options 802.3ad <ae-name>
set interface aggregate-ethernet <ae-name> family ethernet-switching port-mode trunk
set interface aggregate-ethernet <ae-name> family ethernet-switching vlan members <vlan-id>
```

### STP / PVST

```bash
set protocols spanning-tree force-version 4           # 4=PVST, 2=RSTP, 3=MSTP
set protocols spanning-tree pvst vlan <id> enable true
set protocols spanning-tree pvst vlan <id> bridge-priority <0-61440>
set protocols spanning-tree pvst vlan <id> interface <port> path-cost <cost>

# 删除 STP 配置
delete protocols spanning-tree pvst vlan <id>
delete protocols spanning-tree force-version
```

### MSTP

```bash
set protocols spanning-tree mstp bridge-priority <priority>
set protocols spanning-tree mstp configuration name <name>
set protocols spanning-tree mstp configuration revision <num>
set protocols spanning-tree mstp instance <id> vlan <vlan-id>
set protocols spanning-tree mstp instance <id> bridge-priority <priority>
```

### L3 接口 / 路由

```bash
set vlans vlan-id <id> l3-interface <name>
set l3-interface vlan-interface <name> address <ip> prefix-length <len>
set route <prefix>/<len> next-hop <gateway>
```

### OSPF

```bash
set protocols ospf area <area-id> interface <port>
set protocols ospf area <area-id> interface <port> interface-type p2p
```

### 提交、退出与回滚

```bash
# 提交当前配置
commit

# 退出配置模式（有未提交配置时不能直接 exit）
exit discard          # 丢弃未提交的配置并退出
# exit               # 仅在无未提交配置时可用

# 回滚（回滚后必须 commit 才生效）
rollback 1            # 回退到上一次 commit 的配置
rollback 2            # 回退到两次 commit 之前的配置
rollback default      # 清空所有配置（恢复出厂）
commit                # 回滚后必须执行 commit 才真正生效
```

---

## 端口命名规则

PicOS 端口命名格式：`<类型>-<fpc>/<pic>/<port>`，通常为 `<类型>-1/1/<n>`

| 前缀 | 速率 | 示例 |
|------|------|------|
| `ge-` | 1 GbE（千兆） | `ge-1/1/1` |
| `xe-` | 10 GbE（万兆） | `xe-1/1/1` |
| `te-` | 10 GbE（万兆，部分型号） | `te-1/1/1` |
| `ce-` | 100 GbE | `ce-1/1/1` |
| `et-` | 400 GbE | `et-1/1/1` |
| `ae` | 聚合以太网（LAG） | `ae1`, `ae2` |
| `lo` | Loopback | `lo` |

> **重要**：不同硬件型号端口前缀不同。下发配置前务必先执行 `show interface brief` 确认实际端口名称，不可臆测。

---

## STP Path Cost 参考（IEEE 802.1D-2004）

| 端口速度 | Path Cost |
|----------|-----------|
| 10M | 2,000,000 |
| 100M | 200,000 |
| 1G | 20,000 |
| 2.5G | 8,000 |
| 5G | 4,000 |
| 10G | 2,000 |
| 25G | 800 |
| 40G | 500 |
| 100G | 200 |
| 400G | 50 |

> **注意**：LAG 接口的 path cost 在 PicOS 中为单成员物理端口 cost 的一半。

---

## Linux Shell 模式

通过 `start shell sh` 进入（原生模式），或 `run start shell sh`（配置模式）。  
提示符：`admin@PICOS:~$`，用 `exit` 返回原生 CLI。

### 日志采集

```bash
# 采集 N 秒日志
timeout <N> tail -f /var/log/messages

# 带过滤
timeout <N> tail -f /var/log/messages | grep -i <keyword>
```

### tcpdump 抓包

```bash
# 需要 sudo
sudo tcpdump -c <count> -i <interface> -n

# 常用示例
sudo tcpdump -c 20 -i any -n                          # 抓任意接口 20 包
sudo tcpdump -c 50 -i eth0 -n port 179                # 抓 BGP 包
sudo tcpdump -c 50 -i any -n host 10.1.1.2            # 抓指定主机
sudo tcpdump -c 20 -i any -n -w /tmp/cap.pcap         # 保存为 pcap 文件
```

> 接口名参考 `show interface brief` 输出，Linux 下物理口名称可能与 PicOS CLI 不同（如 `xe-1/1/1` 在 Linux 下可能显示为 `swp1`）。

### vtysh（FRRouting 路由管理）

```bash
sudo vtysh           # 进入 vtysh，提示符变为 PICOS#
exit                 # 退出 vtysh 回 Linux shell
```

**vtysh 常用 show 命令：**

```
show ip route                    # 查看路由表
show bgp summary                 # BGP 邻居状态
show bgp neighbors               # BGP 邻居详情
show ospf neighbor               # OSPF 邻居状态
show ospf interface              # OSPF 接口状态
show ospf database               # OSPF LSDB
show running-config              # 查看 FRR 当前配置
```

**vtysh 配置命令（在 vtysh 内）：**

```
configure terminal               # 进入配置模式，提示符变为 PICOS(config)#
router ospf                      # 进入 OSPF 配置
  network <prefix> area <id>
router bgp <asn>                 # 进入 BGP 配置
  neighbor <ip> remote-as <asn>
end                              # 退出配置模式回 PICOS#
write memory                     # 保存 FRR 配置到文件（持久化）
```

> **注意**：vtysh 配置的是 FRR 路由协议层，与 PicOS `set protocols` 配置相互独立。修改后用 `write memory` 保存，否则重启后丢失。
