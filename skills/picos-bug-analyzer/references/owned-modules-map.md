# 负责模块专用定位映射

按以下规则路由分析：

- 联合 Component、标题、描述、评论、CLI 命令和日志识别模块；不要只按单个关键词判断。
- 一次只选择一条与主症状最匹配的处理链。默认提出 1 个主假设；证据确有歧义时最多增加 2 个备选假设。
- 输出 2–6 个按 bullet 或编号计数的优先代码点。每项只指定一个主文件、类、函数、field、XRL 或 CLI node，可附相关符号；说明其链路角色和与证据的关联。
- 信息不足时先列证据缺口，例如原始命令、完整错误、协议名、XRL 错误、关键日志、配置差异、收发计数或硬件响应；不要用扩大目录范围代替证据。
- 只有满足本模块的扩大条件时才进入邻域，并明确写出扩大原因。未满足时保持在主链，不并列罗列相邻模块。
- 症状路由表中的首选代码点是候选集合；最终按当前证据从对应行选取约 2–6 个，不要把多行合并成宽泛清单。

## Recovery Procedures

### 识别信号

- Component 或描述出现 `Recovery Procedures`，并有 `rollback`、`commit confirmed`、`auto rollback`、`configuration history`、`pica.conf.*`、回滚编号、确认超时或配置历史差异等信号。
- 将“恢复”与 CLI 候选配置恢复语义绑定；仅有 `recovery` 字样不能命中本模块。

### 模块边界

- 负责 manual rollback 选择/加载、配置历史保存/轮转、commit-confirmed 超时自动回滚，以及 operational/configuration 两类 rollback 展示。
- manual rollback 涉及 `pica/cli/pica_cli.cc` 与 `xorp/rtrmgr/slave_conf_tree.cc`；commit-confirmed 自动回滚涉及 `pica/cli/picash_base.cc` 和 `xorp/rtrmgr/xrl_rtrmgr_interface.cc` 的 master config tree。
- `pica/cli/pica_cli.cc::SwitchCLI::add_rollback_subtree` 只扫描历史文件并动态构建 rollback CLI command tree，不解析或合并配置树。
- `pica/shell/rollback.sh` 只服务 operational `show system rollback` 的 list/cat/diff，不参与配置加载、保存或轮转。
- 排除 ERPS、协议 graceful restart、进程/板卡/硬件 recovery；不要因同名日志进入这些模块。

### 处理链路

1. Manual rollback：`pica/cli/pica_cli.cc::SwitchCLI::rollback_text_entry_func` 选择历史文件并启动线程 → `pica/cli/pica_cli.cc::thread_load_config` 丢弃候选修改后调用 → `xorp/rtrmgr/slave_conf_tree.cc::SlaveConfigTree::load_from_file` 解析并 merge 到候选树。
2. 历史保存/轮转：`pica/cli/pica_cli.cc::SwitchCLI::save_rollback_func` 在 C++ 中执行 `rename` 轮转并触发配置保存；该链不经过 `rollback.sh`。
3. Commit confirmed：`pica/cli/pica_cli.cc::SwitchCLI::commit_func` 设置参数状态 → `pica/cli/picash_base.cc::XorpShell::commit_changes` 内调用 `_rtrmgr_client.send_apply_config_change(...)` → `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::rtrmgr_0_1_apply_config_change` → `XrlRtrmgrInterface::apply_config_change_done_cb` 创建 one-shot timer → `XrlRtrmgrInterface::rollback_config` → `XrlRtrmgrInterface::load_config_done`。
4. `pica/cli/pica_cli.cc::SwitchCLI::_commit_confirmed`（field）与 `SwitchCLI::_auto_rollback_timeout`（field）只是从 CLI 传递确认模式和超时的参数状态，不是 timer callback 或加载函数。
5. 自动回滚由 `XrlRtrmgrInterface::rollback_config` 调用 master config tree 的 `load_config`；不经过 `thread_load_config` 或 `SlaveConfigTree::load_from_file`。
6. Show 分流：operational `show system rollback list|file|compare to` CLI nodes 由 `pica/etc/common/templates/xorpsh.cmds`（及平台派生模板）调用 `pica/shell/rollback.sh`；configuration mode compare 走 `pica/cli/pica_cli.cc::SwitchCLI::compare_with_rollback` → `xorp/rtrmgr/slave_conf_tree.cc::SlaveConfigTree::make_diff_with_file`。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| manual rollback 选择后加载失败、卡顿、候选修改未丢弃或内容未生效 | 1. `pica/cli/pica_cli.cc::SwitchCLI::rollback_text_entry_func`<br>2. `pica/cli/pica_cli.cc::thread_load_config`<br>3. `xorp/rtrmgr/slave_conf_tree.cc::SlaveConfigTree::load_from_file` | 检查历史编号到文件映射、线程/锁、丢弃候选修改时机、文件解析与 merge 错误回传；不要把 `add_rollback_subtree` 或 `rollback.sh` 当作配置合并点。 |
| rollback CLI 历史项缺失、编号命令树错误 | 1. `pica/cli/pica_cli.cc::SwitchCLI::add_rollback_subtree`<br>2. `pica/cli/pica_cli.cc::SwitchCLI::rollback_text_entry_func` | 检查历史文件扫描、编号到文件映射和动态 CLI command tree；不检查配置树 merge。 |
| 配置历史缺失、覆盖或轮转顺序错误 | 1. `pica/cli/pica_cli.cc::SwitchCLI::save_rollback_func`<br>2. `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::rtrmgr_0_1_apply_config_change` | 检查 C++ `rename` 轮转、保存触发时机、路径/权限及 commit 并发；`rollback.sh` 不在保存链。 |
| commit confirmed 未确认却不回滚、提前回滚或确认后仍回滚 | 1. `pica/cli/pica_cli.cc::SwitchCLI::commit_func`<br>2. `pica/cli/picash_base.cc::XorpShell::commit_changes`<br>3. `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::rtrmgr_0_1_apply_config_change`<br>4. `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::apply_config_change_done_cb`<br>5. `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::rollback_config`<br>6. `xorp/rtrmgr/xrl_rtrmgr_interface.cc::XrlRtrmgrInterface::load_config_done` | 检查 `commit_changes` 内 `_rtrmgr_client.send_apply_config_change(...)` 的参数传递、确认清理、one-shot timer 生命周期/单位和 master tree `load_config` 完成结果。 |
| operational show rollback list/file/diff 错误 | 1. `pica/etc/common/templates/xorpsh.cmds::show system rollback list/file/compare to` CLI nodes<br>2. `pica/shell/rollback.sh::show_list/show_config/show_diff` command cases | 检查模板 token、历史文件路径及 list/cat/diff 输出；脚本不参与加载或保存。 |
| configuration mode compare 错误 | 1. `pica/cli/pica_cli.cc::SwitchCLI::compare_with_rollback`<br>2. `xorp/rtrmgr/slave_conf_tree.cc::SlaveConfigTree::make_diff_with_file` | 检查所选文件、path segments、候选树基准和 diff 返回；不要误走 operational 脚本。 |

