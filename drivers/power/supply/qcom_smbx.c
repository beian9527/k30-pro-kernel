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
#include <linux/devm-helpers.h>
#include <linux/iio/consumer.h>
#include <linux/interrupt.h>
#include <linux/kernel.h>
#include <linux/minmax.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeirq.h>
#include <linux/of.h>
#include <linux/power_supply.h>
#include <linux/regmap.h>
#include <linux/types.h>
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

#define SMB_ICL_STATUS(chip)		(SMB_STATUS_BLOCK_OFFSET(chip) + 0x07)
#define SMB_POWER_PATH_STATUS(chip)	(SMB_STATUS_BLOCK_OFFSET(chip) + 0x0B)

/* clang-format off */
#define BATTERY_CHARGER_STATUS_1			0x06
#define BVR_INITIAL_RAMP_BIT				BIT(7)
#define CC_SOFT_TERMINATE_BIT				BIT(6)
#define STEP_CHARGING_STATUS_SHIFT			3
#define STEP_CHARGING_STATUS_MASK			GENMASK(5, 3)
#define BATTERY_CHARGER_STATUS_MASK			GENMASK(2, 0)

#define BATTERY_CHARGER_STATUS_2			0x07
#define INPUT_CURRENT_LIMITED_BIT			BIT(7)
#define CHARGER_ERROR_STATUS_SFT_EXPIRE_BIT		BIT(6)
#define CHARGER_ERROR_STATUS_BAT_OV_BIT			BIT(5)
#define CHARGER_ERROR_STATUS_BAT_TERM_MISSING_BIT	BIT(4)
#define BAT_TEMP_STATUS_MASK				GENMASK(3, 0)
#define BAT_TEMP_STATUS_SOFT_LIMIT_MASK			GENMASK(3, 2)
#define BAT_TEMP_STATUS_HOT_SOFT_LIMIT_BIT		BIT(3)
#define BAT_TEMP_STATUS_COLD_SOFT_LIMIT_BIT		BIT(2)
#define BAT_TEMP_STATUS_TOO_HOT_BIT			BIT(1)
#define BAT_TEMP_STATUS_TOO_COLD_BIT			BIT(0)

#define BATTERY_CHARGER_STATUS_4			0x0A
#define CHARGE_CURRENT_POST_JEITA_MASK			GENMASK(7, 0)

#define BATTERY_CHARGER_STATUS_7			0x0D
#define ENABLE_TRICKLE_BIT				BIT(7)
#define ENABLE_PRE_CHARGING_BIT				BIT(6)
#define ENABLE_FAST_CHARGING_BIT			BIT(5)
#define ENABLE_FULLON_MODE_BIT				BIT(4)
#define TOO_COLD_ADC_BIT				BIT(3)
#define TOO_HOT_ADC_BIT					BIT(2)
#define HOT_SL_ADC_BIT					BIT(1)
#define COLD_SL_ADC_BIT					BIT(0)

/*
 * BATTERY_CHARGER_STATUS_7 doubles as the SMB5 battery status register:
 * bit 1 is its battery-overvoltage flag and bits 5:2 carry its JEITA
 * temperature state.
 */
#define SMB5_CHARGER_ERROR_STATUS_BAT_OV_BIT		BIT(1)
#define SMB5_BAT_TEMP_STATUS_HOT_SOFT_BIT		BIT(5)
#define SMB5_BAT_TEMP_STATUS_COLD_SOFT_BIT		BIT(4)
#define SMB5_BAT_TEMP_STATUS_TOO_HOT_BIT		BIT(3)
#define SMB5_BAT_TEMP_STATUS_TOO_COLD_BIT		BIT(2)

#define CHARGING_ENABLE_CMD				0x42
#define CHARGING_ENABLE_CMD_BIT				BIT(0)

#define CHGR_CFG2					0x51
#define CHG_EN_SRC_BIT					BIT(7)
#define CHG_EN_POLARITY_BIT				BIT(6)
#define PRETOFAST_TRANSITION_CFG_BIT			BIT(5)
#define BAT_OV_ECC_BIT					BIT(4)
#define I_TERM_BIT					BIT(3)
#define AUTO_RECHG_BIT					BIT(2)
#define EN_ANALOG_DROP_IN_VBATT_BIT			BIT(1)
#define CHARGER_INHIBIT_BIT				BIT(0)

#define PRE_CHARGE_CURRENT_CFG				0x60
#define PRE_CHARGE_CURRENT_SETTING_MASK			GENMASK(5, 0)

#define FAST_CHARGE_CURRENT_CFG				0x61
#define FAST_CHARGE_CURRENT_SETTING_MASK		GENMASK(7, 0)

#define FLOAT_VOLTAGE_CFG				0x70
#define FLOAT_VOLTAGE_SETTING_MASK			GENMASK(7, 0)

/* SMB2 only: recharge threshold source selection */
#define FG_UPDATE_CFG_2_SEL				0x7D
#define SOC_LT_OTG_THRESH_SEL_BIT			BIT(3)
#define SOC_LT_CHG_RECHARGE_THRESH_SEL_BIT		BIT(2)
#define VBT_LT_CHG_RECHARGE_THRESH_SEL_BIT		BIT(1)
#define IBT_LT_CHG_TERM_THRESH_SEL_BIT			BIT(0)

/* SMB5 only: recharge threshold, 8-bit code (250 ~= 98% SOC) */
#define SMB5_CHARGE_RCHG_SOC_THRESHOLD_CFG		0x7D
#define SMB5_CHARGE_RCHG_SOC_THRESHOLD_MASK		GENMASK(7, 0)

#define JEITA_EN_CFG					0x90
#define JEITA_EN_HARDLIMIT_BIT				BIT(4)
#define JEITA_EN_HOT_SL_FCV_BIT				BIT(3)
#define JEITA_EN_COLD_SL_FCV_BIT			BIT(2)
#define JEITA_EN_HOT_SL_CCC_BIT				BIT(1)
#define JEITA_EN_COLD_SL_CCC_BIT			BIT(0)

