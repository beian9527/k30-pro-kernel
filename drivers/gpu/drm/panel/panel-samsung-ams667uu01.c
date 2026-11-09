// SPDX-License-Identifier: GPL-2.0-only
/*
 * Samsung AMS667UU01 1080x2400 command-mode DSI panel, as found in the
 * Xiaomi Redmi K30 Pro / POCO F2 Pro (lmi).
 *
 * The vendor command sequence, mode timings, HBM tier values and the
 * ESD fault-line polarity are hardware facts carried over from the
 * downstream panel command tables. The mainline link runs in command
 * mode (see docs/adaptation-notes.md in this repository).
 */

#include <linux/backlight.h>
#include <linux/completion.h>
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

#include <drm/drm_mipi_dsi.h>
#include <drm/drm_modes.h>
#include <drm/drm_of.h>
#include <drm/drm_panel.h>

#define AMS667UU01_MAX_BRIGHTNESS	2047

/* Vendor register pages */
#define AMS667UU01_PAGE_UNLOCK			0xf0
#define AMS667UU01_KEY_UNLOCK			0x5a
#define AMS667UU01_KEY_LOCK			0xa5
#define AMS667UU01_PAGE_MISC			0xfc

/* HBM brightness tiers, written as 16-bit DCS brightness payloads */
#define AMS667UU01_HBM_OFF			0x0bbb
#define AMS667UU01_HBM_L1			0x0ccc
#define AMS667UU01_HBM_L2			0x0d98
#define AMS667UU01_HBM_L3			0x0e8c

/* CABC modes via the content-adaptive register on the vendor page */
#define AMS667UU01_CABC_REG			0x55

/* Maximum recovery cycles in one normal prepare/unprepare session. */
#define AMS667UU01_ESD_MAX_RECOVERIES		3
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
	/*
	 * Set while the recovery worker owns the panel power cycle.  It runs
	 * the (slow) power_off/power_on without ctx->lock, so every other
	 * path that can issue DSI commands waits on recovery_done before it
	 * touches the panel.
	 */
	bool recovering;
	struct completion recovery_done;

	/*
	 * ESD fault monitoring on the panel's fault line (TLMM GPIO51 on
	 * lmi, active-low: healthy panel drives it high, a fault latches
	 * it low until power is cycled).
	 */
	struct gpio_desc *esd_gpio;
	int esd_irq;
	bool esd_armed;
	bool esd_forced;	/* test hook bypasses the line check */
	unsigned int esd_recoveries;
	unsigned int esd_arm_retries;
	struct work_struct esd_recover_work;
	struct delayed_work esd_arm_work;

	/* userspace-visible panel state */
	unsigned int hbm_level;
	unsigned int cabc_mode;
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

static int ams667uu01_on(struct ams667uu01 *ctx)
{
	int ret;

	ret = ams667uu01_send_init_seq(ctx);
	if (ret)
		return ret;

	/*
	 * Restore the cached brightness: the freshly initialised panel
	 * always comes up at its (very bright) power-on default.  The value
	 * may be updated from the backlight work while the ESD recovery
	 * worker runs this, hence the READ_ONCE().
	 */
	return ams667uu01_write_brightness(ctx, READ_ONCE(ctx->brightness));
}

static int ams667uu01_off(struct ams667uu01 *ctx)
{
	struct mipi_dsi_multi_context dsi = { .dsi = ctx->dsi };

	/* HBM/CABC may have left the vendor page selected. */
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x00);
	mipi_dsi_dcs_set_display_off_multi(&dsi);
	mipi_dsi_msleep(&dsi, 32);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi);
	mipi_dsi_msleep(&dsi, 120);

	return dsi.accum_err;
}

/*
 * Power helpers issue DSI commands, so callers must guarantee that no other
 * DSI path runs concurrently: either they hold ctx->lock (DRM lifecycle
 * callbacks) or they own the "recovering" section (the ESD worker).  The
 * ESD worker deliberately runs these outside ctx->lock because a fault
 * cycle can take seconds when the link is unhealthy (each DCS transfer may
 * time out); concurrent paths wait for recovery_done instead of blocking on
 * the mutex.
 */
static int ams667uu01_power_on(struct ams667uu01 *ctx)
{
	int ret;

	ret = regulator_bulk_enable(AMS667UU01_NUM_SUPPLIES, ctx->supplies);
	if (ret)
		return ret;

	usleep_range(16000, 17000);
	ams667uu01_hw_reset(ctx);

	ret = ams667uu01_on(ctx);
	if (ret) {
		dev_err(&ctx->dsi->dev, "failed to initialise panel: %d\n", ret);
		ams667uu01_assert_reset(ctx);
		regulator_bulk_disable(AMS667UU01_NUM_SUPPLIES, ctx->supplies);
		return ret;
	}

	ctx->powered = true;
	ctx->hbm_level = 0;
	ctx->cabc_mode = 0;

	return 0;
}