### 扩大条件

- manual rollback 的日志/调用栈出现文件解析、节点冲突或 merge 错误时，保持在 `SlaveConfigTree::load_from_file`；自动回滚问题则只跟 master config tree `load_config`，不得混链。
- 只有 operational show 的脚本返回、文件缺失或权限异常，才深挖 `rollback.sh`/文件系统；保存轮转异常回到 `SwitchCLI::save_rollback_func`。
- ERPS、graceful restart、硬件恢复必须有各自协议/板卡证据后另行路由，不能作为本模块备选假设。

### 搜索符号

`SwitchCLI::rollback_text_entry_func`、`thread_load_config`、`SlaveConfigTree::load_from_file`、`SwitchCLI::add_rollback_subtree`、`SwitchCLI::save_rollback_func`、`SwitchCLI::commit_func`、`SwitchCLI::_commit_confirmed`（field）、`SwitchCLI::_auto_rollback_timeout`（field）、`XorpShell::commit_changes`、`_rtrmgr_client.send_apply_config_change(...)`、`XrlRtrmgrInterface::rtrmgr_0_1_apply_config_change`、`XrlRtrmgrInterface::apply_config_change_done_cb`、`XrlRtrmgrInterface::rollback_config`、`XrlRtrmgrInterface::load_config_done`、`SwitchCLI::compare_with_rollback`、`SlaveConfigTree::make_diff_with_file`、`show system rollback` CLI nodes。

## CLI/aes256

### 识别信号

- 命中 CLI 敏感字段、`aes256`、密码加密类型迁移、密文写入候选配置、解密失败、`commands_with_keys`、`encode_aes256`、`decode_aes256` 或 `common_decode_aes256`。
- 同时记录具体 CLI、敏感字段名、协议名、配置密文和消费端 XRL/错误日志；先判断失败发生在写入前、AES 编解码还是协议消费阶段。

### 模块边界

- 负责 CLI 敏感字段识别、加密类型选择/迁移、候选树密文写入、公共 AES-256-CBC 编解码及具体协议 target 的消费调用。
- 排除登录用户密码 hash、MACsec AES、IPsec AES；这些机制即使含 AES/password 也不进入本链。
- 未知消费协议时不要扫描全部协议 target；先索取协议名和 XRL 错误，最多列 1–2 个由证据命中的候选消费点。

### 处理链路

