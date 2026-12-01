#!/usr/bin/env python3
"""PicOS 编译参数查询：型号/平台名 -> run.sh 与 build.sh 参数。

用法：
    python3 lookup_model.py S5870-48T6S
    python3 lookup_model.py as7326_56x
    python3 lookup_model.py x86h --json
    python3 lookup_model.py --list            # 列出全部合法 build.sh 参数

数据来源（pica8 仓库 commit 04385b26，main 分支）：
  - run.sh:4-12                    镜像分派
  - build.sh:142-301               PLATFORM 分派
  - build.sh:303-320               OEM_TYPE / PF_TYPE 归一次分派
  - build.sh:401-406               LINUX_BRANCH
  - build.sh:432-466               driver BOX
  - os-dev/installer_common/machine_common.conf / machine_common_h.conf
  - os-dev/get_allowed_models.sh  （实跑输出）
  - oem/fs/etc/rc.sh:60-118        OEM 品牌名改写

脚本不联网、不读仓库，纯查表。表落后于脚本时以仓库为准，并更新本文件的表。
"""

from __future__ import annotations

import argparse
import json
import sys

# ---------------------------------------------------------------------------
# 平台表：build.sh 参数 -> 派生值。字段为 None 表示脚本里没给该变量。
# ---------------------------------------------------------------------------