static void ams667uu01_power_off(struct ams667uu01 *ctx)
{
	int ret;

	if (!ctx->powered)
		return;

	ret = ams667uu01_off(ctx);
	if (ret)
		dev_err(&ctx->dsi->dev, "failed to power down panel: %d\n", ret);

	ams667uu01_assert_reset(ctx);
	regulator_bulk_disable(AMS667UU01_NUM_SUPPLIES, ctx->supplies);
	ctx->powered = false;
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
	return ctx->esd_gpio && !ctx->stopping && !ctx->recovering &&
		ctx->powered && ctx->enabled &&
		ctx->esd_recoveries < AMS667UU01_ESD_MAX_RECOVERIES;
}

/*
 * Wait for an in-flight ESD power cycle, dropping ctx->lock while sleeping.
 * Called with ctx->lock held; returns with it held again.  Callers must
 * revalidate ctx->stopping/powered/enabled after the wait.
 *
 * Safety: the ESD worker is the only writer of ctx->recovering and it never
 * waits for recovery_done itself, so waiters can neither deadlock against it
 * nor miss the completion: reinit_completion() happens before recovering is
 * published under the same lock.
 */
static void ams667uu01_esd_wait_locked(struct ams667uu01 *ctx)
{
	while (ctx->recovering) {
		mutex_unlock(&ctx->lock);
		wait_for_completion(&ctx->recovery_done);
		mutex_lock(&ctx->lock);
	}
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
			 * Let recovery recheck it, with the usual session budget.
			 * Do not force recovery: a later healthy/error sample wins.
			 */
			schedule_work(&ctx->esd_recover_work);
			goto out;
		}
		mod_delayed_work(system_dfl_wq, &ctx->esd_arm_work, delay);
		goto out;
	}

	ctx->esd_arm_retries = 0;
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

static void ams667uu01_esd_recover(struct work_struct *work)
{
	struct ams667uu01 *ctx =
		container_of(work, struct ams667uu01, esd_recover_work);
	int fault, ret;

	mutex_lock(&ctx->lock);
	if (!ams667uu01_esd_active(ctx))
		goto out;

	fault = ctx->esd_forced ? 1 : gpiod_get_value_cansleep(ctx->esd_gpio);
	ctx->esd_forced = false;
	ams667uu01_esd_disarm(ctx);
	if (fault <= 0) {
		dev_dbg(&ctx->dsi->dev,
			"ESD fault no longer confirmed (%d), retrying monitor\n", fault);
		ctx->esd_arm_retries = 0;
		ams667uu01_esd_schedule_arm(ctx);
		goto out;
	}

	ctx->esd_recoveries++;
	ctx->recovering = true;
	reinit_completion(&ctx->recovery_done);
	dev_err(&ctx->dsi->dev,
		"panel ESD fault asserted, cycling panel (attempt %u)\n",
		ctx->esd_recoveries);
	mutex_unlock(&ctx->lock);

	/*
	 * The whole power cycle runs without ctx->lock: with an unhealthy
	 * link it can block for seconds on DCS timeouts, while backlight
	 * updates and unprepare() must stay responsive.  Those paths wait
	 * for recovery_done instead.
	 */
	ams667uu01_power_off(ctx);
	ret = ams667uu01_power_on(ctx);

	mutex_lock(&ctx->lock);
	ctx->recovering = false;
	complete_all(&ctx->recovery_done);
	if (ret) {
		ctx->enabled = false;
		ctx->esd_armed = false;
	} else if (!ctx->stopping && ctx->enabled) {
		ams667uu01_esd_schedule_arm(ctx);
	} else {
		/* DRM blanked or tore the panel down while we were cycling. */
		ctx->esd_armed = false;
	}
	mutex_unlock(&ctx->lock);
	return;

out:
	mutex_unlock(&ctx->lock);
}

