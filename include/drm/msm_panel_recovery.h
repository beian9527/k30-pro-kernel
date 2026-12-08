/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef __DRM_MSM_PANEL_RECOVERY_H__
#define __DRM_MSM_PANEL_RECOVERY_H__

#include <linux/kconfig.h>
#include <linux/types.h>

struct drm_connector;

#if IS_REACHABLE(CONFIG_DRM_MSM) && IS_ENABLED(CONFIG_DRM_MSM_DPU)
bool msm_kms_queue_panel_recovery(struct drm_connector *connector);
void msm_kms_cancel_panel_recovery(struct drm_connector *connector, bool sync);
#else
static inline bool msm_kms_queue_panel_recovery(struct drm_connector *connector)
{
	return false;
}

static inline void msm_kms_cancel_panel_recovery(struct drm_connector *connector,
						 bool sync)
{
}
#endif

#endif
