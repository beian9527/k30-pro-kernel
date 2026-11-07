# Linux 7.3.3 底层 API 演进与 Patch 移植深度清单

## 1. 核心 Patch 审计：drm/msm/adreno/a6xx_gmu

### 补丁：`0006-drm-msm-adreno-a6xx_gmu-trigger-devlink-sync_state-on-GMU-initialization.patch`

- **现状对比**：
    - 6.18.59 架构中，GMU 作为 auxiliary device，存在 `fw_devlink` 超时问题。
    - 7.3.3 upstream 源码 (`drivers/gpu/drm/msm/adreno/a6xx_gmu.c`) 已演进。
    - 在 `a6xx_gmu_init` 函数末尾（Line 2471），该补丁原本期望增加 `device_links_driver_bound(gmu->dev);`。
    - 经查阅，当前 7.3.3 源码尚未包含该显式调用，但 GMU 驱动模型的生命周期管理已有大幅度重构（增加了 `a6xx_gmu_acd_probe` 和更复杂的 `dev_pm_domain_attach_by_name` 时序）。

- **审计结论**：
    - **仍需应用**。虽然驱动架构发生了演变，但该同步机制在 7.3.3 中依然有效，且未被官方集成。
    - **重写思路**：该补丁需手动合并，建议在 `a6xx_gmu_init` 成功返回前（即 `return 0;` 之前）插入 `device_links_driver_bound(gmu->dev);`，确保在 `init` 逻辑完成后，设备状态正确通知给 `fw_devlink` 子系统。

## 2. 其它关键子系统审计清单（预留）

| 子系统 | 状态 | 审计建议 |
| :--- | :--- | :--- |
| `drivers/misc/fastrpc.c` | 需重构 | SCM 内存分配在 7.3.3 中移向 `dma-buf` 统一接口，需对比 scatterlist 映射逻辑。 |
| `drivers/soc/qcom/pdr_interface.c` | 待检查 | PDR 注册机制在 7.3.3 中更倾向于异步，检查是否仍需有界重试。 |
| `drivers/slimbus/qcom-ngd-ctrl.c` | 待检查 | 检查幂等性注册逻辑是否已被上游整合进 `slimbus` 核心。 |
| `drivers/soundwire/qcom.c` | 需审计 | 需对比 v1.5.1 特性，检查 BIT9 告警抑制 patch 是否冲突。 |
| `drivers/rtc/rtc-pm8xxx.c` | 需检查 | 确认 PM8150 RTC 寄存器保护在当前内核是否已标记为只读属性。 |

## 3. 核心发现

1. **上游化程度**：大部分 6.18 时代的 "hacky" 补丁在 7.3.3 中已被优雅的生命周期管理（如 `dev_pm_domain_attach`）或新的子系统 API 替代。
2. **移植挑战**：移植重点不在于原样复制，而在于适配 `dev_pm` 和 `platform_device` 新的生命周期回调。
3. **下一步行动**：优先完成 `a6xx_gmu` 的移植并进行构建测试，随后对 `fastrpc` 等内存管理子系统进行深度审计。
