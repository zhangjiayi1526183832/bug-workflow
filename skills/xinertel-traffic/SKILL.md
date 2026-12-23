---
name: xinertel-traffic
description: >
  使用信而泰（Xinertel / DarYu / Renix）测试仪进行端口预留、L2/L3 打流、收发包统计与连通性验证。
  当用户提到"信而泰"、"Xinertel"、"DarYu"、"Renix"、"打流"、"流量测试"、"发包统计"、
  "StreamBlockStats"、"PortStats" 或需要通过测试仪发包验证时立即触发。
---

# 信而泰（Xinertel）测试仪打流 Skill

## 1. 环境与调用方式

- **执行器**：Windows 本机 `tclsh.exe`
- **Renix 库路径**：`C:/Program Files/Xinertel/Renix3.3.4/server/tcl/renix.itcl`
- **产品类型**：`DARYU`（`xet-edit sysentry_1 -ProductType DARYU`）
- **输入参数（由 Agent / 调用方从拓扑或上下文传入）**：
  - 机框地址：`<CHASSIS_IP>`
  - 发包端口：`//<CHASSIS_IP>/<TX_SLOT>/<TX_PORT>`
  - 收包端口：`//<CHASSIS_IP>/<RX_SLOT>/<RX_PORT>`
  - 采样时长：`<DURATION_MS>`（毫秒，如 `5000`）

## 2. 标准打流流程（Tcl 脚本模板）

1. **打流前检查**：确认被测设备对应物理端口处于 `Enabled` 且 `Physical link is Up`。
2. **编写并运行 Tcl 脚本**（将 `<...>` 替换为实际输入值）：

```tcl
source "C:/Program Files/Xinertel/Renix3.3.4/server/tcl/renix.itcl"
xet-edit sysentry_1 -ProductType DARYU

# 1. 连接机框并预留端口
ConnectChassisCommand ccc -HostnameList "<CHASSIS_IP>"
catch {ccc execute}

set locList [list "//<CHASSIS_IP>/<TX_SLOT>/<TX_PORT>" "//<CHASSIS_IP>/<RX_SLOT>/<RX_PORT>"]
ReservePortCommand rpc -LocationList $locList
catch {rpc execute}
set ports [rpc cget -OnlinePorts]
if {[llength $ports] < 2} {
    puts "ERROR: 预留端口不足，ports=$ports"
    renix_exit
    exit 1
}

Port port_tx -handle [lindex $ports 0]
Port port_rx -handle [lindex $ports 1]

# 2. 建流并指定 RX 端口
StreamTemplate stream1 -upper [port_tx handle]
stream1 sync

SelectRxPortCommand spc -Streamlist [stream1 handle] -RxPortList [port_rx handle]
spc execute

# 3. 构造报文头（按需选择，如 Ethernet.ethernetII / IPv4.ipv4）
CreateHeaderCommand chc -stream [stream1 handle] -HeaderTypes "Ethernet.ethernetII"
chc execute

# 4. 订阅统计视图
CreateResultViewCommand crv_p -DataClassName PortStats
crv_p execute
PageResultView pv -handle [crv_p cget -ResultViewHandle]
SubscribeResultCommand sub_p -ResultViewHandles [crv_p cget -ResultViewHandle]
sub_p execute

CreateResultViewCommand crv_s -DataClassName StreamBlockStats
crv_s execute
PageResultView sv -handle [crv_s cget -ResultViewHandle]
SubscribeResultCommand sub_s -ResultViewHandles [crv_s cget -ResultViewHandle]
sub_s execute

# 5. 开始打流并等待采样
StartAllStreamCommand sac
sac execute
after <DURATION_MS>

# 6. 读取并打印统计
puts "===== StreamBlockStats ====="
set sq [sv lower_objects]
foreach i [$sq lower_objects] {
    $i sync
    puts [$i str]
}

puts "===== PortStats ====="
set pq [pv lower_objects]
foreach i [$pq lower_objects] {
    $i sync
    puts [$i str]
}

# 7. 释放端口与 cl 进程
renix_exit
```

3. **执行命令**：
```powershell
tclsh.exe <script_path.tcl>
```

## 3. 注意事项

- **必须释放端口**：脚本结束（含异常分支）前务必调用 `renix_exit`，避免端口长期被占用。
- **循环创建对象**：在 `foreach` 中实例化 `Port` 时，必须使用唯一对象名（如 `Port p_$idx -handle $ph`），否则会报 `command "p" already exists`。
- **核心统计指标**：重点关注 `StreamBlockStats` 中的 `TxStreamFrames`、`RxStreamFrames`、`RealtimeLossRate`、`RxLossStreamFrames`、`RxFcsErrorFrames`、`AvaLatency`。
