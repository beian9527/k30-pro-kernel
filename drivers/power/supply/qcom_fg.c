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
#define BATT_MONOTONIC_SOC_CP				0x00a

/* Parameter registers (word access) */
#define PARAM_ADDR_BATT_VOLTAGE				0x1a0
#define PARAM_ADDR_BATT_CURRENT				0x1a2
#define PARAM_ADDR_BATT_VOLTAGE_CP				0x1a6
#define PARAM_ADDR_BATT_CURRENT_CP				0x1a8

#define FG_READ_RETRIES					3

/* RRADC */
#define ADC_RR_INT_RT_STS				0x210
#define ADC_RR_BT_MISS_BIT				BIT(0)
#define ADC_RR_BATT_TEMP_LSB				0x288

struct qcom_fg_chip {
	struct device *dev;
	unsigned int base;
	struct regmap *regmap;

	struct power_supply *batt_psy;
	struct power_supply *chg_psy;
	struct notifier_block nb;
	struct delayed_work status_changed_work;
};

static int qcom_fg_read(struct qcom_fg_chip *chip, u8 *val, u16 addr, int len)
{
	return regmap_bulk_read(chip->regmap, chip->base + addr, val, len);
}

static int qcom_fg_read_snapshot(struct qcom_fg_chip *chip, u8 *val,
				u16 addr, u16 cp_addr, int len)
{
	u8 copy[2];
	int ret, i;

	if (len < 1 || len > sizeof(copy))
		return -EINVAL;

	for (i = 0; i < FG_READ_RETRIES; i++) {
		ret = qcom_fg_read(chip, val, addr, len);
		if (ret)
			return ret;
		ret = qcom_fg_read(chip, copy, cp_addr, len);
		if (ret)
			return ret;
		if (!memcmp(val, copy, len))
			return 0;
	}

	return -EAGAIN;
}

static int qcom_fg_get_capacity(struct qcom_fg_chip *chip, int *val)
{
	u8 cap;
	int ret;

	ret = qcom_fg_read_snapshot(chip, &cap, BATT_MONOTONIC_SOC,
				    BATT_MONOTONIC_SOC_CP, sizeof(cap));
	if (ret) {
		dev_err(chip->dev, "failed to read capacity: %d\n", ret);
		return ret;
	}

	if (!cap)
		*val = 0;
	else if (cap == 0xff)
		*val = 100;
	else
		*val = DIV_ROUND_CLOSEST((cap - 1) * 98, 0xff - 2) + 1;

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

	ret = qcom_fg_read_snapshot(chip, readval, PARAM_ADDR_BATT_CURRENT,
				    PARAM_ADDR_BATT_CURRENT_CP, sizeof(readval));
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

	ret = qcom_fg_read_snapshot(chip, readval, PARAM_ADDR_BATT_VOLTAGE,
				    PARAM_ADDR_BATT_VOLTAGE_CP, sizeof(readval));
	if (ret) {
		dev_err(chip->dev, "failed to read voltage: %d\n", ret);
		return ret;
	}

	temp = readval[1] << 8 | readval[0];
	*val = div_u64((u64)temp * 122070, 1000);

	return 0;
}

static enum power_supply_property qcom_fg_props[] = {
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_TECHNOLOGY,
	POWER_SUPPLY_PROP_CAPACITY,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_PRESENT,
	POWER_SUPPLY_PROP_TEMP,
};

static int qcom_fg_get_property(struct power_supply *psy,
				enum power_supply_property psp,
				union power_supply_propval *val)
{
	struct qcom_fg_chip *chip = power_supply_get_drvdata(psy);
	struct power_supply *charger = READ_ONCE(chip->chg_psy);
	int temp, ret = 0;
	u8 status;