#define INT_RT_STS					0x310
#define TYPE_C_CHANGE_RT_STS_BIT			BIT(7)
#define USBIN_ICL_CHANGE_RT_STS_BIT			BIT(6)
#define USBIN_SOURCE_CHANGE_RT_STS_BIT			BIT(5)
#define USBIN_PLUGIN_RT_STS_BIT				BIT(4)
#define USBIN_OV_RT_STS_BIT				BIT(3)
#define USBIN_UV_RT_STS_BIT				BIT(2)
#define USBIN_LT_3P6V_RT_STS_BIT			BIT(1)
#define USBIN_COLLAPSE_RT_STS_BIT			BIT(0)

#define OTG_CFG						0x153
#define OTG_RESERVED_MASK				GENMASK(7, 6)
#define DIS_OTG_ON_TLIM_BIT				BIT(5)
#define QUICKSTART_OTG_FASTROLESWAP_BIT			BIT(4)
#define INCREASE_DFP_TIME_BIT				BIT(3)
#define ENABLE_OTG_IN_DEBUG_MODE_BIT			BIT(2)
#define OTG_EN_SRC_CFG_BIT				BIT(1)
#define CONCURRENT_MODE_CFG_BIT				BIT(0)

#define OTG_ENG_OTG_CFG					0x1C0
#define ENG_BUCKBOOST_HALT1_8_MODE_BIT			BIT(0)

#define APSD_STATUS					0x307
#define APSD_STATUS_7_BIT				BIT(7)
#define HVDCP_CHECK_TIMEOUT_BIT				BIT(6)
#define SLOW_PLUGIN_TIMEOUT_BIT				BIT(5)
#define ENUMERATION_DONE_BIT				BIT(4)
#define VADP_CHANGE_DONE_AFTER_AUTH_BIT			BIT(3)
#define QC_AUTH_DONE_STATUS_BIT				BIT(2)
#define QC_CHARGER_BIT					BIT(1)
#define APSD_DTC_STATUS_DONE_BIT			BIT(0)

#define APSD_RESULT_STATUS				0x308
#define ICL_OVERRIDE_LATCH_BIT				BIT(7)
#define APSD_RESULT_STATUS_MASK				GENMASK(6, 0)
#define QC_3P0_BIT					BIT(6)
#define QC_2P0_BIT					BIT(5)
#define FLOAT_CHARGER_BIT				BIT(4)
#define DCP_CHARGER_BIT					BIT(3)
#define CDP_CHARGER_BIT					BIT(2)
#define OCP_CHARGER_BIT					BIT(1)
#define SDP_CHARGER_BIT					BIT(0)

#define TYPE_C_STATUS_1					0x30B
#define UFP_TYPEC_MASK					GENMASK(7, 5)
#define UFP_TYPEC_RDSTD_BIT				BIT(7)
#define UFP_TYPEC_RD1P5_BIT				BIT(6)
#define UFP_TYPEC_RD3P0_BIT				BIT(5)
#define UFP_TYPEC_FMB_255K_BIT				BIT(4)
#define UFP_TYPEC_FMB_301K_BIT				BIT(3)
#define UFP_TYPEC_FMB_523K_BIT				BIT(2)
#define UFP_TYPEC_FMB_619K_BIT				BIT(1)
#define UFP_TYPEC_OPEN_OPEN_BIT				BIT(0)

#define TYPE_C_STATUS_2					0x30C
#define DFP_RA_OPEN_BIT					BIT(7)
#define TIMER_STAGE_BIT					BIT(6)
#define EXIT_UFP_MODE_BIT				BIT(5)
#define EXIT_DFP_MODE_BIT				BIT(4)
#define DFP_TYPEC_MASK					GENMASK(3, 0)
#define DFP_RD_OPEN_BIT					BIT(3)
#define DFP_RD_RA_VCONN_BIT				BIT(2)
#define DFP_RD_RD_BIT					BIT(1)
#define DFP_RA_RA_BIT					BIT(0)

#define TYPE_C_STATUS_3					0x30D
#define ENABLE_BANDGAP_BIT				BIT(7)
#define U_USB_GND_NOVBUS_BIT				BIT(6)
#define U_USB_FLOAT_NOVBUS_BIT				BIT(5)
#define U_USB_GND_BIT					BIT(4)
#define U_USB_FMB1_BIT					BIT(3)
#define U_USB_FLOAT1_BIT				BIT(2)
#define U_USB_FMB2_BIT					BIT(1)
#define U_USB_FLOAT2_BIT				BIT(0)

#define TYPE_C_STATUS_4					0x30E
#define UFP_DFP_MODE_STATUS_BIT				BIT(7)
#define TYPEC_VBUS_STATUS_BIT				BIT(6)
#define TYPEC_VBUS_ERROR_STATUS_BIT			BIT(5)
#define TYPEC_DEBOUNCE_DONE_STATUS_BIT			BIT(4)
#define TYPEC_UFP_AUDIO_ADAPT_STATUS_BIT		BIT(3)
#define TYPEC_VCONN_OVERCURR_STATUS_BIT			BIT(2)
#define CC_ORIENTATION_BIT				BIT(1)
#define CC_ATTACHED_BIT					BIT(0)

#define TYPE_C_STATUS_5					0x30F
#define TRY_SOURCE_FAILED_BIT				BIT(6)
#define TRY_SINK_FAILED_BIT				BIT(5)
#define TIMER_STAGE_2_BIT				BIT(4)
#define TYPEC_LEGACY_CABLE_STATUS_BIT			BIT(3)
#define TYPEC_NONCOMP_LEGACY_CABLE_STATUS_BIT		BIT(2)
#define TYPEC_TRYSOURCE_DETECT_STATUS_BIT		BIT(1)
#define TYPEC_TRYSINK_DETECT_STATUS_BIT			BIT(0)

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
#define SMB5_BYPASS_VSAFE0V_DURING_ROLE_SWAP_BIT	BIT(3)
#define SMB5_SEL_SRC_UPPER_REF_BIT			BIT(2)
#define SMB5_EXIT_SNK_BASED_ON_CC_BIT			BIT(0)

#define USBIN_CMD_IL					0x340
#define USBIN_SUSPEND_BIT				BIT(0)