static irqreturn_t ams667uu01_esd_irq(int irq, void *data)
{
	struct ams667uu01 *ctx = data;
	irqreturn_t ret = IRQ_NONE;

	mutex_lock(&ctx->lock);
	if (ams667uu01_esd_active(ctx) && ctx->esd_armed) {
		ams667uu01_esd_disarm(ctx);
		schedule_work(&ctx->esd_recover_work);
		ret = IRQ_HANDLED;
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

/* Stop every queueing source before draining either work item. */
static void ams667uu01_stop(void *data)
{
	struct ams667uu01 *ctx = data;

	mutex_lock(&ctx->lock);
	ctx->stopping = true;
	ctx->enabled = false;
	ctx->esd_arm_retries = 0;
	ams667uu01_esd_disarm(ctx);
	/*
	 * An ESD power cycle may be running without ctx->lock.  Wait for it
	 * here, before cancel_work_sync(), so the worker cannot power the
	 * panel back up after the teardown path below has turned it off.
	 */
	ams667uu01_esd_wait_locked(ctx);
	mutex_unlock(&ctx->lock);

	if (ctx->esd_gpio) {
		synchronize_irq(ctx->esd_irq);
		cancel_work_sync(&ctx->esd_recover_work);
		cancel_delayed_work_sync(&ctx->esd_arm_work);
	}

	/* Teardown need not send commands to a host that may already be off. */
	mutex_lock(&ctx->lock);
	if (ctx->powered) {
		ams667uu01_assert_reset(ctx);
		regulator_bulk_disable(AMS667UU01_NUM_SUPPLIES, ctx->supplies);
		ctx->powered = false;
	}
	mutex_unlock(&ctx->lock);
}

/* ---- DRM panel ------------------------------------------------------ */

static int ams667uu01_prepare(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	int ret = 0;

	mutex_lock(&ctx->lock);
	ams667uu01_esd_wait_locked(ctx);
	if (ctx->stopping) {
		ret = -ENODEV;
	} else if (!ctx->powered) {
		/* DRM enables the backlight only after the panel enable callback. */
		ctx->brightness = 0;
		ctx->esd_arm_retries = 0;
		ret = ams667uu01_power_on(ctx);
		if (!ret)
			ctx->esd_recoveries = 0;
	}
	mutex_unlock(&ctx->lock);

	return ret;
}

static int ams667uu01_enable(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);
	int ret = 0;

	mutex_lock(&ctx->lock);
	ams667uu01_esd_wait_locked(ctx);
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
	ctx->esd_forced = false;
	ctx->esd_arm_retries = 0;
	ams667uu01_esd_disarm(ctx);
	ams667uu01_esd_wait_locked(ctx);
	mutex_unlock(&ctx->lock);

	return 0;
}

static int ams667uu01_unprepare(struct drm_panel *panel)
{
	struct ams667uu01 *ctx = to_ams667uu01(panel);

	mutex_lock(&ctx->lock);
	ctx->enabled = false;
	ctx->esd_forced = false;
	ctx->esd_arm_retries = 0;
	ams667uu01_esd_disarm(ctx);
	ams667uu01_esd_wait_locked(ctx);
	ams667uu01_power_off(ctx);
	mutex_unlock(&ctx->lock);

	return 0;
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
	unsigned int i;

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

/* ---- backlight ------------------------------------------------------ */

static int ams667uu01_bl_update(struct backlight_device *bl)
{
	struct mipi_dsi_device *dsi = bl_get_data(bl);
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(dsi);
	u16 brightness = backlight_get_brightness(bl);
	int ret = 0;

	mutex_lock(&ctx->lock);
	if (ctx->stopping) {
		ret = -ENODEV;
		goto out;
	}

	/*
	 * Cache the level first: if an ESD power cycle is in flight, the
	 * recovery worker restores this value once the panel is back up, so
	 * neither side has to block on ctx->lock.
	 */
	ctx->brightness = brightness;
	if (!ctx->powered || !ctx->enabled)
		goto out;

	ams667uu01_esd_wait_locked(ctx);
	if (ctx->stopping || !ctx->powered || !ctx->enabled)
		goto out;

	ret = ams667uu01_write_brightness(ctx, brightness);
out:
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

/* ---- sysfs: HBM / CABC / ESD test hook ------------------
 * Note: These sysfs attributes represent an out-of-tree vendor compatibility
 * layer for specialized userspace tools. For upstream submission, these should
 * either be dropped or transitioned to standard DRM properties / color management.
 */

static const u16 ams667uu01_hbm_levels[] = {
	AMS667UU01_HBM_OFF,
	AMS667UU01_HBM_L1,
	AMS667UU01_HBM_L2,
	AMS667UU01_HBM_L3,
};

static int ams667uu01_set_hbm(struct ams667uu01 *ctx, unsigned int level)
{
	struct mipi_dsi_multi_context dsi = { .dsi = ctx->dsi };
	u8 payload[3];
	u16 value;
	int ret;

	value = ams667uu01_hbm_levels[level];

	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x10);

	if (level) {
		payload[0] = MIPI_DCS_SET_DISPLAY_BRIGHTNESS;
		payload[1] = value >> 8;
		payload[2] = value & 0xff;
		mipi_dsi_dcs_write_buffer_multi(&dsi, payload, sizeof(payload));
		if (dsi.accum_err)
			return dsi.accum_err;
	} else {
		/*
		 * HBM off: 0x51 on page 0x10 is the ordinary brightness
		 * register, so the 0x0bbb HBM-off payload would be
		 * overwritten immediately.  Skip that redundant DCS write and
		 * the page can stay selected.  The restore uses the same HS
		 * path as bl_update(): the page commands above went out in LP
		 * mode and a brightness write left in LP mode can be ignored
		 * by the panel, leaving it stuck at the HBM level.
		 */
		ret = ams667uu01_write_brightness(ctx, ctx->brightness);
		if (ret)
			return ret;
	}

	/* Return to page 0 so the next DCS command hits the right register. */
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x00);
	if (dsi.accum_err)
		return dsi.accum_err;

	ctx->hbm_level = level;

	return 0;
}

static ssize_t hbm_show(struct device *dev, struct device_attribute *attr,
			char *buf)
{
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(to_mipi_dsi_device(dev));

	return sysfs_emit(buf, "%u\n", READ_ONCE(ctx->hbm_level));
}

static ssize_t hbm_store(struct device *dev, struct device_attribute *attr,
			 const char *buf, size_t len)
{
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(to_mipi_dsi_device(dev));
	unsigned long mode_flags;
	unsigned int level;
	int ret;

	ret = kstrtouint(buf, 0, &level);
	if (ret)
		return ret;

	if (level >= ARRAY_SIZE(ams667uu01_hbm_levels))
		return -EINVAL;

	mutex_lock(&ctx->lock);
	ams667uu01_esd_wait_locked(ctx);
	if (ctx->stopping || !ctx->powered || !ctx->enabled) {
		ret = -ENODEV;
		goto out;
	}

	/* HBM commands go out in low-power mode. */
	mode_flags = ctx->dsi->mode_flags;
	ctx->dsi->mode_flags |= MIPI_DSI_MODE_LPM;
	ret = ams667uu01_set_hbm(ctx, level);
	ctx->dsi->mode_flags = mode_flags;
out:
	mutex_unlock(&ctx->lock);

	return ret ? ret : len;
}
static DEVICE_ATTR_RW(hbm);

/*
 * CABC (content-adaptive backlight), downstream
 * "mi,mdss-dsi-cabc{ui,still,movie}on-command": unlock the vendor page
 * (0xf0 5a 5a), select page 0x10, then write 0x55: 1 = ui, 2 = still,
 * 3 = movie, 0 = off, and lock the page again.  The sequence is derived
 * from the downstream command table and still needs a read-back check on
 * hardware.
 */
static int ams667uu01_set_cabc(struct ams667uu01 *ctx, unsigned int mode)
{
	struct mipi_dsi_multi_context dsi = { .dsi = ctx->dsi };
	u8 payload[2];

	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_UNLOCK,
				     AMS667UU01_KEY_UNLOCK);
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x10);
	payload[0] = AMS667UU01_CABC_REG;
	payload[1] = mode;
	mipi_dsi_dcs_write_buffer_multi(&dsi, payload, sizeof(payload));
	mipi_dsi_dcs_write_seq_multi(&dsi, AMS667UU01_PAGE_UNLOCK,
				     AMS667UU01_KEY_LOCK,
				     AMS667UU01_KEY_LOCK);
	/* The vendor page must not leak into the next DCS sequence. */
	mipi_dsi_dcs_write_seq_multi(&dsi, 0xff, 0x00);
	if (dsi.accum_err)
		return dsi.accum_err;

	ctx->cabc_mode = mode;

	return 0;
}

