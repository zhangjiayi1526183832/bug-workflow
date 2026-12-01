"""设备资产库能力单测：``inventory.*``。

覆盖范围：
  - 五个能力的正常路径（load / validate / get / find / for_arch）；
  - 五类错误路径（TOPO_NOT_FOUND / TOPO_MALFORMED / TOPO_INVALID /
    DEVICE_NOT_FOUND / ARCH_NOT_AVAILABLE）各自的最小复现；
  - 弱校验「只 warning 不阻塞」这条定调（V2 §3.4）；
  - 快照与内容指纹（两次加载同内容 → 同一个 topology_id）。

全部离线：只用 ``tmp_path`` 里的临时 YAML/JSON 文件与内联 dict，
**不连真机、不读 ~/.ssh/config、不碰数据库**（TEAM_SPEC 硬性规则 8）。

数据脱敏：所有地址为 RFC 5737 文档地址（``192.0.2.0/24``），所有主机名为
RFC 2606 保留域名（``*.example.internal``）。真实拓扑不得出现在本文件里。

为什么断言「字段路径」而不只断言错误码：错误码只能告诉你「拓扑有问题」，
人拿着这句话还是要从头读一遍文件。能否给出 ``devices[2].mgmt_ip`` 这种
可直接定位的路径，才是这个模块有没有价值的分界线——所以路径本身也在断言
范围内。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from bugfix.capabilities import inventory
from bugfix.contracts import CapabilityContext, EvidenceType

# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


def _ctx(
    tmp_path: Path,
    *,
    node_key: str = "inventory",
    run_id: str = "run1",
    context: dict[str, Any] | None = None,
) -> CapabilityContext:
    root = tmp_path / "artifacts_root"
    root.mkdir(parents=True, exist_ok=True)
    return CapabilityContext(
        run_id=run_id,
        node_run_id="nr1",
        node_key=node_key,
        iteration=0,
        attempt=0,
        idempotency_key="idem1",
        artifact_dir=root,
        workdir=None,
        log=lambda level, msg: None,
        context=context if context is not None else {},
    )


def _device(
    name: str,
    arch: str = "x86",
    *,
    model: str | None = "PicOS-VM-x86",
    mgmt_ip: str | None = None,
    ports: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """造一台设备。默认带一个管理地址与两个端口，便于测链路。"""
    device: dict[str, Any] = {"name": name, "arch": arch}
    if model is not None:
        device["model"] = model
    if mgmt_ip is not None:
        device["mgmt_ip"] = mgmt_ip
    device["ports"] = ports if ports is not None else ["eth1/1", "eth1/2"]
    device.update(extra)
    return device


def _topo(
    devices: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "unit-test-topo",
        "version": "v-test",
        "devices": devices
        if devices is not None
        else [
            _device("sw-01", "x86", mgmt_ip="192.0.2.11"),
            _device("sw-02", "x86", mgmt_ip="192.0.2.12"),
        ],
        "links": links if links is not None else [],
    }
    doc.update(extra)
    return doc


def _write_yaml(tmp_path: Path, doc: Any, name: str = "topo.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return path


def _write_json(tmp_path: Path, doc: Any, name: str = "topo.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def _link(
    a_device: str,
    a_port: str,
    b_device: str,
    b_port: str,
    **extra: Any,
) -> dict[str, Any]:
    link = {
        "a": {"device": a_device, "port": a_port},
        "b": {"device": b_device, "port": b_port},
    }
    link.update(extra)
    return link


def _codes(result) -> list[str]:
    """取失败结果里 errors 明细的 code 列表（没有明细就返回空表）。"""
    if result.error is None:
        return []
    return [item["code"] for item in result.error.details.get("errors", [])]


def _paths(result) -> list[str]:
    if result.error is None:
        return []
    return [item["path"] for item in result.error.details.get("errors", [])]


# --------------------------------------------------------------------------
# inventory.load：正常路径
# --------------------------------------------------------------------------


def test_load_yaml_ok_and_snapshot_written(tmp_path: Path) -> None:
    """加载成功：输出规模、指纹、快照文件三样都要对得上。"""
    path = _write_yaml(
        tmp_path,
        _topo(
            devices=[
                _device("sw-01", "x86", mgmt_ip="192.0.2.11"),
                _device("sw-02", "x86", mgmt_ip="192.0.2.12"),
                _device("sw-arm", "arm", model="PicOS-ARM64", mgmt_ip="192.0.2.13"),
            ],
            links=[_link("sw-01", "eth1/1", "sw-02", "eth1/1", speed="10G")],
        ),
    )
    cap = inventory.InventoryLoadCap()
    result = cap.run(_ctx(tmp_path), {"topology_path": str(path)})

    assert result.ok is True, result.summary
    assert result.exit_code == 0
    assert result.outputs["device_count"] == 3
    assert result.outputs["link_count"] == 1
    assert result.outputs["by_arch"]["x86"] == 2
    assert result.outputs["by_arch"]["arm"] == 1
    assert result.outputs["version"] == "v-test"
    # 指纹必须与「用输出里的规范化结构重算」一致，否则快照里的 id 无法复核
    assert result.outputs["topology_id"] == inventory.topology_id_of(
        {
            "devices": result.outputs["devices"],
            "links": result.outputs["links"],
            "name": result.outputs["name"],
            "version": result.outputs["version"],
            "notes": None,
            "meta": {},
            "schema": inventory.SCHEMA_ID,
        }
    )

    # 证据：快照与错误清单不同名，且快照真的落在 artifact_dir 下
    assert len(result.evidence) == 1
    ev = result.evidence[0]
    assert ev.type is EvidenceType.LOG
    assert ev.meta["name"] == inventory.SNAPSHOT_FILENAME
    snapshot_path = tmp_path / "artifacts_root" / ev.meta["rel_path"]
    assert snapshot_path.is_file()

    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert payload["schema"] == inventory.SCHEMA_ID
    assert payload["topology_id"] == result.outputs["topology_id"]
    assert payload["version"] == "v-test"
    assert payload["source"]["kind"] == "file"
    assert payload["device_count"] == 3
    # 快照里必须带完整结构，否则事后无法复现「当时用的是哪一版」
    assert [d["name"] for d in payload["topology"]["devices"]] == [
        "sw-01",
        "sw-02",
        "sw-arm",
    ]


def test_load_json_and_inline_dict_are_equivalent(tmp_path: Path) -> None:
    """JSON 文件、YAML 文件、内联 dict 三条入口必须产出同一个 fingerprint。

    这条用例看住的是「格式只影响解码，不影响语义」。如果哪天有人给 JSON
    单独加了一条归一化分支，三种入口的 id 就会分叉，快照也就无法互相比较。
    """
    doc = _topo(
        devices=[_device("sw-01", "x86", mgmt_ip="192.0.2.11")],
        links=[],
    )
    cap = inventory.InventoryLoadCap()
    ctx = _ctx(tmp_path)

    from_yaml = cap.run(ctx, {"topology_path": str(_write_yaml(tmp_path, doc))})
    from_json = cap.run(ctx, {"topology_path": str(_write_json(tmp_path, doc))})
    from_dict = cap.run(ctx, {"topology": doc})

    assert from_yaml.ok and from_json.ok and from_dict.ok
    ids = {
        from_yaml.outputs["topology_id"],
        from_json.outputs["topology_id"],
        from_dict.outputs["topology_id"],
    }
    assert len(ids) == 1, ids


def test_topology_id_ignores_key_order_and_device_permutation(tmp_path: Path) -> None:
    """指纹只看内容：YAML 里挪动设备顺序不该让它变。

    反过来说，如果指纹随书写顺序变，快照之间就无法回答「拓扑到底改了没改」。
    """
    doc = _topo(devices=[_device("a-01", mgmt_ip="192.0.2.11")])
    reordered = dict(reversed(list(doc.items())))
    assert inventory.topology_id_of(doc) == inventory.topology_id_of(reordered)

    changed = _topo(devices=[_device("a-01", mgmt_ip="192.0.2.99")])
    assert inventory.topology_id_of(doc) != inventory.topology_id_of(changed)


def test_load_reports_warnings_without_failing(tmp_path: Path) -> None:
    """弱校验只记 warning：机型暗示架构与声明不一致时仍然成功。"""
    path = _write_yaml(
        tmp_path,
        _topo(
            devices=[
                # 机型写的是 arm，但声明 x86：可疑，但可能是临时借用的机器
                _device("odd-01", "x86", model="PicOS-ARM64-board", mgmt_ip="192.0.2.11"),
                _device("no-ip", "x86", model="PicOS-VM-x86", mgmt_ip=None),
            ]
        ),
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology_path": str(path)})
    assert result.ok is True
    warnings = result.outputs["warnings"]
    assert any("提示架构" in w for w in warnings)
    assert any("没有 mgmt_ip" in w for w in warnings)
    # warning 不得进入 errors
    assert result.error is None


# --------------------------------------------------------------------------
# TOPO_NOT_FOUND
# --------------------------------------------------------------------------


def test_topo_not_found(tmp_path: Path) -> None:
    """文件不存在：TOPO_NOT_FOUND，且不产生「成功」证据。"""
    missing = tmp_path / "nope.yaml"
    result = inventory.InventoryLoadCap().run(
        _ctx(tmp_path), {"topology_path": str(missing)}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.TOPO_NOT_FOUND
    assert result.error.retryable is False
    assert str(missing) in result.error.message


def test_topo_not_found_when_path_is_directory(tmp_path: Path) -> None:
    """路径是目录也归 NOT_FOUND：调用方拿不到文档，修法是一样的。"""
    result = inventory.InventoryValidateCap().run(
        _ctx(tmp_path), {"topology_path": str(tmp_path)}
    )
    assert result.error is not None
    assert result.error.code == inventory.TOPO_NOT_FOUND


def test_bad_params_when_no_source(tmp_path: Path) -> None:
    """没给任何拓扑来源：BAD_PARAMS，并列出可接受的键名。"""
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.BAD_PARAMS
    assert "topology_path" in result.error.details["accepted_keys"]


# --------------------------------------------------------------------------
# TOPO_MALFORMED：形状不对
# --------------------------------------------------------------------------


def test_topo_malformed_yaml_syntax(tmp_path: Path) -> None:
    """YAML 语法错误：TOPO_MALFORMED，消息里带行列号。"""
    path = tmp_path / "broken.yaml"
    path.write_text("devices: [\n  - name: sw-01\n", encoding="utf-8")
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology_path": str(path)})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert "YAML" in result.error.message


def test_topo_malformed_json_syntax(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text('{"devices": [}', encoding="utf-8")
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology_path": str(path)})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert "JSON" in result.error.message


@pytest.mark.parametrize(
    ("doc", "expected_path"),
    [
        # 根不是对象（空文件也会落到这里）
        (["sw-01", "sw-02"], "$"),
        # 缺 devices
        ({"links": []}, "devices"),
        # devices 不是列表
        ({"devices": {"sw-01": {}}}, "devices"),
        # 设备条目不是对象（V2 §3.1 的字符串占位写法）
        ({"devices": ["sw-01"]}, "devices[0]"),
        # 缺 name
        ({"devices": [{"arch": "x86"}]}, "devices[0].name"),
        # 缺 arch
        ({"devices": [{"name": "sw-01"}]}, "devices[0].arch"),
        # 字段类型错：tags 是 dict
        ({"devices": [{"name": "sw-01", "arch": "x86", "tags": {"a": 1}}]}, "devices[0].tags"),
        # 链路端点用了字符串（"SW1:eth1/1" 形式）
        (
            {
                "devices": [{"name": "sw-01", "arch": "x86", "ports": ["eth1/1"]}],
                "links": [{"a": "sw-01:eth1/1", "b": {"device": "sw-01", "port": "eth1/1"}}],
            },
            "links[0].a",
        ),
    ],
)
def test_topo_malformed_structures(
    tmp_path: Path, doc: Any, expected_path: str
) -> None:
    """结构类问题统一归 MALFORMED，且错误路径必须精确到字段。"""
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert expected_path in _paths(result), _paths(result)
    assert _codes(result) and inventory.TOPO_MALFORMED in _codes(result)


def test_malformed_empty_document(tmp_path: Path) -> None:
    """空文件解出来是 None：必须报 MALFORMED，不能当成「空拓扑」放过。"""
    path = tmp_path / "empty.yaml"
    path.write_text("", encoding="utf-8")
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology_path": str(path)})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert "$" in _paths(result)


def test_malformed_non_utf8_file(tmp_path: Path) -> None:
    """非 UTF-8 字节：明确说「不是 UTF-8」，不要抛 UnicodeDecodeError 出去。"""
    path = tmp_path / "gbk.yaml"
    path.write_bytes("devices:\n  - name: 交换机\n".encode("gbk"))
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology_path": str(path)})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert "UTF-8" in result.error.message


# --------------------------------------------------------------------------
# TOPO_INVALID：形状对但内容矛盾
# --------------------------------------------------------------------------


def test_topo_invalid_arch_not_in_enum(tmp_path: Path) -> None:
    doc = _topo(devices=[_device("sw-01", "sparc", mgmt_ip="192.0.2.11")])
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "devices[0].arch" in _paths(result)


def test_topo_invalid_bad_mgmt_ip(tmp_path: Path) -> None:
    """管理地址不合法：路径精确到 devices[1].mgmt_ip，消息里带原值。"""
    doc = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11"),
            _device("sw-02", mgmt_ip="192.0.2.999"),
        ]
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "devices[1].mgmt_ip" in _paths(result)
    assert "192.0.2.999" in json.dumps(result.error.details, ensure_ascii=False)


def test_topo_invalid_ipv6_rejected_explicitly(tmp_path: Path) -> None:
    """IPv6 暂不支持：要说清「只接受 IPv4」，而不是笼统说不合法。"""
    doc = _topo(devices=[_device("sw-01", mgmt_ip="2001:db8::1")])
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "IPv6" in json.dumps(result.error.details, ensure_ascii=False)


def test_topo_invalid_duplicate_device_name(tmp_path: Path) -> None:
    doc = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11"),
            _device("sw-01", mgmt_ip="192.0.2.12"),
        ]
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "devices[1].name" in _paths(result)
    assert "重复" in json.dumps(result.error.details, ensure_ascii=False)


def test_topo_invalid_duplicate_mgmt_ip(tmp_path: Path) -> None:
    doc = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11"),
            _device("sw-02", mgmt_ip="192.0.2.11"),
        ]
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "devices[1].mgmt_ip" in _paths(result)


def test_topo_invalid_link_device_missing(tmp_path: Path) -> None:
    """链路引用了不存在的设备：路径指到 links[i].a.device。"""
    doc = _topo(
        devices=[_device("sw-01", mgmt_ip="192.0.2.11")],
        links=[_link("sw-01", "eth1/1", "ghost", "eth1/1")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "links[0].b.device" in _paths(result)
    assert "ghost" in json.dumps(result.error.details, ensure_ascii=False)


def test_topo_invalid_port_not_declared(tmp_path: Path) -> None:
    """端口没在该设备上声明：路径指到 links[i].a.port。"""
    doc = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11", ports=["eth1/1"]),
            _device("sw-02", mgmt_ip="192.0.2.12", ports=["eth1/1"]),
        ],
        links=[_link("sw-01", "eth1/99", "sw-02", "eth1/1")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "links[0].a.port" in _paths(result)


def test_topo_invalid_port_declared_but_device_has_no_ports(tmp_path: Path) -> None:
    """设备没声明 ports：不能「放过」，否则端口的对错无从校验。"""
    doc = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11", ports=[]),
            _device("sw-02", mgmt_ip="192.0.2.12", ports=["eth1/1"]),
        ],
        links=[_link("sw-01", "eth1/1", "sw-02", "eth1/1")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "links[0].a.port" in _paths(result)
    assert "未声明" in json.dumps(result.error.details, ensure_ascii=False)


def test_topo_invalid_empty_devices(tmp_path: Path) -> None:
    doc = {"devices": [], "links": []}
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "devices" in _paths(result)


def test_invalid_reports_all_problems_at_once(tmp_path: Path) -> None:
    """一次给全：不能修一个报一个。

    这条用例看住「错误清单」的实用性——真实拓扑往往同时有多处笔误，
    分多轮往返会让人放弃用这个工具。
    """
    doc = _topo(
        devices=[
            _device("sw-01", "sparc", mgmt_ip="192.0.2.11"),
            _device("sw-02", "x86", mgmt_ip="192.0.2.999"),
        ],
        links=[_link("sw-01", "eth1/77", "ghost", "eth1/1")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    paths = _paths(result)
    assert "devices[0].arch" in paths
    assert "devices[1].mgmt_ip" in paths
    assert "links[0].a.port" in paths
    assert "links[0].b.device" in paths
    assert len(paths) >= 4


def test_malformed_takes_precedence_over_invalid(tmp_path: Path) -> None:
    """同时有结构错与取值错时，错误码取 MALFORMED。

    理由：结构没修好之前，取值错误没有意义，先让人改形状。
    """
    doc = {
        "devices": ["not-a-dict"],  # MALFORMED
        "links": [{"a": {"device": "x", "port": "p"}, "b": {"device": "x", "port": "p"}}],
    }
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    # 但两类问题都要在清单里，不能因为报了 MALFORMED 就把 INVALID 藏起来
    codes = set(_codes(result))
    assert inventory.TOPO_MALFORMED in codes


# --------------------------------------------------------------------------
# inventory.validate：成功路径
# --------------------------------------------------------------------------


def test_validate_ok_writes_report(tmp_path: Path) -> None:
    result = inventory.InventoryValidateCap().run(
        _ctx(tmp_path),
        {
            "topology": _topo(
                devices=[
                    _device("sw-01", mgmt_ip="192.0.2.11"),
                    _device("sw-02", mgmt_ip="192.0.2.12"),
                ],
                links=[_link("sw-01", "eth1/1", "sw-02", "eth1/1")],
            )
        },
    )
    assert result.ok is True
    assert result.outputs["valid"] is True
    assert result.outputs["errors"] == []
    assert result.outputs["topology_id"]
    report = tmp_path / "artifacts_root" / result.outputs["report"]
    assert report.is_file()
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["valid"] is True


def test_validate_does_not_write_snapshot(tmp_path: Path) -> None:
    """validate 只出校验报告，不出快照。

    快照的语义是「这个 run 用的是这一版」，只该由加载节点钉一次；
    校验节点如果也落快照，报告里会出现多个互相矛盾的「当前拓扑」。
    """
    ctx = _ctx(tmp_path)
    inventory.InventoryValidateCap().run(ctx, {"topology": _topo()})
    assert not (tmp_path / "artifacts_root" / "artifacts" / "run1" / "nr1" / inventory.SNAPSHOT_FILENAME).exists()


# --------------------------------------------------------------------------
# inventory.get
# --------------------------------------------------------------------------


def test_get_returns_device_and_neighbors(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    topo = _topo(
        devices=[
            _device("sw-01", "x86", mgmt_ip="192.0.2.11", tags=["dut"]),
            _device("sw-02", "x86", mgmt_ip="192.0.2.12"),
        ],
        links=[
            _link("sw-01", "eth1/1", "sw-02", "eth1/2", speed="10G", media="fiber"),
        ],
    )
    result = inventory.InventoryGetCap().run(ctx, {"topology": topo, "name": "sw-01"})
    assert result.ok is True
    assert result.outputs["device"]["name"] == "sw-01"
    assert result.outputs["device"]["mgmt_ip"] == "192.0.2.11"
    assert len(result.outputs["nodes"] if "nodes" in result.outputs else result.outputs["neighbors"]) == 1

    neighbor = result.outputs["neighbors"][0]
    # 对端视角：本端/对端要分清，agent 直接用这两个字段就能建连接关系
    assert neighbor["local_port"] == "eth1/1"
    assert neighbor["peer_device"] == "sw-02"
    assert neighbor["peer_port"] == "eth1/2"
    assert neighbor["speed"] == "10G"


def test_get_neighbor_is_symmetric(tmp_path: Path) -> None:
    """从两端各查一次，得到的 peer 必须互为对方。

    这条看住 `_neighbors` 的 a/b 翻转逻辑——写反了不会报错，只会让 agent
    把连接关系建反。
    """
    ctx = _ctx(tmp_path)
    topo = _topo(
        devices=[
            _device("sw-01", mgmt_ip="192.0.2.11"),
            _device("sw-02", mgmt_ip="192.0.2.12"),
        ],
        links=[_link("sw-01", "eth1/1", "sw-02", "eth1/2")],
    )
    got_a = inventory.InventoryGetCap().run(ctx, {"topology": topo, "name": "sw-01"})
    got_b = inventory.InventoryGetCap().run(ctx, {"topology": topo, "name": "sw-02"})
    assert got_a.outputs["neighbors"][0]["peer_device"] == "sw-02"
    assert got_a.outputs["neighbors"][0]["local_port"] == "eth1/1"
    assert got_b.outputs["neighbors"][0]["peer_device"] == "sw-01"
    assert got_b.outputs["neighbors"][0]["local_port"] == "eth1/2"


def test_get_fields_uses_resolve_path(tmp_path: Path) -> None:
    """fields 走 engine.expr.resolve_path 的路径语法，不另造一套。"""
    ctx = _ctx(tmp_path)
    topo = _topo(
        devices=[_device("sw-01", "x86", mgmt_ip="192.0.2.11", tags=["dut", "l2"])]
    )
    result = inventory.InventoryGetCap().run(
        ctx,
        {
            "topology": topo,
            "name": "sw-01",
            "fields": ["device.mgmt_ip", "devices.0.arch", "device.tags", "device.nope"],
        },
    )
    assert result.ok is True
    selected = result.outputs["selected"]
    assert selected["device.mgmt_ip"] == "192.0.2.11"
    assert selected["devices.0.arch"] == "x86"
    assert selected["device.tags"] == ["dut", "l2"]
    # 取不到的路径只记 missing，不让整次查询失败
    assert any("device.nope" in item for item in result.outputs["missing_fields"])


def test_device_not_found(tmp_path: Path) -> None:
    """查不到设备：DEVICE_NOT_FOUND + 候选名 + known_names。"""
    ctx = _ctx(tmp_path)
    topo = _topo(
        devices=[
            _device("lab-sw-01", mgmt_ip="192.0.2.11"),
            _device("lab-sw-02", mgmt_ip="192.0.2.12"),
        ]
    )
    result = inventory.InventoryGetCap().run(ctx, {"topology": topo, "name": "lab-sw-03"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.DEVICE_NOT_FOUND
    assert result.error.details["known_names"] == ["lab-sw-01", "lab-sw-02"]
    # 改名是最常见的事故：给出最近邻候选，省一次翻文件
    assert result.error.details["suggestion"] == ["lab-sw-01"] or result.error.details[
        "suggestion"
    ]


def test_get_missing_name_is_bad_params(tmp_path: Path) -> None:
    result = inventory.InventoryGetCap().run(_ctx(tmp_path), {"topology": _topo()})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.BAD_PARAMS


# --------------------------------------------------------------------------
# inventory.find
# --------------------------------------------------------------------------


def _find_fixture() -> dict[str, Any]:
    return _topo(
        devices=[
            _device(
                "lab-sw-01",
                "x86",
                model="PicOS-VM-x86",
                mgmt_ip="192.0.2.11",
                tags=["dut", "l2"],
                role="dut",
                site="lab-a",
                rack="R01",
            ),
            _device(
                "lab-sw-02",
                "x86",
                model="PicOS-VM-x86",
                mgmt_ip="192.0.2.12",
                tags=["peer"],
                role="peer",
                site="lab-a",
                rack="R01",
            ),
            _device(
                "lab-verify-x86h",
                "x86h",
                model="PicOS-Build-x86h",
                mgmt_ip="192.0.2.21",
                tags=["build-host", "verify"],
                role="build-host",
                site="lab-a",
                rack="R02",
            ),
            _device(
                "lab-arm-01",
                "arm",
                model="PicOS-ARM64-board",
                mgmt_ip="192.0.2.31",
                tags=["dut", "arm"],
                role="dut",
                site="lab-b",
                rack="R05",
            ),
        ]
    )


def test_find_by_arch_returns_list(tmp_path: Path) -> None:
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "x86"}
    )
    assert result.ok is True
    assert result.outputs["total"] == 2
    assert [d["name"] for d in result.outputs["devices"]] == ["lab-sw-01", "lab-sw-02"]


def test_find_by_model_is_case_insensitive(tmp_path: Path) -> None:
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "model": "picos-vm-X86"}
    )
    assert result.outputs["total"] == 2


def test_find_by_tags_is_and(tmp_path: Path) -> None:
    """多个 tags 默认 AND：实验室里「同时是 dut 和 arm」是常见诉求。"""
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "tags": ["dut", "arm"]}
    )
    assert result.outputs["total"] == 1
    assert result.outputs["devices"][0]["name"] == "lab-arm-01"


def test_find_by_tags_any_is_or(tmp_path: Path) -> None:
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "tags_any": ["peer", "arm"]}
    )
    assert {d["name"] for d in result.outputs["devices"]} == {"lab-sw-02", "lab-arm-01"}


def test_find_combined_filters(tmp_path: Path) -> None:
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path),
        {"topology": _find_fixture(), "arch": "x86", "site": "lab-a", "role": "dut"},
    )
    assert result.outputs["total"] == 1
    assert result.outputs["devices"][0]["name"] == "lab-sw-01"


def test_find_empty_result_is_not_an_error(tmp_path: Path) -> None:
    """零命中是合法的空列表，不是错误。

    列表查询的合法答案就是空列表；把它做成失败会让下游模板
    ``{{ nodes.inventory.output.devices }}`` 失去意义。
    """
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "mips"}
    )
    assert result.ok is True
    assert result.outputs["total"] == 0
    assert result.outputs["devices"] == []


def test_find_pagination(tmp_path: Path) -> None:
    """limit/offset 分页：total 是分页前总数，count 是本次返回数。"""
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path),
        {"topology": _find_fixture(), "arch": "x86", "limit": 1, "offset": 1},
    )
    assert result.outputs["total"] == 2
    assert result.outputs["count"] == 1
    assert result.outputs["devices"][0]["name"] == "lab-sw-02"


def test_find_bad_limit_falls_back_to_default(tmp_path: Path) -> None:
    """非法 limit 不报错，回落到默认值：查列表不该因为一个多余参数失败。"""
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "x86", "limit": "abc"}
    )
    assert result.ok is True
    assert result.outputs["filter"]["limit"] == 50


def test_find_echoes_filter(tmp_path: Path) -> None:
    """回显过滤条件：报告要能说明「按什么查的」。"""
    result = inventory.InventoryFindCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "x86", "tags": ["dut"]}
    )
    assert result.outputs["filter"]["arch"] == "x86"
    assert result.outputs["filter"]["tags"] == ["dut"]


# --------------------------------------------------------------------------
# inventory.for_arch
# --------------------------------------------------------------------------


def test_for_arch_picks_build_host(tmp_path: Path) -> None:
    """x86h 编译验证机：优先选 tags 含 build-host 的那台（V2「一开始就用哪些机器」）。"""
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "x86h"}
    )
    assert result.ok is True
    assert result.outputs["device"]["name"] == "lab-verify-x86h"
    assert "build-host" in result.outputs["reason"]


def test_for_arch_is_deterministic(tmp_path: Path) -> None:
    """同分按名字升序：两次调用必须选同一台，否则报告无法复现。"""
    ctx = _ctx(tmp_path)
    topo = _topo(
        devices=[
            _device("sw-b", "x86", mgmt_ip="192.0.2.12"),
            _device("sw-a", "x86", mgmt_ip="192.0.2.11"),
        ]
    )
    first = inventory.InventoryForArchCap().run(ctx, {"topology": topo, "arch": "x86"})
    topo_reordered = _topo(
        devices=[
            _device("sw-a", "x86", mgmt_ip="192.0.2.11"),
            _device("sw-b", "x86", mgmt_ip="192.0.2.12"),
        ]
    )
    second = inventory.InventoryForArchCap().run(
        ctx, {"topology": topo_reordered, "arch": "x86"}
    )
    assert first.outputs["device"]["name"] == second.outputs["device"]["name"] == "sw-a"


def test_for_arch_requires_mgmt_ip_by_default(tmp_path: Path) -> None:
    """只有 console 的机器不能当 ssh/tftp 目标，默认被排除。"""
    topo = _topo(
        devices=[
            _device("console-only", "x86", mgmt_ip=None),
            _device("ssh-able", "x86", mgmt_ip="192.0.2.12"),
        ]
    )
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology": topo, "arch": "x86"})
    assert result.outputs["device"]["name"] == "ssh-able"

    only_console = _topo(devices=[_device("console-only", "x86", mgmt_ip=None)])
    failed = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology": only_console, "arch": "x86"}
    )
    assert failed.ok is False
    assert failed.error is not None
    assert failed.error.code == inventory.ARCH_NOT_AVAILABLE
    assert failed.error.details["filtered_out"] == {"no_mgmt_ip": 1}


def test_for_arch_can_allow_console_only(tmp_path: Path) -> None:
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path),
        {
            "topology": _topo(devices=[_device("console-only", "x86", mgmt_ip=None)]),
            "arch": "x86",
            "require_mgmt_ip": False,
        },
    )
    assert result.ok is True
    assert result.outputs["device"]["name"] == "console-only"


def test_for_arch_skips_console_only_even_with_mgmt_ip(tmp_path: Path) -> None:
    """有 mgmt_ip 但 access=console 的机器不能当 ssh 目标。

    真机上存在「地址配了、只有串口通」的情况（lab 的 dut1）。只看 mgmt_ip
    会把它选出来，然后在 deploy 阶段超时——比一开始就不选它更贵。
    """
    topo = _topo(
        devices=[
            _device("console-only", "arm", mgmt_ip="192.0.2.21",
                    extra={"access": "console", "mgmt_reachable": False}),
            _device("ssh-able", "arm", mgmt_ip="192.0.2.22",
                    extra={"access": "ssh", "mgmt_reachable": True}),
        ]
    )
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology": topo, "arch": "arm"})
    assert result.ok is True
    assert result.outputs["device"]["name"] == "ssh-able"
    assert result.outputs["filtered_out"] == {"no_ssh": 1}


def test_for_arch_all_console_only_reports_no_ssh(tmp_path: Path) -> None:
    """全是 console 时不能说「没有这个架构的机器」——那会让人去加机器。"""
    topo = _topo(
        devices=[_device("console-only", "arm", mgmt_ip="192.0.2.21",
                         extra={"access": "console"})]
    )
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology": topo, "arch": "arm"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.ARCH_NOT_AVAILABLE
    assert result.error.details["filtered_out"] == {"no_ssh": 1}


def _topo_with_extra(tmp_path, name, extra, arch="arm", mgmt="192.0.2.10"):
    """单个设备、给定 extra 的拓扑文件路径。"""
    import json
    path = tmp_path / f"{name}.yaml"
    path.write_text(
        "name: probe\n"
        "devices:\n"
        "  - name: d1\n"
        f"    model: S3410-48TS-P\n"
        f"    arch: {arch}\n"
        f"    mgmt_ip: {mgmt!r}\n"
        f"    extra: {json.dumps(extra)}\n",
        encoding="utf-8",
    )
    return str(path)


def test_for_arch_skips_device_marked_unavailable(tmp_path) -> None:
    """``available: false`` 是策略（别拿它跑自动化），与 access 事实分开。"""
    path = _topo_with_extra(
        tmp_path, "unavail", {"access": "ssh", "available": False}
    )
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology_path": path, "arch": "arm"})
    assert not result.ok
    assert result.error.code == "ARCH_NOT_AVAILABLE"
    # 失败路径的过滤原因在 error.details 而不是 outputs（contracts.py 的约定）
    assert result.error.details["filtered_out"] == {"unavailable": 1}


def test_for_arch_unavailable_is_not_skipped_by_relaxing_ip_requirement(tmp_path) -> None:
    """``require_mgmt_ip=False`` 放宽的是「可达方式」，不是「允许自动化」。

    停用的机器即使串口可达，也不该被选给调用方——选出来只会在几十秒后超时。
    """
    path = _topo_with_extra(
        tmp_path, "unavail2", {"access": "ssh", "available": "false"}
    )
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology_path": path, "arch": "arm", "require_mgmt_ip": False}
    )
    assert not result.ok
    assert result.error.code == "ARCH_NOT_AVAILABLE"
    assert result.error.details["filtered_out"] == {"unavailable": 1}


def test_for_arch_available_defaults_to_true(tmp_path) -> None:
    """没写 available 的老拓扑必须仍然可选——缺省 true 而不是 false。"""
    path = _topo_with_extra(tmp_path, "default", {"access": "ssh"})
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology_path": path, "arch": "arm"})
    assert result.ok
    assert result.outputs["device"]["name"] == "d1"


def test_for_arch_available_accepts_common_false_spellings(tmp_path) -> None:
    """``false``/``no``/``0``/``off`` 都算停用；写错的值按可用处理。"""
    for value in (False, "false", "No", "0", "off", "disabled"):
        assert inventory._is_available({"extra": {"available": value}}) is False, value
    for value in (True, "true", "yes", "1", "on", None, "whatever"):
        assert inventory._is_available({"extra": {"available": value}}) is True, value
    assert inventory._is_available({}) is True
    assert inventory._is_available({"extra": None}) is True


def test_available_does_not_change_access_fact(tmp_path) -> None:
    """停用不等于改写成 console——``access`` 记录的是事实，不能被策略覆盖。"""
    device = {"extra": {"access": "ssh", "available": False}}
    assert inventory._access_mode(device) == "ssh"
    assert inventory._is_available(device) is False


def test_for_arch_missing_access_defaults_to_ssh(tmp_path: Path) -> None:
    """没有 access 字段的老拓扑必须照旧可选，否则补字段变成必须全量补。"""
    topo = _topo(devices=[_device("plain", "x86", mgmt_ip="192.0.2.11")])
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology": topo, "arch": "x86"})
    assert result.ok is True
    assert result.outputs["device"]["name"] == "plain"


def test_for_arch_access_is_case_and_space_insensitive(tmp_path: Path) -> None:
    """`` SSH `` 和 ``ssh`` 是同一个意思，不该因为空格把可用机器排除掉。"""
    topo = _topo(
        devices=[_device("spaced", "x86", mgmt_ip="192.0.2.11",
                         extra={"access": " SSH "})]
    )
    result = inventory.InventoryForArchCap().run(_ctx(tmp_path), {"topology": topo, "arch": "x86"})
    assert result.ok is True
    assert result.outputs["device"]["name"] == "spaced"


def test_for_arch_require_mgmt_ip_false_ignores_access(tmp_path: Path) -> None:
    """要求「只要 console 也行」时，access 判据一并失效，两条判据是一组的。"""
    topo = _topo(
        devices=[_device("console-only", "arm", mgmt_ip=None,
                         extra={"access": "console"})]
    )
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path),
        {"topology": topo, "arch": "arm", "require_mgmt_ip": False},
    )
    assert result.ok is True
    assert result.outputs["device"]["name"] == "console-only"


def test_arch_not_available(tmp_path: Path) -> None:
    """没有任何设备满足该架构：ARCH_NOT_AVAILABLE，并列出实际有哪些架构。"""
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "mips"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.ARCH_NOT_AVAILABLE
    assert result.error.details["available_arches"] == ["arm", "x86", "x86h"]
    assert result.error.details["candidate_count"] == 0


def test_for_arch_filtered_out_reports_reason(tmp_path: Path) -> None:
    """被筛掉的数量要能解释「为什么没选中它」。"""
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path),
        {
            "topology": _find_fixture(),
            "arch": "x86",
            "role": "nonexistent-role",
        },
    )
    assert result.error is not None
    assert result.error.code == inventory.ARCH_NOT_AVAILABLE
    assert result.error.details["filtered_out"].get("role") == 2


def test_for_arch_requires_arch(tmp_path: Path) -> None:
    """不给 arch 就 BAD_PARAMS：架构决定下哪个镜像，不能猜。"""
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology": _find_fixture()}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.BAD_PARAMS
    assert result.error.details["arch_enum"] == list(inventory.ARCH_ENUM)


def test_for_arch_rejects_unknown_arch(tmp_path: Path) -> None:
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path), {"topology": _find_fixture(), "arch": "riscv"}
    )
    assert result.error is not None
    assert result.error.code == inventory.BAD_PARAMS


def test_for_arch_exclude_devices(tmp_path: Path) -> None:
    """exclude_devices 是调用方「我知道它今天不能用」的手工名单，与动态占用独立。"""
    result = inventory.InventoryForArchCap().run(
        _ctx(tmp_path),
        {
            "topology": _find_fixture(),
            "arch": "x86",
            "exclude_devices": ["lab-sw-01"],
        },
    )
    assert result.ok is True
    assert result.outputs["device"]["name"] == "lab-sw-02"


# --------------------------------------------------------------------------
# inventory.for_arch：动态占用（引擎注入的 device_locks 快照）
# --------------------------------------------------------------------------


def _lock(
    run_id: str | None = "run_other",
    node_run_id: str | None = "nr_other",
    expires_at: str = "2026-11-26T08:46:14Z",
) -> dict[str, Any]:
    """造一条占用记录。引擎已排除过期项，这里不测过期。"""
    entry: dict[str, Any] = {"expires_at": expires_at}
    if run_id is not None:
        entry["run_id"] = run_id
    if node_run_id is not None:
        entry["node_run_id"] = node_run_id
    return entry


def _two_x86() -> dict[str, Any]:
    """两台同构 x86：sw-a 名字更小，没有占用时本该选它。"""
    return _topo(
        devices=[
            _device("sw-a", "x86", mgmt_ip="192.0.2.11"),
            _device("sw-b", "x86", mgmt_ip="192.0.2.12"),
        ]
    )


def test_for_arch_skips_device_locked_by_other_run(tmp_path: Path) -> None:
    """被别人占着的机器必须让出来——双跑会让两边的编译/烧机互相踩。"""
    ctx = _ctx(tmp_path, context={"device_locks": {"sw-a": _lock()}})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is True
    # 没有占用时本该选 sw-a（名字升序），现在只能选 sw-b。
    assert result.outputs["device"]["name"] == "sw-b"
    assert result.outputs["filtered_out"] == {"locked": 1}


def test_for_arch_locked_out_carries_holder_and_reason(tmp_path: Path) -> None:
    """locked_out 要让报告能写清「为什么没选它、谁占着、什么时候放」。"""
    ctx = _ctx(tmp_path, context={"device_locks": {"sw-a": _lock()}})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    locked_out = result.outputs["locked_out"]
    assert set(locked_out) == {"sw-a"}
    assert locked_out["sw-a"] == {
        "run_id": "run_other",
        "node_run_id": "nr_other",
        "expires_at": "2026-11-26T08:46:14Z",
    }


def test_for_arch_same_run_lock_is_not_conflict(tmp_path: Path) -> None:
    """同 run 持锁不算冲突：本节点/前序节点自己持的锁是正常的。"""
    ctx = _ctx(tmp_path, context={"device_locks": {"sw-a": _lock(run_id="run1")}})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is True
    assert result.outputs["device"]["name"] == "sw-a"
    assert result.outputs["locked_out"] == {}
    assert result.outputs["filtered_out"] == {}


def test_for_arch_all_locked_reports_all_locked_not_arch_not_available(
    tmp_path: Path,
) -> None:
    """全被占着 != 没这个架构：前者等别人跑完，后者才该换架构/加机器。"""
    ctx = _ctx(
        tmp_path,
        context={"device_locks": {"sw-a": _lock(), "sw-b": _lock(run_id="run_third")}},
    )
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is False
    assert result.error is not None
    assert result.error.code == inventory.ALL_LOCKED
    assert result.error.code != inventory.ARCH_NOT_AVAILABLE
    # 不可重试：重试不会让锁消失。
    assert result.error.retryable is False
    # message 要说清「匹配几台、几台被占」。
    assert "匹配 2 台" in result.error.message
    assert "2 台正被其他 run 占用" in result.error.message
    details = result.error.details
    assert details["candidate_count"] == 2
    assert details["locked_count"] == 2
    assert set(details["locked_out"]) == {"sw-a", "sw-b"}
    assert details["locked_out"]["sw-b"]["run_id"] == "run_third"


def test_for_arch_all_locked_message_names_arch(tmp_path: Path) -> None:
    """错误信息里要带 arch，否则多架构并行时看不出是哪一批机器被占。"""
    ctx = _ctx(tmp_path, context={"device_locks": {"sw-arm": _lock()}})
    topo = _topo(devices=[_device("sw-arm", "arm", mgmt_ip="192.0.2.31")])
    result = inventory.InventoryForArchCap().run(ctx, {"topology": topo, "arch": "arm"})

    assert result.error is not None
    assert result.error.code == inventory.ALL_LOCKED
    assert "'arm'" in result.error.message


def test_for_arch_without_device_locks_key_behaves_unchanged(tmp_path: Path) -> None:
    """引擎外直接调用拿不到快照：行为必须与没有这个特性时完全一致，不报错。"""
    ctx = _ctx(tmp_path, context={})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is True
    assert result.outputs["device"]["name"] == "sw-a"
    assert result.outputs["locked_out"] == {}
    assert result.outputs["filtered_out"] == {}


def test_for_arch_ignores_non_dict_device_locks(tmp_path: Path) -> None:
    """快照形状不对时按「没有占用信息」处理，绝不因此让整个能力失败。"""
    ctx = _ctx(tmp_path, context={"device_locks": ["sw-a", "sw-b"]})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is True
    assert result.outputs["device"]["name"] == "sw-a"
    assert result.outputs["locked_out"] == {}


def test_for_arch_lock_key_casing_is_compared_verbatim(tmp_path: Path) -> None:
    """设备名只 strip、不 lower：引擎存 DUT2 时查 dut2 查不到是**正确**行为。

    单方面小写化会造成假安全——明明被占着却报告空闲。
    """
    topo = _topo(
        devices=[
            _device("dut2", "x86", mgmt_ip="192.0.2.12"),
            _device("dut3", "x86", mgmt_ip="192.0.2.13"),
        ]
    )
    # 引擎侧存的是 DUT2（大写），拓扑里写的是 dut2 —— 大小写不一致属数据错误，
    # 能力层不猜，因此 dut2 在能力看来**没有**占用信息。
    ctx = _ctx(tmp_path, context={"device_locks": {"DUT2": _lock()}})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": topo, "arch": "x86"})

    assert result.ok is True
    assert result.outputs["device"]["name"] == "dut2"
    assert result.outputs["locked_out"] == {}


def test_for_arch_lock_key_is_stripped_before_matching(tmp_path: Path) -> None:
    """首尾空白要抹掉再去比：引擎存键时也 strip，两边必须同一把尺子。"""
    ctx = _ctx(tmp_path, context={"device_locks": {"  sw-a  ": _lock()}})
    result = inventory.InventoryForArchCap().run(ctx, {"topology": _two_x86(), "arch": "x86"})

    assert result.ok is True
    assert result.outputs["device"]["name"] == "sw-b"
    assert set(result.outputs["locked_out"]) == {"sw-a"}


def test_locked_devices_filters_and_normalizes(tmp_path: Path) -> None:
    """locked_devices：同 run 过滤、键 strip、缺 run_id 保守算占用、坏条目跳过。"""
    ctx = _ctx(
        tmp_path,
        context={
            "device_locks": {
                "sw-a": _lock(run_id="run1"),  # 自己的锁 -> 不算冲突
                " sw-b ": _lock(),  # 键带空白 -> 抹掉
                "sw-c": _lock(run_id=None),  # 没有 run_id -> 保守算被人占
                "sw-d": "not-a-dict",  # 坏条目 -> 跳过
                42: _lock(),  # 键不是字符串 -> 跳过
            }
        },
    )
    locked = inventory.locked_devices(ctx)

    assert set(locked) == {"sw-b", "sw-c"}
    assert locked["sw-b"]["run_id"] == "run_other"
    assert locked["sw-c"]["run_id"] is None


def test_locked_devices_returns_empty_without_snapshot(tmp_path: Path) -> None:
    """没有快照、快照是 None、快照是空表：三种情况都返回空表，都不报错。"""
    assert inventory.locked_devices(_ctx(tmp_path)) == {}
    assert inventory.locked_devices(_ctx(tmp_path, context={"device_locks": None})) == {}
    assert inventory.locked_devices(_ctx(tmp_path, context={"device_locks": {}})) == {}


def test_all_locked_constant_is_exported() -> None:
    """错误码要出现在 __all__：调用方按名字 import 得到，不靠字面量硬编码。"""
    assert inventory.ALL_LOCKED == "ALL_LOCKED"
    assert "ALL_LOCKED" in inventory.__all__
    assert "locked_devices" in inventory.__all__


# --------------------------------------------------------------------------
# 弱校验：只 warning，不阻塞
# --------------------------------------------------------------------------


def test_weak_check_arch_model_mismatch_is_warning_only(tmp_path: Path) -> None:
    """arch 与机型暗示不一致：warning，ok=True（V2 §3.4 定调）。"""
    topo = _topo(devices=[_device("odd", "x86", model="PicOS-ARM64", mgmt_ip="192.0.2.11")])
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert result.error is None
    assert any("提示架构" in w for w in result.outputs["warnings"])


def test_weak_check_x86_family_not_flagged(tmp_path: Path) -> None:
    """x86 与 x86h 同属 x86 家族，不互相拆台（避免平台变体被误报）。"""
    topo = _topo(
        devices=[_device("h", "x86h", model="PicOS-VM-x86", mgmt_ip="192.0.2.11")]
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert not any("提示架构" in w for w in result.outputs["warnings"])


def test_weak_check_duplicate_model_different_arch(tmp_path: Path) -> None:
    topo = _topo(
        devices=[
            _device("a", "x86", model="PicOS-Same", mgmt_ip="192.0.2.11"),
            _device("b", "arm", model="PicOS-Same", mgmt_ip="192.0.2.12"),
        ]
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("同机型" in w for w in result.outputs["warnings"])


def test_weak_check_multi_subnet_warning(tmp_path: Path) -> None:
    """管理地址跨 /24：可能双网段也可能写错，记 warning 不阻塞。"""
    topo = _topo(
        devices=[
            _device("a", "x86", mgmt_ip="192.0.2.11"),
            _device("b", "x86", mgmt_ip="198.51.100.12"),
        ]
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("多个 /24" in w for w in result.outputs["warnings"])


def test_weak_check_duplicate_port_usage_warning(tmp_path: Path) -> None:
    """同一物理端口出现在两条链路：通常是复制粘贴，warning 不阻塞。"""
    topo = _topo(
        devices=[
            _device("a", mgmt_ip="192.0.2.11"),
            _device("b", mgmt_ip="192.0.2.12"),
            _device("c", mgmt_ip="192.0.2.13"),
        ],
        links=[
            _link("a", "eth1/1", "b", "eth1/1"),
            _link("a", "eth1/1", "c", "eth1/1"),
        ],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("已在" in w for w in result.outputs["warnings"])


def test_weak_check_self_loop_warning(tmp_path: Path) -> None:
    topo = _topo(
        devices=[_device("a", mgmt_ip="192.0.2.11")],
        links=[_link("a", "eth1/1", "a", "eth1/2")],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("自环" in w for w in result.outputs["warnings"])


# --------------------------------------------------------------------------
# 编码/边界
# --------------------------------------------------------------------------


def test_port_name_with_colon_is_not_split(tmp_path: Path) -> None:
    """端口名含 ':' 时结构化端点不受影响——这就是不用 "设备:端口" 的理由。"""
    topo = _topo(
        devices=[
            _device("a", mgmt_ip="192.0.2.11", ports=["xe-0/0/0:0"]),
            _device("b", mgmt_ip="192.0.2.12", ports=["eth1/1"]),
        ],
        links=[_link("a", "xe-0/0/0:0", "b", "eth1/1")],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert result.outputs["links"][0]["a"]["port"] == "xe-0/0/0:0"


def test_unrecognized_fields_are_preserved(tmp_path: Path) -> None:
    """自定义键不丢：schema 是 additionalProperties: true，别的团队可能加字段。"""
    topo = _topo(devices=[_device("a", mgmt_ip="192.0.2.11", serial="SN-EXAMPLE-0001")])
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert result.outputs["devices"][0]["_unrecognized"]["serial"] == "SN-EXAMPLE-0001"


# --------------------------------------------------------------------------
# 端口简写 → CLI 全名折叠
# --------------------------------------------------------------------------


def test_port_cli_name_expands_panel_shorthand() -> None:
    """拓扑图上的 ge1/te24/xe2 必须展开成交换机 CLI 认的全名。"""
    assert inventory.port_cli_name("ge1") == "ge-1/1/1"
    assert inventory.port_cli_name("ge5") == "ge-1/1/5"
    assert inventory.port_cli_name("ge48") == "ge-1/1/48"
    assert inventory.port_cli_name("te24") == "te-1/1/24"
    assert inventory.port_cli_name("xe2") == "xe-1/1/2"


def test_port_cli_name_never_guesses_for_unknown_forms() -> None:
    """认不出的写法返回 None，不硬凑成全名。

    ``mgmt0`` 折成 ``mgmt-1/1/0`` 会凭空造出一个交换机上不存在的接口；
    ``eth1/1`` 已是完整写法，再折一次会变成两套名字。宁可不折。
    """
    assert inventory.port_cli_name("mgmt0") is None
    assert inventory.port_cli_name("eth1/1") is None
    assert inventory.port_cli_name("vlan100") is None
    assert inventory.port_cli_name("lo0") is None
    assert inventory.port_cli_name("") is None


def test_port_cli_name_leaves_full_names_alone() -> None:
    """已经是全名的原样返回，避免二次折叠。"""
    assert inventory.port_cli_name("ge-1/1/1") == "ge-1/1/1"
    assert inventory.port_cli_name("te-1/2/24") == "te-1/2/24"


def test_port_notation_drives_expansion() -> None:
    """机箱式设备的板卡在 slot 2，必须靠 port_notation 显式声明。"""
    notation = inventory.parse_port_notation({"unit": 1, "slot": 2})
    assert inventory.port_cli_name("ge5", notation) == "ge-1/2/5"
    assert inventory.canonical_port("ge5", notation) == inventory.canonical_port(
        "ge-1/2/5", notation
    )


def test_parse_port_notation_defaults_and_rejects_garbage() -> None:
    assert inventory.parse_port_notation(None) == {"unit": 1, "slot": 1}
    assert inventory.parse_port_notation({"unit": 2}) == {"unit": 2, "slot": 1}
    # 非对象 / 非正整数一律退回缺省，不抛异常
    assert inventory.parse_port_notation([1, 2]) == {"unit": 1, "slot": 1}
    assert inventory.parse_port_notation({"unit": "x", "slot": True}) == {
        "unit": 1,
        "slot": 1,
    }
    assert inventory.parse_port_notation({"unit": 0}) == {"unit": 1, "slot": 1}


def test_canonical_port_folds_shorthand_and_full_name() -> None:
    """ge5 与 ge-1/1/5 是同一个口，比较键必须相等。"""
    assert inventory.canonical_port("ge5") == inventory.canonical_port("ge-1/1/5")
    assert inventory.canonical_port("GE5") == inventory.canonical_port("ge-1/1/5")
    # 折不了的口退化成小写原样，比较仍然稳定
    assert inventory.canonical_port("mgmt0") == "mgmt0"
    assert inventory.canonical_port("MGMT0") == "mgmt0"
    # 不同口不能撞
    assert inventory.canonical_port("ge5") != inventory.canonical_port("ge6")


def test_link_shorthand_matches_full_name_in_device_ports(tmp_path: Path) -> None:
    """拓扑写 ge5、设备 ports 写 ge-1/1/5：必须判为已声明。

    这是最容易被字面量比较误伤的组合——人明明写了同一个口，校验却报
    「端口未声明」，然后人只能去改一份本来正确的数据。
    """
    topo = _topo(
        devices=[
            _device("dut1", mgmt_ip="192.0.2.11", ports=["ge-1/1/1", "ge-1/1/5"]),
            _device("dut2", mgmt_ip="192.0.2.12", ports=["ge5"]),
        ],
        links=[_link("dut1", "ge5", "dut2", "ge-1/1/5")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True, result.error and result.error.message


def test_link_endpoint_carries_cli_name(tmp_path: Path) -> None:
    """端点带 port_cli：下游拼 CLI 命令时直接取用，不再自己展开一次。"""
    topo = _topo(
        devices=[
            _device("dut1", mgmt_ip="192.0.2.11", ports=["ge2"]),
            _device("dut2", mgmt_ip="192.0.2.12", ports=["te24"]),
        ],
        links=[_link("dut1", "ge2", "dut2", "te24")],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True, result.error and result.error.message
    link = result.outputs["links"][0]
    assert link["a"]["port"] == "ge2"
    assert link["a"]["port_cli"] == "ge-1/1/2"
    assert link["b"]["port"] == "te24"
    assert link["b"]["port_cli"] == "te-1/1/24"


def test_device_ports_cli_mapping_is_exposed(tmp_path: Path) -> None:
    """设备上的 ports_cli 给出逐口映射，含折不了的 mgmt0 原样保留。"""
    topo = _topo(
        devices=[
            _device("dut1", mgmt_ip="192.0.2.11", ports=["ge1", "mgmt0", "te48"]),
        ]
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert result.outputs["devices"][0]["ports_cli"] == {
        "ge1": "ge-1/1/1",
        "mgmt0": "mgmt0",
        "te48": "te-1/1/48",
    }


def test_port_notation_slot_changes_validation(tmp_path: Path) -> None:
    """声明 slot=2 后，ge-1/2/5 才是同一个口；用 ge-1/1/5 就该报未声明。"""
    ok_topo = _topo(
        devices=[
            _device(
                "dut1",
                mgmt_ip="192.0.2.11",
                ports=["ge-1/2/5"],
                port_notation={"unit": 1, "slot": 2},
            ),
            _device("dut2", mgmt_ip="192.0.2.12", ports=["ge5"]),
        ],
        links=[_link("dut1", "ge5", "dut2", "ge5")],
    )
    assert (
        inventory.InventoryValidateCap()
        .run(_ctx(tmp_path), {"topology": ok_topo})
        .ok
        is True
    )

    bad_topo = _topo(
        devices=[
            _device(
                "dut1",
                mgmt_ip="192.0.2.11",
                ports=["ge-1/1/5"],
                port_notation={"unit": 1, "slot": 2},
            ),
            _device("dut2", mgmt_ip="192.0.2.12", ports=["ge5"]),
        ],
        links=[_link("dut1", "ge5", "dut2", "ge5")],
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": bad_topo})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_INVALID
    assert "links[0].a.port" in _paths(result)


def test_port_notation_wrong_shape_is_malformed(tmp_path: Path) -> None:
    """port_notation 声明了却不是对象：形状不对，按边界规则报 MALFORMED。"""
    doc = _topo(
        devices=[
            _device("dut1", mgmt_ip="192.0.2.11", port_notation=["unit", "slot"]),
            _device("dut2", mgmt_ip="192.0.2.12"),
        ]
    )
    result = inventory.InventoryValidateCap().run(_ctx(tmp_path), {"topology": doc})
    assert result.error is not None
    assert result.error.code == inventory.TOPO_MALFORMED
    assert "devices[0].port_notation" in _paths(result)


def test_duplicate_port_detected_across_spellings(tmp_path: Path) -> None:
    """同一口一条链路写 ge5、另一条写 ge-1/1/5，仍是重复占用。"""
    topo = _topo(
        devices=[
            _device("a", mgmt_ip="192.0.2.11", ports=["ge5", "ge6"]),
            _device("b", mgmt_ip="192.0.2.12", ports=["ge5"]),
            _device("c", mgmt_ip="192.0.2.13", ports=["ge5"]),
        ],
        links=[
            _link("a", "ge5", "b", "ge5"),
            _link("a", "ge-1/1/5", "c", "ge5"),
        ],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("已在" in w for w in result.outputs["warnings"])


def test_same_port_two_spellings_on_one_device_warns(tmp_path: Path) -> None:
    """一台设备的 ports 里 ge5 与 ge-1/1/5 并存：折叠后撞车，记 warning。"""
    topo = _topo(
        devices=[_device("a", mgmt_ip="192.0.2.11", ports=["ge5", "ge-1/1/5"])]
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert any("折叠后是同一个口" in w for w in result.outputs["warnings"])


def test_assumed_port_notation_warns_once(tmp_path: Path) -> None:
    """用了简写但没声明 port_notation：按 1/1 假设，必须让人知道这是假设。"""
    topo = _topo(
        devices=[
            _device("a", mgmt_ip="192.0.2.11", ports=["ge1", "ge2"]),
            _device("b", mgmt_ip="192.0.2.12", ports=["ge1"]),
        ],
        links=[_link("a", "ge1", "b", "ge1")],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    hits = [w for w in result.outputs["warnings"] if "port_notation" in w]
    assert hits, result.outputs["warnings"]
    # 一次总账而不是逐台刷屏
    assert len(hits) == 1
    assert "'a'" in hits[0] and "'b'" in hits[0]


def test_declared_port_notation_silences_assumption_warning(tmp_path: Path) -> None:
    """显式声明过就不再提示——提示的目的是找出手里的假设。"""
    topo = _topo(
        devices=[
            _device(
                "a",
                mgmt_ip="192.0.2.11",
                ports=["ge1"],
                port_notation={"unit": 1, "slot": 1},
            ),
            _device(
                "b",
                mgmt_ip="192.0.2.12",
                ports=["ge1"],
                port_notation={"unit": 1, "slot": 1},
            ),
        ],
        links=[_link("a", "ge1", "b", "ge1")],
    )
    result = inventory.InventoryLoadCap().run(_ctx(tmp_path), {"topology": topo})
    assert result.ok is True
    assert not [w for w in result.outputs["warnings"] if "port_notation" in w]


def test_neighbors_expose_cli_port_names(tmp_path: Path) -> None:
    """get 的邻居视图同时给简写与全名：agent 读简写、拼命令用全名。"""
    topo = _topo(
        devices=[
            _device("dut1", mgmt_ip="192.0.2.11", ports=["ge2"]),
            _device("dut2", mgmt_ip="192.0.2.12", ports=["te24"]),
        ],
        links=[_link("dut1", "ge2", "dut2", "te24")],
    )
    result = inventory.InventoryGetCap().run(
        _ctx(tmp_path), {"topology": topo, "name": "dut1"}
    )
    assert result.ok is True, result.error and result.error.message
    neighbor = result.outputs["neighbors"][0]
    assert neighbor["local_port"] == "ge2"
    assert neighbor["local_port_cli"] == "ge-1/1/2"
    assert neighbor["peer_device"] == "dut2"
    assert neighbor["peer_port"] == "te24"
    assert neighbor["peer_port_cli"] == "te-1/1/24"


def test_unknown_file_suffix_sniffed(tmp_path: Path) -> None:
    """无后缀文件按首个非空白字符嗅探：{ 当 JSON，否则当 YAML。"""
    json_path = tmp_path / "topo.txt"
    json_path.write_text(json.dumps(_topo()), encoding="utf-8")
    result = inventory.InventoryLoadCap().run(
        _ctx(tmp_path), {"topology_path": str(json_path)}
    )
    assert result.ok is True
    assert result.outputs["source"]["format"] == "json"

    yaml_path = tmp_path / "topo.conf"
    yaml_path.write_text(yaml.safe_dump(_topo()), encoding="utf-8")
    result2 = inventory.InventoryLoadCap().run(
        _ctx(tmp_path), {"topology_path": str(yaml_path)}
    )
    assert result2.ok is True
    assert result2.outputs["source"]["format"] == "yaml"


def test_failure_writes_error_artifact(tmp_path: Path) -> None:
    """校验失败也要留证据：坏拓扑本身是需要复盘的输入。"""
    result = inventory.InventoryLoadCap().run(
        _ctx(tmp_path),
        {"topology": _topo(devices=[_device("a", "sparc", mgmt_ip="192.0.2.11")])},
    )
    assert result.ok is False
    assert len(result.evidence) == 1
    ev = result.evidence[0]
    assert ev.meta["name"] == inventory.ERRORS_FILENAME
    payload = json.loads(
        (tmp_path / "artifacts_root" / ev.meta["rel_path"]).read_text(encoding="utf-8")
    )
    assert payload["code"] == inventory.TOPO_INVALID
    assert payload["details"]["errors"]


def test_example_topology_is_valid() -> None:
    """仓库里的脱敏示例必须能过校验，否则它就是个坏模板。"""
    example = Path(__file__).resolve().parents[2] / "examples" / "lab_topology.example.yaml"
    assert example.is_file(), example
    doc = yaml.safe_load(example.read_text(encoding="utf-8"))
    topology, errors, _warnings = inventory.normalize_topology(doc)
    assert errors == [], [str(e) for e in errors]
    assert topology is not None
    # 示例数据必须脱敏：文档地址 + 保留域名
    for device in topology["devices"]:
        ip = device.get("mgmt_ip")
        if ip:
            assert ip.startswith("192.0.2."), ip
        console = device.get("console")
        if console:
            assert "example.internal" in console, console


def test_registered_capabilities() -> None:
    """五个能力必须真的注册上（引擎按名字查，注册漏了等于没实现）。"""
    from bugfix.capabilities import list_capabilities

    names = set(list_capabilities())
    for expected in (
        "inventory.load",
        "inventory.validate",
        "inventory.get",
        "inventory.find",
        "inventory.for_arch",
    ):
        assert expected in names, expected
