// SPDX-License-Identifier: GPL-2.0-only
/*
 * Samsung AMS667UU01 1080x2400 command-mode DSI panel, as found in the
 * Xiaomi Redmi K30 Pro / POCO F2 Pro (lmi).
 *
 * The vendor command sequence, mode timings and ESD fault-line polarity
 * are carried over from the downstream panel command tables.
 */

#include <linux/backlight.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/interrupt.h>
#include <linux/jiffies.h>
#include <linux/module.h>
#include <linux/mod_devicetable.h>
#include <linux/mutex.h>
#include <linux/property.h>
#include <linux/regulator/consumer.h>
#include <linux/workqueue.h>

#include <video/mipi_display.h>

#include <drm/drm_atomic.h>
#include <drm/drm_atomic_helper.h>
#include <drm/drm_atomic_uapi.h>
#include <drm/drm_bridge.h>
#include <drm/drm_connector.h>
#include <drm/drm_mipi_dsi.h>
#include <drm/drm_modes.h>
#include <drm/drm_modeset_lock.h>
#include <drm/drm_of.h>
#include <drm/drm_panel.h>
#include <drm/drm_probe_helper.h>

#define AMS667UU01_MAX_BRIGHTNESS	2047

/* Vendor register pages */
#define AMS667UU01_PAGE_UNLOCK			0xf0
#define AMS667UU01_KEY_UNLOCK			0x5a
#define AMS667UU01_KEY_LOCK			0xa5
#define AMS667UU01_PAGE_MISC			0xfc

/* Maximum recovery attempts for a single ESD fault. */
#define AMS667UU01_ESD_MAX_RECOVERIES		3
#define AMS667UU01_ESD_FENCE_TIMEOUT		msecs_to_jiffies(1000)
/* Panel settle time before trusting the ESD line after display-on */
#define AMS667UU01_ESD_ARM_DELAY		msecs_to_jiffies(1000)
/*
 * A line that is still unhealthy one second after display-on may simply be
 * settling; retry with an increasing delay instead of giving the protection
 * up for the rest of the session.
 */
#define AMS667UU01_ESD_ARM_RETRIES		3
#define AMS667UU01_ESD_ARM_RETRY_DELAY		msecs_to_jiffies(1000)
/* Slow poll once the fast retries are spent: never lose ESD protection. */
#define AMS667UU01_ESD_ARM_POLL_DELAY		msecs_to_jiffies(8000)

struct ams667uu01 {
	struct drm_panel panel;
	struct mipi_dsi_device *dsi;

	struct regulator_bulk_data *supplies;
	struct gpio_desc *reset_gpio;

	enum drm_panel_orientation orientation;
	/* Effective backlight level, including blanking, for ESD recovery. */
	u16 brightness;

	/* Serializes DSI I/O, power and ESD lifecycle state. */
	struct mutex lock;
	bool powered;
	bool enabled;
	bool stopping;
	/* References known to be owned, and releases with unknown results. */
	unsigned long supplies_enabled;
	unsigned long supplies_unknown;
	int supplies_error;
	int last_error;
	/* KMS locks precede ctx->lock; lifecycle callbacks never wait on work. */
	bool recovering;
	bool recovery_requested;
	bool display_requested;
	bool monitoring;
	struct drm_bridge *bridge;
	/* Borrowed while attached; HPD disable drains users before KMS teardown. */
	struct drm_connector *connector;

	/*
	 * ESD fault monitoring on the panel's fault line (TLMM GPIO51 on
	 * lmi, active-low: healthy panel drives it high, a fault latches
	 * it low until power is cycled).
	 */
	struct gpio_desc *esd_gpio;
	int esd_irq;
	bool esd_armed;
	unsigned int esd_recoveries;
	unsigned int esd_arm_retries;
	struct delayed_work esd_recover_work;
	struct delayed_work esd_arm_work;

};

static const struct regulator_bulk_data ams667uu01_supply_table[] = {
	{ .supply = "vddio" },
	{ .supply = "vci" },
};

#define AMS667UU01_NUM_SUPPLIES		ARRAY_SIZE(ams667uu01_supply_table)

static inline struct ams667uu01 *to_ams667uu01(struct drm_panel *panel)
{
	return container_of(panel, struct ams667uu01, panel);
}

static void ams667uu01_assert_reset(struct ams667uu01 *ctx)
{
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
}

static void ams667uu01_hw_reset(struct ams667uu01 *ctx)
{
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	usleep_range(10000, 11000);
}