1. `pica/cli/pica_cli.cc` 的 `commands_with_keys`（field/container）识别需保护的 CLI/字段，`SwitchCLI::update_system_password_encryption_type` 选择或迁移加密类型。
2. CLI 将处理后的密文写入候选配置树，再进入 commit。
3. `pica/lib/pica_common.cc::encode_aes256`、`pica/lib/pica_common.cc::decode_aes256`、`pica/lib/pica_common.cc::common_decode_aes256` 提供公共编解码。
4. 具体协议 target 读取配置/XRL 密文后，可能直接调用 `decode_aes256`，也可能调用 `common_decode_aes256`；必须以该 target 的实际调用点为准，错误沿 target 返回。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| 敏感字段未加密、错误字段被加密或候选配置写入错误 | 1. `pica/cli/pica_cli.cc::commands_with_keys`（field/container）<br>2. `pica/cli/pica_cli.cc::SwitchCLI::update_system_password_encryption_type`<br>3. `pica/cli/pica_cli.cc` 中证据命中的候选树写入函数 | 检查命令匹配粒度、字段索引、加密类型、明文/密文标记和写树时机。 |
| 加密类型切换、升级或迁移后密文异常 | 1. `pica/cli/pica_cli.cc::SwitchCLI::update_system_password_encryption_type`<br>2. `pica/lib/pica_common.cc::decode_aes256`<br>3. `pica/lib/pica_common.cc::encode_aes256` | 检查旧类型识别、先解后加顺序、重复加密、空值和迁移失败回滚。 |
| 公共 AES 编码/解码失败或 round-trip 不一致 | 1. `pica/lib/pica_common.cc::encode_aes256`<br>2. `pica/lib/pica_common.cc::decode_aes256`<br>3. `pica/lib/pica_common.cc::common_decode_aes256` | 检查输入格式、长度/padding、密钥/IV 来源、错误返回和兼容格式。 |
| 已知协议 target 报解密/XRL 错误 | 1. `<证据命中的具体协议 target 文件>::<直接调用 decode_aes256 或 common_decode_aes256 的函数>`<br>2. `pica/lib/pica_common.cc::decode_aes256`<br>3. `pica/lib/pica_common.cc::common_decode_aes256` | 先确认消费 target 实际选择的解码入口，再反查收到的原始值、类型标记、参数和错误传播。 |
| 协议未知，仅知提交或运行失败 | 1. `pica/cli/pica_cli.cc::commands_with_keys`（field/container）<br>2. `pica/cli/pica_cli.cc::SwitchCLI::update_system_password_encryption_type` | 先列协议名、失败 CLI、XRL target/method 和完整错误为证据缺口；拿到证据后补具体消费函数。 |

### 扩大条件

- 只有明确协议名、target 名、XRL method、调用栈或协议日志命中时，才进入对应消费 target；未知时不得枚举协议目录。
- 只有公共编解码单测/日志显示同一输入在 `pica_common.cc` 内失败，才把主假设移到 AES 实现。
- 出现登录认证 hash、MACsec 或 IPsec 配置证据时退出本映射并重新路由。

### 搜索符号

`commands_with_keys`（field/container）、`SwitchCLI::update_system_password_encryption_type`、`encode_aes256`、`decode_aes256`、`common_decode_aes256`、`aes256`、`password-encryption`、具体协议 target/XRL method。

## Ping

### 识别信号

- 一次性 operational `ping`/`ping6` CLI，包含 IPv4/IPv6、VRF、source、interface、packets、deadline、interval、tos、ttl、size 等参数或 `ping.sh` 输出。
- 先区分 source 两类模板：短语法传 `-o source`；含 deadline/interval/tos/ttl/size 等长组合的节点可直接传 `-I source`。

### 模块边界

- 默认只分析 `pica/etc/common/templates/misc.cmds` 到 `pica/shell/ping.sh` 的 CLI 参数生成、校验与底层 ping 执行。
- 普通 Ping 不是 NQM 持久探测；NQM 仅可作为外部对照，不进入主链。
- VRF、route、ACL、CoPP 属于转发邻域；参数和实际退出语义确认后仍有转发证据时才进入。

### 处理链路