#define CMD_APSD					0x341
#define APSD_RERUN_BIT					BIT(0)

/* SMB5 moved the input-current-limit override to its own command reg */
#define CMD_ICL_OVERRIDE				0x342
#define ICL_OVERRIDE_BIT				BIT(0)

#define TYPE_C_CFG					0x358
#define APSD_START_ON_CC_BIT				BIT(7)
#define WAIT_FOR_APSD_BIT				BIT(6)
#define FACTORY_MODE_DETECTION_EN_BIT			BIT(5)
#define FACTORY_MODE_ICL_3A_4A_BIT			BIT(4)
#define FACTORY_MODE_DIS_CHGING_CFG_BIT			BIT(3)
#define SUSPEND_NON_COMPLIANT_CFG_BIT			BIT(2)
#define VCONN_OC_CFG_BIT				BIT(1)
#define TYPE_C_OR_U_USB_BIT				BIT(0)

#define TYPE_C_CFG_2					0x359
#define TYPE_C_DFP_CURRSRC_MODE_BIT			BIT(7)
#define DFP_CC_1P4V_OR_1P6V_BIT				BIT(6)
#define VCONN_SOFTSTART_CFG_MASK			GENMASK(5, 4)
#define EN_TRY_SOURCE_MODE_BIT				BIT(3)
#define USB_FACTORY_MODE_ENABLE_BIT			BIT(2)
#define TYPE_C_UFP_MODE_BIT				BIT(1)
#define EN_80UA_180UA_CUR_SOURCE_BIT			BIT(0)

#define TYPE_C_CFG_3					0x35A
#define TVBUS_DEBOUNCE_BIT				BIT(7)
#define TYPEC_LEGACY_CABLE_INT_EN_BIT			BIT(6)
#define TYPEC_NONCOMPLIANT_LEGACY_CABLE_INT_EN_B	BIT(5)
#define TYPEC_TRYSOURCE_DETECT_INT_EN_BIT		BIT(4)
#define TYPEC_TRYSINK_DETECT_INT_EN_BIT			BIT(3)
#define EN_TRYSINK_MODE_BIT				BIT(2)
#define EN_LEGACY_CABLE_DETECTION_BIT			BIT(1)
#define ALLOW_PD_DRING_UFP_TCCDB_BIT			BIT(0)

#define USBIN_OPTIONS_1_CFG				0x362
#define CABLE_R_SEL_BIT					BIT(7)
#define HVDCP_AUTH_ALG_EN_CFG_BIT			BIT(6)
#define HVDCP_AUTONOMOUS_MODE_EN_CFG_BIT		BIT(5)
#define INPUT_PRIORITY_BIT				BIT(4)
#define AUTO_SRC_DETECT_BIT				BIT(3)
#define HVDCP_EN_BIT					BIT(2)
#define VADP_INCREMENT_VOLTAGE_LIMIT_BIT		BIT(1)
#define VADP_TAPER_TIMER_EN_BIT				BIT(0)

#define USBIN_OPTIONS_2_CFG				0x363
#define WIPWR_RST_EUD_CFG_BIT				BIT(7)
#define SWITCHER_START_CFG_BIT				BIT(6)
#define DCD_TIMEOUT_SEL_BIT				BIT(5)
#define OCD_CURRENT_SEL_BIT				BIT(4)
#define SLOW_PLUGIN_TIMER_EN_CFG_BIT			BIT(3)
#define FLOAT_OPTIONS_MASK				GENMASK(2, 0)
#define FLOAT_DIS_CHGING_CFG_BIT			BIT(2)
#define SUSPEND_FLOAT_CFG_BIT				BIT(1)
#define FORCE_FLOAT_SDP_CFG_BIT				BIT(0)

#define TAPER_TIMER_SEL_CFG				0x364
#define TYPEC_SPARE_CFG_BIT				BIT(7)
#define TYPEC_DRP_DFP_TIME_CFG_BIT			BIT(5)
#define TAPER_TIMER_SEL_MASK				GENMASK(1, 0)

#define USBIN_LOAD_CFG					0x365
#define USBIN_OV_CH_LOAD_OPTION_BIT			BIT(7)
#define ICL_OVERRIDE_AFTER_APSD_BIT			BIT(4)

#define USBIN_ICL_OPTIONS				0x366
#define CFG_USB3P0_SEL_BIT				BIT(2)
#define USB51_MODE_BIT					BIT(1)
#define USBIN_MODE_CHG_BIT				BIT(0)

#define TYPE_C_INTRPT_ENB_SOFTWARE_CTRL			0x368
#define EXIT_SNK_BASED_ON_CC_BIT			BIT(7)
#define VCONN_EN_ORIENTATION_BIT			BIT(6)
#define TYPEC_VCONN_OVERCURR_INT_EN_BIT			BIT(5)
#define VCONN_EN_SRC_BIT				BIT(4)
#define VCONN_EN_VALUE_BIT				BIT(3)
#define TYPEC_POWER_ROLE_CMD_MASK			GENMASK(2, 0)
#define UFP_EN_CMD_BIT					BIT(2)
#define DFP_EN_CMD_BIT					BIT(1)
#define TYPEC_DISABLE_CMD_BIT				BIT(0)

#define USBIN_CURRENT_LIMIT_CFG				0x370
#define USBIN_CURRENT_LIMIT_MASK			GENMASK(7, 0)

#define USBIN_AICL_OPTIONS_CFG				0x380
#define SUSPEND_ON_COLLAPSE_USBIN_BIT			BIT(7)
#define USBIN_AICL_HDC_EN_BIT				BIT(6)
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

#define DC_ENG_SSUPPLY_CFG2				0x4C1
#define ENG_SSUPPLY_IVREF_OTG_SS_MASK			GENMASK(2, 0)
#define OTG_SS_SLOW					0x3

#define DCIN_AICL_REF_SEL_CFG				0x481
#define DCIN_CONT_AICL_THRESHOLD_CFG_MASK		GENMASK(5, 0)

