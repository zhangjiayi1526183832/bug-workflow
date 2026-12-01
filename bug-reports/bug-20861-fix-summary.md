# Bug #20861 修复总结报告

> 生成时间: 2026-12-01 09:30
> 设备型号: S5860-48XMG-U
> 软件版本: 9.8.7（修复前 `9.8.7-fixbug-18897-EC1/bdc7bfe9b1`，修复后 `9.8.7-bugfix-run_bdc53b5655f145ce-EC1/191f32c842`）
> 组件: MLAG

---

## 一、问题描述

**环境**：两台 S5860-48XMG-U，100GE 授权，组成 MLAG 双机（domain 1，node 0/1），通过 peer-link 互连，下挂 LAG 成员口作为 MLAG 聚合链路。

**操作**：在**其中一台**设备的 MLAG 成员口（LAG 口）上增加一个 VLAN，另一台尚未同步配置。触发动作仅一条：
```
set interface aggregate-ethernet ae1 family ethernet-switching vlan members 100
commit
```

**现象**：PicOS 立即判定 MLAG 配置不一致，把**整条 MLAG 链路的 MLAG/LACP 关闭**，该链路二层流量全断（不只是新增的那个 VLAN 断）。设备日志出现：
```
MLAG link ID 29 configuration mismatch
MLAG link ID 57 configuration mismatch
MLAG link ID 61 configuration mismatch
```
实测 `show mlag link summary` 由 `FULL / UP / UP / Yes` 变为 `ASDOWN / DOWN / DOWN / No`，`show interface brief` 里 `ae1` 及全部成员口变 `Down`。

**预期**：配置差异只影响被改动的那一个 VLAN——该 VLAN 在 MLAG 链路上暂停转发，其余 VLAN 继续正常转发，链路本身保持 up。客户对比其他平台行为也是这个预期，认为「改一个 VLAN 就整条链路断」是设计缺陷。

---

## 二、问题根本原因

**根因**：`MlagMgr::validate_cc_link()` 在比较两侧 LAG 成员的 LCC（link configuration consistency）时，把「trunk VLAN 列表不一致」误判为**致命链路不一致**，额外置上了整链关闭标志 `MLAG_CC_TYPE_ONE`。该标志的唯一消费点是按 `enum` 定义「down」的整条 LAG 关闭动作，于是 per-VLAN 的配置差异被放大成整链 LACP/MLAG 关闭。

**定位**：`pica/sif/mlag/mlag_mgr.cc` 中 `MlagMgr::validate_cc_link()`（函数起始 2067 行），link-LCC 比较分支内的 trunk VLAN 判断（原 2085-2090 行）。

修复前代码：
```cpp
if(local_link_lcc->_native_vlan != peer_link_lcc->_native_vlan){
    cc_it->second |= MLAG_CC_TYPE_ONE;              // native vlan 不同 → 整链不可用（语义正确）
} else {
    //If the trunk VLAN is different, change it to MLAG_CC_TYPE_TWO
    cc_it->second |= MLAG_CC_TYPE_TWO;              // 注释写明只置 TYPE_TWO（no action）
    if(local_link_lcc->_trunk_vlan_count != peer_link_lcc->_trunk_vlan_count ||
        local_link_lcc->_trunk_vlans != peer_link_lcc->_trunk_vlans){
        cc_it->second |= MLAG_CC_TYPE_ONE;          // ← 本 bug：与上一行注释矛盾
        cc_it->second |= MLAG_CC_TYPE_SEVEN;
    }
}
```

关键链条：
1. `MLAG_CC_TYPE_ONE`（`mlag_mgr.hh:22-32` 定义注释 `//down`）的唯一消费点是 `mlag_mgr.cc:1739-1743`：
   ```cpp
   if((link_v & MLAG_CC_TYPE_ONE) || !new_cc_type_one) {
       lag->set_mlag_enabled(false);               // ← 整条 LAG 的 MLAG 被关
   } else if (!(gbl_v & MLAG_CC_TYPE_ERROR)) {
       lag->set_mlag_enabled(true);
   }
   ```
   该分支在 `_node_id == 1` 一侧执行，因此对端（node 1）把整条 LAG 的 MLAG 关掉，本端 LACP 随之 down。
