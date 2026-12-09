// SPDX-License-Identifier: GPL-2.0-only
/*
 * Copyright (c) 2016-2019 The Linux Foundation. All rights reserved.
 * Copyright (c) 2023, Linaro Ltd.
 * Author: Casey Connolly <casey.connolly@linaro.org>
 *
 * This driver is for the switch-mode battery charger and boost
 * hardware found in pmi8998 (SMB2) and pm8150b/pm7250b (SMB5) and
 * related PMICs.
 */

#include <linux/bits.h>
#include <linux/iio/consumer.h>
#include <linux/interrupt.h>
#include <linux/kernel.h>
#include <linux/limits.h>
#include <linux/minmax.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeirq.h>
#include <linux/of.h>
#include <linux/power_supply.h>
#include <linux/property.h>
#include <linux/regmap.h>
#include <linux/types.h>
#include <linux/unaligned.h>
#include <linux/workqueue.h>

/*
 * Charger generations handled here.  The two differ in where the
 * status/ICL register block lives, which status bits mean what, and
 * the current programming step size.
 */
enum smb_generation {
	SMB2,	/* pmi8998, pm660 */
	SMB5,	/* pm7250b, pm8150b */
};

/* Offset of the ICL/POWER_PATH status block for the given generation */
#define SMB_STATUS_BLOCK_OFFSET(chip)	\
	((chip)->gen == SMB2 ? 0x600 : 0x100)

#define SMB_POWER_PATH_STATUS(chip)	(SMB_STATUS_BLOCK_OFFSET(chip) + 0x0B)

/* clang-format off */
#define BATTERY_CHARGER_STATUS_1			0x06
#define BATTERY_CHARGER_STATUS_MASK			GENMASK(2, 0)

#define BATTERY_CHARGER_STATUS_2			0x07
#define CHARGER_ERROR_STATUS_BAT_OV_BIT			BIT(5)
#define BAT_TEMP_STATUS_HOT_SOFT_LIMIT_BIT		BIT(3)
#define BAT_TEMP_STATUS_COLD_SOFT_LIMIT_BIT		BIT(2)
#define BAT_TEMP_STATUS_TOO_HOT_BIT			BIT(1)
#define BAT_TEMP_STATUS_TOO_COLD_BIT			BIT(0)


#define BATTERY_CHARGER_STATUS_7			0x0D

/*
 * SMB5 reports battery overvoltage in STATUS_2 bit 1. STATUS_7 carries
 * JEITA temperature state in bits 5:2; its bit 1 is temperature AFP, not OV.
 */
#define SMB5_CHARGER_ERROR_STATUS_BAT_OV_BIT		BIT(1)
#define SMB5_BAT_TEMP_STATUS_HOT_SOFT_BIT		BIT(5)
#define SMB5_BAT_TEMP_STATUS_COLD_SOFT_BIT		BIT(4)
#define SMB5_BAT_TEMP_STATUS_TOO_HOT_BIT		BIT(3)
#define SMB5_BAT_TEMP_STATUS_TOO_COLD_BIT		BIT(2)

#define CHARGING_ENABLE_CMD				0x42
#define CHARGING_ENABLE_CMD_BIT				BIT(0)

/* SMB2 only: charger enable, termination and recharge configuration. */
#define SMB2_CHGR_CFG2					0x51
#define CHG_EN_SRC_BIT					BIT(7)
#define CHG_EN_POLARITY_BIT				BIT(6)
#define PRETOFAST_TRANSITION_CFG_BIT			BIT(5)
#define BAT_OV_ECC_BIT					BIT(4)
#define I_TERM_BIT					BIT(3)
#define AUTO_RECHG_BIT					BIT(2)
#define EN_ANALOG_DROP_IN_VBATT_BIT			BIT(1)
#define CHARGER_INHIBIT_BIT				BIT(0)

/* SMB5 only: update the documented recharge and inhibit fields. */
#define SMB5_CHGR_CFG2					0x51
#define SMB5_RECHG_MASK					GENMASK(2, 1)
#define SMB5_SOC_BASED_RECHG_MASK				GENMASK(2, 1)
#define SMB5_CHARGER_INHIBIT_BIT				BIT(0)

#define PRE_CHARGE_CURRENT_CFG				0x60
#define PRE_CHARGE_CURRENT_SETTING_MASK			GENMASK(5, 0)

#define FAST_CHARGE_CURRENT_CFG				0x61
#define FAST_CHARGE_CURRENT_SETTING_MASK			GENMASK(7, 0)

#define SMB5_NO_SAMPLE_TERM_RCHG_CFG			0x6B
#define SMB5_NO_OF_SAMPLE_FOR_RCHG_MASK			GENMASK(3, 2)

#define FLOAT_VOLTAGE_CFG				0x70
#define FLOAT_VOLTAGE_SETTING_MASK			GENMASK(7, 0)

/* SMB2 only: recharge threshold source selection */
#define FG_UPDATE_CFG_2_SEL				0x7D
#define SOC_LT_CHG_RECHARGE_THRESH_SEL_BIT		BIT(2)
#define VBT_LT_CHG_RECHARGE_THRESH_SEL_BIT		BIT(1)

/* SMB5 only: recharge threshold, 8-bit code (250 ~= 98% SOC) */
#define SMB5_CHARGE_RCHG_SOC_THRESHOLD_CFG		0x7D
#define SMB5_CHARGE_RCHG_SOC_THRESHOLD_MASK		GENMASK(7, 0)

#define JEITA_EN_CFG					0x90
#define JEITA_EN_HARDLIMIT_BIT				BIT(4)

/* SMB5 hard temperature thresholds, hot followed by cold, big endian */
#define SMB5_JEITA_HARD_THRESHOLD_CFG			0x98
#define SMB5_JEITA_HARD_THRESHOLD_PROPERTY		"qcom,jeita-hard-thresholds"


#define OTG_CFG						0x153
#define OTG_EN_SRC_CFG_BIT				BIT(1)


#define APSD_STATUS					0x307
#define APSD_DTC_STATUS_DONE_BIT			BIT(0)

#define APSD_RESULT_STATUS				0x308
#define APSD_RESULT_STATUS_MASK				GENMASK(6, 0)
#define FLOAT_CHARGER_BIT				BIT(4)
#define DCP_CHARGER_BIT					BIT(3)
#define CDP_CHARGER_BIT					BIT(2)
#define OCP_CHARGER_BIT					BIT(1)

#define USBIN_INT_RT_STS					0x310
#define USBIN_PLUGIN_RT_STS_BIT				BIT(4)






/* 0x5xx region: SMB5-only Type-C control registers */
#define SMB5_TYPE_C_SRC_STATUS				0x508
#define SMB5_DETECTED_SNK_TYPE_MASK			GENMASK(4, 0)
#define SMB5_SRC_DEBUG_ACCESS_BIT			BIT(4)
#define SMB5_SRC_RD_OPEN_BIT				BIT(3)
#define SMB5_SRC_RD_RA_VCONN_BIT			BIT(2)
#define SMB5_AUDIO_ACCESS_RA_RA_BIT			BIT(0)

#define SMB5_TYPE_C_DEBUG_ACCESS_SINK			0x54A
#define SMB5_TYPEC_DEBUG_ACCESS_SINK_MASK		GENMASK(4, 0)

#define SMB5_TYPE_C_EXIT_STATE_CFG			0x550
#define SMB5_SEL_SRC_UPPER_REF_BIT			BIT(2)

#define USBIN_CMD_IL					0x340
#define USBIN_SUSPEND_BIT				BIT(0)

#define CMD_APSD					0x341
#define APSD_RERUN_BIT					BIT(0)

/* SMB5 moved the input-current-limit override to its own command reg */
#define CMD_ICL_OVERRIDE				0x342
#define ICL_OVERRIDE_BIT				BIT(0)

#define TYPE_C_CFG					0x358
#define APSD_START_ON_CC_BIT				BIT(7)
#define FACTORY_MODE_DETECTION_EN_BIT			BIT(5)
#define VCONN_OC_CFG_BIT				BIT(1)



#define USBIN_OPTIONS_1_CFG				0x362
#define AUTO_SRC_DETECT_BIT				BIT(3)
#define HVDCP_EN_BIT					BIT(2)



#define USBIN_LOAD_CFG					0x365
#define ICL_OVERRIDE_AFTER_APSD_BIT			BIT(4)

#define USBIN_ICL_OPTIONS				0x366
#define USB51_MODE_BIT					BIT(1)
#define USBIN_MODE_CHG_BIT				BIT(0)

#define TYPE_C_INTRPT_ENB_SOFTWARE_CTRL			0x368
#define VCONN_EN_SRC_BIT				BIT(4)
#define VCONN_EN_VALUE_BIT				BIT(3)
#define TYPEC_POWER_ROLE_CMD_MASK			GENMASK(2, 0)

#define USBIN_CURRENT_LIMIT_CFG				0x370

#define USBIN_AICL_OPTIONS_CFG				0x380
#define SUSPEND_ON_COLLAPSE_USBIN_BIT			BIT(7)
#define USBIN_AICL_START_AT_MAX_BIT			BIT(5)
#define USBIN_AICL_RERUN_EN_BIT				BIT(4)
#define USBIN_AICL_ADC_EN_BIT				BIT(3)
#define USBIN_AICL_EN_BIT				BIT(2)
#define USBIN_HV_COLLAPSE_RESPONSE_BIT			BIT(1)
#define USBIN_LV_COLLAPSE_RESPONSE_BIT			BIT(0)