#define WI_PWR_OPTIONS					0x495
#define CHG_OK_BIT					BIT(7)
#define WIPWR_UVLO_IRQ_OPT_BIT				BIT(6)
#define BUCK_HOLDOFF_ENABLE_BIT				BIT(5)
#define CHG_OK_HW_SW_SELECT_BIT				BIT(4)
#define WIPWR_RST_ENABLE_BIT				BIT(3)
#define DCIN_WIPWR_IRQ_SELECT_BIT			BIT(2)
#define AICL_SWITCH_ENABLE_BIT				BIT(1)
#define ZIN_ICL_ENABLE_BIT				BIT(0)

/*
 * ICL_STATUS / POWER_PATH_STATUS sit in a generation-dependent block,
 * see SMB_ICL_STATUS() / SMB_POWER_PATH_STATUS() above.
 */
#define INPUT_CURRENT_LIMIT_MASK			GENMASK(7, 0)

#define P_PATH_INPUT_SS_DONE_BIT			BIT(7)
#define P_PATH_USBIN_SUSPEND_STS_BIT			BIT(6)
#define P_PATH_DCIN_SUSPEND_STS_BIT			BIT(5)
#define P_PATH_USE_USBIN_BIT				BIT(4)
#define P_PATH_USE_DCIN_BIT				BIT(3)
#define P_PATH_POWER_PATH_MASK				GENMASK(2, 1)
#define P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT		BIT(0)

#define AICL_CMD					0x644
#define RESTART_AICL_BIT				BIT(1)

#define WD_CFG						0x651
#define WATCHDOG_TRIGGER_AFP_EN_BIT			BIT(7)
#define BARK_WDOG_INT_EN_BIT				BIT(6)
#define BITE_WDOG_INT_EN_BIT				BIT(5)
#define SFT_AFTER_WDOG_IRQ_MASK				GENMASK(4, 3)
#define WDOG_IRQ_SFT_BIT				BIT(2)
#define WDOG_TIMER_EN_ON_PLUGIN_BIT			BIT(1)
#define WDOG_TIMER_EN_BIT				BIT(0)

#define SNARL_BARK_BITE_WD_CFG				0x653
#define BITE_WDOG_DISABLE_CHARGING_CFG_BIT		BIT(7)
#define SNARL_WDOG_TIMEOUT_MASK				GENMASK(6, 4)
#define BARK_WDOG_TIMEOUT_MASK				GENMASK(3, 2)
#define BITE_WDOG_TIMEOUT_MASK				GENMASK(1, 0)

#define AICL_RERUN_TIME_CFG				0x661
#define AICL_RERUN_TIME_MASK				GENMASK(1, 0)

#define STAT_CFG					0x690
#define STAT_SW_OVERRIDE_VALUE_BIT			BIT(7)
#define STAT_SW_OVERRIDE_CFG_BIT			BIT(6)
#define STAT_PARALLEL_OFF_DG_CFG_MASK			GENMASK(5, 4)
#define STAT_POLARITY_CFG_BIT				BIT(3)
#define STAT_PARALLEL_CFG_BIT				BIT(2)
#define STAT_FUNCTION_CFG_BIT				BIT(1)
#define STAT_IRQ_PULSING_EN_BIT				BIT(0)

#define SDP_CURRENT_UA					500000
#define CDP_CURRENT_UA					1500000
#define DCP_CURRENT_UA					1500000

/*
 * Battery-side fast-charge limit used when the board does not override it
 * with "qcom,fast-charge-current-max-microamp".  1.95 A is the value the
 * lmi thermal budget was validated with; it is always clamped to the
 * battery's constant-charge-current-max-microamp below.
 */
#define FAST_CHARGE_CURRENT_UA_DEFAULT			1950000

/* AICL rerun interval encoding for AICL_RERUN_TIME_CFG */
#define AICL_RERUN_TIME_3S				0x0
/* clang-format on */

enum charger_status {
	TRICKLE_CHARGE = 0,
	PRE_CHARGE,
	FAST_CHARGE,
	FULLON_CHARGE,
	TAPER_CHARGE,
	TERMINATE_CHARGE,
	INHIBIT_CHARGE,
	DISABLE_CHARGE,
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
 * @batt_info:		Battery data from DT
 * @batt_info_fallback:	Local battery description used when DT has none
 * @gen:		Charger generation (SMB2 / SMB5)
 * @icl_step_ua:	ICL register step size in uA
 * @icl_max_ua:		Maximum programmable input current in uA
 * @icl_user_lock:	Serializes the ICL cap and hardware programming
 * @icl_user_ua:	Userspace input current cap in uA
 * @icl_user_set:	Whether a userspace cap is in effect
 * @status_change_work: Worker to handle plug/unplug events
 * @cable_irq:		USB plugin IRQ
 * @usb_in_i_chan:	USB_IN current measurement channel
 * @usb_in_v_chan:	USB_IN voltage measurement channel
 * @chg_psy:		Charger power supply instance
 */
struct smb_chip {
	struct device *dev;
	const char *name;
	unsigned int base;
	struct regmap *regmap;
	struct power_supply_battery_info *batt_info;
	/*
	 * Kept inside @smb_chip so the fallback lives exactly as long as the
	 * chip and can never be freed under a running status_change_work.
	 */
	struct power_supply_battery_info batt_info_fallback;

	enum smb_generation gen;
	unsigned int icl_step_ua;
	unsigned int icl_max_ua;
	struct mutex icl_user_lock;	/* ICL policy and hardware writes */
	unsigned int icl_user_ua;
	bool icl_user_set;

	struct delayed_work status_change_work;
	int cable_irq;

	struct iio_channel *usb_in_i_chan;
	struct iio_channel *usb_in_v_chan;

