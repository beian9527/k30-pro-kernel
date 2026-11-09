// SPDX-License-Identifier: GPL-2.0-only
/*
 * Qualcomm PMIC fuel gauge driver, PM8150B "Gen4" flavour.
 *
 * State of charge is read from the monotonic SOC register pair, all
 * other quantities come from the PMIC's parameter registers or the
 * RRADC block.  Register addresses and the unit conversions below are
 * hardware facts carried over from the downstream driver (via the
 * legacy project's on-device verification).
 */

#include <linux/device.h>
#include <linux/err.h>
#include <linux/interrupt.h>
#include <linux/kernel.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/mod_devicetable.h>
#include <linux/platform_device.h>
#include <linux/power_supply.h>
#include <linux/property.h>
#include <linux/regmap.h>
#include <linux/workqueue.h>

/* Battery status */
#define BATT_MONOTONIC_SOC				0x009

/* Parameter registers (word access) */
#define PARAM_ADDR_BATT_VOLTAGE				0x1a0
#define PARAM_ADDR_BATT_CURRENT				0x1a2

/* JEITA thresholds, 0.5 C resolution with a -30 C base */
#define BATT_INFO_JEITA_COLD				0x162
#define BATT_INFO_JEITA_COOL				0x163
#define BATT_INFO_JEITA_WARM				0x164
#define BATT_INFO_JEITA_HOT				0x165

/* RRADC */
#define ADC_RR_BATT_TEMP_LSB				0x288

/* MEMIF block (base 0x400 on Gen3, 0x300 on Gen4/PM8150B) */
#define MEMIF_BASE					0x300

#define MEM_INTF_IMA_CFG					(MEMIF_BASE + 0x52)
#define MEM_INTF_IMA_EXP_STS				(MEMIF_BASE + 0x55)
#define MEM_INTF_IMA_HW_STS					(MEMIF_BASE + 0x56)
#define MEM_INTF_IMA_ERR_STS				(MEMIF_BASE + 0x5f)
#define MEM_INTF_WR_DATA0					(MEMIF_BASE + 0x63)
#define MEM_INTF_RD_DATA0					(MEMIF_BASE + 0x67)
#define MEM_INTF_ADDR_LSB					(MEMIF_BASE + 0x61)
#define MEM_IF_DMA_STS						(MEMIF_BASE + 0x70)
#define MEM_IF_DMA_CTL						(MEMIF_BASE + 0x71)

struct qcom_fg_chip {
	struct device *dev;
	unsigned int base;
	struct regmap *regmap;

	struct power_supply *batt_psy;
	struct power_supply_battery_info *batt_info;
	struct power_supply *chg_psy;
	struct notifier_block nb;
	int status;
	struct delayed_work status_changed_work;
};

static int qcom_fg_read(struct qcom_fg_chip *chip, u8 *val, u16 addr, int len)
{
	return regmap_bulk_read(chip->regmap, chip->base + addr, val, len);
}

static int qcom_fg_write(struct qcom_fg_chip *chip, const u8 *val, u16 addr,
			 int len)
{
	return regmap_bulk_write(chip->regmap, chip->base + addr, val, len);
}

static int qcom_fg_masked_write(struct qcom_fg_chip *chip, u16 addr, u8 mask,
				u8 val)
{
	u8 reg;
	int ret;

	ret = qcom_fg_read(chip, &reg, addr, 1);
	if (ret)
		return ret;

	reg &= ~mask;
	reg |= val & mask;

	return qcom_fg_write(chip, &reg, addr, 1);
}

static int qcom_fg_get_capacity(struct qcom_fg_chip *chip, int *val)
{
	u8 cap[2];
	int ret;

	ret = qcom_fg_read(chip, cap, BATT_MONOTONIC_SOC, 2);
	if (ret) {
		dev_err(chip->dev, "failed to read capacity: %d\n", ret);
		return ret;
	}

	/* Two copies of the SOC are kept; report the lower one when they
	 * disagree mid-update.
	 */
	if (cap[0] != cap[1])
		cap[0] = min(cap[0], cap[1]);

	if (!cap[0])
		*val = 0;
	else if (cap[0] == 0xff)
		*val = 100;
	else
		*val = DIV_ROUND_CLOSEST((cap[0] - 1) * 98, 0xff - 2) + 1;

	return 0;
}

