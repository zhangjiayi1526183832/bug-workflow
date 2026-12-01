# 型号 → 平台名映射

三层命名，从外到内：

```
市场型号 (S5870-48T6S / N8550-24CD8D / Z9100-ON)
    ↓  oem/<dist>/etc/rc.sh 的 case（仅 OEM 品牌机需要）
硬件短名 (AS4625-54T / as4625 / n9550 / as7326_56x)
    ↓  os-dev/installer_common/machine_common*.conf 的 MACHINE_NAME_ARRAY
平台名 (x86 / x86h / as4610 / n3048 / s3410 / mips ...)  ← build.sh 与 run.sh 都吃这个
```

**关键区分**：OEM 品牌名（S5870*/N5850*/T55xx* 等）只影响**运行时**怎么显示和识别型号，
不影响编译参数；编译参数只由硬件短名所在的平台决定。所以 S5870-48T6S 和 AS4625-54T
编的是同一个 `x86h` 镜像。

---

## 一、x86 家族（build.sh 参数 `x86`，`x86EC1`，`x86DCN`）

来源：`os-dev/installer_common/machine_common.conf`（第 12–29 行）+ 实跑
`sh os-dev/get_allowed_models.sh x86 os-dev`。

`SUPPORTED_MODELS` 实测输出（20 项）：

```
AG5648, AG7648, AG9032, AS5712-54X, AS5812-54T, AS5812-54X, AS6812-32X, AS7312-54X,
AS7712-32X, N2224PX-ON, N2224X-ON, N2248PX-ON, N2248X-ON, N5850-48S6Q,
S4048-ON, S4128F-ON, S4128T-ON, S4148F-ON, S4148T-ON, Z9100-ON
```

硬件短名 → ONIE 硬件名（`machine_common.conf` 原文）：

| 硬件短名 | ONIE 硬件标识 | 市场型号 |
|---|---|---|
| `as5712_54x` | `x86_64-accton_as5712_54x-r0` | AS5712-54X |
| `as5812_54x` | `x86_64-accton_as5812_54x-r0`、`x86_64-fs-n5850_48s6q-r0` | AS5812-54X / **N5850-48S6Q** |
| `as5812_54t` | `x86_64-accton_as5812_54t-r0` | AS5812-54T |
| `as6812_32x` | `x86_64-accton_as6812_32x-r0` | AS6812-32X |
| `as7312_54x` | `x86_64-accton_as7312_54x-r0`、`..._54xs-r0` | AS7312-54X |
| `as7712_32x` | `x86_64-accton_as7712_32x-r0` | AS7712-32X |
| `ag5648` | `x86_64-delta_ag5648v1-r0`、`x86_64-ag5648v1-r0` | AG5648 |
| `ag7648` | `x86_64-delta_ag7648-r0`、`x86_64-ag7648-r0` | AG7648 |
| `ag9032` | `x86_64-delta_ag9032v1-r0`、`x86_64-ag9032v1-r0` | AG9032 |
| `s4000` | `x86_64-dell_s4000_` | S4048-ON |
| `z9100` | `x86_64-dell_z9100_` | Z9100-ON |
| `n2200` | `x86_64-dellemc_n2248px_` 等 4 个 | N2224PX-ON / N2224X-ON / N2248PX-ON / N2248X-ON |
| `s4100` | `x86_64-dellemc_s4148f_`、`_s4148t_`、`_s4100_`、`_s4128f_`、`_s4128t_` | S4128F/T-ON、S4148F/T-ON |
| `x86v` | `x86_64-kvm_x86_64-r0` | KVM 虚拟机 |
| `armv` | `arm-qemu_armv7a-r0` | qemu ARM 虚拟机 |

x86 家族的型号目录在 `pica/etc/x86/<短名>/<MODEL>`，例如
`pica/etc/x86/as5712_54x/as5712_54x`、`pica/etc/x86/s4100/S4128F-ON`。

---

## 二、x86h 家族（build.sh 参数 `x86h`，`x86hEC1`，`x86hDCN`）