#define USBIN_5V_AICL_THRESHOLD_CFG			0x381
#define USBIN_5V_AICL_THRESHOLD_CFG_MASK		GENMASK(2, 0)

#define USBIN_CONT_AICL_THRESHOLD_CFG			0x384
#define USBIN_CONT_AICL_THRESHOLD_CFG_MASK		GENMASK(5, 0)




/*
 * POWER_PATH_STATUS sits in a generation-dependent block, see
 * SMB_POWER_PATH_STATUS() above.
 */
#define INPUT_CURRENT_LIMIT_MASK			GENMASK(7, 0)

#define P_PATH_USE_USBIN_BIT				BIT(4)
#define P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT		BIT(0)

#define AICL_CMD					0x644
#define RESTART_AICL_BIT				BIT(1)

#define WD_CFG						0x651
#define WATCHDOG_TRIGGER_AFP_EN_BIT			BIT(7)
#define BARK_WDOG_INT_EN_BIT				BIT(6)
#define WDOG_TIMER_EN_ON_PLUGIN_BIT			BIT(1)
#define WDOG_TIMER_EN_BIT					BIT(0)
#define SMB_WATCHDOG_ENABLE_MASK				\
	(WATCHDOG_TRIGGER_AFP_EN_BIT | BARK_WDOG_INT_EN_BIT | \
	 WDOG_TIMER_EN_ON_PLUGIN_BIT | WDOG_TIMER_EN_BIT)

#define SNARL_BARK_BITE_WD_CFG				0x653

#define AICL_RERUN_TIME_CFG				0x661
#define AICL_RERUN_TIME_MASK				GENMASK(1, 0)

#define STAT_CFG					0x690
#define STAT_SW_OVERRIDE_CFG_BIT			BIT(6)

#define SDP_CURRENT_UA					500000
#define CDP_CURRENT_UA					1500000
#define DCP_CURRENT_UA					1500000

#define SMB_APSD_MAX_RETRIES				3
#define SMB_APSD_POLL_MS				30000

/* AICL rerun interval encoding for AICL_RERUN_TIME_CFG */
#define AICL_RERUN_TIME_3S				0x0
/* clang-format on */

enum smb2_charger_status {
	SMB2_TRICKLE_CHARGE = 0,
	SMB2_PRE_CHARGE,
	SMB2_FAST_CHARGE,
	SMB2_FULLON_CHARGE,
	SMB2_TAPER_CHARGE,
	SMB2_TERMINATE_CHARGE,
	SMB2_INHIBIT_CHARGE,
	SMB2_DISABLE_CHARGE,
};

enum smb5_charger_status {
	SMB5_INHIBIT_CHARGE = 0,
	SMB5_TRICKLE_CHARGE,
	SMB5_PRE_CHARGE,
	SMB5_FULLON_CHARGE,
	SMB5_TAPER_CHARGE,
	SMB5_TERMINATE_CHARGE,
	SMB5_PAUSE_CHARGE,
	SMB5_DISABLE_CHARGE,
};

struct smb_init_register {
	u16 addr;
	u8 mask;
	u8 val;
};

/**
 * struct smb_chip - smb chip structure
 * @dev:		Device reference for power_supply
 * @name:		The platform device name
 * @base:		Base address for smb registers
 * @regmap:		Register map
 * @gen:		Charger generation (SMB2 / SMB5)
 * @icl_step_ua:	ICL register step size in uA
 * @icl_max_ua:		Maximum programmable input current in uA
 * @variant:		Variant-specific charge current parameters
 * @icl_user_lock:	Serializes the ICL cap and hardware programming
 * @icl_user_ua:	Userspace input current cap in uA
 * @icl_user_set:	Whether a userspace cap is in effect
 * @ready:		Charge limits and protection checks are complete
 * @removing:		Teardown has stopped accepting setters
 * @apsd_retries:	APSD reruns for the current connection
 * @status_retries:	Consecutive failures to reconcile the input current limit
 * @status_change_work: Worker to handle plug/unplug events
 * @cable_irq:		USB plugin IRQ
 * @apsd_irq:		Optional USB source detection IRQ
 * @usb_in_i_chan:	USB_IN current measurement channel
 * @usb_in_v_chan:	USB_IN voltage measurement channel
 * @chg_psy:		Charger power supply instance
 * @probe_done:		Probe completed, so the disable action runs on unbind
 */
struct smb_chip {
	struct device *dev;
	const char *name;
	unsigned int base;
	struct regmap *regmap;
	enum smb_generation gen;
	unsigned int icl_step_ua;
	unsigned int icl_max_ua;
	const struct smb_variant *variant;
	struct mutex icl_user_lock;	/* ICL policy and hardware writes */
	unsigned int icl_user_ua;
	bool icl_user_set;
	bool ready;
	bool removing;
	unsigned int apsd_retries;
	unsigned int status_retries;

	struct delayed_work status_change_work;
	int cable_irq;
	int apsd_irq;

	struct iio_channel *usb_in_i_chan;
	struct iio_channel *usb_in_v_chan;

	struct power_supply *chg_psy;
	bool probe_done;
};

/* Per-variant parameters, selected through the .data of the match table */
struct smb_variant {
	const char *name;
	enum smb_generation gen;
	unsigned int icl_step_ua;
	unsigned int icl_max_ua;
	unsigned int fcc_default_ua;
	unsigned int fcc_min_ua;
	unsigned int fcc_max_ua;
	unsigned int fcc_step_ua;
	const struct smb_init_register *init_seq;
	size_t init_seq_len;
};

struct smb_input_state {
	int current_ua;
	int usb_type;
	bool apsd_pending;
};

static enum power_supply_property smb_properties[] = {
	POWER_SUPPLY_PROP_MANUFACTURER,
	POWER_SUPPLY_PROP_MODEL_NAME,
	POWER_SUPPLY_PROP_CURRENT_MAX,
	POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR,
	POWER_SUPPLY_PROP_HEALTH,
	POWER_SUPPLY_PROP_ONLINE,
	POWER_SUPPLY_PROP_USB_TYPE,
};

static int smb_get_prop_usb_online(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + SMB_POWER_PATH_STATUS(chip),
			 &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read power path status: %d\n", rc);
		return rc;
	}

	*val = (stat & P_PATH_USE_USBIN_BIT) &&
	       (stat & P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT);
	return 0;
}

/* Unlike the power-path status, presence remains valid while suspended. */
static int smb_get_usb_present(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + USBIN_INT_RT_STS, &stat);
	if (rc)
		return rc;

	*val = !!(stat & USBIN_PLUGIN_RT_STS_BIT);
	return 0;
}

/*
 * Qualcomm "automatic power source detection" aka APSD
 * tells us what type of charger we're connected to.
 */
static int smb_apsd_get_charger_type(struct smb_chip *chip, int *val)
{
	unsigned int apsd_stat, stat;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + APSD_STATUS, &apsd_stat);
	if (rc < 0) {
		dev_err(chip->dev, "Failed to read apsd status, rc = %d", rc);
		return rc;
	}
	if (!(apsd_stat & APSD_DTC_STATUS_DONE_BIT)) {
		dev_dbg(chip->dev, "Apsd not ready");
		return -EAGAIN;
	}

	rc = regmap_read(chip->regmap, chip->base + APSD_RESULT_STATUS, &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Failed to read apsd result, rc = %d", rc);
		return rc;
	}

	stat &= APSD_RESULT_STATUS_MASK;

	if (stat & CDP_CHARGER_BIT)
		*val = POWER_SUPPLY_USB_TYPE_CDP;
	else if (stat & (DCP_CHARGER_BIT | OCP_CHARGER_BIT | FLOAT_CHARGER_BIT))
		*val = POWER_SUPPLY_USB_TYPE_DCP;
	else /* SDP (or an unrecognised result) */
		*val = POWER_SUPPLY_USB_TYPE_SDP;

	return 0;
}

/*
 * Battery overvoltage flag: STATUS_2 uses a different bit per generation.
 * Returns 1 when in OV state, 0 otherwise, or a negative errno.
 */
static int smbx_bat_ov_status(struct smb_chip *chip)
{
	u32 mask;
	u32 val;
	int rc;

	switch (chip->gen) {
	case SMB2:
		mask = CHARGER_ERROR_STATUS_BAT_OV_BIT;
		break;
	case SMB5:
		mask = SMB5_CHARGER_ERROR_STATUS_BAT_OV_BIT;
		break;
	default:
		return -EINVAL;
	}

	rc = regmap_read(chip->regmap,
			 chip->base + BATTERY_CHARGER_STATUS_2, &val);
	if (rc)
		return rc;

	return !!(val & mask);
}

static int smb2_decode_status(unsigned int stat)
{
	switch (stat) {
	case SMB2_TRICKLE_CHARGE:
	case SMB2_PRE_CHARGE:
	case SMB2_FAST_CHARGE:
	case SMB2_FULLON_CHARGE:
	case SMB2_TAPER_CHARGE:
		return POWER_SUPPLY_STATUS_CHARGING;
	case SMB2_DISABLE_CHARGE:
		return POWER_SUPPLY_STATUS_NOT_CHARGING;
	case SMB2_TERMINATE_CHARGE:
	case SMB2_INHIBIT_CHARGE:
		return POWER_SUPPLY_STATUS_FULL;
	default:
		return POWER_SUPPLY_STATUS_UNKNOWN;
	}
}