static int qcom_fg_get_temperature(struct qcom_fg_chip *chip, int *val)
{
	s16 temp;
	u8 readval[2];
	int ret;

	ret = qcom_fg_read(chip, readval, ADC_RR_BATT_TEMP_LSB, 2);
	if (ret) {
		dev_err(chip->dev, "failed to read temperature: %d\n", ret);
		return ret;
	}

	/*
	 * ADC_RR_BATT_TEMP reports integer Celsius degrees directly (e.g. 0x0017
	 * = 23 C, matching pm8150b-thermal ~23.7 C). Linux power_supply expects
	 * tenths of a degree Celsius (0.1 C).
	 */
	temp = (s16)(readval[1] << 8 | readval[0]);
	if (temp < -40 || temp > 80) {
		dev_warn_once(chip->dev,
			      "RRADC temperature out of range (%d C)\n",
			      temp);
		return -ENODATA;
	}

	*val = (int)temp * 10;

	return 0;
}

static int qcom_fg_get_current(struct qcom_fg_chip *chip, int *val)
{
	s16 temp;
	u8 readval[2];
	int ret;

	ret = qcom_fg_read(chip, readval, PARAM_ADDR_BATT_CURRENT, 2);
	if (ret) {
		dev_err(chip->dev, "failed to read current: %d\n", ret);
		return ret;
	}

	temp = (s16)(readval[1] << 8 | readval[0]);
	*val = div_s64((s64)temp * 488281, 1000);

	/* The power-supply API expects charging to read positive, which is
	 * the inverse of what the PMIC reports.
	 */
	*val = -*val;

	return 0;
}

static int qcom_fg_get_voltage(struct qcom_fg_chip *chip, int *val)
{
	int temp;
	u8 readval[2];
	int ret;

	ret = qcom_fg_read(chip, readval, PARAM_ADDR_BATT_VOLTAGE, 2);
	if (ret) {
		dev_err(chip->dev, "failed to read voltage: %d\n", ret);
		return ret;
	}

	temp = readval[1] << 8 | readval[0];
	*val = div_u64((u64)temp * 122070, 1000);

	return 0;
}

static int qcom_fg_get_temp_threshold(struct qcom_fg_chip *chip,
				      enum power_supply_property psp, int *val)
{
	u8 temp;
	u16 reg;
	int ret;

	switch (psp) {
	case POWER_SUPPLY_PROP_TEMP_MIN:
		reg = BATT_INFO_JEITA_COLD;
		break;
	case POWER_SUPPLY_PROP_TEMP_MAX:
		reg = BATT_INFO_JEITA_HOT;
		break;
	case POWER_SUPPLY_PROP_TEMP_ALERT_MIN:
		reg = BATT_INFO_JEITA_COOL;
		break;
	case POWER_SUPPLY_PROP_TEMP_ALERT_MAX:
		reg = BATT_INFO_JEITA_WARM;
		break;
	default:
		return -EINVAL;
	}

	ret = qcom_fg_read(chip, &temp, reg, 1);
	if (ret) {
		dev_err(chip->dev, "failed to read JEITA level %d: %d\n",
			psp, ret);
		return ret;
	}

	/*
	 * An unprogrammed threshold reads back as 0, which would decode to
	 * -30.0 C and be taken as a real pack limit by userspace.  Nothing in
	 * this driver programs JEITA (TD-34), so report the absence instead.
	 */
	if (!temp)
		return -ENODATA;

	/* Resolution is 0.5 C in 0.1 C units; the register is signed. */
	*val = ((int)(s8)temp * 5) - 300;

	return 0;
}

static int qcom_fg_iacs_clear_sequence(struct qcom_fg_chip *chip)
{
	u8 temp;
	int ret;

	/* clear the error */
	ret = qcom_fg_masked_write(chip, MEM_INTF_IMA_CFG, BIT(2), BIT(2));
	if (ret) {
		dev_err(chip->dev, "failed to write IMA_CFG: %d\n", ret);
		return ret;
	}

	temp = 0x4;
	ret = qcom_fg_write(chip, &temp, MEM_INTF_ADDR_LSB + 1, 1);
	if (ret) {
		dev_err(chip->dev, "failed to write MEM_INTF_ADDR_MSB: %d\n",
			ret);
		goto clear_ima_bit;
	}

	temp = 0x0;
	ret = qcom_fg_write(chip, &temp, MEM_INTF_WR_DATA0 + 3, 1);
	if (ret) {
		dev_err(chip->dev, "failed to write WR_DATA3: %d\n", ret);
		goto clear_ima_bit;
	}

	ret = qcom_fg_read(chip, &temp, MEM_INTF_RD_DATA0 + 3, 1);
	if (ret) {
		dev_err(chip->dev, "failed to read RD_DATA3: %d\n", ret);
		goto clear_ima_bit;
	}

	return qcom_fg_masked_write(chip, MEM_INTF_IMA_CFG, BIT(2), 0);

clear_ima_bit:
	/* Never leave the IMA error-clear bit asserted on a failed sequence. */
	qcom_fg_masked_write(chip, MEM_INTF_IMA_CFG, BIT(2), 0);
	return ret;
}