PLATFORMS: dict[str, dict] = {
    "x86": {
        "arch": "x86",
        "pf_type": "x86",
        "image": "x86",
        "product": "",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86",
    },
    "x86EC1": {
        "arch": "x86",
        "pf_type": "x86",
        "image": "x86",
        "product": "-EC1",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86",
    },
    "x86DCN": {
        "arch": "x86",
        "pf_type": "x86",
        "image": "x86",
        "product": "-DCN",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86",
    },
    "x86h": {
        "arch": "x86",
        "pf_type": "x86h",
        "image": "x86h",
        "product": "",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86h",
    },
    "x86hEC1": {
        "arch": "x86",
        "pf_type": "x86h",
        "image": "x86h",
        "product": "-EC1",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86h",
    },
    "x86hDCN": {
        "arch": "x86",
        "pf_type": "x86h",
        "image": "x86h",
        "product": "-DCN",
        "cross_compile": "",
        "linux_branch": "5.10.y-picos-main",
        "build_lite": False,
        "driver_box": "GRUB 循环（35 个 x86 家族目录，已排除 x86v）",
        "family": "x86h",
    },
    "x86v": {
        "arch": "x86",
        "pf_type": "x86v",
        "image": "x86v",
        "product": "",
        "cross_compile": "",
        "linux_branch": "5.10.y-x86v-main",
        "build_lite": False,
        "driver_box": "x86v",
        "family": "x86v",
    },
    "armv": {
        "arch": "arm",
        "pf_type": "armv",
        "image": "armv",
        "product": "",
        "cross_compile": "arm-linux-gnueabi-",
        "linux_branch": "4.19.y-armv-main",
        "build_lite": False,
        "driver_box": "armv",
        "family": "armv",
        "kernel_type": "armv",
        "kernel_defconfig": "qemu_virt_defconfig",
        "its_file": "uImage-arm-virt.its",
        "image_type": "arm_flash_gzip",
    },
    "armvl": {
        "arch": "arm",
        "pf_type": "armvl",
        "image": "armvl",
        "product": "",
        "cross_compile": "arm-buildroot-linux-gnueabi-",
        "linux_branch": "4.19.y-armv-main",
        "build_lite": True,
        "driver_box": "armvl",
        "family": "armvl",
        "kernel_type": "armv",
        "kernel_defconfig": "qemu_virt_defconfig",
        "its_file": "uImage-arm-virt.its",
        "image_type": "arm_flash_gzip",
        "note": "内部 buildroot-lite 变体，不在 supported builds 文案里，但 case 有分支",
    },
    "as4610": {
        "arch": "arm",
        "pf_type": "as4610",
        "image": "as4610",
        "product": "",
        "cross_compile": "arm-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": False,
        "driver_box": "as4610",
        "family": "as4610",
    },
    "n3048": {
        "arch": "arm",
        "pf_type": "n3048",
        "image": "N3000",
        "product": "",
        "cross_compile": "arm-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": False,
        "driver_box": "n3048",
        "family": "n3048",
        "kernel_type": "arm",
        "image_type": "arm_flash",
        "note": "case n30* 会把 PLATFORM 改写为 n3048、IMAGE 改为 N3000；"
                "ALLOWED_MODELS 实跑为 N3024EP-ON,N3024ET-ON,N3048EP-ON,N3048ET-ON"
                "（不含 N3132PX-ON，N3132 只能 ./build.sh --driver n3132 单编 driver）",
    },
    "s3270": {
        "arch": "arm",
        "pf_type": "s3270",
        "image": "S3270",
        "product": "-EC2",
        "cross_compile": "arm-buildroot-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": True,
        "driver_box": "s3270",
        "family": "s3270",
        "kernel_type": "arm_hr3",
        "kernel_defconfig": "iproc_hr3_s3270_defconfig",
        "its_file": "uImage-arm-hr3-s3270.its",
        "image_type": "arm_flash",
    },
    "s3410": {
        "arch": "arm",
        "pf_type": "s3410",
        "image": "S3410",
        "product": "-EC2",
        "cross_compile": "arm-buildroot-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": True,
        "driver_box": "s3910 → s3100 → s3410（依次）",
        "family": "s3410",
        "kernel_type": "arm_hr2",
        "kernel_defconfig": "iproc_hr2_defconfig",
        "its_file": "uImage-arm-hr2.its",
        "image_type": "arm_flash",
        "note": "S3100 / S3910 也用这个参数，三者共用一份镜像",
    },
    "s5810": {
        "arch": "arm",
        "pf_type": "s5810",
        "image": "S5810",
        "product": "-EC1",
        "cross_compile": "arm-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": False,
        "driver_box": "s5810",
        "family": "s5810",
        "kernel_type": "arm_gh2",
        "kernel_defconfig": "iproc_helix4_s5810_defconfig",
        "its_file": "uImage-arm-hl4-s5810.its",
        "image_type": "arm_flash_gzip",
    },
    "s5860": {
        "arch": "arm",
        "pf_type": "s5860",
        "image": "S5860",
        "product": "-EC1",
        "cross_compile": "arm-linux-gnueabi-",
        "linux_branch": "4.19.y-picos-main",
        "build_lite": False,
        "driver_box": "s5860",
        "family": "s5860",
        "kernel_type": "arm_gh2",
        "kernel_defconfig": "iproc_gh2_defconfig",
        "its_file": "uImage-arm-gh2.its",
        "image_type": "arm_flash_gzip",
    },
    "s5580-48s": {
        "arch": "mips",
        "pf_type": "s5580-48s",
        "image": "S5580-48S",
        "product": "-EC1",
        "cross_compile": "mips64-linux-gnuabi64-",
        "linux_branch": "linux-5.4.y-mips-cc",
        "build_lite": True,
        "driver_box": "s5580-48s",
        "family": "s5580-48s",
        "kernel_type": "mips",
        "kernel_defconfig": "s5580_48s_defconfig",
        "its_file": "uImage-mips-s5580-48s.its",
        "image_type": "mips",
        "rootfs_type": "debian12",
        "rootfs_arch": "mips64",
    },
    "mips": {
        "arch": "mips",
        "pf_type": "mips",
        "image": "MIPS",
        "product": "",
        "cross_compile": "mips64-linux-gnuabi64-",
        "linux_branch": "linux-5.4.y-mips-dc",
        "build_lite": True,
        "driver_box": "n8560_64c_mips → n8560_48bc_mips → n5860_48sc_mips（依次）",
        "family": "mips",
        "kernel_type": "mips_dc",
        "kernel_defconfig": "rg_cavium_octeon_defconfig",
        "image_type": "mips",
        "rootfs_type": "debian12",
        "rootfs_arch": "mips64",
    },
}

# ---------------------------------------------------------------------------
# 型号表：归一化后的键 -> (平台名, 备注)
# 键一律大写、下划线换成连字符，方便匹配。
# ---------------------------------------------------------------------------