static int smb5_decode_status(unsigned int stat)
{
	switch (stat) {
	case SMB5_TRICKLE_CHARGE:
	case SMB5_PRE_CHARGE:
	case SMB5_FULLON_CHARGE:
	case SMB5_TAPER_CHARGE:
		return POWER_SUPPLY_STATUS_CHARGING;
	case SMB5_TERMINATE_CHARGE:
		return POWER_SUPPLY_STATUS_FULL;
	/* Inhibit alone does not establish that the battery is full. */
	case SMB5_INHIBIT_CHARGE:
	case SMB5_PAUSE_CHARGE:
	case SMB5_DISABLE_CHARGE:
		return POWER_SUPPLY_STATUS_NOT_CHARGING;
	default:
		return POWER_SUPPLY_STATUS_UNKNOWN;
	}
}

static int smb_get_prop_status(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (rc < 0)
		return rc;
	if (!usb_online) {
		*val = POWER_SUPPLY_STATUS_DISCHARGING;
		return 0;
	}

	rc = regmap_read(chip->regmap,
			 chip->base + BATTERY_CHARGER_STATUS_1, &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Failed to read charging status ret=%d\n",
			rc);
		return rc;
	}

	rc = smbx_bat_ov_status(chip);
	if (rc < 0)
		return rc;

	/* In overvoltage state */
	if (rc == 1) {
		*val = POWER_SUPPLY_STATUS_NOT_CHARGING;
		return 0;
	}

	stat = stat & BATTERY_CHARGER_STATUS_MASK;

	if (chip->gen == SMB5)
		*val = smb5_decode_status(stat);
	else
		*val = smb2_decode_status(stat);

	return 0;
}

/*
 * POWER_SUPPLY_PROP_CURRENT_MAX describes what the attached adapter can
 * deliver, from TCPM or BC1.2/APSD.  It must not be derived
 * from the input limit currently programmed into the charger: userspace
 * lowers that limit for thermal reasons, and reading the lowered limit
 * back as "capability" turned every throttle step into a permanent cap
 * (PWR-X1).  The programmed limit is exposed through
 * POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT and accepts writes instead.
 */
static unsigned int smb_usb_type_current_ua(int charger_type)
{
	switch (charger_type) {
	case POWER_SUPPLY_USB_TYPE_CDP:
		return CDP_CURRENT_UA;
	case POWER_SUPPLY_USB_TYPE_DCP:
		return DCP_CURRENT_UA;
	default:
		return SDP_CURRENT_UA;
	}
}

static int smb_get_input_state(struct smb_chip *chip, struct smb_input_state *state)
{
	union power_supply_propval online, budget, type;
	int present;
	int rc;

	*state = (struct smb_input_state) {};
	rc = smb_get_usb_present(chip, &present);
	if (rc || !present)
		return rc;

	if (device_property_present(chip->dev, "power-supplies")) {
		rc = power_supply_get_property_from_supplier(chip->chg_psy,
					POWER_SUPPLY_PROP_ONLINE, &online);
		if (rc || !online.intval)
			return rc;

		/* CURRENT_NOW is the effective limit, including PD standby. */
		rc = power_supply_get_property_from_supplier(chip->chg_psy,
					POWER_SUPPLY_PROP_CURRENT_NOW, &budget);
		if (rc)
			return rc;
		if (budget.intval < 0)
			return -EINVAL;
		rc = power_supply_get_property_from_supplier(chip->chg_psy,
					POWER_SUPPLY_PROP_USB_TYPE, &type);
		if (rc)
			return rc;

		/* Catch a disconnect while sampling the source's budget. */
		rc = smb_get_usb_present(chip, &present);
		if (rc || !present)
			return rc;

		/* Only default USB Type-C current may be superseded by BC1.2. */
		if (type.intval != POWER_SUPPLY_USB_TYPE_C ||
		    budget.intval != SDP_CURRENT_UA) {
			state->usb_type = type.intval;
			state->current_ua = min_t(unsigned int, budget.intval,
						  chip->icl_max_ua);
			return 0;
		}
	}

	rc = smb_apsd_get_charger_type(chip, &state->usb_type);
	if (rc == -EAGAIN) {
		state->apsd_pending = true;
		rc = 0;
	}
	if (rc)
		return rc;

	state->current_ua = min(smb_usb_type_current_ua(state->usb_type), chip->icl_max_ua);
	return 0;
}

static int smb_get_current_max(struct smb_chip *chip, int *val)
{
	struct smb_input_state state;
	int rc;

	rc = smb_get_input_state(chip, &state);
	if (!rc)
		*val = state.current_ua;
	return rc;
}

static int smb_get_usb_type(struct smb_chip *chip, int *val)
{
	struct smb_input_state state;
	int rc;

	rc = smb_get_input_state(chip, &state);
	if (rc)
		return rc;
	if (state.apsd_pending)
		return -EAGAIN;
	*val = state.usb_type;
	return 0;
}

static inline int smb_get_configured_current_limit(struct smb_chip *chip,
						   int *val)
{
	unsigned int raw;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + USBIN_CMD_IL, &raw);
	if (rc)
		return rc;
	if (raw & USBIN_SUSPEND_BIT) {
		*val = 0;
		return 0;
	}

	rc = regmap_read(chip->regmap,
			 chip->base + USBIN_CURRENT_LIMIT_CFG, &raw);

	if (rc >= 0)
		*val = (raw & INPUT_CURRENT_LIMIT_MASK) * chip->icl_step_ua;
	return rc;
}

/*
 * Present input current.  On SMB5 the buck/boost converter sits
 * between USBIN and the measurement shunt, so the raw ADC reading
 * needs a generation-specific scale factor that also depends on
 * whether a sink is attached.
 *
 * The usbin_i channel is the ADC5 USB_IN_I channel, which reports a
 * voltage in uV (drivers/iio/adc/qcom-spmi-adc5.c maps it through
 * SCALE_HW_CALIB_DEFAULT, i.e. qcom_vadc_scale_hw_calib_volt).  The
 * factors below therefore fold the sense resistor and the
 * current-sense amplifier gain into one constant:
 *
 *	uA = uV * 100 / 40  ->  2.5 uA/uV (sink attached)
 *	uA = uV * 100 / 20  ->  5.0 uA/uV (nothing attached)
 *
 * i.e. a 10 mOhm shunt with 40x resp. 20x gain (1000 / 10 / 40 = 2.5,
 * 1000 / 10 / 20 = 5).  Neither value is documented anywhere in this
 * tree; both come from the vendor SMB5 read path, so this is a board
 * assumption until a USB ammeter comparison confirms it (PWR-N1).
 * A wrong scale here only affects this diagnostic property: the
 * charging control loop uses the input current limit, not this value.
 */
static int smb_get_current_now(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	bool sink_connected;
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (rc < 0)
		return rc;
	if (!usb_online) {
		*val = 0;
		return 0;
	}

	rc = iio_read_channel_processed(chip->usb_in_i_chan, val);
	if (rc < 0)
		return rc;

	/* SMB2 RRADC USB_IN_I already reports processed current in uA. */
	if (chip->gen == SMB2)
		return 0;

	rc = regmap_read(chip->regmap, chip->base + SMB5_TYPE_C_SRC_STATUS,
			 &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read type-C status rc=%d\n", rc);
		return rc;
	}

	switch (stat & SMB5_DETECTED_SNK_TYPE_MASK) {
	case SMB5_AUDIO_ACCESS_RA_RA_BIT:
	case SMB5_SRC_DEBUG_ACCESS_BIT:
	case SMB5_SRC_RD_RA_VCONN_BIT:
	case SMB5_SRC_RD_OPEN_BIT:
		sink_connected = true;
		break;
	default:
		sink_connected = false;
		break;
	}

	if (sink_connected)
		*val = DIV_ROUND_CLOSEST(*val * 100, 40);
	else
		*val = DIV_ROUND_CLOSEST(*val * 100, 20);

	return rc;
}

static int smb_run_aicl(struct smb_chip *chip)
{
	int usb_online = 0;
	int rc;

	if (chip->gen != SMB5)
		return 0;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (rc < 0 || !usb_online)
		return rc;

	return regmap_write_bits(chip->regmap, chip->base + AICL_CMD,
				 RESTART_AICL_BIT, RESTART_AICL_BIT);
}

static int smb_set_float_voltage(struct smb_chip *chip, unsigned int voltage_uv)
{
	unsigned int min_uv, max_uv, step_uv, val_raw;

	if (chip->gen == SMB5) {
		min_uv = 3600000;
		max_uv = 4790000;
		step_uv = 10000;
	} else {
		min_uv = 3487500;
		max_uv = 4920000;
		step_uv = 7500;
	}

	if (voltage_uv < min_uv || voltage_uv > max_uv)
		return -EINVAL;

	val_raw = (voltage_uv - min_uv) / step_uv;

	return regmap_update_bits(chip->regmap, chip->base + FLOAT_VOLTAGE_CFG,
				  FLOAT_VOLTAGE_SETTING_MASK, val_raw);
}