	struct power_supply *chg_psy;
};

/* Per-variant parameters, selected through the .data of the match table */
struct smb_variant {
	const char *name;
	enum smb_generation gen;
	unsigned int icl_step_ua;
	unsigned int icl_max_ua;
	const struct smb_init_register *init_seq;
	size_t init_seq_len;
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

/*
 * Qualcomm "automatic power source detection" aka APSD
 * tells us what type of charger we're connected to.
 */
static int smb_apsd_get_charger_type(struct smb_chip *chip, int *val)
{
	unsigned int apsd_stat, stat;
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (!usb_online) {
		*val = POWER_SUPPLY_USB_TYPE_UNKNOWN;
		return rc;
	}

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
	else /* SDP_CHARGER_BIT (or others) */
		*val = POWER_SUPPLY_USB_TYPE_SDP;

	return 0;
}

/*
 * Battery overvoltage flag: lives in different registers per
 * generation.  Returns 1 when in OV state, 0 otherwise, or a negative
 * errno.
 */
static int smbx_bat_ov_status(struct smb_chip *chip)
{
	u16 reg;
	u32 mask;
	u32 val;
	int rc;

	switch (chip->gen) {
	case SMB2:
		reg = BATTERY_CHARGER_STATUS_2;
		mask = CHARGER_ERROR_STATUS_BAT_OV_BIT;
		break;
	case SMB5:
		reg = BATTERY_CHARGER_STATUS_7;
		mask = SMB5_CHARGER_ERROR_STATUS_BAT_OV_BIT;
		break;
	default:
		return -EINVAL;
	}

	rc = regmap_read(chip->regmap, chip->base + reg, &val);
	if (rc)
		return rc;

	return !!(val & mask);
}

static int smb_get_prop_status(struct smb_chip *chip, int *val)
{
	unsigned int stat;
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (!usb_online) {
		*val = POWER_SUPPLY_STATUS_DISCHARGING;
		return rc;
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

	switch (stat) {
	case TRICKLE_CHARGE:
	case PRE_CHARGE:
	case FAST_CHARGE:
	case FULLON_CHARGE:
	case TAPER_CHARGE:
		*val = POWER_SUPPLY_STATUS_CHARGING;
		return rc;
	case DISABLE_CHARGE:
		*val = POWER_SUPPLY_STATUS_NOT_CHARGING;
		return rc;
	case TERMINATE_CHARGE:
	case INHIBIT_CHARGE:
		*val = POWER_SUPPLY_STATUS_FULL;
		return rc;
	default:
		*val = POWER_SUPPLY_STATUS_UNKNOWN;
		return rc;
	}
}

/*
 * POWER_SUPPLY_PROP_CURRENT_MAX describes what the attached adapter can
 * deliver, i.e. the BC1.2/APSD detection result.  It must not be derived
 * from the input limit currently programmed into the charger: userspace
 * lowers that limit for thermal reasons, and reading the lowered limit
 * back as "capability" turned every throttle step into a permanent cap
 * (PWR-X1).  The programmed limit is exposed through
 * POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT and accepts writes instead.
 */
static int smb_get_current_max(struct smb_chip *chip, unsigned int *val)
{
	int charger_type;
	int usb_online = 0;
	int rc;

	rc = smb_get_prop_usb_online(chip, &usb_online);
	if (rc < 0)
		return rc;
	if (!usb_online) {
		*val = 0;
		return 0;
	}

	rc = smb_apsd_get_charger_type(chip, &charger_type);
	if (rc == -EAGAIN ||
	    (rc == 0 && charger_type == POWER_SUPPLY_USB_TYPE_UNKNOWN)) {
		/* No established contract yet: retain the conservative USB cap. */
		*val = min(SDP_CURRENT_UA, chip->icl_max_ua);
		return 0;
	}
	if (rc < 0)
		return rc;

	switch (charger_type) {
	case POWER_SUPPLY_USB_TYPE_CDP:
		*val = CDP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_DCP:
		/* BC1.2 does not establish any higher input-current contract. */
		*val = DCP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_SDP:
	default:
		*val = SDP_CURRENT_UA;
		break;
	}

	*val = min(*val, chip->icl_max_ua);
	return 0;
}

static inline int smb_get_configured_current_limit(struct smb_chip *chip,
						   unsigned int *val)
{
	int rc = regmap_read(chip->regmap,
			     chip->base + USBIN_CURRENT_LIMIT_CFG, val);

	if (rc >= 0)
		*val = (*val & INPUT_CURRENT_LIMIT_MASK) * chip->icl_step_ua;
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
	if (rc < 0 || chip->gen == SMB2)
		return rc;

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
	/* Preserve the existing SMB2 encoding; SMB5 starts at raw zero. */
	if (chip->gen == SMB2)
		val_raw++;

	return regmap_update_bits(chip->regmap, chip->base + FLOAT_VOLTAGE_CFG,
				  FLOAT_VOLTAGE_SETTING_MASK, val_raw);
}

static int smb_set_current_limit(struct smb_chip *chip, unsigned int val)
{
	unsigned int val_raw;
	int rc;

	lockdep_assert_held(&chip->icl_user_lock);

	if (val < chip->icl_step_ua || val > chip->icl_max_ua) {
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

	rc = smb_run_aicl(chip);
	if (rc < 0)
		dev_warn(chip->dev, "Couldn't restart AICL rc=%d\n", rc);

	return 0;
}

static int smb_update_current_limit(struct smb_chip *chip,
				    unsigned int current_ua)
{
	int rc;

	mutex_lock(&chip->icl_user_lock);
	if (chip->icl_user_set)
		current_ua = min(current_ua, chip->icl_user_ua);
	rc = smb_set_current_limit(chip, current_ua);
	mutex_unlock(&chip->icl_user_lock);

	return rc;
}

/*
 * Userspace input current cap: writing a value below the maximum
 * clamps every future limit decision (including the automatic ones
 * made on plug events); writing the maximum clears the cap.  This is
 * the knob the thermal/charging daemon on lmi uses.
 */
static int smb_set_user_current_limit(struct smb_chip *chip, unsigned int val)
{
	unsigned int protocol_ua;
	int rc;

	if (val < chip->icl_step_ua || val > chip->icl_max_ua) {
		dev_err(chip->dev,
			"current limit %u uA outside valid range %u-%u uA\n",
			val, chip->icl_step_ua, chip->icl_max_ua);
		return -EINVAL;
	}

	mutex_lock(&chip->icl_user_lock);
	if (val == chip->icl_max_ua) {
		chip->icl_user_set = false;
		rc = 0;
	} else {
		/* A user cap must never raise the detected protocol ceiling. */
		rc = smb_get_current_max(chip, &protocol_ua);
		if (!rc && protocol_ua > 0)
			rc = smb_set_current_limit(chip, min(val, protocol_ua));
		if (!rc) {
			chip->icl_user_ua = val;
			chip->icl_user_set = true;
		}
	}
	mutex_unlock(&chip->icl_user_lock);
	if (rc < 0)
		return rc;

	if (val == chip->icl_max_ua)
		schedule_delayed_work(&chip->status_change_work, 0);

	power_supply_changed(chip->chg_psy);
	return 0;
}

static void smb_status_change_work(struct work_struct *work)
{
	unsigned int charger_type, current_ua;
	int usb_online = 0;
	int count, rc;
	struct smb_chip *chip;

	chip = container_of(work, struct smb_chip, status_change_work.work);

	smb_get_prop_usb_online(chip, &usb_online);
	if (!usb_online || !chip->batt_info)
		return;

	for (count = 0; count < 3; count++) {
		dev_dbg(chip->dev, "get charger type retry %d\n", count);
		rc = smb_apsd_get_charger_type(chip, &charger_type);
		if (rc != -EAGAIN)
			break;
		msleep(100);
	}

	if (rc < 0 && rc != -EAGAIN) {
		dev_err(chip->dev, "get charger type failed: %d\n", rc);
		return;
	}

	if (rc < 0) {
		rc = regmap_update_bits(chip->regmap, chip->base + CMD_APSD,
					APSD_RERUN_BIT, APSD_RERUN_BIT);
		schedule_delayed_work(&chip->status_change_work,
				      msecs_to_jiffies(1000));
		dev_dbg(chip->dev, "get charger type failed, rerun apsd\n");
		return;
	}

	switch (charger_type) {
	case POWER_SUPPLY_USB_TYPE_CDP:
		current_ua = CDP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_DCP:
		current_ua = DCP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_SDP:
	default:
		current_ua = SDP_CURRENT_UA;
		break;
	}

	current_ua = min(current_ua, chip->icl_max_ua);
	rc = smb_update_current_limit(chip, current_ua);
	if (rc < 0)
		return;

	power_supply_changed(chip->chg_psy);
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

	switch (stat) {
	case CHARGER_ERROR_STATUS_BAT_OV_BIT:
		*val = POWER_SUPPLY_HEALTH_OVERVOLTAGE;
		return 0;
	case BAT_TEMP_STATUS_TOO_COLD_BIT:
		*val = POWER_SUPPLY_HEALTH_COLD;
		return 0;
	case BAT_TEMP_STATUS_TOO_HOT_BIT:
		*val = POWER_SUPPLY_HEALTH_OVERHEAT;
		return 0;
	case BAT_TEMP_STATUS_COLD_SOFT_LIMIT_BIT:
		*val = POWER_SUPPLY_HEALTH_COOL;
		return 0;
	case BAT_TEMP_STATUS_HOT_SOFT_LIMIT_BIT:
		*val = POWER_SUPPLY_HEALTH_WARM;
		return 0;
	default:
		*val = POWER_SUPPLY_HEALTH_GOOD;
		return 0;
	}
}

static int smb5_get_prop_health(struct smb_chip *chip, int *val)
{
	int rc;
	unsigned int stat;

	rc = smbx_bat_ov_status(chip);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't determine overvoltage status\n");
		return rc;
	}
	if (rc) {
		dev_err(chip->dev, "battery over-voltage\n");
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

	rc = regmap_update_bits(chip->regmap,
				chip->base + CHARGING_ENABLE_CMD,
				CHARGING_ENABLE_CMD_BIT, enable);
	if (rc < 0)
		return rc;

	power_supply_changed(chip->chg_psy);
	return 0;
}

static int smb_get_property(struct power_supply *psy,
			    enum power_supply_property psp,
			     union power_supply_propval *val)
{
	struct smb_chip *chip = power_supply_get_drvdata(psy);
	unsigned int current_max;
	int rc;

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
		return smb_apsd_get_charger_type(chip, &val->intval);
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
		power_supply_changed(chip->chg_psy);
	} else {
		/* Report the clearing edge so userspace can resume charging. */
		dev_info(chip->dev, "battery overvoltage cleared\n");
		power_supply_changed(chip->chg_psy);
	}

	return IRQ_HANDLED;
}

static irqreturn_t smb_handle_usb_plugin(int irq, void *data)
{
	struct smb_chip *chip = data;

	power_supply_changed(chip->chg_psy);

	schedule_delayed_work(&chip->status_change_work,
			      msecs_to_jiffies(1500));

	return IRQ_HANDLED;
}

static irqreturn_t smb_handle_usb_icl_change(int irq, void *data)
{
	struct smb_chip *chip = data;

	power_supply_changed(chip->chg_psy);

	return IRQ_HANDLED;
}

static const struct power_supply_desc smb_psy_desc = {
	.name = "qcom-smbx-charger",
	.type = POWER_SUPPLY_TYPE_USB,
	.charge_behaviours = BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO) |
			     BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE),
	.usb_types = BIT(POWER_SUPPLY_USB_TYPE_SDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_CDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_DCP) |
		     BIT(POWER_SUPPLY_USB_TYPE_UNKNOWN),
	.properties = smb_properties,
	.num_properties = ARRAY_SIZE(smb_properties),
	.get_property = smb_get_property,
	.set_property = smb_set_property,
	.property_is_writeable = smb_property_is_writable,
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
	/* Enable charging */
	{ .addr = USBIN_OPTIONS_1_CFG, .mask = HVDCP_EN_BIT, .val = 0 },
	{ .addr = CHARGING_ENABLE_CMD,
	  .mask = CHARGING_ENABLE_CMD_BIT,
	  .val = CHARGING_ENABLE_CMD_BIT },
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
	{ .addr = CHGR_CFG2,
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
	  .mask = WATCHDOG_TRIGGER_AFP_EN_BIT | WDOG_TIMER_EN_ON_PLUGIN_BIT |
		  BARK_WDOG_INT_EN_BIT,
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
	/* Make sure USBIN is not suspended */
	{ .addr = USBIN_CMD_IL, .mask = USBIN_SUSPEND_BIT, .val = 0 },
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
	/* Recharge when the state of charge drops below 98%. */
	{ .addr = SMB5_CHARGE_RCHG_SOC_THRESHOLD_CFG,
	  .mask = SMB5_CHARGE_RCHG_SOC_THRESHOLD_MASK,
	  .val = 250 },
	/*
	 * Charger enable source, termination and recharge policy.  Without
	 * this write every one of these bits keeps whatever ABL left behind,
	 * which is why charge_behaviour = inhibit-charge could not be trusted
	 * to actually stop charging (PWR-N2).
	 *
	 * CHGR_CFG2 (0x51) and its bit assignment are shared with the SMB2
	 * block above (see the smb2_init_seq entry and CHGR_CFG2's bit
	 * definitions); the values mirror both that entry and the downstream
	 * defaults it was derived from:
	 *  CHG_EN_SRC      = 0  enable comes from software
	 *                       (CHARGING_ENABLE_CMD), not the enable pin
	 *  CHG_EN_POLARITY = 0  enable pin polarity, only meaningful for
	 *                       hardware control, kept at its reset value
	 *  I_TERM          = 0  charge termination enabled
	 *  AUTO_RECHG      = 0  automatic recharge when the battery is full
	 *  CHARGER_INHIBIT = 1  let the charger also inhibit itself based on
	 *                       battery voltage
	 * PRETOFAST_TRANSITION, BAT_OV_ECC and EN_ANALOG_DROP_IN_VBATT stay
	 * cleared, as in the SMB2 sequence.  Written before
	 * CHARGING_ENABLE_CMD so the software enable is already in effect.
	 */
	{ .addr = CHGR_CFG2,
	  .mask = CHG_EN_SRC_BIT | CHG_EN_POLARITY_BIT |
		  PRETOFAST_TRANSITION_CFG_BIT | BAT_OV_ECC_BIT | I_TERM_BIT |
		  AUTO_RECHG_BIT | EN_ANALOG_DROP_IN_VBATT_BIT |
		  CHARGER_INHIBIT_BIT,
	  .val = CHARGER_INHIBIT_BIT },
	/* Enable charging */
	{ .addr = CHARGING_ENABLE_CMD,
	  .mask = CHARGING_ENABLE_CMD_BIT,
	  .val = CHARGING_ENABLE_CMD_BIT },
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
	  .mask = WATCHDOG_TRIGGER_AFP_EN_BIT | WDOG_TIMER_EN_ON_PLUGIN_BIT |
		  BARK_WDOG_INT_EN_BIT,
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
	.init_seq = smb2_init_seq,
	.init_seq_len = ARRAY_SIZE(smb2_init_seq),
};

static const struct smb_variant pm660_variant = {
	.name = "pm660",
	.gen = SMB2,
	.icl_step_ua = 25000,
	.icl_max_ua = 4800000,
	.init_seq = smb2_init_seq,
	.init_seq_len = ARRAY_SIZE(smb2_init_seq),
};

static const struct smb_variant pm8150b_variant = {
	.name = "pm8150b",
	.gen = SMB5,
	.icl_step_ua = 50000,
	.icl_max_ua = 5000000,
	.init_seq = smb5_init_seq,
	.init_seq_len = ARRAY_SIZE(smb5_init_seq),
};

static const struct smb_variant pm7250b_variant = {
	.name = "pm7250b",
	.gen = SMB5,
	.icl_step_ua = 50000,
	.icl_max_ua = 5000000,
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

static void smb_disable_charging(void *data)
{
	struct smb_chip *chip = data;

	/*
	 * If probe fails after the hardware has been enabled (or the driver
	 * is unbound), leave the charger in a safe state instead of letting
	 * it continue with a partially configured current limit.
	 */
	regmap_update_bits(chip->regmap, chip->base + CHARGING_ENABLE_CMD,
			   CHARGING_ENABLE_CMD_BIT, 0);
}

static int smb_init_irq(struct smb_chip *chip, int *irq, const char *name,
			irqreturn_t (*handler)(int irq, void *data))
{
	int irqnum;
	int rc;

	irqnum = platform_get_irq_byname(to_platform_device(chip->dev), name);
	if (irqnum < 0)
		return irqnum;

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
	struct smb_chip *chip;
	unsigned int fast_charge_max_ua, jeita;
	bool have_batt_info, have_cc;
	int rc, irq, vmax;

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
	mutex_init(&chip->icl_user_lock);

	/*
	 * Both IIO channels are mandatory and are validated here, once.  The
	 * property paths therefore use them directly without IS_ERR() checks.
	 */
	chip->usb_in_v_chan = devm_iio_channel_get(chip->dev, "usbin_v");
	if (IS_ERR(chip->usb_in_v_chan))
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_v_chan),
				     "Couldn't get usbin_v IIO channel\n");