# 硬件短名（os-dev 目录名 / machine_common*.conf 里的名字）
HW_PLATFORM: dict[str, str] = {
    # x86 家族
    "AG5648": "x86", "AG7648": "x86", "AG9032": "x86",
    "AS5712-54X": "x86", "AS5812-54T": "x86", "AS5812-54X": "x86",
    "AS6812-32X": "x86", "AS7312-54X": "x86", "AS7712-32X": "x86",
    "N2200": "x86", "S4000": "x86", "S4100": "x86", "Z9100": "x86",
    # x86h 家族
    "AS4625": "x86h", "AS4630": "x86h", "AS5835": "x86h",
    "AS7326-56X": "x86h", "AS7726-32X": "x86h", "AS7816-64X": "x86h",
    "AS9716-32D": "x86h", "AS9726-32DB": "x86h", "AS9737-32DB": "x86h",
    "AS9817-32O": "x86h", "AS9817-64O": "x86h",
    "N3200": "x86h", "N5580": "x86h", "N8510": "x86h", "N8550": "x86h",
    "N8560": "x86h", "N8560-64C": "x86h", "N8610": "x86h",
    "N9550": "x86h", "N9600-64OD": "x86h", "S5200": "x86h", "Z9264": "x86h",
    # 非 x86
    "AS4610": "as4610",
    "N3000": "n3048", "N3024": "n3048", "N3048": "n3048",
    "S3270": "s3270",
    "S3410": "s3410", "S3100": "s3410", "S3910": "s3410",
    "S5810": "s5810", "S5860": "s5860",
    "S5580-48S": "s5580-48s",
    "N5860-48SC": "mips",
}

# 市场型号（大小写不敏感匹配，键为归一化后的大写形式）
MARKET_PLATFORM: dict[str, str] = {
    # ---- x86 家族 ----
    "AG5648": "x86", "AG7648": "x86", "AG9032": "x86",
    "AS5712-54X": "x86",
    "AS5812-54T": "x86", "AS5812-54X": "x86",
    "N5850-48S6Q": "x86",
    "AS6812-32X": "x86", "AS7312-54X": "x86", "AS7712-32X": "x86",
    "N2224PX-ON": "x86", "N2224X-ON": "x86",
    "N2248PX-ON": "x86", "N2248X-ON": "x86",
    "S4048-ON": "x86",
    "S4128F-ON": "x86", "S4128T-ON": "x86",
    "S4148F-ON": "x86", "S4148T-ON": "x86",
    "Z9100-ON": "x86",

    # ---- x86h 家族：machine_common_h.conf 的 21 个短名展开 ----
    "AS4625-54P": "x86h", "AS4625-54T": "x86h",
    "AS4630-54NPE": "x86h", "AS4630-54NPEM": "x86h",
    "AS4630-54PE": "x86h", "AS4630-54TE": "x86h",
    "AS5835-54T": "x86h", "AS5835-54X": "x86h",
    "DXS-F3610-54S": "x86h", "DXS-F3610-54T": "x86h",
    "AS7326-56X": "x86h", "AS7326-CAMPUS": "x86h", "AS7326-DC": "x86h",
    "AS7726-32X": "x86h", "AS7816-64X": "x86h",
    "AS9716-32D": "x86h", "AS9726-32DB": "x86h", "AS9737-32DB": "x86h",
    "AS9817-32O": "x86h", "AS9817-64O": "x86h",
    "N3208PX-ON": "x86h", "N3224F-ON": "x86h", "N3224P-ON": "x86h",
    "N3224PX-ON": "x86h", "N3224T-ON": "x86h", "N3248P-ON": "x86h",
    "N3248PXE-ON": "x86h", "N3248TE-ON": "x86h", "N3248X-ON": "x86h",
    "N5580-32CB": "x86h",
    "N8510-24CD8D": "x86h",
    "N8550-24CD8D": "x86h",
    "N8560-64C": "x86h",
    "N8610-64DB": "x86h",
    "N9550-64D": "x86h",
    "N9600-64OD": "x86h",
    "Z9264F-ON": "x86h",
    "S5212F-ON": "x86h", "S5224F-ON": "x86h", "S5232F-ON": "x86h",
    "S5248F-ON": "x86h", "S5296F-ON": "x86h",

    # ---- x86h 家族：来自 oem/*/etc/rc.sh 的 FS/OEM 品牌型号 ----
    "S5870-48T6S": "x86h", "S5870-48T6S-U": "x86h",
    "S5870-48T6BC": "x86h", "S5870-48T6BC-U": "x86h",
    "S5870-48MX6BC-U": "x86h", "S5870-48S6Q": "x86h",
    "S4320M-48MX6BC-U": "x86h",
    "N5850-48X6C": "x86h", "N5850-48S6C": "x86h",
    "N8550-32C": "x86h", "N8550-48B8C": "x86h", "N8550-64C": "x86h",
    "N9550-32D": "x86h",
    "S6860-24CD8D": "x86h",
    "S5890-32C": "x86h",
    "N5570-48S6C": "x86h", "N5570-48X6C": "x86h",
    "N5580-32C": "x86h", "N5580-48Y8C": "x86h",
    "N5630-64C": "x86h", "N5680-32D": "x86h",
    "N8520-32D": "x86h", "S8520-32D": "x86h",
    "N8610-32D": "x86h", "N8610-64D": "x86h",
    "N8650-32OD": "x86h", "N8650-64OD": "x86h",
    "S5570-48X": "x86h", "S5580-48Y": "x86h", "S5590-64C": "x86h",
    "T5570-48S6C": "x86h", "T5580-32C": "x86h", "T5580-48Y8C": "x86h",
    "T5630-64C": "x86h", "T8520-32D": "x86h",

    # ---- 非 x86 ----
    "AS4610-30P": "as4610", "AS4610-30T": "as4610",
    "AS4610-54P": "as4610", "AS4610-54T": "as4610", "AS4610-54T-B": "as4610",
    "N3024EP-ON": "n3048", "N3024ET-ON": "n3048",
    "N3048EP-ON": "n3048", "N3048ET-ON": "n3048",
    "N3132PX-ON": "n3048",   # 注意：不能用 n3132（case 无此分支）；且 n3048 的白名单不含 N3132PX-ON
    "S3270-10TM": "s3270", "S3270-10TM-P": "s3270",
    "S3270-24TM": "s3270", "S3270-24TM-P": "s3270", "S3270-48TM": "s3270",
    "S3410-24TF-P": "s3410", "S3410-24TS-P": "s3410", "S3410-48TS-P": "s3410",
    # S3410L / S3410C 是 s3410 平台内的硬件变体，运行时由 S05nos_init 的 rename_box_name()
    # 把底层 product_name 改写成这些市场名，pica/etc 下没有同名目录。
    "S3410L-48TF": "s3410", "S3410L-24TF": "s3410", "S3410L-24TF-P": "s3410",
    "S3410C-16TF": "s3410", "S3410C-16TF-P": "s3410",
    "S3410C-16TMS-P": "s3410", "S3410C-8TMS-P": "s3410",
    "S3100-16TF": "s3410", "S3100-16TF-P": "s3410",
    "S3100-16TMS-P": "s3410", "S3100-8TMS-P": "s3410",
    "S3910-24TF": "s3410", "S3910-24TS": "s3410",
    "S3910-48TF": "s3410", "S3910-48TS": "s3410",
    "S5810-28FS": "s5810", "S5810-28TS": "s5810",
    "S5810-48FS": "s5810", "S5810-48TS": "s5810", "S5810-48TS-P": "s5810",
    "S5860-20SQ": "s5860", "S5860-24MG-U": "s5860", "S5860-24XB-U": "s5860",
    "S5860-24XMG": "s5860", "S5860-48MG-U": "s5860",
    "S5860-48XMG": "s5860", "S5860-48XMG-U": "s5860",
    "S5580-48S": "s5580-48s",
    "N5860-48SC": "mips",
}