2. `MLAG_CC_TYPE_SEVEN`（定义注释 `//Trunk VLAN Mismatch`）本来就已经实现了**细粒度**语义，链路完整：
   `mlag_mgr.cc:1730` `vlan_inconsistent = (link_v & MLAG_CC_TYPE_SEVEN) ? true : false`
   → `mlag_mgr.cc:1731` `new_link_vlan_cc[it->first]`
   → `mlag_mgr.cc:1785-1793` `mirrortree.set_link_vlan_cc_state(ifname, bool)` + `send_mirror`
   → `pica/sif/mlag/lib/mlag_mirror.cc:331` 编成 `UPD_LINK_VLAN_CC` TLV（`:444` 解码）
   → `pica/mstp/mstp_manager.cc:8840-8844` 检测状态变化
   → `MstpManager::update_link_vlan`（`mstp_manager.cc:9101-9119`）`port->mlag_port_tx_bpdu = it->second`
   → `MstpManager::will_mlag_port_tx_bpdu`（`mstp_manager.cc:12011`）
   即：**只让受影响的 VLAN 走 STP 阻塞，其它 VLAN 继续转发**——这正是期望行为。
3. **对照证据**：同一函数内另外两处 per-VLAN 不一致判断，都**只置 `TYPE_TWO | TYPE_SEVEN`，不置 `TYPE_ONE`**：
   - PVST `exclusive_vlan` 分支（`mlag_mgr.cc:2145-2148`）
   - MSTP `exclusive_inst` 分支（`mlag_mgr.cc:2198-2201`）
   说明「per-VLAN 不一致不触发整链关闭」本来就是本模块的既定语义，trunk VLAN 分支的 `TYPE_ONE` 是多余置位，且与紧邻上一行的注释直接矛盾。

修复后代码：
```cpp
if(local_link_lcc->_trunk_vlan_count != peer_link_lcc->_trunk_vlan_count ||
    local_link_lcc->_trunk_vlans != peer_link_lcc->_trunk_vlans){
    // Bug 20861: trunk VLAN diff is a per-VLAN inconsistency, not a
    // fatal link mismatch. ...
    cc_it->second |= MLAG_CC_TYPE_SEVEN;
}
```

---

## 三、问题影响范围

**受影响功能**：MLAG 的配置一致性检查（LCC）、MLAG 成员口增删 VLAN、以及依赖该 LAG 的二层转发。

**受影响场景**：
- MLAG 双机环境下，**任意一侧**在 MLAG 成员口（LAG 口）上增删 trunk VLAN，且两台设备的 VLAN 列表短暂不同步（人工配置有时间差、配置脚本分批下发、单侧回滚等）。
- 该差异只需存在数秒即可触发整链关闭。

**业务影响**：整条 MLAG 链路二层流量中断（全 VLAN 黑洞，不只是被改动的 VLAN）。客户为 100GE 核心互联场景，一旦触发即为大面积业务中断。**影响现网**。

**风险等级**：**严重**。（注：Bugzilla 原始记录为 Severity=Trivial / Priority=Low / Status=UNCONFIRMED，但从实测行为看，一次正常的单侧 VLAN 配置操作即可导致整链路中断，按影响面应上评为严重；建议在 Bugzilla 侧同步修正）

---

## 四、修复代码引入影响范围

**修改内容**：`pica/sif/mlag/mlag_mgr.cc` 的 `MlagMgr::validate_cc_link()`，删除 trunk VLAN 列表不一致分支中的 `cc_it->second |= MLAG_CC_TYPE_ONE;`，只保留 `MLAG_CC_TYPE_SEVEN`（连同分支前已置的 `TYPE_TWO`）。改动 1 行逻辑 + 注释，共 7 insertions / 1 deletion。

**受影响功能**：
- MLAG 成员口 trunk VLAN 不一致的处理方式：由「整链关闭」改为「仅受影响的 VLAN 走 per-VLAN STP 阻塞」。
- `Config Matched` 字段：仍会如实报 `No`（配置差异照旧被识别并上报，只是不再升级为整链关闭）。