来源：`os-dev/installer_common/machine_common_h.conf`（第 6–26 行）+ 实跑
`sh os-dev/get_allowed_models.sh x86h os-dev` 得 **77 项**。

`SUPPORTED_MODELS` 实测输出（77 项，按字母序）：

```
AS4625-54P  AS4625-54T  AS4630-54NPE  AS4630-54NPEM  AS4630-54PE  AS4630-54TE
AS5835-54T  AS5835-54X  AS7326-56X  AS7326-CAMPUS  AS7326-DC  AS7726-32X
AS7816-64X  AS9716-32D  AS9726-32DB  AS9737-32DB  AS9817-32O  AS9817-64O
DXS-F3610-54S  DXS-F3610-54T
N3208PX-ON  N3224F-ON  N3224P-ON  N3224PX-ON  N3224T-ON  N3248P-ON
N3248PXE-ON  N3248TE-ON  N3248X-ON
N5570-48S6C  N5570-48X6C  N5580-32C  N5580-32CB  N5580-48Y8C
N5630-64C  N5680-32D  N5850-48S6C  N5850-48X6C
N8510-24CD8D  N8520-32D  N8550-24CD8D  N8550-32C  N8550-48B8C  N8550-64C
N8560-64C  N8610-32D  N8610-64D  N8610-64DB  N8650-32OD  N8650-64OD
N9550-32D  N9550-64D  N9600-64OD
S4320M-48MX6BC-U  S5212F-ON  S5224F-ON  S5232F-ON  S5248F-ON  S5296F-ON
S5570-48X  S5580-48Y  S5590-64C
S5870-48MX6BC-U  S5870-48S6Q  S5870-48T6BC  S5870-48T6BC-U  S5870-48T6S  S5870-48T6S-U
S5890-32C  S6860-24CD8D  S8520-32D
T5570-48S6C  T5580-32C  T5580-48Y8C  T5630-64C  T8520-32D
Z9264F-ON
```

硬件短名 → ONIE 硬件名（`machine_common_h.conf` 原文，一行可含多个别名）：

| 硬件短名 | ONIE 硬件标识 | 主要市场型号 |
|---|---|---|
| `as4625` | `x86_64-accton_as4625-r0`、`_as4625_54t-r0`、`_as4625_54p-r0` | AS4625-54T / 54P |
| `n9550` | `x86_64-fs_n9550_64d-r0` | N9550-64D |
| `n8610` | `x86_64-fs_n8610_64db-r0` | N8610-64DB |
| `n8550` | `x86_64-fs_n8550_24cd8d-r0` | N8550-24CD8D |
| `n9600_64od` | `x86_64-fs_n9600_64od-r0` | N9600-64OD |
| `as7816_64x` | `x86_64-accton_as7816_64x-r0` | AS7816-64X |
| `z9264` | `x86_64-dellemc_z9264f_` | Z9264F-ON |
| `n8560_64c` | `x86_64-fs_n8560_64c-r0` | N8560-64C |
| `as9716_32d` | `x86_64-accton_as9716_32d-r0` | AS9716-32D |
| `as4630` | `x86_64-accton_as4630_54npem-r0`、`_54npe-r0`、`_54pe-r0`、`_54te-r0`、`x86_64-netweb_tyrone_g48c210r-r0` | AS4630-54NPE/NPEM/PE/TE |
| `n3200` | `x86_64-dellemc_n3224f_`、`_n3248pxe_`、`_n3248p_`、`_n3224t_`、`_n3248x_`、`_n3224px_`、`_n3208px_`、`_n3248te_`、`_n3224p_` | N32xx-ON 系列 |
| `as5835` | `x86_64-accton_as5835_54t-r0`、`_as5835_54x-r0`、`x86_64-dlink_dxs_f3610_54t-r0`、`_f3610_54s-r0` | AS5835-54T/54X、**DXS-F3610-54S/54T** |
| `s5200` | `x86_64-dellemc_s5248f_`、`_s5232f_`、`_s5200_`、`_s5212f_`、`_s5296f_`、`_s5224f_` | S52xx-ON 系列 |
| `as7726_32x` | `x86_64-accton_as7726_32x-r0`、`x86_64-fs-n8850_32c-r0` | AS7726-32X / N8550-32C |
| `as7326_56x` | `x86_64-accton_as7326_56x-r0`、`x86_64-netweb_tyrone_f48c810r-r0`、`x86_64-fs-n8850_48b8c-r0` | AS7326-56X / N8550-48B8C |
| `as9737_32db` | `x86_64-accton_as9737_32db-r0` | AS9737-32DB |
| `as9726_32db` | `x86_64-accton_as9726_32d-r0`、`x86_64-fs_n8520_32d-r0`、`x86_64-fs_s8520_32d-r0` | AS9726-32DB / N8520-32D / S8520-32D |
| `as9817_32o` | `x86_64-accton_as9817_32o-r0` | AS9817-32O |
| `as9817_64o` | `x86_64-accton_as9817_64o-r0` | AS9817-64O |
| `n5580` | `x86_64-fs_n5580_32cb-r0` | N5580-32CB |
| `n8510` | `x86_64-fs_n8510_24cd8d-r0`、`x86_64-fs_s8510_24cd-r0` | N8510-24CD8D |

