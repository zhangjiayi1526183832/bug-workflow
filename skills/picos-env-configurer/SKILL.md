---
name: picos-env-configurer
description: >
  配置 PicOS 交换机环境的专项 skill。当用户需要对 PicOS 交换机进行任何配置下发操作时立即激活，
  包括但不限于：给出 bug 文档让复现环境、提供飞书云文档描述的拓扑配置、口头描述需要配置的环境、
  提供 TCL 测试脚本需要搭建对应环境、配置 VLAN/STP/PVST/MSTP/LAG/路由/ACL 等任意协议。
  触发关键词：PicOS、pica8、交换机配置、下发配置、配置环境、复现环境、topo、拓扑、
  set vlan、set interface、set protocols、spanning-tree、LAG、聚合口。
  只要用户提到配置交换机、搭建测试环境，就应该使用此 skill，即使用户没有明确说"配置 PicOS"。
---

# PicOS 环境配置 Skill

## 概述

本 skill 负责解析用户提供的各类输入（bug 文档、飞书云文档、口头描述、TCL 脚本），
提取拓扑信息和配置需求，通过 SSH 将配置命令下发到指定的 PicOS 交换机。

---

## 第一步：解析输入，提取配置需求

用户输入可能是以下几种形式，分别处理：

### 形式 A：Bug 文档 / 复现环境
读取 bug 文档，重点提取：
- 测试拓扑（几台交换机，端口连接关系）
- 需要配置的内容（VLAN、STP 模式、bridge-priority、LAG、path-cost 等）
- 软件版本要求（如有）

### 形式 B：飞书云文档
用户提供飞书文档链接，从 URL 中提取 `document_id` 后调用飞书 MCP 工具读取内容。

**飞书 URL 格式与 document_id 提取规则：**
```
https://<tenant>.feishu.cn/docx/<document_id>
https://<tenant>.feishu.cn/wiki/<document_id>
https://<tenant>.larkoffice.com/docx/<document_id>

示例：
https://example.feishu.cn/docx/HIH2dHv21ox9kVxjRuwc1W0jnkf
→ document_id = HIH2dHv21ox9kVxjRuwc1W0jnkf
```

提取 document_id 后使用飞书 MCP 工具读取文档：
- 普通文档：`mcp_lark_mcp_docx_v1_document_rawContent`（path.document_id = 提取的 ID）
- Wiki 文档：先用 `mcp_lark_mcp_wiki_v2_space_getNode` 获取实际 document_id，再读取内容

读取完成后按形式 A 处理提取到的拓扑和配置信息。

### 形式 C：口头描述
用户直接描述需要的环境，参考 `references/picos_cli_reference.md` 中的命令模板，
结合官方文档 https://pica8-fs.atlassian.net/wiki/spaces/PicOS45/overview 生成配置命令。

### 形式 D：TCL 脚本
解析 `picaCliScriptRun` 或 `send_expect` 调用中的配置命令块，提取实际的 set/delete 命令。

---

## 第二步：确认目标设备

**在下发任何配置之前，必须向用户确认设备信息。**

询问用户：
> "我已解析出以下配置，准备下发到 [N] 台交换机。
> 请提供目标设备信息：
> - IP 地址、用户名、密码（可多台）
> - 多台交换机时，请明确每台设备对应拓扑中的哪个角色（SW1/SW2/SW3 等）"

同时询问端口与三层接口的绑定关系：
> "请确认各设备的物理端口与三层接口的绑定方式：
> - 哪些物理端口需要绑定三层 VLAN 接口？
> - 对应的 IP 地址和子网掩码是什么？"

若用户提供新设备，记录每台设备的 `host / user / password / port(默认22)`。

---

## 第三步：生成配置命令

根据解析结果，为每台设备生成 PicOS `set` / `delete` 命令列表。

### CLI 模式规则（重要）

| 场景 | 说明 |
|------|------|
| 原生模式查看 | 直接执行 `show xxx` / `clear xxx`，无需任何前缀 |
| 进入配置模式 | 执行 `configure`，提示符变为 `admin@PICOS#` |
| 配置模式下配置 | 执行 `set xxx` / `delete xxx`，最后 `commit` 提交 |
| 配置模式下查看 | **必须加 `run` 前缀**，例如 `run show vlans`（唯一例外：`show \| display set` 不需要 run） |
| 退出配置模式 | 有未提交配置时用 `exit discard`（丢弃未提交内容）；无未提交配置时可用 `exit` |
| 回滚配置 | `rollback <N>` 回退 N 次 commit，`rollback default` 清空所有配置，**回滚后必须 commit 才生效** |

配置流程：
1. SSH 连接 → 原生模式（`admin@PICOS>`）
2. 执行 `configure` → 进入配置模式（`admin@PICOS#`）
3. 逐条执行 `set` / `delete` 命令
4. 执行 `commit` 提交

### 配置命令规范

参考 `references/picos_cli_reference.md` 中的完整命令模板。核心规范：

```bash
# VLAN
set vlans vlan-id <id>

# 端口 trunk 模式
set interface gigabit-ethernet <port> family ethernet-switching port-mode trunk
set interface gigabit-ethernet <port> family ethernet-switching vlan members <vlan-id>

# 端口 access 模式
set interface gigabit-ethernet <port> family ethernet-switching port-mode access
set interface gigabit-ethernet <port> family ethernet-switching native-vlan-id <vlan-id>

# LAG
set interface gigabit-ethernet <port> ether-options 802.3ad <ae-name>
set interface aggregate-ethernet <ae-name> family ethernet-switching port-mode trunk

# PVST
set protocols spanning-tree force-version 4
set protocols spanning-tree pvst vlan <id> enable true
set protocols spanning-tree pvst vlan <id> bridge-priority <0-61440>

# 提交
commit
```