1. `pica/etc/common/templates/misc.cmds::ping <IP>`/`ping6 <IPv6>` CLI nodes 给 family 初值并生成 `ping.sh ipv4|ipv6 <vrf> ...`。
2. 短 source nodes（如 `ping <IP> source <address>`）传 `-o`；`pica/shell/ping.sh` 校验 source 格式、本机地址及 family 后转换成底层 `-I`。
3. deadline/interval/tos/ttl/size 等长组合 source nodes 可在模板中直接传 `-I source`，因此脚本把它当 interface 参数，绕过 `-o` 分支的 source 格式、本机地址和 source/destination family 一致性校验。
4. 模板 family 只是初值；`ping.sh` 从最终参数中的 destination 再判 IPv4/IPv6，并据此执行 `ping -4` 或 `ping -6`。
5. `ping.sh` 最终无条件 `exit 0`，不传播底层 ping 的非零状态；底层 ping 失败时 CLI 仍可能表现为命令成功。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| CLI 语法拒绝、参数位置错、help/默认值或 packets 映射错误 | 1. `pica/etc/common/templates/misc.cmds::ping <IP>` CLI nodes<br>2. `pica/etc/common/templates/misc.cmds::ping6 <IPv6>` CLI nodes<br>3. `pica/shell/ping.sh` | 检查模板 token、默认 `-c 5`、packets → `-c`、参数边界和脚本最终参数串。 |
| 短 source 语法被拒、地址不存在或 family 不匹配 | 1. `pica/etc/common/templates/misc.cmds::ping <IP> source <address>` CLI node<br>2. `pica/etc/common/templates/misc.cmds::ping <IP> packets <packets> source <address>` CLI node<br>3. `pica/shell/ping.sh::-o source validation and -I conversion` | 检查 `-o` 传参、source 格式/本机地址、source family 与 destination 重判结果。 |
| 长组合 source 未校验、行为与短语法不一致 | 1. `pica/etc/common/templates/misc.cmds::ping <IP> packets <packets> deadline <deadline> source <address> ...` CLI nodes<br>2. `pica/etc/common/templates/misc.cmds::ping6 <IPv6> packets <packets> deadline <deadline> source <address> ...` CLI nodes<br>3. `pica/shell/ping.sh::-I interface branch` | 检查模板是否直接传 `-I source`；该值会绕过 `-o` source validation，不要误判为脚本已校验。 |
| 模板 family 与 destination 实际 family 不一致，或 IPv4/IPv6 分支错误 | 1. `pica/etc/common/templates/misc.cmds::ping/ping6 family argument` CLI nodes<br>2. `pica/shell/ping.sh::destination-based ver reassignment`<br>3. `pica/shell/ping.sh::ping -4/-6 execution branch` | 检查 destination 在参数串中的位置、脚本重判结果、VRF 上下文和最终二进制参数。 |
| 底层 ping 明确失败但 CLI/上层显示成功 | 1. `pica/shell/ping.sh::ping -4/-6 execution branch`<br>2. `pica/shell/ping.sh::unconditional exit 0` | 对照底层 stderr/返回码与脚本固定成功退出；不能仅凭 CLI success 认定转发成功。 |
| 最终命令正确且底层失败证据指向转发 | 1. `pica/etc/common/templates/misc.cmds::命中的具体 ping/ping6 CLI node`<br>2. `pica/shell/ping.sh::ping -4/-6 execution branch`<br>3. `<证据命中的具体 VRF/route/ACL/CoPP 文件与函数>` | 先证明 AF、VRF、destination、`-I`、`-c` 正确并记录真实底层结果，再按抓包/计数只进入一个邻域。 |

### 扩大条件

- 必须取得脚本 trace/最终命令和底层 ping 的真实 stderr/退出状态；脚本自身的 `0` 不能作为成功证据。
- 只有抓包、路由查询、ACL hit、CoPP counter 或明确错误证明转发层异常，才进入对应的一个邻域。
- 若问题是周期 probe、统计、阈值或 reaction，改路由到 NQM，不把它作为 Ping 备选链。

### 搜索符号

`misc.cmds::ping <IP>` CLI nodes、`misc.cmds::ping6 <IPv6>` CLI nodes、`-o`、`-I`、`ping.sh` source validation、destination-based `ver` reassignment、`ping -4`、`ping -6`、unconditional `exit 0`。

## L2 trace

### 识别信号

- 外部 CLI/用户名称为 `tracemac`，内部实现、进程和日志名称为 `l2trace`。
- 命中 destination MAC、VLAN、enable、固定 BPDU/CFM 捕获、LTM、LTR、hop、`send_LTM`、`recv_LTM`、`forward_LTM`、`send_LTR` 或 `recv_LTR`。

### 模块边界

- `pica/etc/common/templates/l2trace.tp` 只配置 tracemac enable/disable；不是用户可配置 packet filter。
- `pica/sif/l2trace/l2traceconfig.cc::L2traceConfig::apply_config` 按 enable 状态安装/删除固定 `Mac::L2TRACE_MULTICAST()` BPDU 捕获，以及 system MAC + `ETH_TYPE_CFM` 规则；不要描述为同步用户 filter 给 LCMGR。
- LCMGR 负责 LTM/LTR 收发、下一跳查询和转发；FDB/VLAN 只在首跳后中断/错误出口且有 MAC/VLAN 证据时进入。
- 排除 L3 traceroute；不要把主范围扩大为完整 EOAM。

### 处理链路