**注意**：上表 21 个短名通过 `machine_common_h.conf` 直接声明；其余 55 项型号码来自
`get_allowed_models.sh` 的第二个来源——扫 `oem/*/etc/rc.sh` 的 `models=(...)` 数组和
`box_name`，所以像 `S6860-24CD8D`、`S5890-32C`、`T5570-48S6C`、`N5680-32D` 这些
**只在 OEM 脚本里出现，没有独立硬件短名**，但它们仍属 x86h 平台。
这些型号在 `pica/etc/x86/` 下也不一定有目录，属于"同一硬件换品牌名"的情况。

---

## 三、OEM 品牌名映射（`pica8/oem/fs/etc/rc.sh:61-107` 的 `case "$box_name"`）

`fs` 分发（Fiberstore/FS）在启动时把 ONIE 报的 AS 硬件名改写成自家型号。
**这张表不影响编译参数**，只影响设备上 `show version` 显示的型号。

| 硬件名（shell glob） | 改写后的 FS 型号 |
|---|---|
| `AS4625*54T*` | S5870-48T6S |
| `AS4625*54P*` | S5870-48T6S-U |
| `AS4630*54NPE*` | S5870-48MX6BC-U |
| `AS4630*54NPEM*` | S4320M-48MX6BC-U（**实际走不到，见下**） |
| `AS4630*54PE*` | S5870-48T6BC-U |
| `AS4630*54TE*` | S5870-48T6BC |
| `AS5812*54X*` | N5850-48S6Q |
| `AS5835*54T*` | N5850-48X6C |
| `AS5835*54X*` | N5850-48S6C |
| `AS7326*56X*` | N8550-48B8C |
| `AS7726*32X*` | N8550-32C |
| `AS7816*64X*` | N8550-64C |
| `AS9716*32D*` | N9550-32D |
| `LS*9855*24B8D*` | N8550-24CD8D |
| `S9825*64D*` | N9550-64D |

**已知缺陷**（推断，依据是 `case` 自上而下匹配）：`AS4630*54NPEM*` 分支排在
`AS4630*54NPE*` 之后，`54NPEM` 会先命中 `*54NPE*`，所以那条 S4320M-48MX6BC-U
永远不生效。但 `get_allowed_models.sh` 从 `models=(...)` 数组独立读到 S4320M，
所以它仍在白名单里。

---

## 四、非 x86 平台