# 已知的非法名（曾出现过、文档里写过、或长得像但不合法）
REJECTED: dict[str, str] = {
    "S5470": "s5470 只出现在飞书老文档与 make-image 的旧数组里，build.sh 无此分支，git log 也查不到",
    "ARM64": "arm64 不是 build.sh 参数；ARM 平台用 armv（qemu）或具体型号如 s5810",
    "AARCH64": "aarch64 只出现在 make-image 的旧 supported 数组里",
    "N3132": "build.sh 的 supported builds 文案列了 n3132，但 case 里没有该分支。"
             "传 n3048 能编，但 ALLOWED_MODELS 用 n3048 算，bin 白名单不含 N3132PX-ON；"
             "要白名单正确只能非全量 `./build.sh --driver n3132` 单编 driver",
    "AS4625": "as4625 是 os-dev 目录名，不是平台名；它在 x86h 家族，传 x86h",
    "AS4630": "as4630 是 os-dev 目录名，不是平台名；它在 x86h 家族，传 x86h",
    "S4000": "s4000 是 os-dev 目录名，不是平台名；它在 x86 家族，传 x86",
    "N3100": "n3100 不是 build.sh 参数；N3132 平台见 N3132 条目",
    "N1100": "n1100 不是 build.sh 参数（pica/etc/n1100 有目录但 case 无分支）",
}

ARCH_ONLY = {
    "arm": "arm 只在 run.sh 的镜像分派里有意义（落到 debian-bookworm-arm）；"
           "build.sh 需要具体平台名，如 armv / as4610 / s5810",
}