static ssize_t cabc_show(struct device *dev, struct device_attribute *attr,
			 char *buf)
{
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(to_mipi_dsi_device(dev));

	return sysfs_emit(buf, "%u\n", READ_ONCE(ctx->cabc_mode));
}

static ssize_t cabc_store(struct device *dev, struct device_attribute *attr,
			  const char *buf, size_t len)
{
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(to_mipi_dsi_device(dev));
	unsigned long mode_flags;
	unsigned int mode;
	int ret;

	ret = kstrtouint(buf, 0, &mode);
	if (ret)
		return ret;

	if (mode > 3)
		return -EINVAL;

	mutex_lock(&ctx->lock);
	ams667uu01_esd_wait_locked(ctx);
	if (ctx->stopping || !ctx->powered || !ctx->enabled) {
		ret = -ENODEV;
		goto out;
	}

	/* CABC commands are marked dsi_hs_mode downstream. */
	mode_flags = ctx->dsi->mode_flags;
	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	ret = ams667uu01_set_cabc(ctx, mode);
	ctx->dsi->mode_flags = mode_flags;
out:
	mutex_unlock(&ctx->lock);

	return ret ? ret : len;
}
static DEVICE_ATTR_RW(cabc);

/* Test hook: fake an ESD event so the in-kernel recovery path can be
 * exercised without actually zapping the panel.
 */