---

## 第四步：下发配置

使用 `scripts/picos_ssh.py` 脚本通过 SSH 下发配置。

### 下发前先获取设备当前状态

```bash
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --show "show interface brief"
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --show "show version"
```

### 将配置写入临时文件后下发

```python
# 将命令写入临时配置文件
with open("config_sw1.txt", "w") as f:
    f.write("\n".join(commands))

# 下发
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --config-file config_sw1.txt
```

### 也可直接在代码中调用

> 下面示例里的地址、账号、密码一律是占位符，换成你自己的。

```python
import sys
sys.path.insert(0, "scripts")
from picos_ssh import push_config, run_show

# 查看当前状态
run_show("sw-dut1.example.internal", "admin", "<设备密码>", "show interface brief")

# 下发配置
commands = [
    "set vlans vlan-id 100",
    "set interface gigabit-ethernet xe-1/1/1 family ethernet-switching port-mode trunk",
    "set interface gigabit-ethernet xe-1/1/1 family ethernet-switching vlan members 100",
]
push_config("sw-dut1.example.internal", "admin", "<设备密码>", commands)
```

### 多台设备并发下发

```python
from picos_ssh import push_config
import threading

devices = [
    {"host": "sw-dut1.example.internal", "user": "admin", "password": "<设备密码>"},
    {"host": "sw-dut2.example.internal", "user": "admin", "password": "<设备密码>"},
]

def deploy(dev, cmds):
    push_config(dev["host"], dev["user"], dev["password"], cmds)

threads = []
for dev, cmds in zip(devices, commands_list):
    t = threading.Thread(target=deploy, args=(dev, cmds))
    t.start()
    threads.append(t)
for t in threads:
    t.join()
```

---

## 第五步：Linux Shell 诊断（日志 / 抓包 / 路由查询）

需要深入诊断时，可进入 Linux shell 执行以下操作。

### 进入方式

```python
# 原生模式下进入 Linux shell
# 等价于在 CLI 输入：start shell sh
# 配置模式下需加 run：run start shell sh

from picos_ssh import collect_logs, run_tcpdump, run_vtysh
```

### 场景 1：采集设备日志

```python
# 采集 10 秒日志
collect_logs("sw-dut1.example.internal", "admin", "<设备密码>", duration=10)

# 过滤关键字（如只看 ospf 相关）
collect_logs("sw-dut1.example.internal", "admin", "<设备密码>", duration=10, grep="ospf")
```

命令行方式：
```bash
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --logs 10
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --logs 10 --log-grep ospf
```

### 场景 2：tcpdump 抓包

```python
# 在 any 接口抓 20 包
run_tcpdump("sw-dut1.example.internal", "admin", "<设备密码>", interface="any", count=20)

# 指定接口 + 过滤条件
run_tcpdump("sw-dut1.example.internal", "admin", "<设备密码>", interface="eth0", count=50, extra_filter="port 179")
```

命令行方式：
```bash
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --tcpdump any --tcpdump-count 20
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --tcpdump eth0 --tcpdump-count 50 --tcpdump-filter "port 179"
```

### 场景 3：vtysh 路由查询与配置

FRRouting（FRR）管理路由协议（OSPF、BGP、RIP 等），通过 vtysh 访问。

```python
# 查看路由状态
run_vtysh("sw-dut1.example.internal", "admin", "<设备密码>", [
    "show ip route",
    "show bgp summary",
    "show ospf neighbor",
    "show ospf interface",
])

# 下发路由配置（通过 configure terminal 进入配置模式）
run_vtysh("sw-dut1.example.internal", "admin", "<设备密码>", [
    "configure terminal",
    "router ospf",
    "network 198.51.100.0/24 area 0",
    "end",
    "write memory",   # 保存配置
])
```

命令行方式：
```bash
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --vtysh "show ip route" "show bgp summary"
```

---

## 第六步：验证配置

下发完成后，执行 show 命令验证结果：

```bash
# 原生模式验证（不加 run）
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --show "show vlans"
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --show "show spanning-tree pvst interface vlan <id>"
python scripts/picos_ssh.py --host <IP> --user <user> --password <pwd> --show "show lacp interfaces"
```

将验证结果汇报给用户，包括：
- 配置是否成功 commit
- 关键状态是否符合预期（端口 UP/DOWN、STP 角色、VLAN 成员等）
- 如有异常，给出可能原因和修复建议

---

## 参考资料

- CLI 命令速查：`references/picos_cli_reference.md`
- 官方文档：https://pica8-fs.atlassian.net/wiki/spaces/PicOS45/overview
- SSH 工具脚本：`scripts/picos_ssh.py`

---

## 注意事项

- 下发配置前务必先 `show interface brief` 确认端口名称（不同型号端口前缀不同，详见 `references/picos_cli_reference.md` 端口命名规则）
- VLAN 要在 `show vlans` 中显示，必须同时绑定物理端口（`native-vlan-id`）和三层接口（`l3-interface`），下发前需向用户确认绑定关系
- 配置下发失败（commit 报错或命令执行报错）时，自动执行 `rollback 1` + `commit` 回退到上一次干净状态，并告知用户
- 清理配置只在用户明确要求时执行，不主动清理
- `commit` 后验证关键状态是否符合预期，如有异常给出原因和修复建议
- LAG 的 STP path cost 在 PicOS 中是单成员物理端口 cost 的一半（这是 PicOS 的预期行为）