	chip->usb_in_i_chan = devm_iio_channel_get(chip->dev, "usbin_i");
	if (IS_ERR(chip->usb_in_i_chan)) {
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_i_chan),
				     "Couldn't get usbin_i IIO channel\n");
	}

	rc = devm_add_action_or_reset(chip->dev, smb_disable_charging, chip);
	if (rc)
		return rc;

	rc = smb_init_hw(chip, variant->init_seq, variant->init_seq_len);
	if (rc < 0)
		return rc;

	/*
	 * Record the JEITA configuration the bootloader left behind.  This
	 * driver does not program JEITA itself: the per-pack thresholds and
	 * slope limits are not described by any documented DT property, and
	 * guessing them would silently move the thermal envelope (PWR-07,
	 * technical debt filed with the battery pack data as the gate).
	 * Reading the register back at least makes "JEITA disabled" visible
	 * in dmesg instead of being an invisible assumption.
	 */
	rc = regmap_read(chip->regmap, chip->base + JEITA_EN_CFG, &jeita);
	if (rc < 0)
		dev_warn(chip->dev, "Couldn't read JEITA config rc=%d\n", rc);
	else
		dev_info(chip->dev,
			 "JEITA config inherited from bootloader: 0x%02x%s\n",
			 jeita, jeita ? "" : " (disabled)");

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
	 * Initialise the work before userspace can see the power supply.
	 * The devm autocancel registration below still runs after the psy
	 * registration so that devres unwinding cancels the work first.
	 */
	INIT_DELAYED_WORK(&chip->status_change_work, smb_status_change_work);

	chip->chg_psy =
		devm_power_supply_register(chip->dev, desc, &supply_config);
	if (IS_ERR(chip->chg_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->chg_psy),
				     "failed to register power supply\n");

	/*
	 * Register delayed work after power supply so that during devres unwinding
	 * (LIFO), the delayed work is cancelled before chg_psy is unregistered,
	 * preventing a use-after-free race.
	 */
	rc = devm_delayed_work_autocancel(chip->dev, &chip->status_change_work,
					  smb_status_change_work);
	if (rc)
		return dev_err_probe(chip->dev, rc,
				     "Failed to init status change work\n");

	rc = power_supply_get_battery_info(chip->chg_psy, &chip->batt_info);
	if (rc) {
		/*
		 * Not every board describes its battery: the monitored-battery
		 * reference may be absent, the referenced node may not be a
		 * simple-battery, or the description may be incomplete.  The
		 * charger is usable without it, so substitute a local
		 * description instead of failing probe.  That description is
		 * embedded in @smb_chip, so it is released with the driver
		 * data and cannot go away under a running work item.
		 */
		dev_warn(chip->dev,
			 "no battery info (%d); using conservative defaults\n",
			 rc);

		chip->batt_info = &chip->batt_info_fallback;

		/*
		 * constant_charge_current_max_ua feeds the DCP/AICL current
		 * limit in smb_status_change_work(); zero there would program a
		 * 0 A limit, so start from the driver's own conservative DCP
		 * current.
		 */
		chip->batt_info->constant_charge_current_max_ua = DCP_CURRENT_UA;

		/*
		 * Negative values mean "unknown" - the same sentinel that
		 * power_supply_get_battery_info() leaves in a partial
		 * description - so the float-voltage logic below keeps the
		 * bootloader setting instead of programming 0 V.
		 */
		chip->batt_info->voltage_min_design_uv = -1;
		chip->batt_info->voltage_max_design_uv = -1;
		chip->batt_info->constant_charge_voltage_max_uv = -1;
	}

	have_batt_info = rc == 0;

	/* Not every board describes a constant-charge current. */
	have_cc = chip->batt_info->constant_charge_current_max_ua > 0;
	if (!have_cc)
		chip->batt_info->constant_charge_current_max_ua = DCP_CURRENT_UA;

	/*
	 * A board may describe only the charge voltage, or neither.  Keep the
	 * bootloader's float voltage instead of failing probe for boards that
	 * do not fill in voltage-max-design.
	 */
	vmax = chip->batt_info->constant_charge_voltage_max_uv;
	if (vmax < 0)
		vmax = chip->batt_info->voltage_max_design_uv;
	if (vmax < 0) {
		dev_warn(chip->dev,
			 "no battery float voltage; keeping bootloader setting\n");
	} else {
		rc = smb_set_float_voltage(chip, vmax);
		if (rc < 0)
			return dev_err_probe(chip->dev, rc, "Couldn't set vbat max\n");
	}

	rc = smb_init_irq(chip, &irq, "bat-ov", smb_handle_batt_overvoltage);
	if (rc < 0)
		return rc;

	rc = smb_init_irq(chip, &chip->cable_irq, "usb-plugin",
			  smb_handle_usb_plugin);
	if (rc < 0)
		return rc;

	rc = smb_init_irq(chip, &irq, "usbin-icl-change",
			  smb_handle_usb_icl_change);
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

	platform_set_drvdata(pdev, chip);

	/*
	 * Fast-charge current.  Boards override it through
	 * "qcom,fast-charge-current-max-microamp" when their thermal budget
	 * allows more than the conservative default; the value is always
	 * clamped to the battery's constant-charge-current-max-microamp, so
	 * the property can only lower - never raise - the pack limit.
	 *
	 * The property is optional: without it the driver keeps the 1.95 A
	 * it has always programmed on lmi (~0.41 C for the 4.7 Ah pack),
	 * which is below what the battery description allows (PWR-N3).
	 */
	rc = device_property_read_u32(chip->dev,
				      "qcom,fast-charge-current-max-microamp",
				      &fast_charge_max_ua);
	if (rc < 0)
		fast_charge_max_ua = FAST_CHARGE_CURRENT_UA_DEFAULT;

	/*
	 * Program a fast-charge cap only when the battery actually describes
	 * one.  Without battery info (have_batt_info == false) the bootloader
	 * setting is kept instead of inheriting lmi's 1.95 A or a made-up
	 * default; the DCP limit is still applied later by
	 * smb_status_change_work() once a charger is detected.
	 */
	if (have_cc && have_batt_info) {
		unsigned int fast_ua, max_ua;

		max_ua = chip->batt_info->constant_charge_current_max_ua;
		fast_ua = min(fast_charge_max_ua, max_ua);
		fast_ua -= fast_ua % chip->icl_step_ua;
		if (fast_ua >= chip->icl_step_ua) {
			rc = regmap_write(chip->regmap,
					  chip->base + FAST_CHARGE_CURRENT_CFG,
					  fast_ua / chip->icl_step_ua);
			if (rc < 0)
				return dev_err_probe(chip->dev, rc,
						     "Couldn't write fast charge current cfg\n");
		} else {
			dev_dbg(chip->dev,
				"fast-charge current %u uA is below one ICL step (%u uA); keeping bootloader value\n",
				fast_charge_max_ua, chip->icl_step_ua);
		}
	}

	rc = regmap_write_bits(chip->regmap, chip->base + AICL_RERUN_TIME_CFG,
			       AICL_RERUN_TIME_MASK, AICL_RERUN_TIME_3S);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc,
				     "Couldn't write AICL rerun time\n");

	/* Initialise charger state */
	schedule_delayed_work(&chip->status_change_work, 0);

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
MODULE_LICENSE("GPL");