static int ams667uu01_send_init_seq(struct ams667uu01 *ctx)
{
	struct mipi_dsi_multi_context dsi = { .dsi = ctx->dsi };

	mipi_dsi_dcs_exit_sleep_mode_multi(&dsi);
	mipi_dsi_usleep_range(&dsi, 10000, 11000);

	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_UNLOCK,
				     AMS667UU01_KEY_UNLOCK);
	mipi_dsi_dcs_set_tear_on_multi(&dsi, MIPI_DSI_DCS_TEAR_MODE_VBLANK);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xb7, 0x01, 0x4b);
	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_LOCK,
				     AMS667UU01_KEY_LOCK);
	mipi_dsi_dcs_set_page_address_multi(&dsi, 0x0000, 0x095f);

	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_UNLOCK,
				     AMS667UU01_KEY_UNLOCK);
	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_MISC,
				     AMS667UU01_KEY_UNLOCK,
				     AMS667UU01_KEY_UNLOCK);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xe9,
				     0x11, 0x75, 0xa5, 0x8e, 0x76, 0xa6, 0x37,
				     0xbe, 0x00, 0x32, 0x32);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xe1,
				     0x00, 0x00, 0x02, 0x02, 0x42, 0x02);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xe2,
				     0x00, 0x00, 0x00, 0x00, 0x00, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xb0, 0x0c);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xe1, 0x19);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xb0, 0x09);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xee, 0x07);
	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_LOCK,
				     AMS667UU01_KEY_LOCK);
	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_MISC,
				     AMS667UU01_KEY_LOCK,
				     AMS667UU01_KEY_LOCK);
	mipi_dsi_dcs_write_seq_multi(&dsi, MIPI_DCS_WRITE_CONTROL_DISPLAY,
				     0x20);
	mipi_dsi_dcs_write_seq_multi(&dsi, MIPI_DCS_WRITE_POWER_SAVE, 0x00);
	mipi_dsi_msleep(&dsi, 67);
	mipi_dsi_dcs_set_display_on_multi(&dsi);
	mipi_dsi_msleep(&dsi, 20);

	return dsi.accum_err;
}

/*
 * Brightness writes must go out in high-speed mode.  The DSI device keeps
 * MIPI_DSI_MODE_LPM set for the panel's normal command traffic and this
 * controller silently drops 0x51 writes issued in low-power mode, which
 * leaves the panel stuck at its previous level after ESD recovery.
 */
static int ams667uu01_write_brightness(struct ams667uu01 *ctx, u16 brightness)
{
	unsigned long mode_flags = ctx->dsi->mode_flags;
	int ret;

	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	ret = mipi_dsi_dcs_set_display_brightness_large(ctx->dsi, brightness);
	ctx->dsi->mode_flags = mode_flags;

	return ret;
}

static int ams667uu01_on(struct ams667uu01 *ctx, u16 brightness)
{
	int ret;

	ret = ams667uu01_send_init_seq(ctx);
	if (ret)
		return ret;

	/*
	 * Restore the cached brightness: the freshly initialised panel
	 * always comes up at its (very bright) power-on default.  The caller
	 * snapshots the level under ctx->lock before starting a power cycle.
	 */
	return ams667uu01_write_brightness(ctx, brightness);
}

static int ams667uu01_off(struct ams667uu01 *ctx)
{
	struct mipi_dsi_multi_context dsi = { .dsi = ctx->dsi };

	/* Select the standard command page before sending DCS commands. */
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x00);
	mipi_dsi_dcs_set_display_off_multi(&dsi);
	mipi_dsi_msleep(&dsi, 32);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi);
	mipi_dsi_msleep(&dsi, 120);

	return dsi.accum_err;
}

/* Called with ctx->lock held, including from KMS lifecycle callbacks. */
static int ams667uu01_disable_supplies(struct ams667uu01 *ctx)
{
	int i, ret;

	/* A failed disable may already have consumed the consumer reference. */
	if (ctx->supplies_error)
		return ctx->supplies_error;

	for (i = AMS667UU01_NUM_SUPPLIES - 1; i >= 0; i--) {
		if (!(ctx->supplies_enabled & BIT(i)))
			continue;

		ret = regulator_disable(ctx->supplies[i].consumer);
		ctx->supplies_enabled &= ~BIT(i);
		if (ret) {
			ctx->supplies_unknown |= BIT(i);
			ctx->supplies_error = ret;
			ams667uu01_assert_reset(ctx);
			ctx->powered = false;
			dev_err(&ctx->dsi->dev,
				"failed to disable %s: %d; reference state unknown, power transitions stopped\n",
				ctx->supplies[i].supply, ret);
			/* Do not retry an unknown release or reorder the rails. */
			return ret;
		}
	}

	return 0;
}

static int ams667uu01_power_on(struct ams667uu01 *ctx, u16 brightness)
{
	int i, ret;

	/* Never acquire new references after an uncertain release. */
	ret = ams667uu01_disable_supplies(ctx);
	if (ret)
		return ret;

	for (i = 0; i < AMS667UU01_NUM_SUPPLIES; i++) {
		ret = regulator_enable(ctx->supplies[i].consumer);
		if (ret)
			goto power_off;
		ctx->supplies_enabled |= BIT(i);
	}

	usleep_range(16000, 17000);
	ams667uu01_hw_reset(ctx);

	ret = ams667uu01_on(ctx, brightness);
	if (ret) {
		dev_err(&ctx->dsi->dev, "failed to initialise panel: %d\n", ret);
		goto power_off;
	}

	return 0;

power_off:
	ams667uu01_assert_reset(ctx);
	/* A failed release latches an error and cannot be retried safely. */
	ams667uu01_disable_supplies(ctx);
	return ret;
}