static int smb_set_current_limit(struct smb_chip *chip, unsigned int val)
{
	unsigned int val_raw;
	int rc;

	lockdep_assert_held(&chip->icl_user_lock);

	/* No valid sink budget (or less than one step): stop drawing input. */
	if (val < chip->icl_step_ua)
		return regmap_update_bits(chip->regmap, chip->base + USBIN_CMD_IL,
					  USBIN_SUSPEND_BIT, USBIN_SUSPEND_BIT);

	if (val > chip->icl_max_ua) {
		dev_err(chip->dev,
			"current limit %u uA outside valid range %u-%u uA\n",
			val, chip->icl_step_ua, chip->icl_max_ua);
		return -EINVAL;
	}

	val_raw = val / chip->icl_step_ua;

	/*
	 * SMB5 needs the ICL override latched after APSD for the
	 * programmed limit to actually apply.
	 */
	if (chip->gen == SMB5) {
		rc = regmap_update_bits(chip->regmap,
					chip->base + USBIN_LOAD_CFG,
					ICL_OVERRIDE_AFTER_APSD_BIT,
					ICL_OVERRIDE_AFTER_APSD_BIT);
		if (rc < 0)
			return rc;
	}

	rc = regmap_write(chip->regmap, chip->base + USBIN_CURRENT_LIMIT_CFG,
			  val_raw);
	if (rc < 0)
		return rc;

	/*
	 * USBIN_LOAD_CFG only arms the post-APSD override.  The command
	 * register is what actually latches the newly programmed limit on
	 * SMB5; without it the write above is ignored by the charger.
	 */
	if (chip->gen == SMB5) {
		rc = regmap_update_bits(chip->regmap,
					chip->base + CMD_ICL_OVERRIDE,
					ICL_OVERRIDE_BIT, ICL_OVERRIDE_BIT);
		if (rc < 0)
			return rc;
	}

	rc = regmap_update_bits(chip->regmap, chip->base + USBIN_CMD_IL,
				USBIN_SUSPEND_BIT, 0);
	if (rc < 0)
		return rc;

	rc = smb_run_aicl(chip);
	if (rc < 0)
		dev_warn(chip->dev, "Couldn't restart AICL rc=%d\n", rc);

	return rc;
}

static void smb_schedule_status_retry(struct smb_chip *chip)
{
	schedule_delayed_work(&chip->status_change_work,
		msecs_to_jiffies(min(1000U << chip->status_retries, 60000U)));
	if (chip->status_retries < 6)
		chip->status_retries++;
}

static void smb_retry_input_limit(struct smb_chip *chip)
{
	int rc;

	/* A failed transaction must not leave a higher limit in use. */
	rc = smb_set_current_limit(chip, 0);
	if (rc < 0)
		dev_err_ratelimited(chip->dev, "Couldn't suspend input: %d\n", rc);

	smb_schedule_status_retry(chip);
}

/*
 * Userspace input current cap: writing a value below the maximum
 * clamps every future limit decision (including the automatic ones
 * made on plug events); writing the maximum clears the cap.  This is
 * the knob the thermal/charging daemon on lmi uses.
 */
static int smb_set_user_current_limit(struct smb_chip *chip, unsigned int val)
{
	int protocol_ua;
	int rc;

	if (val < chip->icl_step_ua || val > chip->icl_max_ua) {
		dev_err(chip->dev,
			"current limit %u uA outside valid range %u-%u uA\n",
			val, chip->icl_step_ua, chip->icl_max_ua);
		return -EINVAL;
	}

	mutex_lock(&chip->icl_user_lock);
	if (!chip->ready || chip->removing) {
		rc = -EAGAIN;
		goto out_unlock;
	}
	if (val == chip->icl_max_ua) {
		chip->icl_user_set = false;
		rc = 0;
	} else {
		/* A user cap must never raise the detected protocol ceiling. */
		rc = smb_get_current_max(chip, &protocol_ua);
		if (!rc)
			rc = smb_set_current_limit(chip,
						min_t(unsigned int, val, protocol_ua));
		if (!rc) {
			chip->icl_user_ua = val;
			chip->icl_user_set = true;
		} else {
			smb_retry_input_limit(chip);
		}
	}
	if (!rc) {
		if (val == chip->icl_max_ua)
			schedule_delayed_work(&chip->status_change_work, 0);
		power_supply_changed(chip->chg_psy);
	}
out_unlock:
	mutex_unlock(&chip->icl_user_lock);
	return rc;
}

static void smb_disable_status_change_work(void *data)
{
	struct smb_chip *chip = data;

	/* Stop sysfs writers before draining work and unregistering the PSY. */
	mutex_lock(&chip->icl_user_lock);
	chip->removing = true;
	WRITE_ONCE(chip->ready, false);
	mutex_unlock(&chip->icl_user_lock);
	disable_delayed_work_sync(&chip->status_change_work);
}

static void smb_status_change_work(struct work_struct *work)
{
	struct smb_chip *chip;
	struct smb_input_state state;
	int rc;

	chip = container_of(work, struct smb_chip, status_change_work.work);

	mutex_lock(&chip->icl_user_lock);
	if (!chip->ready)
		goto out_unlock;

	rc = smb_get_input_state(chip, &state);
	if (rc < 0) {
		dev_err_ratelimited(chip->dev, "Couldn't read source budget: %d\n", rc);
		goto suspend_input;
	}
	if (chip->icl_user_set)
		state.current_ua = min_t(unsigned int, state.current_ua, chip->icl_user_ua);
	rc = smb_set_current_limit(chip, state.current_ua);
	if (rc < 0) {
		dev_err_ratelimited(chip->dev, "Couldn't set input current: %d\n", rc);
		goto suspend_input;
	}

	if (!state.apsd_pending) {
		chip->apsd_retries = 0;
	} else if (chip->apsd_retries < SMB_APSD_MAX_RETRIES) {
		unsigned int attempt = chip->apsd_retries++;

		rc = regmap_write_bits(chip->regmap, chip->base + CMD_APSD,
				       APSD_RERUN_BIT, APSD_RERUN_BIT);
		if (rc < 0) {
			dev_err(chip->dev, "Couldn't rerun APSD: %d\n", rc);
			smb_schedule_status_retry(chip);
			goto out_notify;
		}
		schedule_delayed_work(&chip->status_change_work,
				      msecs_to_jiffies(1000U << attempt));
	} else {
		if (chip->apsd_retries == SMB_APSD_MAX_RETRIES) {
			chip->apsd_retries++;
			dev_warn(chip->dev, "APSD timed out; retaining safe input limit\n");
		}
		if (!chip->apsd_irq)
			schedule_delayed_work(&chip->status_change_work,
					      msecs_to_jiffies(SMB_APSD_POLL_MS));
	}
	chip->status_retries = 0;
	goto out_notify;

suspend_input:
	smb_retry_input_limit(chip);

out_notify:
	power_supply_changed(chip->chg_psy);
out_unlock:
	mutex_unlock(&chip->icl_user_lock);
}

static int smb_get_iio_chan(struct smb_chip *chip, struct iio_channel *chan,
			    int *val)
{
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (rc < 0)
		return rc;
	if (!usb_online) {
		*val = 0;
		return 0;
	}

	return iio_read_channel_processed(chan, val);
}

static int smb2_get_prop_health(struct smb_chip *chip, int *val)
{
	int rc;
	unsigned int stat;

	rc = regmap_read(chip->regmap, chip->base + BATTERY_CHARGER_STATUS_2,
			 &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read charger status rc=%d\n", rc);
		return rc;
	}

	/*
	 * These are independent status bits, not mutually exclusive field
	 * values: several can be set at once (e.g. over-voltage together with
	 * a temperature limit), so test them in priority order.
	 */
	if (stat & CHARGER_ERROR_STATUS_BAT_OV_BIT)
		*val = POWER_SUPPLY_HEALTH_OVERVOLTAGE;
	else if (stat & BAT_TEMP_STATUS_TOO_COLD_BIT)
		*val = POWER_SUPPLY_HEALTH_COLD;
	else if (stat & BAT_TEMP_STATUS_TOO_HOT_BIT)
		*val = POWER_SUPPLY_HEALTH_OVERHEAT;
	else if (stat & BAT_TEMP_STATUS_COLD_SOFT_LIMIT_BIT)
		*val = POWER_SUPPLY_HEALTH_COOL;
	else if (stat & BAT_TEMP_STATUS_HOT_SOFT_LIMIT_BIT)
		*val = POWER_SUPPLY_HEALTH_WARM;
	else
		*val = POWER_SUPPLY_HEALTH_GOOD;

	return 0;
}

static int smb5_get_prop_health(struct smb_chip *chip, int *val)
{
	int rc;
	unsigned int stat;

	rc = smbx_bat_ov_status(chip);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read battery OV status rc=%d\n", rc);
		return rc;
	}
	if (rc) {
		*val = POWER_SUPPLY_HEALTH_OVERVOLTAGE;
		return 0;
	}

	rc = regmap_read(chip->regmap, chip->base + BATTERY_CHARGER_STATUS_7,
			 &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read charger status 7 rc=%d\n", rc);
		return rc;
	}

	if (stat & SMB5_BAT_TEMP_STATUS_TOO_COLD_BIT)
		*val = POWER_SUPPLY_HEALTH_COLD;
	else if (stat & SMB5_BAT_TEMP_STATUS_TOO_HOT_BIT)
		*val = POWER_SUPPLY_HEALTH_OVERHEAT;
	else if (stat & SMB5_BAT_TEMP_STATUS_COLD_SOFT_BIT)
		*val = POWER_SUPPLY_HEALTH_COOL;
	else if (stat & SMB5_BAT_TEMP_STATUS_HOT_SOFT_BIT)
		*val = POWER_SUPPLY_HEALTH_WARM;
	else
		*val = POWER_SUPPLY_HEALTH_GOOD;

	return 0;
}