**影响评估**：
- **未改动**的路径（均已确认保留原语义）：
  - native VLAN 不一致（原 2081-2082）仍置 `TYPE_ONE` —— native VLAN 不同属于整链二层语义无法对齐，应当关闭 MLAG，语义正确。
  - PVST `exclusive_vlan`（2145-2148）、MSTP `exclusive_inst`（2198-2201）分支本来就只置 `TYPE_TWO|TYPE_SEVEN`，未触及。
  - STP/RSTP 参数不一致（2097-2101）仍置 `TYPE_TWO`。
  - PVST/MSTP 的 `common_param_mismatch`（2142-2144、2195-2197）仍置 `TYPE_ONE`。
  - `MlagInterface::set_enable()`（`mlag_interface.cc:560-579`）首行即 `return;`，整段实现被注释掉，`mlag_interface.cc:366` 那条日志路径为空操作，与本 bug 无关，未改动。
- 影响限于 MLAG 一致性检查模块，不涉及 EVPN/VRRP/STP 计算等其他模块，无跨模块连锁影响。

**回归要求**：重点回归 MLAG 相关用例，**建议全量回归 MLAG + MSTP/PVST 交叉场景**：
1. 双机 MLAG：仅一侧 LAG 成员口增 VLAN → 对端 MLAG/LACP 保持 up，未变动 VLAN 转发不断流（本 bug 主场景）
2. 双机 MLAG：仅一侧 LAG 成员口删 VLAN
3. 双机 MLAG：两侧同时配置相同 VLAN（不应产生 mismatch）
4. 双机 MLAG：**native VLAN 不一致** → 应仍然整链关闭 MLAG（确认 `TYPE_ONE` 路径未被削弱）
5. 双机 MLAG + PVST：仅一侧加 VLAN 的 PVST 实例 → 应仅阻塞该 VLAN
6. 双机 MLAG 基础连通性 / cpu-bd / peer-link 恢复

---

## 五、验证证据

**修复前**（`9.8.7-fixbug-18897-EC1/bdc7bfe9b1`，同一对设备同一配置）：

| 阶段 | Link Status | Local | Peer | Config Matched | ae1 端口 |
|---|---|---|---|---|---|
| 配置一致 | FULL | UP | UP | Yes | Up 20Gb/s |
| **仅 A 侧加 vlan 100** | **ASDOWN** | **DOWN** | **DOWN** | No | **Down** |
| 回退 | FULL | UP | UP | Yes | Up 20Gb/s |

**修复后**（`9.8.7-bugfix-run_bdc53b5655f145ce-EC1/191f32c842`，同一对设备同一配置）：

| 阶段 | Link Status | Local | Peer | Config Matched | ae1 端口 | ae1 STP | LACP |
|---|---|---|---|---|---|---|---|
| 配置一致 | FULL | UP | UP | Yes | Up 20Gb/s | FORWARDING | Collecting/Distributing |
| **仅 A 侧加 vlan 100** | **FULL** | **UP** | **UP** | **No** | **Up 20Gb/s** | **DISCARDING** | **Collecting/Distributing** |
| 回退 | FULL | UP | UP | Yes | Up 20Gb/s | FORWARDING | Collecting/Distributing |

修复后关键点：
- 链路保持 `FULL / UP / UP`，LACP 双侧均为 `Collecting Distributing`，**不再整链中断**。
- `Config Matched` 仍为 `No` —— 差异被如实识别，未被掩盖。
- 差异只体现在 `ae1` 的 STP 状态由 `FORWARDING` 变为 `DISCARDING`，即只有该端口受了影响，符合 per-VLAN 语义。

**测试镜像**：`PicOS-9.8.7-bugfix-run_bdc53b5655f145ce-EC1-191f32c842-S5860.bin`（179082774 字节，sha256 `35486daf8ac698e5e77c97f62611d0d84717b28d87526fc991018b3f56cd7032`）

**证据目录**：`artifacts/lab-20861/`（preflash / postflash / after-fixed / final 四组，含每阶段两台设备的 `show mlag link summary`、`show mlag domain summary`、`show lacp internal`、`show spanning-tree mst interface`、`show interface brief` 原始输出）

---

## 六、代码提交

**worktree**：`/home/dev/repos/your-repo/.worktrees/bugfix-run_bdc53b5655f145ce`
**分支**：`bugfix-run_bdc53b5655f145ce`
**基线 commit**：`191f32c84254c0c91c977b4852f4f0890f73caa3`
**变更文件**：`pica/sif/mlag/mlag_mgr.cc`（1 file, 7 insertions, 1 deletion）
**patch sha256**：`3218a71133a0786e5dcfa4685c448e8562c97d2ca31d200400d1b71afb5dfbea`

改动仍在 worktree 工作区，未 commit、未 push（按工作流约定由人工审查后提交）。