| build.sh 参数 | 型号 | 来源 |
|---|---|---|
| `as4610` | AS4610-30P / 30T / 54P / 54T / 54T-B | `pica/etc/as4610/*` |
| `n3048` | N3024EP-ON、N3024ET-ON、N3048EP-ON、N3048ET-ON（IMAGE=N3000） | `pica/etc/n3000/*` |
| `s3270` | S3270-10TM / 10TM-P / 24TM / 24TM-P / 48TM | `pica/etc/s3270/*` |
| `s3410` | S3410-24TF-P / 24TS-P / 48TS-P，**以及 S3100-\*、S3910-\*、S3410L-\*、S3410C-\*** | `pica/etc/s3410/*`、`s3100/*`、`s3910/*` |
| `s5810` | S5810-28FS / 28TS / 48FS / 48TS / 48TS-P | `pica/etc/s5810/*` |
| `s5860` | S5860-20SQ / 24MG-U / 24XB-U / 24XMG / 48MG-U / 48XMG / 48XMG-U | `pica/etc/s5860/*` |
| `s5580-48s` | S5580-48S | `pica/etc/s5580/*` |
| `mips` | N5860-48SC（IMAGE=MIPS，含 n8560_64c_mips / n8560_48bc_mips / n5860_48sc_mips 三个 driver BOX） | `pica/etc/mips/*` |
| `armv` | qemu ARM 虚拟机 | — |
| `x86v` | KVM 虚拟机（IMAGE=x86v） | `pica/etc/x86` + `os-dev/x86v` |

`n1100`（N1124T-ON、N1148T-ON）和 `n3100`（N3132PX-ON）在 `pica/etc/` 和 `os-dev/`
下都有目录，但 **build.sh 的 case 里没有对应分支**，不是合法参数。

`N3132` 要特别小心，**当前 build.sh 没有可用的全量构建路径**：

- 传 `n3132`：撞 `build.sh:299` 的 `supported builds` 报错（case 无此分支）。
- 传 `n3048`（走 `n30*` 通配，IMAGE=N3000）：能编出来，但 `os-dev/Makefile:113` 的
  `ALLOWED_MODELS=$(shell sh get_allowed_models.sh ${PF_TYPE} ...)` 用的是 `n3048`，
  实跑得到 `N3024EP-ON,N3024ET-ON,N3048EP-ON,N3048ET-ON` —— **bin header 白名单里没有
  `N3132PX-ON`**（`sh get_allowed_models.sh n3132 os-dev` 才是 `N3132PX-ON`）。
  即「能编，但装到 N3132 上不在支持列表」。
- 唯一能让 PF_TYPE=n3132 的写法是非全量（≥2 个参数，如 `./build.sh --driver n3132`），
  因为 `build.sh:296-300` 的两条 `error` 都带 `[[ -n "${OPT_ALL-}" ]]` 前置条件，
  非 OPT_ALL 时未知平台**静默通过**。但此时 `KERNEL_TYPE` / `KERNEL_DEFCONFIG` /
  `CROSS_COMPILE` / `LINUX_BRANCH` 等变量全部未设置，**只能用来单编 driver，不能全量**。

结论：**N3132 当前只能单编 driver**（`./build.sh --driver n3132`），要出可安装的
N3132 全量 bin，得先让 `build.sh` 加上 n3132 的 case 分支 —— 这属于构建基础设施改动，
按仓库约定不属于业务修复范围。见 `troubleshooting.md` 末节。

---

## 五、容易搞错的三处

1. **S3100 / S3910 必须传 `s3410`。** `build.sh:298`：

   ```
   [[ -n "${OPT_ALL-}" ]] && [[ "$PLATFORM" == "s3910" || "$PLATFORM" == "s3100" ]] \
     && error "One image for all(s3910/s3410/s3100), please build s3410!\n"
   ```

   三个家族共用一份镜像，driver 阶段依次编 s3910 → s3100 → s3410（`build.sh:432-466`）。

2. **`n3132` 出现在报错文案里但不是合法参数。** `build.sh:299` 的 `supported builds`
   文案列了 `n3132`，但 `case` 里没有 `n3132)` 分支（2019-07-15 commit
   `302d6a9339c` "unite to one makefile for each arch" 删掉了它，改成 driver 循环里
   用 `BOX` 变量）。传 `n3132` 会掉进 `*)` 又被同一条文案拒绝。改用 `n3048`
   能编，但白名单不含 `N3132PX-ON`（详见第四节末）。