	switch (psp) {
	case POWER_SUPPLY_PROP_STATUS:
		/*
		 * Prefer the charger's view when we have one; otherwise
		 * fall back to capacity/current-based detection.
		 */
		if (charger) {
			ret = power_supply_get_property(charger, psp, val);
			if (!ret && val->intval != POWER_SUPPLY_STATUS_UNKNOWN)
				break;
		}

		ret = qcom_fg_get_current(chip, &temp);
		if (ret)
			return ret;
		if (temp < 0) {
			val->intval = POWER_SUPPLY_STATUS_DISCHARGING;
			break;
		}
		if (temp > 0) {
			val->intval = POWER_SUPPLY_STATUS_CHARGING;
			break;
		}

		ret = qcom_fg_get_capacity(chip, &temp);
		if (ret)
			return ret;
		if (temp == 100)
			val->intval = POWER_SUPPLY_STATUS_FULL;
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
	case POWER_SUPPLY_PROP_PRESENT:
		ret = qcom_fg_read(chip, &status, ADC_RR_INT_RT_STS, sizeof(status));
		if (!ret)
			val->intval = !(status & ADC_RR_BT_MISS_BIT);
		break;
	case POWER_SUPPLY_PROP_TEMP:
		ret = qcom_fg_get_temperature(chip, &val->intval);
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

static irqreturn_t qcom_fg_handle_battery_change(int irq, void *data)
{
	struct qcom_fg_chip *chip = data;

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

	if (val == PSY_EVENT_PROP_CHANGED && v == READ_ONCE(chip->chg_psy)) {
		power_supply_changed(chip->batt_psy);

		/*
		 * Query the charger when STATUS is read, not in the notifier.
		 * A second notification lets current-based fallback settle after
		 * a cable change without synchronously draining pending work.
		 */
		mod_delayed_work(system_percpu_wq, &chip->status_changed_work,
				 msecs_to_jiffies(1000));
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

static int qcom_fg_link_charger(struct device *dev)
{
	struct fwnode_handle *fwnode __free(fwnode_handle) =
		fwnode_find_reference(dev_fwnode(dev), "power-supplies", 0);
	struct device *supplier __free(put_device) = NULL;
	struct device_link *link;

	if (IS_ERR(fwnode))
		return PTR_ERR(fwnode);

	supplier = bus_find_device_by_fwnode(&platform_bus_type, fwnode);
	if (!supplier || READ_ONCE(supplier->links.status) != DL_DEV_DRIVER_BOUND)
		return -EPROBE_DEFER;

	link = device_link_add(dev, supplier, DL_FLAG_AUTOREMOVE_CONSUMER);
	if (!link)
		return -EINVAL;

	/* Unbind may have started before the link was installed. */
	if (READ_ONCE(link->status) != DL_STATE_CONSUMER_PROBE ||
	    READ_ONCE(supplier->links.status) != DL_DEV_DRIVER_BOUND)
		return -EPROBE_DEFER;

	return 0;
}

static int qcom_fg_probe(struct platform_device *pdev)
{
	struct power_supply_config supply_config = {};
	struct power_supply *charger;
	struct qcom_fg_chip *chip;
	int irq;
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
	 * Validate the optional supplier before publishing the battery.  Its
	 * devm reference must also outlive the battery's property callbacks.
	 */
	if (device_property_present(chip->dev, "power-supplies")) {
		ret = qcom_fg_link_charger(chip->dev);
		if (ret)
			return dev_err_probe(chip->dev, ret, "failed to link charger\n");

		charger = devm_power_supply_get_by_reference(chip->dev,
							  "power-supplies");
		if (IS_ERR(charger))
			return dev_err_probe(chip->dev, PTR_ERR(charger),
					     "failed to get charger supply\n");
		if (!charger)
			return dev_err_probe(chip->dev, -EPROBE_DEFER,
					     "charger supply not registered yet\n");
		WRITE_ONCE(chip->chg_psy, charger);
	}

	/*
	 * All samples below come from direct parameter/RRADC registers.
	 * SRAM ownership, IMA recovery and DMA setup belong to SRAM clients;
	 * this driver must not initialise or take over that interface.
	 */
	supply_config.drv_data = chip;
	supply_config.fwnode = dev_fwnode(&pdev->dev);

	chip->batt_psy = devm_power_supply_register(chip->dev,
						    &qcom_fg_psy_desc,
						    &supply_config);
	if (IS_ERR(chip->batt_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->batt_psy),
				     "failed to register battery\n");

	irq = platform_get_irq_byname(pdev, "soc-delta");
	if (irq < 0)
		return dev_err_probe(chip->dev, irq,
				     "failed to get soc-delta IRQ\n");

	ret = devm_request_threaded_irq(chip->dev, irq, NULL,
					qcom_fg_handle_battery_change,
					IRQF_ONESHOT, "soc-delta", chip);
	if (ret < 0)
		return dev_err_probe(chip->dev, ret,
				     "failed to request soc-delta IRQ\n");

	irq = platform_get_irq_byname_optional(pdev, "batt-missing");
	if (irq > 0) {
		ret = devm_request_threaded_irq(chip->dev, irq, NULL,
						qcom_fg_handle_battery_change,
						IRQF_ONESHOT, "batt-missing", chip);
		if (ret)
			return dev_err_probe(chip->dev, ret,
					     "failed to request batt-missing IRQ\n");
	} else if (irq != -ENXIO) {
		return dev_err_probe(chip->dev, irq,
				     "failed to get batt-missing IRQ\n");
	}

	if (!READ_ONCE(chip->chg_psy))
		return 0;

	INIT_DELAYED_WORK(&chip->status_changed_work,
			  qcom_fg_status_changed_work);

	chip->nb.notifier_call = qcom_fg_notifier_call;
	ret = power_supply_reg_notifier(&chip->nb);
	if (ret)
		return dev_err_probe(chip->dev, ret,
				     "failed to register notifier\n");

	/* Stop notifier/work before IRQ, battery and supplier teardown. */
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
