# 7.3.3 Kconfig 碎片与配置审计报告

## 1. 核心发现

在基于 Linux 7.3.3 内核构建 k30-pro-kernel (mainline-7.3) 时，通过对比 `sm8250-server.config` 和 `sm8250-xiaomi-lmi.config`，发现以下 Kconfig 符号失效或变动：

### 已废弃/移除的符号 (在 7.3.3 中已被删除)
- `CONFIG_OPENVSWITCH_GRE`
- `CONFIG_OPENVSWITCH_VXLAN`
- `CONFIG_OPENVSWITCH_GENEVE`
  - **原因**：Linux 7.3+ (确切为内核提交 `d26dcf73a8f1`) 移除了 Open vSwitch 对这些遗留隧道类型的支持，转向现代 `COLLECT_METADATA` 隧道实现。

### 已重构/逻辑变动的符号
- `CONFIG_NFS_V4_1`: 已被合并。
  - **建议**：在 fragment 中将 `CONFIG_NFS_V4_1=y` 替换为 `CONFIG_NFS_V4=y`。
- `CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC` 和 `CONFIG_BOOTPARAM_HUNG_TASK_PANIC`: 变更为 `int` 类型。
  - **建议**：这些符号现在期望具体的数值（阈值）而非 bool 值。在 fragment 中使用 `CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=1` 或更高数值以开启 panic 行为。
- `CONFIG_RANDOM_KMALLOC_CACHES`: 已迁移至 `CONFIG_KMALLOC_PARTITION_CACHES`。
  - **建议**：移除旧符号，改用新的分区 slab 配置。

### 驱动层面的符号缺失
- `CONFIG_DRM_PANEL_SAMSUNG_AMS667UU01`: 找不到该符号。
  - **审计**：该驱动为自定义实现（提交 `1d175556811d`），推测 Kconfig 未正确加入构建树或依赖项失效。
- `CONFIG_BATTERY_QCOM_FG`: 找不到该符号。
  - **审计**：`qcom_fg` 驱动（提交 `b5802c775c70`）在 `drivers/power/supply/Kconfig` 中定义，需检查是否因为 `ARCH_QCOM` 或 `POWER_SUPPLY` 依赖未满足导致未显示。
- `CONFIG_SND_SOC_TFA9874`: 找不到该符号。
  - **审计**：该驱动（提交 `2737bec7f838`）在 `sound/soc/codecs/Kconfig` 中定义，请核实 `sound/soc/codecs/Makefile` 是否正确包含了该驱动。

### 强制断言失效（=y 降级为 =m）
- `CONFIG_SND_SOC_QCOM_COMMON`, `CONFIG_SND_SOC_QCOM_SDW`, `CONFIG_SND_SOC_SM8250`：被强制断言为 `=m`。
  - **分析**：这些符号依赖于其他 modular 组件（如 `SND_SOC_USB` 为模块），导致无法强制编译为内置 (`=y`)。

---

## 2. 修正方案草案

请将 `arch/arm64/configs/sm8250-server.config` 和 `sm8250-xiaomi-lmi.config` 更新如下：

1. **移除/替换失效符号**：
   - 移除 `CONFIG_OPENVSWITCH_GRE/VXLAN/GENEVE`。
   - 替换 `CONFIG_NFS_V4_1=y` → `CONFIG_NFS_V4=y`。
   - 替换 `CONFIG_RANDOM_KMALLOC_CACHES=y` → `CONFIG_KMALLOC_PARTITION_CACHES=y`。

2. **修正 Panic 阈值**：
   - 替换 `CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=y` → `CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=1`。
   - 替换 `CONFIG_BOOTPARAM_HUNG_TASK_PANIC=y` → `CONFIG_BOOTPARAM_HUNG_TASK_PANIC=1`。

3. **修复驱动构建**：
   - 检查 `drivers/gpu/drm/panel/Kconfig` 是否包含了 `panel-samsung-ams667uu01.c` 的声明。
   - 检查 `sound/soc/codecs/Makefile` 是否有 `obj-$(CONFIG_SND_SOC_TFA9874) += snd-soc-tfa9874.o`。

---

## 3. 对门禁校验逻辑建议
`lmi/scripts/assert-fragments.py` 当前处理 `int` 类型的硬转换不够灵活。建议修改断言逻辑，如果是 `int` 类型，则检查其是否满足“非零即为开启”的逻辑，而不是强制匹配 `=y`。