DRIVER_X86_BOXES = [
    "ag5648", "ag7648", "ag9032", "as4625", "as4630", "as5712_54x", "as5812_54t",
    "as5812_54x", "as5835", "as6812_32x", "as7312_54x", "as7326_56x", "as7712_32x",
    "as7726_32x", "as7816_64x", "as9716_32d", "as9726_32db", "as9737_32db",
    "as9817_32o", "as9817_64o", "n2200", "n3200", "n5580", "n8510", "n8550",
    "n8560", "n8560_64c", "n8610", "n9550", "n9600_64od", "s4000", "s4100",
    "s5200", "z9100", "z9264",
]


def normalize(token: str) -> str:
    """统一成大写、下划线换连字符、去空白。"""
    return token.strip().replace("_", "-").upper()


def docker_image(platform: str) -> tuple[str, str]:
    """复刻 run.sh:4-12 的分派。返回 (镜像, 命中的分支说明)。"""
    p = platform
    # [[ "$1" =~ ^mips|s5580-48s ]]
    if p.startswith("mips") or "s5580-48s" in p:
        return "picos-build:debian-bookworm-mips64", "命中 ^mips|s5580-48s"
    # [[ "$1" =~ ^arm|^as4610|^n30|^n31|^s58 ]]
    if p.startswith("arm") or p.startswith("as4610") or p.startswith("n30") \
            or p.startswith("n31") or p.startswith("s58"):
        return "picos-build:debian-bookworm-arm", "命中 ^arm|^as4610|^n30|^n31|^s58"
    # [[ "$1" =~ ^s3..0 ]]  —— s3 开头、第 5 个字符是 0
    if len(p) >= 5 and p.startswith("s3") and p[4] == "0":
        return "picos-buildroot-arm:v0", "命中 ^s3..0"
    return "picos-build:debian-bookworm", "落 else 默认分支"


def resolve(token: str) -> dict:
    """把一个用户输入解析成结果字典。"""
    raw = token.strip()
    key = normalize(raw)

    # 1. 直接是平台名
    for name in PLATFORMS:
        if normalize(name) == key:
            return build_result(name, "直接是 build.sh 合法参数")

    # 2. 已知非法名
    if key in REJECTED:
        return {
            "input": raw,
            "resolved": False,
            "reason": REJECTED[key],
            "hint": "见 references/troubleshooting.md 与 references/model-to-platform.md",
        }

    # 3. 只对 run.sh 有意义的架构名
    if raw.lower() in ARCH_ONLY:
        return {
            "input": raw,
            "resolved": False,
            "reason": ARCH_ONLY[raw.lower()],
            "hint": "build.sh 不接受架构名，只接受平台名",
        }

    # 4. 市场型号
    if key in MARKET_PLATFORM:
        platform = MARKET_PLATFORM[key]
        note = ""
        if key in {"S3100-16TF", "S3100-16TF-P", "S3100-16TMS-P", "S3100-8TMS-P",
                   "S3910-24TF", "S3910-24TS", "S3910-48TF", "S3910-48TS"}:
            note = "S3100/S3910 与 S3410 共用镜像，build.sh 必须传 s3410"
        if key.startswith(("S3410L-", "S3410C-")):
            note = (note + "；" if note else "") + \
                ("S3410L/S3410C 是 s3410 平台内的市场名，pica/etc 下无同名目录；"
                 "由 os-dev/rootfs-bb/etc/init.d/S05nos_init 的 rename_box_name() "
                 "在运行时把底层 product_name 改写成该名字；"
                 "bin 白名单（SUPPORTED_MODELS）只有 S3410-24TF-P/24TS-P/48TS-P 三项")
        if key.startswith(("S5870", "S4320M", "N5850", "T55", "T56", "T85",
                           "S5570", "S5580-48Y", "S5590", "S5890", "S6860",
                           "S8520", "N5570", "N5630", "N5680", "N8520",
                           "N8610-32D", "N8610-64D", "N8650")):
            note = (note + "；" if note else "") + \
                "这是 FS/OEM 品牌型号，同一个硬件仍编 x86h；品牌名由 oem/fs/etc/rc.sh 运行时改写"
        return build_result(platform, f"市场型号 {key} → 平台 {platform}" +
                            (f"（{note}）" if note else ""))

    # 5. 硬件短名
    if key in HW_PLATFORM:
        platform = HW_PLATFORM[key]
        return build_result(platform, f"硬件短名 {key} → 平台 {platform}")

    # 6. 前缀兜底
    guesses = [k for k in MARKET_PLATFORM if k.startswith(key)] if len(key) >= 3 else []
    return {
        "input": raw,
        "resolved": False,
        "reason": f"未在表里找到 {raw}。build.sh 的 supported builds 只列 16 个平台名"
                  f"（另有一个未公开的 armvl），且必须能对上 os-dev/ 目录或 x86/mips 前缀。",
        "candidates": sorted(guesses)[:10],
        "hint": "若型号确实存在，查 os-dev/installer_common/machine_common*.conf 的 "
                "MACHINE_NAME_ARRAY 确认它属于哪个平台，然后更新本脚本的表",
    }