static int qcom_fg_clear_ima(struct qcom_fg_chip *chip, bool check_hw_sts)
{
	u8 err_sts, exp_sts, hw_sts;
	bool run_err_clr_seq = false;
	int ret;

	ret = qcom_fg_read(chip, &err_sts, MEM_INTF_IMA_ERR_STS, 1);
	if (ret) {
		dev_err(chip->dev, "failed to read IMA_ERR_STS: %d\n", ret);
		return ret;
	}

	ret = qcom_fg_read(chip, &exp_sts, MEM_INTF_IMA_EXP_STS, 1);
	if (ret) {
		dev_err(chip->dev, "failed to read IMA_EXP_STS: %d\n", ret);
		return ret;
	}

	if (check_hw_sts) {
		ret = qcom_fg_read(chip, &hw_sts, MEM_INTF_IMA_HW_STS, 1);
		if (ret) {
			dev_err(chip->dev, "failed to read IMA_HW_STS: %d\n",
				ret);
			return ret;
		}
		/*
		 * The lower nibble should mirror the upper nibble before
		 * software starts SRAM transactions.
		 */
		if ((hw_sts & 0x0f) != hw_sts >> 4) {
			dev_dbg(chip->dev,
				"IMA HW not in correct state, hw_sts=%x\n",
				hw_sts);
			run_err_clr_seq = true;
		}
	}

	/* Every exception bit counts; BIT(2) is reserved on this hardware. */
	if (exp_sts & ~BIT(2)) {
		dev_dbg(chip->dev, "IMA exception bit set, exp_sts=%x\n",
			exp_sts);
		run_err_clr_seq = true;
	}

	if (run_err_clr_seq) {
		ret = qcom_fg_iacs_clear_sequence(chip);
		if (ret)
			return ret;
		return -EAGAIN;
	}

	return 0;
}

static enum power_supply_property qcom_fg_props[] = {
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_TECHNOLOGY,
	POWER_SUPPLY_PROP_CAPACITY,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN,
	POWER_SUPPLY_PROP_VOLTAGE_MAX_DESIGN,
	POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN,
	POWER_SUPPLY_PROP_PRESENT,
	POWER_SUPPLY_PROP_TEMP,
	POWER_SUPPLY_PROP_TEMP_MIN,
	POWER_SUPPLY_PROP_TEMP_MAX,
	POWER_SUPPLY_PROP_TEMP_ALERT_MIN,
	POWER_SUPPLY_PROP_TEMP_ALERT_MAX,
};

static int qcom_fg_get_property(struct power_supply *psy,
				enum power_supply_property psp,
				union power_supply_propval *val)
{
	struct qcom_fg_chip *chip = power_supply_get_drvdata(psy);
	int temp, ret = 0;