static int ams667uu01_power_off(struct ams667uu01 *ctx)
{
	int ret;

	if (ctx->powered) {
		ret = ams667uu01_off(ctx);
		if (ret)
			dev_err(&ctx->dsi->dev, "failed to power down panel: %d\n", ret);
	}

	ams667uu01_assert_reset(ctx);
	ctx->powered = false;
	return ams667uu01_disable_supplies(ctx);
}

/* ---- ESD protection ------------------------------------------------- */

/* All ESD state and queueing decisions are protected by ctx->lock. */
static void ams667uu01_esd_disarm(struct ams667uu01 *ctx)
{
	if (!ctx->esd_gpio || !ctx->esd_armed)
		return;

	ctx->esd_armed = false;
	/* The IRQ thread takes ctx->lock, so it must not be waited for here. */
	disable_irq_nosync(ctx->esd_irq);
}

static bool ams667uu01_esd_active(struct ams667uu01 *ctx)
{
	return ctx->esd_gpio && ctx->monitoring && !ctx->stopping && !ctx->recovering &&
		!ctx->recovery_requested && !ctx->last_error &&
		ctx->powered && ctx->enabled;
}

static void ams667uu01_esd_arm_work(struct work_struct *work)
{
	struct ams667uu01 *ctx =
		container_of(to_delayed_work(work), struct ams667uu01,
			     esd_arm_work);
	unsigned long delay;
	int fault;

	mutex_lock(&ctx->lock);
	if (!ams667uu01_esd_active(ctx) || ctx->esd_armed)
		goto out;

	/* A healthy active-low line reads logical zero. Never arm a storm. */
	fault = gpiod_get_value_cansleep(ctx->esd_gpio);
	if (fault) {
		/* Read errors are uncertainty, not evidence for a power cycle. */
		if (fault < 0) {
			ctx->esd_arm_retries = 0;
			delay = AMS667UU01_ESD_ARM_POLL_DELAY;
		} else if (ctx->esd_arm_retries < AMS667UU01_ESD_ARM_RETRIES) {
			ctx->esd_arm_retries++;
			delay = AMS667UU01_ESD_ARM_RETRY_DELAY <<
				(ctx->esd_arm_retries - 1);
			dev_warn(&ctx->dsi->dev,
				 "ESD line not healthy (%d), retry %u/%u in %u ms\n",
				 fault, ctx->esd_arm_retries,
				 AMS667UU01_ESD_ARM_RETRIES,
				 jiffies_to_msecs(delay));
		} else {
			/*
			 * A repeatedly asserted line may be latched until reset.
			 * Let recovery recheck it, with a bounded attempt budget.
			 * Do not force recovery: a later healthy/error sample wins.
			 */
			mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work, 0);
			goto out;
		}
		mod_delayed_work(system_dfl_wq, &ctx->esd_arm_work, delay);
		goto out;
	}

	ctx->esd_arm_retries = 0;
	ctx->esd_recoveries = 0;
	ctx->esd_armed = true;
	enable_irq(ctx->esd_irq);
	dev_dbg(&ctx->dsi->dev, "ESD monitor armed\n");
out:
	mutex_unlock(&ctx->lock);
}

static void ams667uu01_esd_schedule_arm(struct ams667uu01 *ctx)
{
	if (!ctx->esd_gpio || !ams667uu01_esd_active(ctx) || ctx->esd_armed)
		return;

	mod_delayed_work(system_dfl_wq, &ctx->esd_arm_work, AMS667UU01_ESD_ARM_DELAY);
}

static bool ams667uu01_recovery_cancelled(void *data)
{
	struct ams667uu01 *ctx = data;

	return READ_ONCE(ctx->stopping) || !READ_ONCE(ctx->monitoring) ||
		!READ_ONCE(ctx->display_requested);
}

/* Force a complete modeset and resend every plane on the affected CRTC. */
static int ams667uu01_esd_commit(struct ams667uu01 *ctx,
				 struct drm_connector *connector,
				 struct drm_modeset_acquire_ctx *acquire_ctx)
{
	struct drm_atomic_commit *state;
	struct drm_crtc *crtc = connector->state->crtc;
	struct drm_crtc_state *crtc_state;
	struct drm_connector *conn;
	struct drm_connector_state *conn_state;
	int i, ret;

	state = drm_atomic_commit_alloc(connector->dev);
	if (!state)
		return -ENOMEM;