static ssize_t esd_trigger_store(struct device *dev,
				 struct device_attribute *attr,
				 const char *buf, size_t len)
{
	struct ams667uu01 *ctx = mipi_dsi_get_drvdata(to_mipi_dsi_device(dev));
	bool trigger;
	int ret;

	ret = kstrtobool(buf, &trigger);
	if (ret)
		return ret;
	if (!trigger)
		return len;

	mutex_lock(&ctx->lock);
	if (!ctx->esd_gpio || !ams667uu01_esd_active(ctx)) {
		ret = -ENODEV;
	} else {
		ctx->esd_forced = true;
		ams667uu01_esd_disarm(ctx);
		schedule_work(&ctx->esd_recover_work);
		ret = 0;
	}
	mutex_unlock(&ctx->lock);

	return ret ? ret : len;
}
static DEVICE_ATTR_WO(esd_trigger);

/* Only exposed when the ESD fault line is wired up. */
static struct attribute *ams667uu01_esd_attrs[] = {
	&dev_attr_esd_trigger.attr,
	NULL,
};

static const struct attribute_group ams667uu01_esd_group = {
	.attrs = ams667uu01_esd_attrs,
};

static struct attribute *ams667uu01_attrs[] = {
	&dev_attr_hbm.attr,
	&dev_attr_cabc.attr,
	NULL,
};
ATTRIBUTE_GROUPS(ams667uu01);

/* ---- probe / remove --------------------------------------------------- */

static int ams667uu01_probe(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	struct ams667uu01 *ctx;
	int ret;

	ctx = devm_drm_panel_alloc(dev, struct ams667uu01, panel,
				   &ams667uu01_panel_funcs,
				   DRM_MODE_CONNECTOR_DSI);
	if (IS_ERR(ctx))
		return PTR_ERR(ctx);

	ctx->dsi = dsi;
	mutex_init(&ctx->lock);
	init_completion(&ctx->recovery_done);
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

	if (ctx->esd_gpio) {
		INIT_WORK(&ctx->esd_recover_work, ams667uu01_esd_recover);
		INIT_DELAYED_WORK(&ctx->esd_arm_work, ams667uu01_esd_arm_work);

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

		ret = devm_device_add_group(dev, &ams667uu01_esd_group);
		if (ret)
			return dev_err_probe(dev, ret,
					     "failed to create ESD sysfs\n");

		dev_info(dev, "ESD monitor on GPIO IRQ %d (line reads %d)\n",
			 ctx->esd_irq, gpiod_get_value_cansleep(ctx->esd_gpio));
	}

	/*
	 * Power the panel down on unbind whether or not an ESD GPIO is
	 * described: the supplies are enabled by ams667uu01_power_on() and
	 * nothing else releases them on teardown.  drm_panel_remove() only
	 * unregisters the panel; it does not run ->disable()/->unprepare().
	 *
	 * Register it exactly once, unconditionally, and after the ESD block so
	 * ams667uu01_stop() always finds initialised work items and a valid IRQ
	 * (this also covers the probe-failure reset path).  Registering before
	 * drm_panel_add() makes this devres action the one that unwinds a
	 * failure in the remaining probe steps.
	 *
	 * Ordering: devres_release_all() runs after the bus ->remove() callback
	 * returned (__device_release_driver(): bus->remove(), then
	 * devres_release_all()), so stop() always runs after
	 * drm_panel_remove() and after mipi_dsi_detach(); DRM can no longer
	 * reach the panel for prepare/enable.  devres is LIFO, so the
	 * regulators and the reset GPIO (registered earlier) are still valid
	 * inside stop(), and the ESD IRQ (registered earlier in this block) is
	 * still alive for synchronize_irq().
	 */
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

	ret = devm_drm_panel_add(dev, &ctx->panel);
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
		.dev_groups = ams667uu01_groups,
	},
};
module_mipi_dsi_driver(ams667uu01_driver);

MODULE_DESCRIPTION("DRM panel driver for the Samsung AMS667UU01 panel in Xiaomi lmi");
MODULE_LICENSE("GPL");