	switch (psp) {
	case POWER_SUPPLY_PROP_STATUS:
		/*
		 * Prefer the charger's view when we have one; otherwise
		 * fall back to capacity/current-based detection.
		 */
		if (chip->chg_psy && chip->status != POWER_SUPPLY_STATUS_UNKNOWN) {
			val->intval = chip->status;
			break;
		}

		ret = qcom_fg_get_capacity(chip, &temp);
		if (ret)
			return ret;
		if (temp == 100) {
			val->intval = POWER_SUPPLY_STATUS_FULL;
			break;
		}

		ret = qcom_fg_get_current(chip, &temp);
		if (ret)
			return ret;
		if (temp > 0)
			val->intval = POWER_SUPPLY_STATUS_CHARGING;
		else if (temp < 0)
			val->intval = POWER_SUPPLY_STATUS_DISCHARGING;
		else
			val->intval = POWER_SUPPLY_STATUS_NOT_CHARGING;
		break;
	case POWER_SUPPLY_PROP_TECHNOLOGY:
		val->intval = POWER_SUPPLY_TECHNOLOGY_LION;
		break;
	case POWER_SUPPLY_PROP_CAPACITY:
		ret = qcom_fg_get_capacity(chip, &val->intval);
		break;
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		ret = qcom_fg_get_current(chip, &val->intval);
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		ret = qcom_fg_get_voltage(chip, &val->intval);
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN:
		if (!chip->batt_info)
			return -ENODATA;
		val->intval = chip->batt_info->voltage_min_design_uv;
		break;
	case POWER_SUPPLY_PROP_VOLTAGE_MAX_DESIGN:
		if (!chip->batt_info)
			return -ENODATA;
		val->intval = chip->batt_info->voltage_max_design_uv;
		break;
	case POWER_SUPPLY_PROP_CHARGE_FULL_DESIGN:
		if (!chip->batt_info)
			return -ENODATA;
		val->intval = chip->batt_info->charge_full_design_uah;
		break;
	case POWER_SUPPLY_PROP_PRESENT:
		val->intval = 1;
		break;
	case POWER_SUPPLY_PROP_TEMP:
		ret = qcom_fg_get_temperature(chip, &val->intval);
		break;
	case POWER_SUPPLY_PROP_TEMP_MIN:
	case POWER_SUPPLY_PROP_TEMP_MAX:
	case POWER_SUPPLY_PROP_TEMP_ALERT_MIN:
	case POWER_SUPPLY_PROP_TEMP_ALERT_MAX:
		ret = qcom_fg_get_temp_threshold(chip, psp, &val->intval);
		break;
	default:
		dev_err(chip->dev, "invalid property: %d\n", psp);
		return -EINVAL;
	}

	return ret;
}

static const struct power_supply_desc qcom_fg_psy_desc = {
	.name = "qcom-battery",
	.type = POWER_SUPPLY_TYPE_BATTERY,
	.properties = qcom_fg_props,
	.num_properties = ARRAY_SIZE(qcom_fg_props),
	.get_property = qcom_fg_get_property,
};

static irqreturn_t qcom_fg_handle_soc_delta(int irq, void *data)
{
	struct qcom_fg_chip *chip = data;

	/* State of charge changed */
	power_supply_changed(chip->batt_psy);

	return IRQ_HANDLED;
}

static void qcom_fg_status_changed_work(struct work_struct *work)
{
	struct qcom_fg_chip *chip = container_of(to_delayed_work(work),
						 struct qcom_fg_chip,
						 status_changed_work);

	power_supply_changed(chip->batt_psy);
}

static int qcom_fg_notifier_call(struct notifier_block *nb, unsigned long val,
				 void *v)
{
	struct qcom_fg_chip *chip = container_of(nb, struct qcom_fg_chip, nb);
	union power_supply_propval propval;
	int ret;

	if (v == chip->chg_psy) {
		ret = power_supply_get_property(chip->chg_psy,
						POWER_SUPPLY_PROP_STATUS,
						&propval);
		if (ret)
			chip->status = POWER_SUPPLY_STATUS_UNKNOWN;
		else
			chip->status = propval.intval;

		power_supply_changed(chip->batt_psy);

		if (chip->status == POWER_SUPPLY_STATUS_UNKNOWN) {
			/*
			 * It can take a while for the current to settle;
			 * re-evaluate later so the current-based status
			 * detection is not missed.
			 */
			cancel_delayed_work_sync(&chip->status_changed_work);
			schedule_delayed_work(&chip->status_changed_work,
					      msecs_to_jiffies(1000));
		}
	}

	return NOTIFY_OK;
}

static void qcom_fg_unregister_notifier(void *data)
{
	struct qcom_fg_chip *chip = data;

	/* Stop new callbacks before draining the work they can queue. */
	power_supply_unreg_notifier(&chip->nb);
	cancel_delayed_work_sync(&chip->status_changed_work);
}