	state->acquire_ctx = acquire_ctx;
	crtc_state = drm_atomic_get_crtc_state(state, crtc);
	if (IS_ERR(crtc_state)) {
		ret = PTR_ERR(crtc_state);
		goto out;
	}

	crtc_state->mode_changed = true;
	ret = drm_atomic_add_affected_connectors(state, crtc);
	if (ret)
		goto out;
	ret = drm_atomic_add_affected_planes(state, crtc);
	if (ret)
		goto out;

	for_each_new_connector_in_state(state, conn, conn_state, i)
		conn_state->link_status = DRM_MODE_LINK_STATUS_GOOD;

	/* The blocking commit drains pending updates before disabling hardware. */
	ret = drm_atomic_helper_commit_with_fence_timeout(state,
			AMS667UU01_ESD_FENCE_TIMEOUT, ams667uu01_recovery_cancelled, ctx);
out:
	drm_atomic_commit_put(state);
	return ret;
}

static void ams667uu01_esd_recover(struct work_struct *work)
{
	struct ams667uu01 *ctx =
		container_of(to_delayed_work(work), struct ams667uu01,
			     esd_recover_work);
	struct drm_modeset_acquire_ctx acquire_ctx;
	struct drm_connector *connector;
	struct drm_device *drm;
	bool notify = false;
	int fault, ret;

	mutex_lock(&ctx->lock);
	connector = ctx->connector;
	if (ctx->stopping || !ctx->monitoring || !connector) {
		mutex_unlock(&ctx->lock);
		return;
	}
	drm = connector->dev;
	mutex_unlock(&ctx->lock);

	drm_modeset_acquire_init(&acquire_ctx, 0);
retry:
	ret = drm_modeset_lock_all_ctx(drm, &acquire_ctx);
	if (ret)
		goto unlock;

	/* Never publish recovery ownership before taking the KMS locks. */
	mutex_lock(&ctx->lock);
	if (ctx->stopping || !ctx->monitoring || !ctx->display_requested ||
	    connector != ctx->connector || !connector->state ||
	    !connector->state->crtc ||
	    !connector->state->crtc->state->active ||
	    (!ctx->recovery_requested && !ams667uu01_esd_active(ctx))) {
		mutex_unlock(&ctx->lock);
		goto unlock;
	}

	ams667uu01_esd_disarm(ctx);
	if (!ctx->recovery_requested) {
		fault = gpiod_get_value_cansleep(ctx->esd_gpio);
		if (fault <= 0) {
			ctx->esd_arm_retries = 0;
			ams667uu01_esd_schedule_arm(ctx);
			mutex_unlock(&ctx->lock);
			goto unlock;
		}
	}

	if (ctx->esd_recoveries >= AMS667UU01_ESD_MAX_RECOVERIES) {
		ctx->last_error = -EIO;
		ctx->recovery_requested = false;
		connector->state->link_status = DRM_MODE_LINK_STATUS_BAD;
		dev_err(&ctx->dsi->dev, "ESD recovery stopped: attempt budget exhausted\n");
		notify = true;
		mutex_unlock(&ctx->lock);
		goto unlock;
	}

	ctx->recovery_requested = true;
	ctx->recovering = true;
	ctx->last_error = -EIO;
	ctx->esd_recoveries++;
	dev_warn(&ctx->dsi->dev, "ESD recovery modeset, attempt %u/%u\n",
		 ctx->esd_recoveries, AMS667UU01_ESD_MAX_RECOVERIES);
	mutex_unlock(&ctx->lock);

	ret = ams667uu01_esd_commit(ctx, connector, &acquire_ctx);

	mutex_lock(&ctx->lock);
	ctx->recovering = false;
	if (ret == -EDEADLK) {
		ctx->esd_recoveries--;
		mutex_unlock(&ctx->lock);
		goto unlock;
	}
	if (!ret)
		ret = ctx->last_error;
	if (!ret && (!ctx->powered || !ctx->enabled))
		ret = -EIO;
	ctx->last_error = ret;
	if (ret && !ctx->stopping && ctx->monitoring && ctx->display_requested &&
	    ctx->esd_recoveries < AMS667UU01_ESD_MAX_RECOVERIES) {
		mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work,
				 AMS667UU01_ESD_ARM_RETRY_DELAY <<
				 (ctx->esd_recoveries - 1));
	} else {
		ctx->recovery_requested = false;
		if (ret && ret != -ECANCELED) {
			dev_err(&ctx->dsi->dev,
				"ESD recovery stopped after %u attempts: %d%s\n",
				ctx->esd_recoveries, ret,
				ctx->stopping || !ctx->monitoring || !ctx->display_requested ?
				" (cancelled)" : " (budget exhausted)");
		} else if (!ret) {
			ctx->esd_arm_retries = 0;
			ams667uu01_esd_schedule_arm(ctx);
		}
	}
	/* Panel callbacks cannot propagate errors through an atomic commit. */
	if (ret && !ctx->stopping && ctx->monitoring && ctx->display_requested) {
		/* The connection mutex is already held by acquire_ctx. */
		connector->state->link_status = DRM_MODE_LINK_STATUS_BAD;
		notify = true;
	}
	mutex_unlock(&ctx->lock);