static int smb_get_prop_health(struct smb_chip *chip, int *val)
{
	if (chip->gen == SMB5)
		return smb5_get_prop_health(chip, val);

	return smb2_get_prop_health(chip, val);
}

static int smb_get_charge_behaviour(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + CHARGING_ENABLE_CMD, &stat);
	if (rc < 0)
		return rc;

	if (stat & CHARGING_ENABLE_CMD_BIT)
		*val = POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO;
	else
		*val = POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE;

	return 0;
}

static int smb_set_charge_behaviour(struct smb_chip *chip, int val)
{
	unsigned int enable;
	int rc;

	switch (val) {
	case POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO:
		enable = CHARGING_ENABLE_CMD_BIT;
		break;
	case POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE:
		enable = 0;
		break;
	default:
		return -EINVAL;
	}

	mutex_lock(&chip->icl_user_lock);
	if (!chip->ready || chip->removing) {
		rc = -EAGAIN;
		goto out_unlock;
	}
	rc = regmap_update_bits(chip->regmap,
				chip->base + CHARGING_ENABLE_CMD,
				CHARGING_ENABLE_CMD_BIT, enable);
	if (!rc)
		power_supply_changed(chip->chg_psy);
out_unlock:
	mutex_unlock(&chip->icl_user_lock);
	return rc;
}

static int smb_get_property(struct power_supply *psy,
			    enum power_supply_property psp,
			     union power_supply_propval *val)
{
	struct smb_chip *chip = power_supply_get_drvdata(psy);
	int current_max;
	int rc;

	if ((psp == POWER_SUPPLY_PROP_CURRENT_MAX ||
	     psp == POWER_SUPPLY_PROP_USB_TYPE) &&
	    /* Pair with probe publication before using chg_psy. */
	    !smp_load_acquire(&chip->ready))
		return -EAGAIN;

	switch (psp) {
	case POWER_SUPPLY_PROP_MANUFACTURER:
		val->strval = "Qualcomm";
		return 0;
	case POWER_SUPPLY_PROP_MODEL_NAME:
		val->strval = chip->name;
		return 0;
	case POWER_SUPPLY_PROP_CURRENT_MAX:
		/* Adapter capability, never the limit userspace programmed. */
		rc = smb_get_current_max(chip, &current_max);
		if (rc < 0)
			return rc;
		val->intval = current_max;
		return 0;
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
		return smb_get_configured_current_limit(chip, &val->intval);
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		return smb_get_current_now(chip, &val->intval);
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		rc = smb_get_iio_chan(chip, chip->usb_in_v_chan,
				      &val->intval);
		return rc;
	case POWER_SUPPLY_PROP_ONLINE:
		return smb_get_prop_usb_online(chip, &val->intval);
	case POWER_SUPPLY_PROP_STATUS:
		return smb_get_prop_status(chip, &val->intval);
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return smb_get_charge_behaviour(chip, &val->intval);
	case POWER_SUPPLY_PROP_HEALTH:
		return smb_get_prop_health(chip, &val->intval);
	case POWER_SUPPLY_PROP_USB_TYPE:
		return smb_get_usb_type(chip, &val->intval);
	default:
		dev_err(chip->dev, "invalid property: %d\n", psp);
		return -EINVAL;
	}
}

static int smb_set_property(struct power_supply *psy,
			    enum power_supply_property psp,
			     const union power_supply_propval *val)
{
	struct smb_chip *chip = power_supply_get_drvdata(psy);

	switch (psp) {
	case POWER_SUPPLY_PROP_CURRENT_MAX:
		/*
		 * Read-only: CURRENT_MAX reports the adapter capability.  If it
		 * accepted writes, the next read would return the written value
		 * as capability and userspace would ratchet its own limit down
		 * (PWR-X1).  INPUT_CURRENT_LIMIT is the writable knob.
		 */
		return -EINVAL;
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
		if (val->intval < 0)
			return -EINVAL;
		return smb_set_user_current_limit(chip, val->intval);
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return smb_set_charge_behaviour(chip, val->intval);
	default:
		dev_err(chip->dev, "No setter for property: %d\n", psp);
		return -EINVAL;
	}
}

static int smb_property_is_writable(struct power_supply *psy,
				    enum power_supply_property psp)
{
	switch (psp) {
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return 1;
	default:
		return 0;
	}
}

static irqreturn_t smb_handle_batt_overvoltage(int irq, void *data)
{
	struct smb_chip *chip = data;
	int ov;

	ov = smbx_bat_ov_status(chip);
	if (ov < 0) {
		dev_err(chip->dev, "Couldn't read battery OV status rc=%d\n", ov);
		return IRQ_HANDLED;
	}

	if (ov) {
		/* The hardware stops charging automatically */
		dev_err(chip->dev, "battery overvoltage detected\n");
	} else {
		/* Report the clearing edge so userspace can resume charging. */
		dev_info(chip->dev, "battery overvoltage cleared\n");
	}

	power_supply_changed(chip->chg_psy);

	return IRQ_HANDLED;
}

static irqreturn_t smb_handle_usb_plugin(int irq, void *data)
{
	struct smb_chip *chip = data;

	mutex_lock(&chip->icl_user_lock);
	chip->apsd_retries = 0;
	mutex_unlock(&chip->icl_user_lock);
	power_supply_changed(chip->chg_psy);

	mod_delayed_work(system_percpu_wq, &chip->status_change_work, 0);

	return IRQ_HANDLED;
}

static irqreturn_t smb_handle_usb_icl_change(int irq, void *data)
{
	struct smb_chip *chip = data;

	power_supply_changed(chip->chg_psy);

	return IRQ_HANDLED;
}

static irqreturn_t smb_handle_usb_source_change(int irq, void *data)
{
	struct smb_chip *chip = data;

	mod_delayed_work(system_percpu_wq, &chip->status_change_work, 0);

	return IRQ_HANDLED;
}

static void smb_external_power_changed(struct power_supply *psy)
{
	struct smb_chip *chip = power_supply_get_drvdata(psy);

	mod_delayed_work(system_percpu_wq, &chip->status_change_work, 0);
}

static const struct power_supply_desc smb_psy_desc = {
	.name = "qcom-smbx-charger",
	.type = POWER_SUPPLY_TYPE_USB,
	.charge_behaviours = BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO) |
			     BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE),
	.usb_types = BIT(POWER_SUPPLY_USB_TYPE_SDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_CDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_DCP) |
		     BIT(POWER_SUPPLY_USB_TYPE_C) |
		     BIT(POWER_SUPPLY_USB_TYPE_PD) |
		     BIT(POWER_SUPPLY_USB_TYPE_PD_DRP) |
		     BIT(POWER_SUPPLY_USB_TYPE_PD_PPS) |
		     BIT(POWER_SUPPLY_USB_TYPE_PD_SPR_AVS) |
		     BIT(POWER_SUPPLY_USB_TYPE_PD_PPS_SPR_AVS) |
		     BIT(POWER_SUPPLY_USB_TYPE_UNKNOWN),
	.properties = smb_properties,
	.num_properties = ARRAY_SIZE(smb_properties),
	.get_property = smb_get_property,
	.set_property = smb_set_property,
	.property_is_writeable = smb_property_is_writable,
	.external_power_changed = smb_external_power_changed,
};