static int qcom_fg_probe(struct platform_device *pdev)
{
	struct power_supply_config supply_config = {};
	struct qcom_fg_chip *chip;
	int irq;
	u8 dma_status;
	bool error_present;
	int ret;

	chip = devm_kzalloc(&pdev->dev, sizeof(*chip), GFP_KERNEL);
	if (!chip)
		return -ENOMEM;

	chip->dev = &pdev->dev;

	chip->regmap = dev_get_regmap(pdev->dev.parent, NULL);
	if (!chip->regmap)
		return dev_err_probe(chip->dev, -ENODEV,
				     "failed to locate the regmap\n");

	ret = device_property_read_u32(chip->dev, "reg", &chip->base);
	if (ret)
		return dev_err_probe(chip->dev, ret,
				     "failed to read base address\n");

	/*
	 * Track FG_MEM_INT on IACS_READY instead of end-of-transaction so
	 * the next SRAM transaction only starts once the hardware is
	 * ready.
	 */
	ret = qcom_fg_masked_write(chip, MEM_INTF_IMA_CFG, BIT(3), BIT(3));
	if (ret)
		return dev_err_probe(chip->dev, ret,
				     "failed to configure IMA interrupt\n");

	ret = qcom_fg_clear_ima(chip, true);
	if (ret && ret != -EAGAIN)
		return dev_err_probe(chip->dev, ret,
				     "failed to clear IMA exception\n");

	/* Check and clear any pending DMA errors */
	ret = qcom_fg_read(chip, &dma_status, MEM_IF_DMA_STS, 1);
	if (ret < 0)
		return dev_err_probe(chip->dev, ret,
				     "failed to read DMA status\n");

	error_present = dma_status & (BIT(1) | BIT(2));
	ret = qcom_fg_masked_write(chip, MEM_IF_DMA_CTL, BIT(0),
				   error_present ? BIT(0) : 0);
	if (ret < 0)
		return dev_err_probe(chip->dev, ret,
				     "failed to write DMA ctl\n");

	supply_config.drv_data = chip;
	supply_config.fwnode = dev_fwnode(&pdev->dev);

	chip->batt_psy = devm_power_supply_register(chip->dev,
						    &qcom_fg_psy_desc,
						    &supply_config);
	if (IS_ERR(chip->batt_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->batt_psy),
				     "failed to register battery\n");

	ret = power_supply_get_battery_info(chip->batt_psy, &chip->batt_info);
	if (ret) {
		/*
		 * Same policy as qcom_smbx: a board without a monitored-battery
		 * description still gets a usable fuel gauge.  Capacity,
		 * voltage, current and temperature all come from the PMIC
		 * registers, so only the design-value properties are lost, and
		 * qcom_fg_get_property() already reports -ENODATA for those
		 * when batt_info is NULL.  Failing probe here used to remove
		 * qcom-battery entirely, which also took the soc-delta IRQ and
		 * the charger notifier with it (PWR-N4).
		 */
		dev_warn(chip->dev,
			 "no battery info (%d); design capacity/voltage properties will be unavailable\n",
			 ret);
		chip->batt_info = NULL;
	}

	irq = platform_get_irq_byname(pdev, "soc-delta");
	if (irq < 0)
		return dev_err_probe(chip->dev, irq,
				     "failed to get soc-delta IRQ\n");

	ret = devm_request_threaded_irq(chip->dev, irq, NULL,
					qcom_fg_handle_soc_delta,
					IRQF_ONESHOT, "soc-delta", chip);
	if (ret < 0)
		return dev_err_probe(chip->dev, ret,
				     "failed to request soc-delta IRQ\n");

	/*
	 * Optional charger link: used to report the charging status from
	 * the charger's point of view.
	 */
	if (!device_property_present(chip->dev, "power-supplies"))
		return 0;

	chip->chg_psy = devm_power_supply_get_by_reference(chip->dev,
							 "power-supplies");
	if (IS_ERR(chip->chg_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->chg_psy),
				     "failed to get charger supply\n");
	if (!chip->chg_psy)
		return dev_err_probe(chip->dev, -EPROBE_DEFER,
				     "charger supply not registered yet\n");

	INIT_DELAYED_WORK(&chip->status_changed_work,
			  qcom_fg_status_changed_work);

	chip->nb.notifier_call = qcom_fg_notifier_call;
	ret = power_supply_reg_notifier(&chip->nb);
	if (ret)
		return dev_err_probe(chip->dev, ret,
				     "failed to register notifier\n");

	/* Released before the charger reference, IRQ and battery supply. */
	return devm_add_action_or_reset(chip->dev, qcom_fg_unregister_notifier,
					chip);
}

static const struct of_device_id qcom_fg_of_match[] = {
	{ .compatible = "qcom,pm8150b-fg" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, qcom_fg_of_match);

static struct platform_driver qcom_fg_driver = {
	.probe = qcom_fg_probe,
	.driver = {
		.name = "qcom-fg",
		.of_match_table = qcom_fg_of_match,
	},
};
module_platform_driver(qcom_fg_driver);

MODULE_DESCRIPTION("Qualcomm PM8150B fuel gauge driver");
MODULE_LICENSE("GPL");