1. `pica/etc/common/templates/l2trace.cmds::tracemac` operational CLI node 启动 `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::start`；`l2trace.tp` 只提供 enable/disable 配置。
2. `L2traceConfig::apply_config` 根据 enable/disable 安装或删除固定 `Mac::L2TRACE_MULTICAST()` BPDU 捕获和 system MAC + `ETH_TYPE_CFM` 规则。
3. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::send_LTM` 发请求；`l2trace_sync.cc::L2traceSyncNode::recv_LTM` 是 `pica_get_port_by_mac_vlan` 的调用点，`pica/lcmgr/pica_lcmgr_api.cc::pica_get_port_by_mac_vlan` 是实现及 FDB SDK 查询点；查询命中后 `recv_LTM` 调用 `send_LTR` 并按 TTL 调 `forward_LTM`，未命中则发无 egress 信息的 LTR。
4. `L2traceSyncNode::recv_LTR` 收集结果；打印工具真实流程为 `ShowL2trace::is_l2trace_enable` → `ShowL2trace::encode_cfm_packet` 请求 LCMGR → `ShowL2trace::packet_by_port_response` 中 `sleep(2)` → 单次 `send_get_tracemac_mac_info` → `ShowL2trace::print_l2trace_mac_info` 打印。
5. 打印工具没有 timeout/poll/retry/排序/去重职责；不要为这些不存在的机制生成定位点。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| tracemac CLI 拒绝、destination/VLAN 传参错或工具未启动 | 1. `pica/etc/common/templates/l2trace.cmds::tracemac` CLI node<br>2. `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::start` | 检查 token、MAC/VLAN 参数、工具启动和 enable-check 请求。 |
| enable/disable 不生效或固定捕获规则错误 | 1. `pica/etc/common/templates/l2trace.tp::tracemac enable/disable` CLI nodes<br>2. `pica/sif/l2trace/l2traceconfig.cc::L2traceConfig::apply_config` | 检查状态变更及固定 multicast BPDU、system MAC + CFM EtherType 规则的增删；不要寻找用户 filter 或 LCMGR 同步。 |
| LTM 首跳未发送/接收 | 1. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::send_LTM`<br>2. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::recv_LTM`<br>3. `pica/sif/l2trace/l2traceconfig.cc::L2traceConfig::apply_config` | 检查报文构造、固定捕获规则、入口端口/VLAN和首跳计数。 |
| 首跳后中断、错误出口，且有 MAC/VLAN 证据 | 1. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::recv_LTM`<br>2. `pica/lcmgr/pica_lcmgr_api.cc::pica_get_port_by_mac_vlan`<br>3. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::forward_LTM`<br>4. `<证据命中的具体 FDB 或 VLAN 文件与函数>` | `recv_LTM` 是调用点，`pica_lcmgr_api.cc::pica_get_port_by_mac_vlan` 是实现/FDB SDK 查询点；仅在该症状和 MAC/VLAN 证据门控满足时提升为优先点。 |
| LTR 未返回或 hop 字段错误 | 1. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::send_LTR`<br>2. `pica/lcmgr/l2trace/l2trace_sync.cc::L2traceSyncNode::recv_LTR`<br>3. `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::get_l2trace_mac_info_response` | 检查 transaction id、回程字段、结果交付；不要添加不存在的排序/去重逻辑。 |
| 结果为空、过早读取或打印异常 | 1. `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::packet_by_port_response`<br>2. `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::get_l2trace_mac_info_response`<br>3. `pica/sif/l2trace/tools/print_l2trace.cc::ShowL2trace::print_l2trace_mac_info` | 检查固定 `sleep(2)` 后的单次获取、XRL 返回和字段长度；不存在 poll/retry/timeout manager。 |

### 扩大条件

- 只有“首跳后中断/错误出口”且 FDB dump、MAC move/缺失、VLAN membership/translation 或 LTM/LTR VLAN 字段异常，才进入具体 FDB/VLAN 点。
- 只有 EOAM 通用封装/收发日志直接失败，才检查共享 EOAM 层；不得默认展开完整 EOAM。
- 出现 IP hop、TTL 或 `traceroute` 命令时重新路由到 L3 traceroute。

### 搜索符号

`l2trace.tp::tracemac enable/disable` CLI nodes、`L2traceConfig::apply_config`、`Mac::L2TRACE_MULTICAST()`、`ETH_TYPE_CFM`、`L2traceSyncNode::send_LTM`、`L2traceSyncNode::recv_LTM`、`pica_get_port_by_mac_vlan`、`L2traceSyncNode::forward_LTM`、`L2traceSyncNode::send_LTR`、`L2traceSyncNode::recv_LTR`、`ShowL2trace::is_l2trace_enable`、`ShowL2trace::packet_by_port_response`、`ShowL2trace::get_l2trace_mac_info_response`、`ShowL2trace::print_l2trace_mac_info`。

## NQM

### 识别信号

- Component/描述出现 NQM、network quality monitor、持久 probe/test、ICMP test、timeout、sent/received、statistics、threshold 或 reaction。
- 识别 `config running deny`、socket/start 失败、sent 增长但 received 不增、统计错误或 VRRP reaction 未触发/误触发。

### 模块边界

- 负责 NQM 模板/XRL 配置、测试对象生命周期、ICMP socket/probe、定时器、回复校验、probe history/stat、threshold 和 VRRP reaction。
- 收包/校验主点在 `pica/nqm/nqm_node.cc::NqmNode::process_icmpv4_packet`/`process_icmpv6_packet` 与 `check_icmpv4_packet`/`check_icmpv6_packet`。
- `pica/nqm/nqm_icmp.cc` 负责 probe history/stat、timeout 侧更新、`calculate_threshold`/`process_threshold`；不要把收包入口伪写在该文件。
- 普通一次性 Ping 仅作为外部对照；没有明确测试类型和实现证据时只分析 ICMP 主链。

### 处理链路

