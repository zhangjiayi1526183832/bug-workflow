#!/usr/bin/env python3
r"""从 ``bugfix/envfile.py`` 的 ``PARAM_SPECS`` 生成两份产物。

生成什么
--------
1. ``.env.example`` —— 给人 ``cp .env.example .env`` 照着填的模板；
2. ``docs/CONFIG.md`` —— 参数总表 + 「这个工作流需要输入什么参数」的清单。

为什么要有这个脚本
------------------
手工维护这两份东西必然漂移：加了一个参数忘了写进模板，或者模板里有但代码
已经不读了。漂移的表现还特别难查——用户「明明配了」却不生效，因为代码读的
是另一个键名（或者压根没人读）。

真源是 ``PARAM_SPECS``，两份产物都是它的投影。改参数只改 ``envfile.py``，
然后跑：

    python tools/gen_env_docs.py

``tests/unit/test_envfile.py`` 里有一条用例断言 ``.env.example`` 覆盖了
全部键，所以忘了跑这个脚本会在 CI/本地测试里红掉，而不是等到部署时才发现。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from bugfix.envfile import PARAM_SPECS  # noqa: E402  （要先加 sys.path）

ENV_EXAMPLE = REPO_ROOT / ".env.example"
CONFIG_DOC = REPO_ROOT / "docs" / "CONFIG.md"
INPUT_SCHEMA = REPO_ROOT / "schemas" / "bug_fix_input.json"

# 参数目录的分组（顺序即文档里的顺序）。必须是 PARAM_SPECS 的一个划分——
# 漏一个参数意味着它既进不了 .env.example 也进不了文档，脚本直接失败。
GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "部署形态",
        (
            "BUGFIX_HOST",
            "BUGFIX_PORT",
            "BUGFIX_DB",
            "BUGFIX_DEFINITIONS",
            "BUGFIX_ARTIFACTS",
            "BUGFIX_DEFAULT_DEF",
            "BUGFIX_SCHEDULER_INTERVAL",
            "BUGFIX_MCP_PATH",
            "BUGFIX_LOG_LEVEL",
            "BUGFIX_REMOTE_DIR",
        ),
    ),
    (
        "编译机（prepare_repo / build / collect_diff 连的那台）",
        (
            "BUGFIX_BUILD_HOST",
            "BUGFIX_BUILD_USER",
            "BUGFIX_BUILD_PORT",
            "BUGFIX_BUILD_WORKDIR",
            "BUGFIX_BUILD_PASSWORD",
        ),
    ),
    (
        "被测设备（deploy / verify_fix / regression 用的那类机器）",
        (
            "BUGFIX_DEVICE_HOST",
            "BUGFIX_DEVICE_USER",
            "BUGFIX_DEVICE_PORT",
            "BUGFIX_DEVICE_PASSWORD",
            "BUGFIX_DEVICE_LOGIN_SHELL",
            "BUGFIX_DEVICE_CREDENTIALS",
        ),
    ),
    ("资产库", ("BUGFIX_TOPOLOGY", "BUGFIX_TARGETS_OVERLAY")),
    (
        "超时（秒）",
        (
            "BUGFIX_NODE_TIMEOUT_SEC",
            "BUGFIX_BUILD_TIMEOUT_SEC",
            "BUGFIX_DEPLOY_TIMEOUT_SEC",
            "BUGFIX_NET_TIMEOUT_SEC",
            "BUGFIX_REPRO_TIMEOUT_SEC",
            "BUGFIX_SWITCH_TIMEOUT_SEC",
        ),
    ),
    (
        "重试与等待",
        (
            "BUGFIX_MAX_ATTEMPTS",
            "BUGFIX_BACKOFF_SEC",
            "BUGFIX_AGENT_LEASE_SEC",
            "BUGFIX_DEVICE_LOCK_TTL_SEC",
            "BUGFIX_RUN_LOCK_TTL_SEC",
            "BUGFIX_RUN_LOCK_WAIT_SEC",
            "BUGFIX_MAX_LEASE_EXPIRIES",
            "BUGFIX_MAX_ADVANCE_FAILURES",
            "BUGFIX_RECONNECT_WAIT_SEC",
            "BUGFIX_RECONNECT_ATTEMPTS",
        ),
    ),
    ("上限", ("BUGFIX_MAX_PICOS_COMMANDS", "BUGFIX_MAX_CAPTURE_SEC")),
)

# `bug_input` 里「跑通需要」的字段。schema 的 required 只有两项，但只给两项
# 跑不出结果，所以单独分级——分级只影响文档措辞，不参与校验。
STRONG_FIELDS: tuple[tuple[str, str], ...] = (
    ("repo", "人填：内网仓库路径"),
    ("base_ref", "人填或默认 `HEAD`"),
    ("topology", "人填：实验室拓扑文件"),
    ("device", "人填：从拓扑里挑一台"),
    ("build_command", "人填：该项目真实构建命令"),
    ("build_artifact_globs", "人填：与构建命令配套"),
    (
        "verify_suite",
        "人填：针对该 bug 的验证命令。脚本自己连设备，并把真实的设备交互原样打印到"
        " stdout（提示符 + 敲的命令 + 设备回显）——报告第五节的「自测过程」会把这些"
        "会话贴成一个代码块。想分段就在脚本里夹"
        " `===== CLI SESSION <设备> =====` 与 `===== END CLI SESSION =====`；"
        "不打标记也行，平台靠 `admin@<设备>>` 提示符同样能切段。判定仍以退出码为准",
    ),
    ("regression_suite", "人填：回归测试命令"),
)

CONDITIONAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("deploy_method", "通常用默认 `pull`"),
    ("source_url", "人填：编译机产物 URL"),
    ("deploy_dest", "人填：设备上的落地路径"),
    ("upgrade_cmd", "人填：只在真要刷机时给"),
    ("reconnect_wait_sec", "一般用默认"),
    ("reconnect_attempts", "一般用默认"),
    ("deploy_verify_cmd", "人填：该设备查版本的命令"),
    ("expect_version", "人填：期望版本串"),
)


def _default_text(value: object) -> str:
    """默认值的展示文本。空串要显示成「（空）」——写成 ```` 会看不出差别。"""
    if isinstance(value, bool):
        return "`true`" if value else "`false`"
    if value == "":
        return "（空）"
    return f"`{value}`"


def _raw_default(value: object) -> str:
    """写进 ``.env.example`` 的字面值。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _by_name() -> dict[str, object]:
    return {spec.name: spec for spec in PARAM_SPECS}