/* SMB2 (pmi8998/pm660) init sequence, derived from the vendor driver */
static const struct smb_init_register smb2_init_seq[] = {
	{ .addr = AICL_RERUN_TIME_CFG, .mask = AICL_RERUN_TIME_MASK, .val = 0 },
	/*
	 * By default configure us as an upstream facing port
	 * FIXME: This will be handled by the type-c driver
	 */
	{ .addr = TYPE_C_INTRPT_ENB_SOFTWARE_CTRL,
	  .mask = TYPEC_POWER_ROLE_CMD_MASK | VCONN_EN_SRC_BIT |
		  VCONN_EN_VALUE_BIT,
	  .val = VCONN_EN_SRC_BIT },
	/*
	 * Disable Type-C factory mode and stay in Attached.SRC state when VCONN
	 * over-current happens
	 */
	{ .addr = TYPE_C_CFG,
	  .mask = FACTORY_MODE_DETECTION_EN_BIT | VCONN_OC_CFG_BIT,
	  .val = 0 },
	/* Configure VBUS for software control */
	{ .addr = OTG_CFG, .mask = OTG_EN_SRC_CFG_BIT, .val = 0 },
	/*
	 * Use VBAT to determine the recharge threshold when battery is full
	 * rather than the state of charge.
	 */
	{ .addr = FG_UPDATE_CFG_2_SEL,
	  .mask = SOC_LT_CHG_RECHARGE_THRESH_SEL_BIT |
		  VBT_LT_CHG_RECHARGE_THRESH_SEL_BIT,
	  .val = VBT_LT_CHG_RECHARGE_THRESH_SEL_BIT },
	/* Disable proprietary high-voltage negotiation. */
	{ .addr = USBIN_OPTIONS_1_CFG, .mask = HVDCP_EN_BIT, .val = 0 },
	/*
	 * Match downstream defaults
	 * CHG_EN_SRC_BIT - charger enable is controlled by software
	 * CHG_EN_POLARITY_BIT - polarity of charge enable pin when in HW control
	 *                       pulled low on OnePlus 6 and SHIFT6mq
	 * PRETOFAST_TRANSITION_CFG_BIT -
	 * BAT_OV_ECC_BIT -
	 * I_TERM_BIT - Current termination ?? 0 = enabled
	 * AUTO_RECHG_BIT - Enable automatic recharge when battery is full
	 *                  0 = enabled
	 * EN_ANALOG_DROP_IN_VBATT_BIT
	 * CHARGER_INHIBIT_BIT - Inhibit charging based on battery voltage
	 *                       instead of ??
	 */
	{ .addr = SMB2_CHGR_CFG2,
	  .mask = CHG_EN_SRC_BIT | CHG_EN_POLARITY_BIT |
		  PRETOFAST_TRANSITION_CFG_BIT | BAT_OV_ECC_BIT | I_TERM_BIT |
		  AUTO_RECHG_BIT | EN_ANALOG_DROP_IN_VBATT_BIT |
		  CHARGER_INHIBIT_BIT,
	  .val = CHARGER_INHIBIT_BIT },
	/* STAT pin software override, match downstream. Parallel charging? */
	{ .addr = STAT_CFG,
	  .mask = STAT_SW_OVERRIDE_CFG_BIT,
	  .val = STAT_SW_OVERRIDE_CFG_BIT },
	/* Set the default SDP charger type to a 500ma USB 2.0 port */
	{ .addr = USBIN_ICL_OPTIONS,
	  .mask = USB51_MODE_BIT | USBIN_MODE_CHG_BIT,
	  .val = USB51_MODE_BIT },
	/* Disable watchdog */
	{ .addr = SNARL_BARK_BITE_WD_CFG, .mask = 0xff, .val = 0 },
	{ .addr = WD_CFG,
	  .mask = SMB_WATCHDOG_ENABLE_MASK,
	  .val = 0 },
	/* These bits aren't documented anywhere */
	{ .addr = USBIN_5V_AICL_THRESHOLD_CFG,
	  .mask = USBIN_5V_AICL_THRESHOLD_CFG_MASK,
	  .val = 0x3 },
	{ .addr = USBIN_CONT_AICL_THRESHOLD_CFG,
	  .mask = USBIN_CONT_AICL_THRESHOLD_CFG_MASK,
	  .val = 0x3 },
	/*
	 * Enable Automatic Input Current Limit, this will slowly ramp up the current
	 * When connected to a wall charger, and automatically stop when it detects
	 * the charger current limit (voltage drop?) or it reaches the programmed limit.
	 */
	{ .addr = USBIN_AICL_OPTIONS_CFG,
	  .mask = USBIN_AICL_START_AT_MAX_BIT | USBIN_AICL_ADC_EN_BIT |
		  USBIN_AICL_EN_BIT | SUSPEND_ON_COLLAPSE_USBIN_BIT |
		  USBIN_HV_COLLAPSE_RESPONSE_BIT |
		  USBIN_LV_COLLAPSE_RESPONSE_BIT,
	  .val = USBIN_HV_COLLAPSE_RESPONSE_BIT |
		 USBIN_LV_COLLAPSE_RESPONSE_BIT | USBIN_AICL_EN_BIT },
	/*
	 * Set pre charge current to default, the OnePlus 6 bootloader
	 * sets this very conservatively.
	 */
	{ .addr = PRE_CHARGE_CURRENT_CFG,
	  .mask = PRE_CHARGE_CURRENT_SETTING_MASK,
	  /* 20 * 25 mA step = 500 mA */
	  .val = 20 },
};

/*
 * SMB5 (pm8150b/pm7250b) init sequence, derived from the vendor driver
 * for the lmi charger bring-up.
 */
static const struct smb_init_register smb5_init_seq[] = {
	/* Keep input suspended until a source limit has been programmed. */
	{ .addr = USBIN_CMD_IL, .mask = USBIN_SUSPEND_BIT, .val = USBIN_SUSPEND_BIT },
	{ .addr = SMB5_TYPE_C_EXIT_STATE_CFG,
	  .mask = SMB5_SEL_SRC_UPPER_REF_BIT,
	  .val = SMB5_SEL_SRC_UPPER_REF_BIT },
	/*
	 * Disable Type-C factory mode and stay in Attached.SRC state when
	 * VCONN over-current happens.
	 */
	{ .addr = TYPE_C_CFG,
	  .mask = APSD_START_ON_CC_BIT,
	  .val = 0 },
	{ .addr = SMB5_TYPE_C_DEBUG_ACCESS_SINK,
	  .mask = SMB5_TYPEC_DEBUG_ACCESS_SINK_MASK,
	  .val = 0x17 },
	/* Configure VBUS for software control */
	{ .addr = OTG_CFG, .mask = OTG_EN_SRC_CFG_BIT, .val = 0 },
	/*
	 * SMB5 selects SOC-based recharge in bits 2:1, with voltage-based
	 * charge inhibit enabled. Preserve the other, undocumented CFG2 bits.
	 * Charging is controlled directly through CHARGING_ENABLE_CMD.
	 */
	{ .addr = SMB5_CHGR_CFG2,
	  .mask = SMB5_RECHG_MASK | SMB5_CHARGER_INHIBIT_BIT,
	  .val = SMB5_SOC_BASED_RECHG_MASK | SMB5_CHARGER_INHIBIT_BIT },
	/* Recharge below approximately 98% SOC, using one sample as downstream. */
	{ .addr = SMB5_CHARGE_RCHG_SOC_THRESHOLD_CFG,
	  .mask = SMB5_CHARGE_RCHG_SOC_THRESHOLD_MASK,
	  .val = 250 },
	{ .addr = SMB5_NO_SAMPLE_TERM_RCHG_CFG,
	  .mask = SMB5_NO_OF_SAMPLE_FOR_RCHG_MASK,
	  .val = 0 },
	/* Enable BC1.2 automatic source detection */
	{ .addr = USBIN_OPTIONS_1_CFG,
	  .mask = AUTO_SRC_DETECT_BIT,
	  .val = AUTO_SRC_DETECT_BIT },
	/* Set the default SDP charger type to a 500mA USB 2.0 port */
	{ .addr = USBIN_ICL_OPTIONS,
	  .mask = USBIN_MODE_CHG_BIT,
	  .val = USBIN_MODE_CHG_BIT },
	{ .addr = CMD_ICL_OVERRIDE,
	  .mask = ICL_OVERRIDE_BIT,
	  .val = 0 },
	{ .addr = USBIN_LOAD_CFG,
	  .mask = ICL_OVERRIDE_AFTER_APSD_BIT,
	  .val = 0 },
	/* Disable watchdog */
	{ .addr = SNARL_BARK_BITE_WD_CFG, .mask = 0xff, .val = 0 },
	{ .addr = WD_CFG,
	  .mask = SMB_WATCHDOG_ENABLE_MASK,
	  .val = 0 },
	/*
	 * Enable Automatic Input Current Limit: ramp the input current up
	 * on a wall charger and back off on collapse, and rerun the
	 * measurement periodically.
	 */
	{ .addr = USBIN_AICL_OPTIONS_CFG,
	  .mask = USBIN_AICL_RERUN_EN_BIT | USBIN_AICL_ADC_EN_BIT |
		  USBIN_AICL_EN_BIT | SUSPEND_ON_COLLAPSE_USBIN_BIT,
	  .val = USBIN_AICL_RERUN_EN_BIT | USBIN_AICL_ADC_EN_BIT |
		 USBIN_AICL_EN_BIT | SUSPEND_ON_COLLAPSE_USBIN_BIT },
};

static const struct smb_variant pmi8998_variant = {
	.name = "pmi8998",
	.gen = SMB2,
	.icl_step_ua = 25000,
	.icl_max_ua = 4800000,
	.fcc_default_ua = 1000000,
	.fcc_min_ua = 25000,
	.fcc_max_ua = 4500000,
	.fcc_step_ua = 25000,
	.init_seq = smb2_init_seq,
	.init_seq_len = ARRAY_SIZE(smb2_init_seq),
};

static const struct smb_variant pm660_variant = {
	.name = "pm660",
	.gen = SMB2,
	.icl_step_ua = 25000,
	.icl_max_ua = 4800000,
	.fcc_default_ua = 1000000,
	.fcc_min_ua = 25000,
	.fcc_max_ua = 4500000,
	.fcc_step_ua = 25000,
	.init_seq = smb2_init_seq,
	.init_seq_len = ARRAY_SIZE(smb2_init_seq),
};

static const struct smb_variant pm8150b_variant = {
	.name = "pm8150b",
	.gen = SMB5,
	.icl_step_ua = 50000,
	.icl_max_ua = 5000000,
	.fcc_default_ua = 1950000,
	.fcc_min_ua = 50000,
	.fcc_max_ua = 8000000,
	.fcc_step_ua = 50000,
	.init_seq = smb5_init_seq,
	.init_seq_len = ARRAY_SIZE(smb5_init_seq),
};

static const struct smb_variant pm7250b_variant = {
	.name = "pm7250b",
	.gen = SMB5,
	.icl_step_ua = 50000,
	.icl_max_ua = 5000000,
	.fcc_default_ua = 1950000,
	.fcc_min_ua = 50000,
	.fcc_max_ua = 8000000,
	.fcc_step_ua = 50000,
	.init_seq = smb5_init_seq,
	.init_seq_len = ARRAY_SIZE(smb5_init_seq),
};

static int smb_init_hw(struct smb_chip *chip,
		       const struct smb_init_register *init_seq,
		       size_t init_seq_len)
{
	int rc, i;

	for (i = 0; i < init_seq_len; i++) {
		dev_dbg(chip->dev, "%d: Writing 0x%02x to 0x%02x\n", i,
			init_seq[i].val, init_seq[i].addr);
		rc = regmap_update_bits(chip->regmap,
					chip->base + init_seq[i].addr,
					init_seq[i].mask,
					init_seq[i].val);
		if (rc < 0)
			return dev_err_probe(chip->dev, rc,
					     "%s: init command %d failed\n",
					     __func__, i);
	}

	return 0;
}