def build_result(platform: str, basis: str) -> dict:
    info = PLATFORMS[platform]
    image, rule = docker_image(platform)
    result = {
        "input": None,
        "resolved": True,
        "basis": basis,
        "platform": platform,
        "run_sh": {"arg": platform, "image": image, "rule": rule},
        "build_sh": {
            "arg": platform,
            "arch": info["arch"],
            "pf_type": info["pf_type"],
            "image": info["image"],
            "product": info["product"] or "(空，默认模板)",
            "cross_compile": info["cross_compile"] or "(空，用宿主工具链)",
            "linux_branch": info["linux_branch"],
            "build_lite": info["build_lite"],
            "driver_box": info["driver_box"],
        },
        "artifact": f"build/PicOS-<RELEASE>{info['product']}-<COMMIT>-{info['image']}.bin",
        "build_command": f"./build.sh {platform}",
    }
    for extra in ("kernel_type", "kernel_defconfig", "its_file", "image_type",
                  "rootfs_type", "rootfs_arch", "note"):
        if extra in info:
            result["build_sh"][extra] = info[extra]
    if platform == "x86":
        result["build_sh"]["driver_box_count"] = len(DRIVER_X86_BOXES)
        result["build_sh"]["driver_box_list"] = DRIVER_X86_BOXES
    return result


def print_human(result: dict) -> None:
    if not result["resolved"]:
        print(f"❌ {result['input']}: 无法解析")
        print(f"   原因：{result['reason']}")
        if result.get("candidates"):
            print(f"   相近候选：{', '.join(result['candidates'])}")
        print(f"   建议：{result['hint']}")
        return

    b = result["build_sh"]
    print(f"平台：{result['platform']}")
    print(f"依据：{result['basis']}")
    print()
    print("run.sh")
    print(f"  ./run.sh {result['run_sh']['arg']}")
    print(f"  → {result['run_sh']['image']}   （{result['run_sh']['rule']}）")
    print()
    print("build.sh（必须在容器内执行）")
    print(f"  ./build.sh {b['arg']}")
    print(f"  ARCH           = {b['arch']}")
    print(f"  PF_TYPE        = {b['pf_type']}")
    print(f"  IMAGE          = {b['image']}")
    print(f"  PRODUCT        = {b['product']}")
    print(f"  CROSS_COMPILE  = {b['cross_compile']}")
    print(f"  LINUX_BRANCH   = {b['linux_branch']}")
    print(f"  BUILD_LITE     = {b['build_lite']}")
    print(f"  driver BOX     = {b['driver_box']}")
    for key in ("kernel_type", "kernel_defconfig", "its_file", "image_type",
                "rootfs_type", "rootfs_arch"):
        if key in b:
            print(f"  {key:<14} = {b[key]}")
    if b.get("note"):
        print(f"  注意           = {b['note']}")
    print()
    print(f"产物：{result['artifact']}")
    print(f"build_command（给 bug-workflow）：{result['build_command']}")
    print()
    print("提醒：run.sh 不带 --rm，交互退出后容器残留；同一代码目录只有一个 build/，"
          "切架构要换目录。")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="PicOS 编译参数查询：型号/平台名 -> run.sh 与 build.sh 参数")
    ap.add_argument("token", nargs="?", help="型号或平台名")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--list", action="store_true", help="列出全部合法 build.sh 参数")
    args = ap.parse_args(argv)

    if args.list:
        rows = [{"platform": k, **_} for k, _ in sorted(PLATFORMS.items())]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            print(f"{'平台':<12} {'ARCH':<6} {'PRODUCT':<8} {'IMAGE':<12} 镜像")
            for k in sorted(PLATFORMS):
                info = PLATFORMS[k]
                img, _ = docker_image(k)
                print(f"{k:<12} {info['arch']:<6} "
                      f"{(info['product'] or '-'):<8} {info['image']:<12} {img}")
        return 0

    if not args.token:
        ap.print_help()
        return 2

    result = resolve(args.token)
    result["input"] = args.token
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_human(result)
    return 0 if result["resolved"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