1. NQM CLI 模板生成配置，由 `pica/nqm/xrl_nqm_target.cc` 的证据命中 XRL handler 接收，并执行 running/config 状态校验。
2. `pica/nqm/nqm_node.cc::NqmNode::prepare_icmp_test` 创建 ICMP 测试、socket/read callback 和生命周期。
3. IPv4/IPv6 reply 分别进入 `NqmNode::process_icmpv4_packet`/`process_icmpv6_packet`：外层 `process_*` 用 identifier 判定 test 归属、用 sequence 作为 history key；IPv4 通过 reverse map `operator[]` 取归属，IPv6 先 `find` 并丢弃未知 identifier。随后 `NqmNode::check_icmpv4_packet` 只校验 reply type/source/checksum，`NqmNode::check_icmpv6_packet` 只校验 reply type/source，通过后再更新 `IcmpEntryProbeInfo` history/stat。
4. Reaction 真链：`pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::calculate_threshold`/`process_threshold` → `pica/nqm/nqm_node.cc::NqmCheckCfg::checked_icmp_status` 处理 accumulated/consecutive 计数和 `OVER_THRESHOLD`/`BELOW_THRESHOLD` 转换 → `NqmCheckCfg::update_probe_result` 向 VRRP 发送 XRL。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| 配置被 `config running deny`、XRL 返回拒绝或状态机不允许 | 1. `pica/nqm/xrl_nqm_target.cc::<证据命中的具体 config/running XRL handler>`<br>2. `pica/nqm/nqm_node.cc::NqmNode::prepare_icmp_test` | 先从错误中的 XRL method 定位具体 handler；检查 running guard、对象状态、参数和错误传播。 |
| socket 创建、bind/start 或 probe timer 启动失败 | 1. `pica/nqm/nqm_node.cc::NqmNode::prepare_icmp_test`<br>2. `pica/nqm/nqm_icmp.cc::<证据命中的具体 probe timer/send 函数>` | 检查 AF/VRF/source、fd 生命周期、read callback、timer 注册和失败清理。 |
| sent 增长但 received 为 0，IPv4 reply 疑似被丢 | 1. `pica/nqm/nqm_node.cc::NqmNode::process_icmpv4_packet`<br>2. `pica/nqm/nqm_node.cc::NqmNode::check_icmpv4_packet`<br>3. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::update_history` | 检查 `process_icmpv4_packet` 是否通过 identifier reverse map `operator[]` 取得 test 归属、以 sequence 作为 history key；检查 `check_icmpv4_packet` 的 reply type/source/checksum 校验，以及 history 更新和迟到回复。 |
| sent 增长但 received 为 0，IPv6 reply 疑似被丢 | 1. `pica/nqm/nqm_node.cc::NqmNode::process_icmpv6_packet`<br>2. `pica/nqm/nqm_node.cc::NqmNode::check_icmpv6_packet`<br>3. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::update_history` | 检查 `process_icmpv6_packet` 是否先 `find` identifier 判定 test 归属并丢弃未知 identifier、以 sequence 作为 history key；检查 `check_icmpv6_packet` 的 reply type/source 校验，以及 history 更新和迟到回复。 |
| received 正常但 loss/RTT/jitter/history/stat 错误 | 1. `pica/nqm/nqm_node.cc::NqmNode::process_icmpv4_packet` 或 `NqmNode::process_icmpv6_packet`（按 AF 二选一）<br>2. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::update_history`<br>3. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::update_all_entry_probe_stat` | 检查样本归属、时间单位、timeout/迟到回复、窗口重置和整数边界。 |
| reaction 未触发、误触发、重复触发或恢复不清 | 1. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::calculate_threshold`<br>2. `pica/nqm/nqm_icmp.cc::IcmpEntryProbeInfo::process_threshold`<br>3. `pica/nqm/nqm_node.cc::NqmCheckCfg::checked_icmp_status`<br>4. `pica/nqm/nqm_node.cc::NqmCheckCfg::update_probe_result` | 检查 accumulated/consecutive 计数、阈值方向、OVER/BELOW 转换、VRRP 状态 gate 和 XRL callback。 |

### 扩大条件

- 只有 NQM 参数、socket、收发校验和统计链均正常，且抓包/路由证据指向外部网络，才进入 VRF/route/ACL/CoPP。
- 只有明确测试类型、XRL method 和对应实现文件证明 HTTP/TCP/UDP 路径已接通，才进入该 probe；否则保持 ICMP 或列为证据缺口。
- 普通 Ping 结果只能帮助区分 NQM 内部与外部依赖，不能把主链改成 `ping.sh`。

### 搜索符号

`NqmNode::prepare_icmp_test`、`NqmNode::process_icmpv4_packet`、`NqmNode::process_icmpv6_packet`、`NqmNode::check_icmpv4_packet`、`NqmNode::check_icmpv6_packet`、`IcmpEntryProbeInfo::update_history`、`IcmpEntryProbeInfo::update_all_entry_probe_stat`、`IcmpEntryProbeInfo::calculate_threshold`、`IcmpEntryProbeInfo::process_threshold`、`NqmCheckCfg::checked_icmp_status`、`NqmCheckCfg::update_probe_result`、`OVER_THRESHOLD`、`BELOW_THRESHOLD`。

## MPLS

### 识别信号

- 命中 MPLS、LDP、label binding、LFIB、push/pop/swap/PHP、保留 label 0/2、card ready、BGP labeled route/VPN POP、VSI 或 pseudowire。
- 先按证据分流：配置/FRR LDP 控制面、FPM 动态 LFIB、BGP valid in-label 通知、特殊 label/card-ready，或 VPLS；不要把这些链平铺。

### 模块边界

- `xorp/rtrmgr/cfg/mpls_config.cc` 是候选配置模型/校验，不是 FRR 执行 handler；FRR 命令执行在 `pica/sif/xrl_sif_target.cc` 的 `mpls_0_1_*` handlers 和 `execute_frr_command`。
- `pica/sif/rib/redist_xrl.cc::RedistTransactionXrlOutput<A>::add_route` 只在 route 有 valid in-label 且 protocol 为 iBGP/eBGP 时通知 BGP labeled route/LFIB；不作为一般 LDP 邻居、binding 或 show 问题的默认点。
- `pica/sif/mpls/mplsconfig.cc::MplsConfig::apply_card_ready` 只重建 label 0/2、LDP filter、缓存的 BGP VPN POP 和 VPLS；不代表普通 transit LFIB 全量 replay。
- VPLS 只有 VSI/pseudowire 证据才进入；lcmgr/ASIC 只有 XRL response、错误码、dump/counter 证据才进入。

### 处理链路

1. 控制面：`pica/etc/common/templates/mpls.tp` CLI nodes → `xorp/rtrmgr/cfg/mpls_config.cc` 候选模型/校验 → `pica/sif/xrl_sif_target.cc::XrlSifTarget::mpls_0_1_*` 具体 handler → `execute_frr_command`。Commit/restore 看 `mpls_0_1_start_commit`、`mpls_0_1_end_commit`、`mpls_0_1_get_status` 与 `MplsConfig::restore_user_config`。
2. BGP labeled route 特例：保留 `pica/sif/rib/redist_xrl.cc::RedistTransactionXrlOutput<A>::add_route`；该函数仅在 `ipr.in_label() > -1` 且 protocol 为 `ibgp`/`ebgp` 时执行 `mpls->addLfib(...)` 调用。当前源码未定位到该调用的下游实现，不能生成独立实现路径。
3. 动态 LFIB 上游：`pica/sif/frr/fpm_netlink.cc::Netlink::data_cb_proc_mpls` 解码 FPM MPLS netlink（无 outlabel 时补 label 3）→ `pica/sif/sif_netlink_socket.cc::SifNetlinkSocket::new_mpls_lsp`。
4. `new_mpls_lsp` 分流：nexthop `0.0.0.0` 进入 local POP；普通 transit 先经过 ARP/VIF/outifindex gates，再由 `pica/sif/sif_neighbor_manager.cc::SifArpEntry::transit_process_mpls_outlabel` 发起 egress 异步处理。
5. 普通 transit 的 callback 后按 ECMP/non-ECMP 分支选择 `SifArpEntry::transit_process_egressid`/`transit_create_mpls_tunnel_switch` 等后续点，最终到 `pica/sif/xrl_io.cc::XrlIO::create_mpls_tunnel_switch`；不要写成所有 `transit_*` 都必然同步串行。
6. `pica/sif/xrl_io.cc::XrlIO::send_add_mpls_tunnel_switch` 将上游传入的 POP 保持为 POP，并在 outlabel 3 时转换为 PHP；POP 必须由上游 local/BGP VPN 分支传入。

### 症状路由表

| 症状/证据 | 首选代码点（最终选约 2–6 个） | 主检查内容 |
|---|---|---|
| MPLS 配置拒绝、FRR commit/restore 失败 | 1. `pica/etc/common/templates/mpls.tp::<命中的具体 CLI node>`<br>2. `xorp/rtrmgr/cfg/mpls_config.cc::<命中的候选模型/校验函数>`<br>3. `pica/sif/xrl_sif_target.cc::XrlSifTarget::<命中的具体 mpls_0_1_* handler>`<br>4. `pica/sif/xrl_sif_target.cc::XrlSifTarget::mpls_0_1_end_commit`<br>5. `pica/sif/xrl_sif_target.cc::XrlSifTarget::mpls_0_1_get_status`<br>6. `pica/sif/mpls/mplsconfig.cc::MplsConfig::restore_user_config` | 区分候选校验、具体 handler 的 `execute_frr_command`、commit 状态和失败 restore；不要把 cfg model 当执行器。 |
| 一般 LDP 邻居/binding/show 异常 | 1. `pica/sif/xrl_sif_target.cc::XrlSifTarget::<证据命中的具体 mpls_0_1_* handler>`<br>2. `pica/sif/xrl_sif_target.cc::execute_frr_command` | 从 XRL method/FRR 日志锁定具体 handler；默认不加入 `redist_xrl.cc`。 |
| valid in-label 的 BGP labeled route 未通知 LFIB | 1. `pica/sif/rib/redist_xrl.cc::RedistTransactionXrlOutput<A>::add_route`<br>2. `pica/include/pica_mpls_client.hh::MPLS_LFIB_OWNER_BGP` | 检查 `ipr.in_label() > -1`、iBGP/eBGP protocol gate、next/out label、`mpls->addLfib(...)` 调用和 LFIB owner。若确认调用已发生但 LFIB 未生效，应先取得实际构建版本中 `addLfib` 的实现源码/符号或运行日志，不得猜测文件路径；该链不泛化到 LDP。 |
| FPM 动态 LFIB 未建或输入 label/nexthop/outlabel 异常 | 1. `pica/sif/frr/fpm_netlink.cc::Netlink::data_cb_proc_mpls`<br>2. `pica/sif/sif_netlink_socket.cc::SifNetlinkSocket::new_mpls_lsp` | 检查 RTA_DST/VIA/NEWDST/OIF、ECMP path 数、无 outlabel 补 3 和 route-table 映射。 |
| local POP 或 BGP VPN POP action/ingress interface 异常 | 1. `pica/sif/sif_netlink_socket.cc::SifNetlinkSocket::new_mpls_lsp`<br>2. `pica/sif/mpls/mplsconfig.cc::MplsConfig::apply_card_ready`<br>3. `pica/sif/xrl_io.cc::XrlIO::create_mpls_tunnel_switch`<br>4. `pica/sif/xrl_io.cc::XrlIO::send_add_mpls_tunnel_switch` | 检查 nexthop `0.0.0.0` 分流、上游 POP 传入、缓存 BGP VPN POP/ingress interface 与 card-ready 范围。 |
| 普通 transit swap/PHP、ARP gate 或 ECMP/non-ECMP 异常 | 1. `pica/sif/sif_netlink_socket.cc::SifNetlinkSocket::new_mpls_lsp`<br>2. `pica/sif/sif_neighbor_manager.cc::SifArpEntry::transit_process_mpls_outlabel`<br>3. `pica/sif/sif_neighbor_manager.cc::SifArpEntry::transit_process_egressid`<br>4. `pica/sif/sif_neighbor_manager.cc::SifArpEntry::transit_create_mpls_tunnel_switch`<br>5. `pica/sif/xrl_io.cc::XrlIO::create_mpls_tunnel_switch`<br>6. `pica/sif/xrl_io.cc::XrlIO::send_add_mpls_tunnel_switch` | 先查 ARP/VIF/outifindex gates 和异步 callback，再按 ECMP/non-ECMP 实际分支选点；label 3 → PHP 在 send 函数，不能把 POP 推断为该函数生成。 |
| card-ready 后特殊项缺失 | 1. `pica/sif/mpls/mplsconfig.cc::MplsConfig::apply_card_ready`<br>2. `pica/sif/xrl_io.cc::XrlIO::create_mpls_tunnel_switch`<br>3. `<证据命中的具体 LDP filter、BGP VPN POP 或 VPLS 函数>` | 只检查 label 0/2、LDP filter、缓存 BGP VPN POP、VPLS；普通 transit LFIB 缺失不能假设由此全量 replay。 |

### 扩大条件

- 只有具体 CLI/XRL/FRR 日志异常，才进入命中的 `mpls_0_1_*` handler；不得扫描整个 FRR。
- 只有 route 有 valid in-label 且协议为 iBGP/eBGP 的证据，才进入 `RedistTransactionXrlOutput<A>::add_route` 内的 `mpls->addLfib(...)` 调用点；只有确认调用已发生但结果缺失时，才要求补充实际构建版本的下游实现源码/符号或运行日志证据。
- 只有 nexthop `0.0.0.0`、BGP VPN POP 或 ingress interface 证据才进入 local/BGP 特殊分支；普通 transit 保持在 FPM → new_mpls_lsp → gate/callback 路径。
- 只有 lcmgr XRL callback、硬件错误码、表项 dump 或 counter 明确失败，才进入对应 lcmgr/ASIC handler；只有 VSI/pseudowire/PW label 证据才进入 VPLS。

### 搜索符号

`XrlSifTarget::mpls_0_1_start_commit`、`XrlSifTarget::mpls_0_1_end_commit`、`XrlSifTarget::mpls_0_1_get_status`、`execute_frr_command`、`MplsConfig::restore_user_config`、`RedistTransactionXrlOutput<A>::add_route`、`mpls->addLfib(...)` call site、`MPLS_LFIB_OWNER_BGP`、`Netlink::data_cb_proc_mpls`、`SifNetlinkSocket::new_mpls_lsp`、`SifArpEntry::transit_process_mpls_outlabel`、`SifArpEntry::transit_process_egressid`、`SifArpEntry::transit_create_mpls_tunnel_switch`、`XrlIO::create_mpls_tunnel_switch`、`XrlIO::send_add_mpls_tunnel_switch`、`MplsConfig::apply_card_ready`、`MPLS_IMPLICIT_LABEL`、`MPLS_SWITCH_ACTION_PHP`、`MPLS_SWITCH_ACTION_POP`。