static int smb_set_fast_charge_current(struct smb_chip *chip, int pack_ua)
{
	const struct smb_variant *variant = chip->variant;
	unsigned int limit_ua = variant->fcc_default_ua;
	unsigned int raw;
	int rc;

	if (device_property_present(chip->dev,
				    "qcom,fast-charge-current-max-microamp")) {
		rc = device_property_read_u32(chip->dev,
				"qcom,fast-charge-current-max-microamp", &limit_ua);
		if (rc)
			return rc;
	}

	if (!pack_ua)
		return -EINVAL;
	if (pack_ua > 0)
		limit_ua = min_t(unsigned int, limit_ua, pack_ua);
	else
		/* Missing battery data must never raise the variant default. */
		limit_ua = min(limit_ua, variant->fcc_default_ua);

	limit_ua = min(limit_ua, variant->fcc_max_ua);
	limit_ua = rounddown(limit_ua, variant->fcc_step_ua);
	if (limit_ua < variant->fcc_min_ua)
		return -EINVAL;
	raw = limit_ua / variant->fcc_step_ua;
	if (raw > FAST_CHARGE_CURRENT_SETTING_MASK)
		return -EINVAL;

	return regmap_write(chip->regmap, chip->base + FAST_CHARGE_CURRENT_CFG, raw);
}

/*
 * The DT property follows the vendor battery-profile order: cold, then hot.
 * The register stores hot first and cold second. NTC ADC codes decrease as
 * temperature rises, so a narrower window raises the hot code and lowers the
 * cold code.
 *
 * Return 0 when the requested window is a safe narrowing, 1 when the firmware
 * window is already inside the requested window, and an error when neither
 * window contains the other. The caller must never widen a firmware limit.
 */
static int smb5_validate_jeita_window(u16 inherited_hot, u16 inherited_cold,
				      const u32 requested[2])
{
	u32 requested_cold = requested[0];
	u32 requested_hot = requested[1];

	if (!inherited_hot || inherited_cold == U16_MAX ||
	    inherited_hot >= inherited_cold || requested_hot > U16_MAX ||
	    requested_cold > U16_MAX || !requested_hot ||
	    requested_cold == U16_MAX || requested_hot >= requested_cold)
		return -EINVAL;

	if (requested_hot == inherited_hot && requested_cold == inherited_cold)
		return 1;

	if (requested_hot >= inherited_hot && requested_cold <= inherited_cold)
		return 0;

	if (inherited_hot >= requested_hot && inherited_cold <= requested_cold)
		return 1;

	return -ERANGE;
}

static int smb_check_charge_config(struct smb_chip *chip)
{
	u8 thresholds[4];
	u8 verify[4];
	u32 requested[2];
	unsigned int val, hot, cold;
	int threshold_action;
	bool configure_thresholds;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + WD_CFG, &val);
	if (rc)
		return rc;
	if (val & SMB_WATCHDOG_ENABLE_MASK)
		return dev_err_probe(chip->dev, -EINVAL, "Charger watchdog is still enabled\n");

	rc = regmap_read(chip->regmap, chip->base + FLOAT_VOLTAGE_CFG, &val);
	if (rc)
		return rc;
	if ((chip->gen == SMB2 && val > 191) ||
	    (chip->gen == SMB5 && val > 119))
		return dev_err_probe(chip->dev, -EINVAL, "Invalid float voltage configuration\n");

	/* Keep the pack-specific firmware settings; never invent thresholds. */
	rc = regmap_read(chip->regmap, chip->base + JEITA_EN_CFG, &val);
	if (rc)
		return rc;
	if (chip->gen == SMB2) {
		if (device_property_present(chip->dev,
					    SMB5_JEITA_HARD_THRESHOLD_PROPERTY))
			return dev_err_probe(chip->dev, -EINVAL,
					     "SMB2 does not support SMB5 hard JEITA thresholds\n");

		/* SMB2 receives its hard temperature-limit state from the FG. */
		if (!(val & JEITA_EN_HARDLIMIT_BIT))
			return dev_err_probe(chip->dev, -EINVAL,
					     "Battery hard temperature limits are disabled\n");
	} else {
		/* SMB5 hard limits are independent of the soft compensation bits. */
		if (!(val & JEITA_EN_HARDLIMIT_BIT))
			return dev_err_probe(chip->dev, -EINVAL,
					     "Battery hard temperature limits are disabled\n");

		rc = regmap_bulk_read(chip->regmap,
				      chip->base + SMB5_JEITA_HARD_THRESHOLD_CFG,
				      thresholds, sizeof(thresholds));
		if (rc)
			return rc;
		hot = get_unaligned_be16(thresholds);
		cold = get_unaligned_be16(thresholds + 2);
		/* An NTC thermistor's code decreases as temperature rises. */
		if (!hot || cold == 0xffff || hot >= cold)
			return dev_err_probe(chip->dev, -EINVAL,
					     "Invalid battery hard temperature thresholds\n");

		configure_thresholds = device_property_present(chip->dev,
							       SMB5_JEITA_HARD_THRESHOLD_PROPERTY);
		if (configure_thresholds) {
			rc = device_property_read_u32_array(chip->dev,
							    SMB5_JEITA_HARD_THRESHOLD_PROPERTY,
					requested, ARRAY_SIZE(requested));
			if (rc)
				return dev_err_probe(chip->dev, rc,
						     "Couldn't read hard JEITA thresholds\n");

			threshold_action = smb5_validate_jeita_window(hot, cold, requested);
			if (threshold_action < 0)
				return dev_err_probe(chip->dev, threshold_action,
						     "Unsafe hard JEITA threshold window\n");

			if (threshold_action == 0) {
				/* Charging remains disabled until the full write verifies. */
				put_unaligned_be16(requested[1], thresholds);
				put_unaligned_be16(requested[0], thresholds + 2);
				rc = regmap_bulk_write(chip->regmap,
						       chip->base + SMB5_JEITA_HARD_THRESHOLD_CFG,
						       thresholds, sizeof(thresholds));
				if (rc)
					return dev_err_probe(chip->dev, rc,
							     "Couldn't program hard JEITA thresholds\n");

				rc = regmap_bulk_read(chip->regmap,
						      chip->base + SMB5_JEITA_HARD_THRESHOLD_CFG,
						      verify, sizeof(verify));
				if (rc)
					return dev_err_probe(chip->dev, rc,
							     "Couldn't verify hard JEITA thresholds\n");

				if (get_unaligned_be16(verify) != requested[1] ||
				    get_unaligned_be16(verify + 2) != requested[0])
					return dev_err_probe(chip->dev, -EIO,
							     "Hard JEITA threshold readback mismatch\n");

				dev_info(chip->dev,
					 "Programmed hard JEITA thresholds cold=0x%04x hot=0x%04x\n",
					 requested[0], requested[1]);
			} else {
				dev_info(chip->dev,
					 "Keeping narrower firmware hard JEITA thresholds hot=0x%04x cold=0x%04x\n",
					 hot, cold);
			}
		}
	}

	dev_dbg(chip->dev, "Inherited JEITA configuration: 0x%02x\n", val);
	return 0;
}

static void smb_disable_charging(void *data)
{
	struct smb_chip *chip = data;
	int rc;

	/*
	 * If probe fails after the hardware has been enabled (or the driver
	 * is unbound), leave the charger in a safe state instead of letting
	 * it continue with a partially configured current limit.
	 *
	 * A probe rollback is already reported by the failing step, so only
	 * the unbind path is worth a message: without it, removing the driver
	 * silently stops charging.
	 */
	if (chip->probe_done)
		dev_info(chip->dev, "unbinding, disabling charging\n");

	rc = regmap_update_bits(chip->regmap, chip->base + CHARGING_ENABLE_CMD,
				CHARGING_ENABLE_CMD_BIT, 0);
	if (rc)
		dev_err(chip->dev, "Failed to disable charging: %d\n", rc);
}

static void smb5_release_usb_input(void *data)
{
	struct smb_chip *chip = data;
	int rc;

	rc = regmap_update_bits(chip->regmap, chip->base + USBIN_CMD_IL,
				USBIN_SUSPEND_BIT, USBIN_SUSPEND_BIT);
	if (rc) {
		dev_err(chip->dev, "Failed to suspend USB input: %d\n", rc);
		return;
	}

	rc = regmap_update_bits(chip->regmap, chip->base + CMD_ICL_OVERRIDE,
				ICL_OVERRIDE_BIT, 0);
	if (rc)
		dev_err(chip->dev, "Failed to clear ICL override: %d\n", rc);
	rc = regmap_update_bits(chip->regmap, chip->base + USBIN_LOAD_CFG,
				ICL_OVERRIDE_AFTER_APSD_BIT, 0);
	if (rc)
		dev_err(chip->dev, "Failed to clear post-APSD ICL override: %d\n", rc);
}