3. **`N8560-32C` 不在任何白名单里。** `pica/etc/x86/n8560/N8560-32C` 目录存在，
   `os-dev/n8560` 也有 GRUB 和 driver/Makefile，但 `machine_common_h.conf` 只声明了
   `n8560_64c`（N8560-64C），`machine_common.conf` 里完全没有 n8560。所以
   `N8560-32C` 既不在 x86 的 20 项也不在 x86h 的 77 项 `SUPPORTED_MODELS` 里。
   编译该型号只能编 `x86`（driver 循环会带上 os-dev/n8560），但 bin header 不会
   声明支持它 —— **属既有缺口，不是本 skill 的错误**。

4. **S3410L-\* / S3410C-\* 是「改名后的市场名」，不是仓库里的目录名。**
   它们没有 `pica/etc/<平台>/<型号>` 目录，也不出现在任何 `SUPPORTED_MODELS` 里，
   但确实是 s3410 平台的机型 —— 靠运行时把底层 product_name 改写出来：

   | 市场名 | 底层硬件 product_name | 依据 |
   |---|---|---|
   | S3410L-48TF | `S3910-48TF-V2` | `os-dev/rootfs-bb/etc/init.d/S05nos_init:53-54` |
   | S3410L-24TF-P | `S3410-24TF-P-V2` | `S05nos_init:56-57` |
   | S3410L-24TF | `S3910-24TF` | `S05nos_init:59-60` |
   | S3410C-16TMS-P | `S3100-16TMS-P` | `S05nos_init:41-42` |
   | S3410C-16TF-P | `S3100-16TF-P` | `S05nos_init:44-45` |
   | S3410C-16TF | `S3100-16TF` | `S05nos_init:47-48` |
   | S3410C-8TMS-P | `S3100-8TMS-P` | `S05nos_init:50-51` |

   链路的每一环（都已核对）：

   - `S05nos_init:31-70` 的 `rename_box_name()`：`box_name=\`cat "/sys/class/swmon/
     hwinfo/product_name"\`` 后按 case 改写，只影响 `HARDWARE_MODEL`（`do_hardware_model()`
     写 `/etc/picos/branding`，`S05nos_init:4-29`），**不改变驱动白名单**。
   - `S3910-48TF-V2` 能被 s3910 驱动认出，是因为 `os-dev/s3910/driver/cpld.c:36`
     `#define SYS_PRODUCT_NAME_LEN 10`，而 `cpld.c:156` 用
     `strncmp(buffer, S3910_48TF_STR, SYS_PRODUCT_NAME_LEN)` —— 只比前 10 个字符，
     `"S3910-48TF"` 正好 10 字符，所以 `-V2` 后缀被忽略。
   - `os-dev/s3910/driver/ctrl-dev.c:104-106` 再把 `ctrl->product_id` 里的
     `"S3910-48TF-V2"` 覆盖成 `"S3910-48TF"`。
   - `pica/webserver/backend/model_map.txt:11` `S3410L-48TF	<tab> S3910-48TF`、
     `:3` `S3410L-24TF-P → S3410-24TF-P`、`:4` `S3410L-24TF → S3910-24TF`、
     `:5-8` `S3410C-* → S3100-*`；`pica/webserver/backend/config.json:9-19`
     把这一族都登记为型号等级 `3`。这两份文件只被 Web 后端读
     （`pica/webserver/backend/app.py:31`、`cli_pool.py:8` 读
     `/pica/srv/www/htdocs/backend/config.json`），**不参与编译**。

   **编译结论**：`./run.sh s3410`（`^s3..0` → `picos-buildroot-arm:v0`）+
   `./build.sh s3410`。不要传 `./run.sh S3410L-48TF` —— 大写开头的完整型号名
   不匹配 `^s3..0`（小写 s 开头才行），会掉到默认的 `picos-build:debian-bookworm` 镜像，
   那个镜像里没有 buildroot 的 arm 交叉工具链。
   注意 `s3410` 一份镜像同时覆盖 S3410 / S3100 / S3910 三族（`build.sh:446-452`
   依次编 `s3910 s3100 s3410` 三个 driver BOX），S3410L-48TF 的硬件属性实际来自
   s3910 那套 driver 与 `rootfs-debian/etc/rc_hw.sh`。