def _check_groups_complete() -> dict[str, object]:
    """`GROUPS` 必须是 `PARAM_SPECS` 的一个划分，否则静默漏项。"""
    by = _by_name()
    flat = [name for _, names in GROUPS for name in names]
    duplicated = sorted({n for n in flat if flat.count(n) > 1})
    if duplicated:
        raise SystemExit(f"GROUPS 里有重复项: {duplicated}")
    missing = sorted(set(by) - set(flat))
    if missing:
        raise SystemExit(f"GROUPS 漏了这些参数（它们不会出现在产物里）: {missing}")
    extra = sorted(set(flat) - set(by))
    if extra:
        raise SystemExit(f"GROUPS 里有参数目录外的键: {extra}")
    return by


def build_env_example() -> str:
    by = _check_groups_complete()
    lines = [
        "# Bug Fix 工作流 —— 环境参数模板",
        "#",
        "# 用法：",
        "#   cp .env.example .env      # 然后按实际环境填值",
        "#   python -m bugfix --mcp",
        "#",
        "# .env 已被 .gitignore 排除，真实地址和密码不会进仓库。",
        "# 本文件由 tools/gen_env_docs.py 从 bugfix/envfile.py 的 PARAM_SPECS 生成，",
        "# 不要手工改 —— 改了会被下一次生成覆盖；要加参数请改 PARAM_SPECS。",
        "#",
        "# 规则：",
        "#   * 已存在的环境变量优先于本文件（临时改一个值不用动文件）；",
        "#   * 本文件只管「同一套部署里不变的东西」。bug_id / device / build_command",
        "#     这类每次运行都不同的，走 create_run 的 bug_input，不要写在这里——",
        "#     否则「忘了传」会静默用到默认那台机器上。",
        "#   * 留空的项等于「没配」，会用代码里的兜底值或工作流定义里的占位符。",
        "#",
        "# 与 definitions/targets.local.yaml 的关系：两者都表达「真实地址」，可以只配",
        "# 一边。.env 更省事（改一个文件）；targets.local.yaml 能表达逐台设备凭据这类",
        "# 结构。两边都配时 targets.local.yaml 与 BUGFIX_TARGETS_OVERLAY 覆盖 .env。",
        "#",
        "# 完整说明见 docs/CONFIG.md。",
    ]
    for title, names in GROUPS:
        lines += ["", "# " + "=" * 70, "# " + title, "# " + "=" * 70]
        for name in names:
            spec = by[name]
            rendered = _raw_default(spec.default)
            lines.append(f"# {spec.doc}")
            lines.append(
                f"# 类型: {spec.kind}，默认: " + (rendered if rendered != "" else "空")
            )
            lines.append(f"{name}={rendered}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_config_doc() -> str:
    by = _check_groups_complete()
    schema = json.loads(INPUT_SCHEMA.read_text(encoding="utf-8"))
    props = schema["properties"]
    required = list(schema.get("required", []))
    out: list[str] = []
    w = out.append

    w("# 配置与输入参数")
    w("")
    w("这份文档回答两个问题：")
    w("")
    w("1. **运维参数**（地址、账号、超时、重试）配在哪 —— 一份 `.env`，见第一节；")
    w("2. **每次运行要给它什么**（bug 号、仓库、用哪台机器）—— `bug_input`，见第二节。")
    w("")
    w("两者边界很重要：把 `device` 这类「这次用哪台机器」的参数做成 `.env` 兜底值，")
    w("会带来「忘了传就默默刷到默认那台」的事故（`docs/ISSUES.md` 的")
    w("ISSUE-VERIFY-CRED-1 就是这个形态）。所以 `.env` 只放**同一套部署里不变")
    w("的东西**，剩下的必须显式传。")
    w("")
    w("---")
    w("")
    w("## 1. 运维参数：`.env`")
    w("")
    w("```bash")
    w("cp .env.example .env      # 按实际环境填")
    w("python -m bugfix --mcp    # 启动时自动加载 .env")
    w("```")
    w("")
    w("`.env` 已被 `.gitignore` 排除（真实地址、密码不进仓库）；仓库里只有")
    w("`.env.example` 模板，由 `tools/gen_env_docs.py` 从")
    w("`bugfix/envfile.py` 的 `PARAM_SPECS` 生成。")
    w("")
    w("生效规则：")
    w("")
    w("- **已存在的环境变量优先**。`BUGFIX_BUILD_HOST=x python -m bugfix` 里的 `x`")
    w("  会赢过 `.env`，临时改一个值不用动文件；")
    w("- 文件位置：`$BUGFIX_ENV_FILE`（显式指定；**指向不存在的文件会直接报错**，")
    w("  静默忽略等于拿占位符去连机器）→ 否则当前工作目录的 `.env`；")
    w("- **空值 = 没配**。`BUGFIX_BUILD_HOST=` 不会把 host 覆盖成空字符串，")
    w("  定义里的占位符继续生效；")
    w("- 拼错的键（`BUGFIX_DEPLY_TIMEOUT_SEC`）启动时会告警一次 —— 没有任何代码")
    w("  读它，配置会静默不生效，事后很难查。")
    w("")
    for title, names in GROUPS:
        w(f"### {title}")
        w("")
        w("| 变量 | 类型 | 默认 | 说明 |")
        w("| --- | --- | --- | --- |")
        for name in names:
            spec = by[name]
            w(f"| `{name}` | {spec.kind} | {_default_text(spec.default)} | {spec.doc} |")
        w("")
    w("### 常规做法：只配 `.env`")
    w("")
    w("```ini")
    w("# 编译机")
    w("BUGFIX_BUILD_HOST=192.0.2.16")
    w("BUGFIX_BUILD_USER=your-user")
    w("BUGFIX_BUILD_WORKDIR=/srv/repos/your-repo")
    w("")
    w("# 设备（同类设备共用账号，逐台密码见下一节）")
    w("BUGFIX_DEVICE_USER=admin")
    w("BUGFIX_DEVICE_LOGIN_SHELL=plain")
    w("")
    w("# 拓扑库：给了它，device 就能反查出管理地址")
    w("BUGFIX_TOPOLOGY=./lab_topology.yaml")
    w("```")
    w("")
    w("`BUGFIX_DEVICE_HOST` 只在「没有拓扑库、只想连一台」时才需要。配了")
    w("`BUGFIX_TOPOLOGY` 之后，`bug_input.device` 由 `resolve_device` 节点查出")
    w("地址，`BUGFIX_DEVICE_HOST` 只作为查不到时的回落。")
    w("")
    w("### 多台设备密码不一样")
    w("")
    w("同类设备（同型号、同账号、同 `login_shell`）只是地址和密码不同，不要为每台")
    w("写一个 target —— 靠 `BUGFIX_DEVICE_CREDENTIALS` 一张表区分：")
    w("")
    w("```ini")
    w("BUGFIX_DEVICE_CREDENTIALS=dut1=pw-a,dut2=pw-a,dut3=pw-b,dut4=pw-b")
    w("# 需要区分用户名时：dut3=root:toor")
    w("```")
    w("")
    w("这张表由引擎使用：`deploy` 节点的 `verify_device` 取 `bug_input.device`，")
    w("按名字换密码。**表里没有这台机器会直接报错**，不会回落到那个共用密码 ——")
    w("回落会拿别台的密码去连，报出来的却是「认证失败」，查起来毫无线索。")
    w("")
    w("### 与 `definitions/targets.local.yaml` 的关系")
    w("")
    w("两者都表达「真实地址」，可以只配一边：")
    w("")
    w("| 方式 | 适合 |")
    w("| --- | --- |")
    w("| `.env` | 改一个文件就够；地址、密码、超时都在一处 |")
    w("| `targets.local.yaml` | 要表达结构（逐台凭据、每台不同的 `port`/`workdir`） |")
    w("")
    w(
        "两边都配时，**`targets.local.yaml` 与 `$BUGFIX_TARGETS_OVERLAY` 覆盖"
        " `.env`**。"
    )
    w("顺序是 `.env` → `targets.local.yaml` → `$BUGFIX_TARGETS_OVERLAY`，后者赢。")
    w("")
    w("> 测试里用 `Runtime(..., targets_overlay={})` 显式说「不要任何覆盖」，")
    w("> 否则开发机上的 `.env` 会让用例连到真机器上。")
    w("")
    w("---")
    w("")
    w("## 2. 每次运行要输入的参数：`bug_input`")
    w("")
    w("`create_run` 收一个 `bug_input` 对象，字段定义在")
    w("`schemas/bug_fix_input.json`。校验只要求 `bug_id` + `title`，")
    w("但**只给这两项跑不出结果** —— 下面的分级说的是「跑通需要什么」。")
    w("")
    w("### 2.1 必填（缺了在 `intake` 节点就失败）")
    w("")
    w("| 字段 | 说明 | 从哪来 |")
    w("| --- | --- | --- |")
    for name in required:
        desc = (props[name].get("description") or "").strip() or "（无说明）"
        w(f"| `{name}` | {desc} | Harness 侧从 Bugzilla 取 |")
    w("")
    w("### 2.2 强烈建议（不给会跑出门禁过不了的结果）")
    w("")
    w("| 字段 | 说明 | 从哪来 |")
    w("| --- | --- | --- |")
    for name, source in STRONG_FIELDS:
        desc = (props[name].get("description") or "").strip() or "（无说明）"
        w(f"| `{name}` | {desc} | {source} |")
    w("")
    w("> `regression_suite` 曾经有个 `default: \"smoke\"`，已删除：平台会把裸词当")
    w("> 命令执行，`smoke` 得到 exit 127，错因看起来像环境问题。现在缺省直接报")
    w("> `MISSING_SUITE`，指向真正原因。")
    w("")
    w("### 2.3 条件必填（按部署方式）")
    w("")
    w("| 字段 | 说明 | 从哪来 |")
    w("| --- | --- | --- |")
    for name, source in CONDITIONAL_FIELDS:
        spec = props[name]
        desc = (spec.get("description") or "").strip() or "（无说明）"
        if "enum" in spec:
            choices = " / ".join(f"`{v}`" for v in spec["enum"])
            desc += f"（取值：{choices}）"
        w(f"| `{name}` | {desc} | {source} |")
    w("")
    w("### 2.4 可选（有默认行为）")
    w("")
    w("| 字段 | 说明 |")
    w("| --- | --- |")
    documented = set(required) | {n for n, _ in STRONG_FIELDS} | {
        n for n, _ in CONDITIONAL_FIELDS
    }
    for name, spec in props.items():
        if name in documented:
            continue
        desc = (spec.get("description") or "").strip() or "（无说明）"
        w(f"| `{name}` | {desc} |")
    w("")
    w("### 2.5 一个能跑通的 `bug_input`")
    w("")
    w("```json")
    for line in json.dumps(
        {
            "bug_id": "22012",
            "title": "示例缺陷",
            "repo": "/srv/repos/your-repo",
            "base_ref": "origin/main",
            "topology": "./lab_topology.yaml",
            "device": "dut3",
            "build_command": "./build.sh x86h",
            "build_artifact_globs": ["build/*.bin"],
            "source_url": "sftp://user@build-host/home/user/pkgs/PicOS.bin",
            "deploy_dest": "/data/PicOS.bin",
            "deploy_verify_cmd": "cli -c 'show version'",
            "expect_version": "9.8.7",
            "verify_suite": "python3 /srv/tests/verify_22012.py",
            "regression_suite": "python3 /srv/tests/regression_smoke.py",
        },
        ensure_ascii=False,
        indent=2,
    ).splitlines():
        w(line)
    w("```")
    w("")
    w("### 2.6 不要放进 `bug_input` 的东西")
    w("")
    w("- **密码**。它们走 `.env`（`BUGFIX_BUILD_PASSWORD` /")
    w("  `BUGFIX_DEVICE_CREDENTIALS`）。`bug_input` 会原样写进")
    w("  `workflow_run.bug_input_json` 并经 `GET /api/runs/{id}` 返回，而那个")
    w("  接口没有鉴权。")
    w("- **每次运行都会变的东西**（时间戳、临时目录）。用节点参数或环境变量")
    w("  表达，写进 `bug_input` 会被当成输入的标识参与版本追踪。")
    w("")
    w("---")
    w("")
    w("## 3. 参数在哪读（实现视角）")
    w("")
    w("| 位置 | 读的是 |")
    w("| --- | --- |")
    w("| `bugfix/envfile.py` | `.env` 解析、参数目录、类型化读取、从 env 合成 target 覆盖 |")
    w("| `bugfix/__main__.py` | `--host/--port/--db/...` 的默认值全部来自 env |")
    w("| `bugfix/api/app.py` | `create_app_from_env()` 读 env 建 Runtime |")
    w("| `bugfix/mcp/server.py` | `runtime_from_env()` 与 CLI 参数默认值读 env |")
    w("| `bugfix/runtime.py` | `_load_targets_overlay()` 合并三个覆盖来源 |")
    w("| `bugfix/capabilities/*.py` | 各能力超时用 `env_int(...)` 读，模块常量只是兜底 |")
    w("")
    w("**不要在模块级写 `TIMEOUT = env_int(...)`**：模块级只在 import 时求值一次，")
    w("之后 `load_env_files()` 就不生效了，测试也没法逐例覆盖。")
    w("")
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str]) -> int:
    check = "--check" in argv
    env_text = build_env_example()
    doc_text = build_config_doc()
    stale: list[str] = []
    for path, text in ((ENV_EXAMPLE, env_text), (CONFIG_DOC, doc_text)):
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current == text:
            continue
        stale.append(str(path.relative_to(REPO_ROOT)))
        if not check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="")
    if check:
        if stale:
            print("生成物已过期（跑 python tools/gen_env_docs.py 更新）:")
            for name in stale:
                print(f"  - {name}")
            return 1
        print("生成物与 PARAM_SPECS 一致。")
        return 0
    if stale:
        print("已更新: " + ", ".join(stale))
    else:
        print("无需更新。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