static int smb_init_irq(struct smb_chip *chip, int *irq, const char *name,
			irqreturn_t (*handler)(int irq, void *data), bool optional)
{
	int irqnum;
	int rc;

	irqnum = platform_get_irq_byname_optional(to_platform_device(chip->dev), name);
	if (irqnum == -ENXIO && optional)
		return 0;
	if (irqnum < 0)
		return dev_err_probe(chip->dev, irqnum, "Couldn't get irq %s\n", name);

	rc = devm_request_threaded_irq(chip->dev, irqnum, NULL, handler,
				       IRQF_ONESHOT, name, chip);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc, "Couldn't request irq %s\n",
				     name);

	if (irq)
		*irq = irqnum;

	return 0;
}

static int smb_probe(struct platform_device *pdev)
{
	const struct smb_variant *variant;
	struct power_supply_config supply_config = {};
	struct power_supply_desc *desc;
	struct power_supply_battery_info *batt_info;
	struct smb_chip *chip;
	int charge_max_ua = -EINVAL, vmax = -EINVAL;
	int current_ua, rc, irq;

	chip = devm_kzalloc(&pdev->dev, sizeof(*chip), GFP_KERNEL);
	if (!chip)
		return -ENOMEM;

	chip->dev = &pdev->dev;
	chip->name = pdev->name;

	chip->regmap = dev_get_regmap(pdev->dev.parent, NULL);
	if (!chip->regmap)
		return dev_err_probe(chip->dev, -ENODEV,
				     "failed to locate the regmap\n");

	rc = device_property_read_u32(chip->dev, "reg", &chip->base);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc,
				     "Couldn't read base address\n");

	variant = device_get_match_data(chip->dev);
	if (!variant)
		return dev_err_probe(chip->dev, -ENODEV,
				     "missing charger variant data\n");

	chip->gen = variant->gen;
	chip->icl_step_ua = variant->icl_step_ua;
	chip->icl_max_ua = variant->icl_max_ua;
	chip->variant = variant;
	mutex_init(&chip->icl_user_lock);

	/*
	 * Acquire both mandatory channels before taking control of charging.
	 * The IIO provider may defer probe while firmware still owns the charger.
	 */
	chip->usb_in_v_chan = devm_iio_channel_get(chip->dev, "usbin_v");
	if (IS_ERR(chip->usb_in_v_chan))
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_v_chan),
				     "Couldn't get usbin_v IIO channel\n");

	chip->usb_in_i_chan = devm_iio_channel_get(chip->dev, "usbin_i");
	if (IS_ERR(chip->usb_in_i_chan))
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_i_chan),
				     "Couldn't get usbin_i IIO channel\n");

	rc = devm_add_action_or_reset(chip->dev, smb_disable_charging, chip);
	if (rc)
		return rc;
	rc = regmap_update_bits(chip->regmap, chip->base + CHARGING_ENABLE_CMD,
				CHARGING_ENABLE_CMD_BIT, 0);
	if (rc)
		return dev_err_probe(chip->dev, rc, "Couldn't disable charging\n");
	/* Only SMB2 selects between pin and command control in CFG2. */
	if (chip->gen == SMB2) {
		rc = regmap_update_bits(chip->regmap, chip->base + SMB2_CHGR_CFG2,
					CHG_EN_SRC_BIT, 0);
		if (rc)
			return dev_err_probe(chip->dev, rc,
					     "Couldn't select software charge control\n");
	}

	if (chip->gen == SMB5) {
		rc = devm_add_action_or_reset(chip->dev, smb5_release_usb_input, chip);
		if (rc)
			return rc;
	}

	rc = smb_init_hw(chip, variant->init_seq, variant->init_seq_len);
	if (rc < 0)
		return rc;

	supply_config.drv_data = chip;
	supply_config.fwnode = dev_fwnode(&pdev->dev);

	desc = devm_kzalloc(chip->dev, sizeof(smb_psy_desc), GFP_KERNEL);
	if (!desc)
		return -ENOMEM;
	memcpy(desc, &smb_psy_desc, sizeof(smb_psy_desc));
	desc->name = devm_kasprintf(chip->dev, GFP_KERNEL, "%s-charger",
				    variant->name);
	if (!desc->name)
		return -ENOMEM;

	/*
	 * Initialise the work before userspace can see the power supply.  This
	 * is the only INIT_DELAYED_WORK() for it: devm_delayed_work_autocancel()
	 * would initialise it a second time and drop a work item queued in
	 * between, so only the disable action is registered below.
	 */
	INIT_DELAYED_WORK(&chip->status_change_work, smb_status_change_work);

	chip->chg_psy =
		devm_power_supply_register(chip->dev, desc, &supply_config);
	if (IS_ERR(chip->chg_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->chg_psy),
				     "failed to register power supply\n");

	/*
	 * Disable and drain work before unregistering the supply.  A mere
	 * cancel would let a still-running sysfs writer queue it again.
	 */
	rc = devm_add_action_or_reset(chip->dev,
				      smb_disable_status_change_work, chip);
	if (rc)
		return dev_err_probe(chip->dev, rc,
				     "Failed to register status change work cleanup\n");

	/* Only probe consumes battery metadata; copy the two limits and free it. */
	rc = power_supply_get_battery_info(chip->chg_psy, &batt_info);
	if (rc) {
		if (rc != -ENODEV && rc != -ENOENT)
			return dev_err_probe(chip->dev, rc,
					     "failed to read battery info\n");

		dev_warn(chip->dev,
			 "no battery info; using default charge current limit\n");
	} else {
		charge_max_ua = batt_info->constant_charge_current_max_ua;
		vmax = batt_info->constant_charge_voltage_max_uv;
		if (vmax < 0)
			vmax = batt_info->voltage_max_design_uv;
		power_supply_put_battery_info(chip->chg_psy, batt_info);
	}

	/* A missing voltage limit leaves the bootloader's float voltage intact. */
	if (vmax < 0) {
		dev_warn(chip->dev,
			 "no battery float voltage; keeping bootloader setting\n");
	} else {
		rc = smb_set_float_voltage(chip, vmax);
		if (rc < 0)
			return dev_err_probe(chip->dev, rc, "Couldn't set vbat max\n");
	}

	rc = smb_set_fast_charge_current(chip, charge_max_ua);
	if (rc)
		return dev_err_probe(chip->dev, rc, "Couldn't set fast charge current limit\n");

	rc = smb_check_charge_config(chip);
	if (rc)
		return dev_err_probe(chip->dev, rc, "Unsafe charger configuration\n");

	rc = smb_init_irq(chip, &irq, "bat-ov", smb_handle_batt_overvoltage, false);
	if (rc < 0)
		return rc;

	rc = smb_init_irq(chip, &chip->cable_irq, "usb-plugin",
			  smb_handle_usb_plugin, false);
	if (rc < 0)
		return rc;

	rc = smb_init_irq(chip, &irq, "usbin-icl-change",
			  smb_handle_usb_icl_change, false);
	if (rc < 0)
		return rc;

	rc = smb_init_irq(chip, &chip->apsd_irq, "usbin-src-change",
			  smb_handle_usb_source_change, true);
	if (rc < 0)
		return rc;

	/*
	 * No "wdog-bark" handler: both init sequences disable the charger
	 * watchdog, so the interrupt could never fire and the old handler only
	 * wrote a pet command for a watchdog that was never armed (PWR-05).
	 * The DT interrupt entry stays harmless and can be dropped separately.
	 */

	devm_device_init_wakeup(chip->dev);

	rc = devm_pm_set_wake_irq(chip->dev, chip->cable_irq);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc, "Couldn't set wake irq\n");

	rc = regmap_write_bits(chip->regmap, chip->base + AICL_RERUN_TIME_CFG,
			       AICL_RERUN_TIME_MASK, AICL_RERUN_TIME_3S);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc,
				     "Couldn't write AICL rerun time\n");

	/* Publish readiness only after limits and protections are in place. */
	mutex_lock(&chip->icl_user_lock);
	rc = smb_get_current_max(chip, &current_ua);
	if (!rc)
		rc = smb_set_current_limit(chip, current_ua);
	if (!rc)
		rc = regmap_update_bits(chip->regmap,
					chip->base + CHARGING_ENABLE_CMD,
					CHARGING_ENABLE_CMD_BIT, CHARGING_ENABLE_CMD_BIT);
	if (!rc) {
		/* Publish charger setup to the acquire in smb_get_property(). */
		smp_store_release(&chip->ready, true);
	}
	mutex_unlock(&chip->icl_user_lock);
	if (rc)
		return dev_err_probe(chip->dev, rc, "Couldn't enable configured charger\n");

	/* Initialise charger state */
	schedule_delayed_work(&chip->status_change_work, 0);

	chip->probe_done = true;

	return 0;
}

static const struct of_device_id smb_match_id_table[] = {
	{ .compatible = "qcom,pmi8998-charger", .data = &pmi8998_variant },
	{ .compatible = "qcom,pm660-charger", .data = &pm660_variant },
	{ .compatible = "qcom,pm7250b-charger", .data = &pm7250b_variant },
	{ .compatible = "qcom,pm8150b-charger", .data = &pm8150b_variant },
	{ /* sentinal */ }
};
MODULE_DEVICE_TABLE(of, smb_match_id_table);

static struct platform_driver qcom_spmi_smb = {
	.probe = smb_probe,
	.driver = {
		.name = "qcom-smbx-charger",
		.of_match_table = smb_match_id_table,
		},
};

module_platform_driver(qcom_spmi_smb);

MODULE_AUTHOR("Casey Connolly <casey.connolly@linaro.org>");
MODULE_DESCRIPTION("Qualcomm SMB2/SMB5 Switch-Mode Battery Charger Driver");
MODULE_IMPORT_NS("IIO_CONSUMER");
MODULE_LICENSE("GPL");