unlock:
	if (ret == -EDEADLK) {
		ret = drm_modeset_backoff(&acquire_ctx);
		if (!ret)
			goto retry;
	}
	drm_modeset_drop_locks(&acquire_ctx);
	drm_modeset_acquire_fini(&acquire_ctx);
	if (notify)
		drm_kms_helper_connector_hotplug_event(connector);
}

static irqreturn_t ams667uu01_esd_irq(int irq, void *data)
{
	struct ams667uu01 *ctx = data;
	irqreturn_t ret = IRQ_NONE;

	mutex_lock(&ctx->lock);
	if (ams667uu01_esd_active(ctx) && ctx->esd_armed) {
		ams667uu01_esd_disarm(ctx);
		mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work, 0);
		ret = IRQ_HANDLED;
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

/* Called without modeset locks, before KMS destroys its private objects. */
static void ams667uu01_monitor_stop(struct ams667uu01 *ctx)
{
	mutex_lock(&ctx->lock);
	ctx->monitoring = false;
	ctx->recovery_requested = false;
	ams667uu01_esd_disarm(ctx);
	mutex_unlock(&ctx->lock);

	if (ctx->esd_gpio)
		synchronize_irq(ctx->esd_irq);
	cancel_delayed_work_sync(&ctx->esd_recover_work);
	cancel_delayed_work_sync(&ctx->esd_arm_work);
}

/* Stop every queueing source before releasing panel resources. */
static void ams667uu01_stop(void *data)
{
	struct ams667uu01 *ctx = data;

	mutex_lock(&ctx->lock);
	ctx->stopping = true;
	ctx->enabled = false;
	ctx->display_requested = false;
	mutex_unlock(&ctx->lock);
	ams667uu01_monitor_stop(ctx);

	/* Teardown need not send commands to a host that may already be off. */
	mutex_lock(&ctx->lock);
	ams667uu01_assert_reset(ctx);
	ctx->powered = false;
	ctx->last_error = ams667uu01_disable_supplies(ctx);
	ctx->connector = NULL;
	mutex_unlock(&ctx->lock);
}

/* ---- DRM panel ------------------------------------------------------ */

static int ams667uu01_prepare(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	int ret = 0;

	mutex_lock(&ctx->lock);
	if (ctx->stopping) {
		ret = -ENODEV;
	} else if (!ctx->powered) {
		ctx->display_requested = true;
		if (!ctx->recovering)
			ctx->esd_recoveries = 0;
		/*
		 * ams667uu01_on() restores the cached level, so keep whatever
		 * the backlight core last asked for instead of forcing a level
		 * here: the DT has no default-brightness-level, and the
		 * registered backlight default is the only initial value.
		 */
		ctx->esd_arm_retries = 0;
		ret = ams667uu01_power_on(ctx, ctx->brightness);
		ctx->last_error = ret;
		if (!ret) {
			ctx->powered = true;
			if (!ctx->recovering) {
				ctx->esd_recoveries = 0;
				ctx->recovery_requested = false;
			}
		} else if (!ctx->recovering) {
			ctx->recovery_requested = true;
			dev_err(&ctx->dsi->dev, "prepare failed, requesting recovery: %d\n", ret);
			if (ctx->monitoring)
				mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work,
						 AMS667UU01_ESD_ARM_RETRY_DELAY);
		}
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

static int ams667uu01_enable(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	int ret = 0;

	mutex_lock(&ctx->lock);
	if (ctx->stopping || !ctx->powered) {
		ret = -ENODEV;
	} else {
		ctx->enabled = true;
		ams667uu01_esd_schedule_arm(ctx);
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

static int ams667uu01_disable(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);

	mutex_lock(&ctx->lock);
	ctx->enabled = false;
	if (!ctx->recovering) {
		ctx->recovery_requested = false;
		ctx->display_requested = false;
	}
	ctx->esd_arm_retries = 0;
	ams667uu01_esd_disarm(ctx);
	mutex_unlock(&ctx->lock);

	return 0;
}

static int ams667uu01_unprepare(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	int ret;

	mutex_lock(&ctx->lock);
	ctx->enabled = false;
	ctx->recovery_requested = false;
	ctx->display_requested = false;
	ctx->esd_arm_retries = 0;
	ams667uu01_esd_disarm(ctx);
	ret = ams667uu01_power_off(ctx);
	if (ret)
		ctx->last_error = ret;
	mutex_unlock(&ctx->lock);

	/* Keep the failed transition visible to the panel core. */
	return ret;
}

static const struct drm_display_mode ams667uu01_modes[] = {
	{
		.clock = 183315,
		.hdisplay = 1080,
		.hsync_start = 1080 + 64,
		.hsync_end = 1080 + 64 + 20,
		.htotal = 1080 + 64 + 20 + 64,
		.vdisplay = 2400,
		.vsync_start = 2400 + 34,
		.vsync_end = 2400 + 34 + 20,
		.vtotal = 2400 + 34 + 20 + 34,
		.width_mm = 70,
		.height_mm = 155,
		.type = DRM_MODE_TYPE_DRIVER | DRM_MODE_TYPE_PREFERRED,
	},
};

static int ams667uu01_get_modes(struct drm_panel *panel,
				struct drm_connector *connector)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	unsigned int i;

	mutex_lock(&ctx->lock);
	if (ctx->stopping) {
		mutex_unlock(&ctx->lock);
		return -ENODEV;
	}
	ctx->connector = connector;
	mutex_unlock(&ctx->lock);

	for (i = 0; i < ARRAY_SIZE(ams667uu01_modes); i++) {
		struct drm_display_mode *mode;

		mode = drm_mode_duplicate(connector->dev,
					  &ams667uu01_modes[i]);
		if (!mode)
			return -ENOMEM;

		drm_mode_set_name(mode);
		drm_mode_probed_add(connector, mode);
	}

	connector->display_info.width_mm = ams667uu01_modes[0].width_mm;
	connector->display_info.height_mm = ams667uu01_modes[0].height_mm;
	connector->display_info.bpc = 8;

	return ARRAY_SIZE(ams667uu01_modes);
}

static enum drm_panel_orientation
ams667uu01_get_orientation(struct drm_panel *panel)
{
	return to_ams667uu01(panel)->orientation;
}

static const struct drm_panel_funcs ams667uu01_panel_funcs = {
	.prepare = ams667uu01_prepare,
	.enable = ams667uu01_enable,
	.disable = ams667uu01_disable,
	.unprepare = ams667uu01_unprepare,
	.get_modes = ams667uu01_get_modes,
	.get_orientation = ams667uu01_get_orientation,
};

struct ams667uu01_bridge {
	struct drm_bridge base;
	struct ams667uu01 *ctx;
};

static struct ams667uu01 *bridge_to_ams667uu01(struct drm_bridge *bridge)
{
	return container_of(bridge, struct ams667uu01_bridge, base)->ctx;
}

static void ams667uu01_bridge_destroy(struct drm_bridge *bridge)
{
	struct ams667uu01 *ctx = bridge_to_ams667uu01(bridge);

	if (ctx)
		drm_panel_put(&ctx->panel);
}

static int ams667uu01_bridge_attach(struct drm_bridge *bridge,
				  struct drm_encoder *encoder,
				  enum drm_bridge_attach_flags flags)
{
	if (!(flags & DRM_BRIDGE_ATTACH_NO_CONNECTOR))
		return -EINVAL;

	return 0;
}

static void ams667uu01_bridge_detach(struct drm_bridge *bridge)
{
	struct ams667uu01 *ctx = bridge_to_ams667uu01(bridge);

	ams667uu01_monitor_stop(ctx);
	mutex_lock(&ctx->lock);
	ctx->connector = NULL;
	mutex_unlock(&ctx->lock);
}

static void ams667uu01_bridge_hpd_enable(struct drm_bridge *bridge)
{
	struct ams667uu01 *ctx = bridge_to_ams667uu01(bridge);

	mutex_lock(&ctx->lock);
	ctx->monitoring = !ctx->stopping;
	if (ctx->monitoring && ctx->display_requested && ctx->recovery_requested)
		mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work, 0);
	ams667uu01_esd_schedule_arm(ctx);
	mutex_unlock(&ctx->lock);
}

static void ams667uu01_bridge_hpd_disable(struct drm_bridge *bridge)
{
	ams667uu01_monitor_stop(bridge_to_ams667uu01(bridge));
}

static bool ams667uu01_bridge_self_refresh(struct drm_bridge *bridge,
					 struct drm_atomic_commit *state, bool enabling)
{
	struct drm_crtc_state *crtc_state;
	struct drm_crtc *crtc;

	if (enabling)
		crtc = drm_atomic_get_new_crtc_for_encoder(state, bridge->encoder);
	else
		crtc = drm_atomic_get_old_crtc_for_encoder(state, bridge->encoder);
	if (!crtc)
		return true;

	crtc_state = enabling ? drm_atomic_get_old_crtc_state(state, crtc) :
			       drm_atomic_get_new_crtc_state(state, crtc);
	return crtc_state && crtc_state->self_refresh_active;
}

static void ams667uu01_bridge_pre_enable(struct drm_bridge *bridge,
				       struct drm_atomic_commit *state)
{
	struct ams667uu01 *ctx = bridge_to_ams667uu01(bridge);

	if (ams667uu01_bridge_self_refresh(bridge, state, true))
		return;

	mutex_lock(&ctx->lock);
	ctx->connector = drm_atomic_get_new_connector_for_encoder(state, bridge->encoder);
	mutex_unlock(&ctx->lock);
	drm_panel_prepare(&ctx->panel);
}

static void ams667uu01_bridge_enable(struct drm_bridge *bridge,
				   struct drm_atomic_commit *state)
{
	if (!ams667uu01_bridge_self_refresh(bridge, state, true))
		drm_panel_enable(&bridge_to_ams667uu01(bridge)->panel);
}

static void ams667uu01_bridge_disable(struct drm_bridge *bridge,
				    struct drm_atomic_commit *state)
{
	struct ams667uu01 *ctx = bridge_to_ams667uu01(bridge);

	if (ams667uu01_bridge_self_refresh(bridge, state, false))
		return;

	/* The panel core skips disable/unprepare after a failed prepare. */
	mutex_lock(&ctx->lock);
	if (!ctx->recovering) {
		ctx->display_requested = false;
		ctx->recovery_requested = false;
	}
	mutex_unlock(&ctx->lock);
	drm_panel_disable(&ctx->panel);
}

static void ams667uu01_bridge_post_disable(struct drm_bridge *bridge,
					 struct drm_atomic_commit *state)
{
	if (!ams667uu01_bridge_self_refresh(bridge, state, false))
		drm_panel_unprepare(&bridge_to_ams667uu01(bridge)->panel);
}

static int ams667uu01_bridge_get_modes(struct drm_bridge *bridge,
				     struct drm_connector *connector)
{
	struct drm_panel *panel = &bridge_to_ams667uu01(bridge)->panel;

	drm_connector_set_orientation_from_panel(connector, panel);
	return drm_panel_get_modes(panel, connector);
}

static const struct drm_bridge_funcs ams667uu01_bridge_funcs = {
	.attach = ams667uu01_bridge_attach,
	.destroy = ams667uu01_bridge_destroy,
	.detach = ams667uu01_bridge_detach,
	.hpd_enable = ams667uu01_bridge_hpd_enable,
	.hpd_disable = ams667uu01_bridge_hpd_disable,
	.atomic_pre_enable = ams667uu01_bridge_pre_enable,
	.atomic_enable = ams667uu01_bridge_enable,
	.atomic_disable = ams667uu01_bridge_disable,
	.atomic_post_disable = ams667uu01_bridge_post_disable,
	.atomic_create_state = drm_atomic_helper_bridge_create_state,
	.atomic_duplicate_state = drm_atomic_helper_bridge_duplicate_state,
	.atomic_destroy_state = drm_atomic_helper_bridge_destroy_state,
	.atomic_get_input_bus_fmts = drm_atomic_helper_bridge_propagate_bus_fmt,
	.get_modes = ams667uu01_bridge_get_modes,
};

/* ---- backlight ------------------------------------------------------ */

static int ams667uu01_bl_update(struct backlight_device *bl)
{
	struct mipi_dsi_device *dsi = bl_get_data(bl);
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(dsi);
	u16 brightness = backlight_get_brightness(bl);
	int ret = 0;

	mutex_lock(&ctx->lock);
	ctx->brightness = brightness;
	if (ctx->stopping) {
		ret = -ENODEV;
	} else if (ctx->last_error) {
		ret = ctx->last_error;
	} else if (ctx->powered && ctx->enabled) {
		ret = ams667uu01_write_brightness(ctx, brightness);
		if (ret && ctx->recovering)
			ctx->last_error = ret;
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

static int ams667uu01_bl_get(struct backlight_device *bl)
{
	struct mipi_dsi_device *dsi = bl_get_data(bl);
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(dsi);

	return READ_ONCE(ctx->brightness);
}

static const struct backlight_ops ams667uu01_bl_ops = {
	.update_status = ams667uu01_bl_update,
	.get_brightness = ams667uu01_bl_get,
};

/* ---- probe / remove --------------------------------------------------- */

static int ams667uu01_probe(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	struct ams667uu01_bridge *bridge;
	struct ams667uu01 *ctx;
	int ret;

	ctx = devm_drm_panel_alloc(dev, struct ams667uu01, panel,
				   &ams667uu01_panel_funcs,
				   DRM_MODE_CONNECTOR_DSI);
	if (IS_ERR(ctx))
		return PTR_ERR(ctx);

	ctx->dsi = dsi;
	mutex_init(&ctx->lock);
	mipi_dsi_set_drvdata(dsi, ctx);

	ret = devm_regulator_bulk_get_const(dev, AMS667UU01_NUM_SUPPLIES,
					    ams667uu01_supply_table,
					    &ctx->supplies);
	if (ret)
		return dev_err_probe(dev, ret, "failed to get regulators\n");

	ctx->reset_gpio = devm_gpiod_get(dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(ctx->reset_gpio))
		return dev_err_probe(dev, PTR_ERR(ctx->reset_gpio),
				     "failed to get reset GPIO\n");

	ret = drm_of_get_panel_orientation(dev->of_node, &ctx->orientation);
	if (ret)
		return dev_err_probe(dev, ret, "failed to get orientation\n");

	ctx->esd_gpio = devm_gpiod_get_optional(dev, "esd", GPIOD_IN);
	if (IS_ERR(ctx->esd_gpio))
		return dev_err_probe(dev, PTR_ERR(ctx->esd_gpio),
				     "failed to get ESD GPIO\n");

	INIT_DELAYED_WORK(&ctx->esd_recover_work, ams667uu01_esd_recover);
	INIT_DELAYED_WORK(&ctx->esd_arm_work, ams667uu01_esd_arm_work);

	if (ctx->esd_gpio) {
		ctx->esd_irq = gpiod_to_irq(ctx->esd_gpio);
		if (ctx->esd_irq < 0)
			return dev_err_probe(dev, ctx->esd_irq,
					     "failed to map ESD GPIO to IRQ\n");

		/*
		 * The fault line is level-triggered and active-low; the IRQ
		 * starts disabled and is only armed once the line has
		 * settled after panel init.
		 */
		ret = devm_request_threaded_irq(dev, ctx->esd_irq, NULL,
						ams667uu01_esd_irq,
						IRQF_TRIGGER_LOW |
						IRQF_ONESHOT |
						IRQF_NO_AUTOEN,
						"ams667uu01-esd", ctx);
		if (ret)
			return dev_err_probe(dev, ret,
					     "failed to request ESD IRQ\n");

		dev_info(dev, "ESD monitor on GPIO IRQ %d (line reads %d)\n",
			 ctx->esd_irq, gpiod_get_value_cansleep(ctx->esd_gpio));
	}

	/* Registered after IRQ/work initialization and before panel registration. */
	ret = devm_add_action_or_reset(dev, ams667uu01_stop, ctx);
	if (ret)
		return ret;

	dsi->lanes = 4;
	dsi->format = MIPI_DSI_FMT_RGB888;
	dsi->mode_flags = MIPI_DSI_CLOCK_NON_CONTINUOUS |
			  MIPI_DSI_MODE_LPM;

	ctx->panel.prepare_prev_first = true;

	{
		const struct backlight_properties props = {
			.type = BACKLIGHT_RAW,
			.brightness = AMS667UU01_MAX_BRIGHTNESS,
			.max_brightness = AMS667UU01_MAX_BRIGHTNESS,
		};

		ctx->panel.backlight =
			devm_backlight_device_register(dev, dev_name(dev),
						       dev, dsi,
						       &ams667uu01_bl_ops,
						       &props);
	}
	if (IS_ERR(ctx->panel.backlight))
		return dev_err_probe(dev, PTR_ERR(ctx->panel.backlight),
				     "failed to register backlight\n");

	bridge = devm_drm_bridge_alloc(dev, struct ams667uu01_bridge, base,
				       &ams667uu01_bridge_funcs);
	if (IS_ERR(bridge))
		return PTR_ERR(bridge);

	bridge->ctx = to_ams667uu01(drm_panel_get(&ctx->panel));
	ctx->bridge = &bridge->base;
	ctx->bridge->of_node = dev->of_node;
	ctx->bridge->type = DRM_MODE_CONNECTOR_DSI;
	ctx->bridge->ops = DRM_BRIDGE_OP_MODES | DRM_BRIDGE_OP_HPD;
	ctx->bridge->pre_enable_prev_first = true;
	ret = devm_drm_bridge_add(dev, ctx->bridge);
	if (ret)
		return ret;

	ret = mipi_dsi_attach(dsi);
	if (ret)
		return dev_err_probe(dev, ret, "failed to attach to DSI host\n");

	return 0;
}

static void ams667uu01_remove(struct mipi_dsi_device *dsi)
{
	int ret;

	ams667uu01_stop(mipi_dsi_get_drvdata(dsi));
	ret = mipi_dsi_detach(dsi);
	if (ret)
		dev_err(&dsi->dev, "failed to detach from DSI host: %d\n", ret);
}

static const struct of_device_id ams667uu01_of_match[] = {
	{ .compatible = "xiaomi,lmi-ams667uu01" },
	{ .compatible = "samsung,ams667uu01" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, ams667uu01_of_match);

static struct mipi_dsi_driver ams667uu01_driver = {
	.probe = ams667uu01_probe,
	.remove = ams667uu01_remove,
	.driver = {
		.name = "panel-samsung-ams667uu01",
		.of_match_table = ams667uu01_of_match,
	},
};
module_mipi_dsi_driver(ams667uu01_driver);

MODULE_DESCRIPTION("DRM panel driver for the Samsung AMS667UU01 panel in Xiaomi lmi");
MODULE_LICENSE("GPL");
