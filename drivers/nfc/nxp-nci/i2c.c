// SPDX-License-Identifier: GPL-2.0-only
/*
 * I2C link layer for the NXP NCI driver
 *
 * Copyright (C) 2014  NXP Semiconductors  All rights reserved.
 * Copyright (C) 2012-2015  Intel Corporation. All rights reserved.
 *
 * Authors: Clément Perrochaud <clement.perrochaud@nxp.com>
 * Authors: Oleg Zhurakivskyy <oleg.zhurakivskyy@intel.com>
 *
 * Derived from PN544 device driver:
 * Copyright (C) 2012  Intel Corporation. All rights reserved.
 */

#include <linux/acpi.h>
#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/irq.h>
#include <linux/module.h>
#include <linux/nfc.h>
#include <linux/gpio/consumer.h>
#include <linux/unaligned.h>

#include <net/nfc/nfc.h>

#include "nxp-nci.h"

#define NXP_NCI_I2C_DRIVER_NAME	"nxp-nci_i2c"

#define NXP_NCI_I2C_MAX_PAYLOAD	32

struct nxp_nci_i2c_phy {
	struct i2c_client *i2c_dev;
	struct nci_dev *ndev;

	struct gpio_desc *gpiod_en;
	struct gpio_desc *gpiod_fw;

	int hard_fault; /*
			 * < 0 if hardware error occurred (e.g. i2c err)
			 * and prevents normal operation.
			 */
};

/*
 * Board dependent power sequencing.  The NXP NQ used on the Redmi K30 Pro
 * needs the enable rail to stay low long enough for its internal POR before
 * the next session starts, and it ignores its I2C address for a while after
 * the rail comes back up.  Both windows are properties of the module rather
 * than of the controller, so keep them tunable at run time.
 *
 * They are deliberately range limited: set_mode() runs with info->info_lock
 * held, so an unchecked value such as UINT_MAX would turn the msleep() below
 * into a ~49 day sleep under that lock - every NFC operation and the unbind
 * path (which waits for the same lock) would hang with no way back.  A bad
 * write now fails with -EINVAL and leaves the previous value in place.
 */
#define NXP_NCI_VEN_DELAY_MIN_MS	1
#define NXP_NCI_VEN_DELAY_MAX_MS	1000

static unsigned int ven_low_ms = 20;
static unsigned int ven_boot_ms = 100;

static int nxp_nci_ven_delay_set(const char *val,
				 const struct kernel_param *kp)
{
	unsigned int ms;
	int r;

	r = kstrtouint(val, 0, &ms);
	if (r)
		return r;

	if (ms < NXP_NCI_VEN_DELAY_MIN_MS || ms > NXP_NCI_VEN_DELAY_MAX_MS)
		return -EINVAL;

	WRITE_ONCE(*(unsigned int *)kp->arg, ms);
	return 0;
}

static const struct kernel_param_ops nxp_nci_ven_delay_ops = {
	.set = nxp_nci_ven_delay_set,
	.get = param_get_uint,
};

module_param_cb(ven_low_ms, &nxp_nci_ven_delay_ops, &ven_low_ms, 0644);
MODULE_PARM_DESC(ven_low_ms,
		 "minimum time VEN stays low before the NFCC may boot again (ms, 1..1000)");

module_param_cb(ven_boot_ms, &nxp_nci_ven_delay_ops, &ven_boot_ms, 0644);
MODULE_PARM_DESC(ven_boot_ms,
		 "time granted to the NFCC after VEN rises before the first NCI frame (ms, 1..1000)");

static int nxp_nci_i2c_set_mode(void *phy_id,
				    enum nxp_nci_mode mode)
{
	struct nxp_nci_i2c_phy *phy = (struct nxp_nci_i2c_phy *) phy_id;

	if (mode == NXP_NCI_MODE_COLD) {
		gpiod_set_value_cansleep(phy->gpiod_fw, 0);
		gpiod_set_value_cansleep(phy->gpiod_en, 0);
		msleep(READ_ONCE(ven_low_ms));
		WRITE_ONCE(phy->hard_fault, 0);
		return 0;
	}

	gpiod_set_value_cansleep(phy->gpiod_fw, (mode == NXP_NCI_MODE_FW) ? 1 : 0);
	gpiod_set_value_cansleep(phy->gpiod_en, 1);

	/* A new session starts from scratch: drop any error latched while the
	 * controller was powered down, otherwise every following write is
	 * rejected with the stale -EREMOTEIO and the controller never answers
	 * again until the driver is re-probed.
	 */
	WRITE_ONCE(phy->hard_fault, 0);
	msleep(READ_ONCE(ven_boot_ms));

	return 0;
}

static int nxp_nci_i2c_write(void *phy_id, struct sk_buff *skb)
{
	int hard_fault;
	int r;
	struct nxp_nci_i2c_phy *phy = phy_id;
	struct i2c_client *client = phy->i2c_dev;

	/* hard_fault is written by the IRQ thread and by set_mode() with
	 * info->info_lock held, but this path runs under the NCI req_lock (or
	 * from the NCI workqueues) and must not take info_lock: the lock order
	 * is req_lock -> info_lock.  READ_ONCE() keeps the read tear-free and
	 * documents that the lock is intentionally not held here.
	 */
	hard_fault = READ_ONCE(phy->hard_fault);
	if (hard_fault)
		return hard_fault;

	r = i2c_master_send(client, skb->data, skb->len);
	if (r < 0) {
		/* Retry, chip was in standby */
		msleep(110);
		r = i2c_master_send(client, skb->data, skb->len);
	}

	if (r < 0) {
		nfc_err(&client->dev, "Error %d on I2C send\n", r);
	} else if (r != skb->len) {
		nfc_err(&client->dev,
			"Invalid length sent: %u (expected %u)\n",
			r, skb->len);
		r = -EREMOTEIO;
	} else {
		/* Success but return 0 and not number of bytes */
		r = 0;
	}

	return r;
}

static const struct nxp_nci_phy_ops i2c_phy_ops = {
	.set_mode = nxp_nci_i2c_set_mode,
	.write = nxp_nci_i2c_write,
};

static int nxp_nci_i2c_fw_read(struct nxp_nci_i2c_phy *phy,
			       struct sk_buff **skb)
{
	struct i2c_client *client = phy->i2c_dev;
	size_t frame_len;
	__be16 header;
	int r;

	r = i2c_master_recv(client, (u8 *) &header, NXP_NCI_FW_HDR_LEN);
	if (r < 0) {
		goto fw_read_exit;
	} else if (r != NXP_NCI_FW_HDR_LEN) {
		nfc_err(&client->dev, "Incorrect header length: %u\n", r);
		r = -EBADMSG;
		goto fw_read_exit;
	}

	frame_len = (be16_to_cpu(header) & NXP_NCI_FW_FRAME_LEN_MASK) +
		    NXP_NCI_FW_CRC_LEN;

	*skb = alloc_skb(NXP_NCI_FW_HDR_LEN + frame_len, GFP_KERNEL);
	if (*skb == NULL) {
		r = -ENOMEM;
		goto fw_read_exit;
	}

	skb_put_data(*skb, &header, NXP_NCI_FW_HDR_LEN);

	r = i2c_master_recv(client, skb_put(*skb, frame_len), frame_len);
	if (r < 0) {
		goto fw_read_exit_free_skb;
	} else if (r != frame_len) {
		nfc_err(&client->dev,
			"Invalid frame length: %u (expected %zu)\n",
			r, frame_len);
		r = -EBADMSG;
		goto fw_read_exit_free_skb;
	}

	return 0;

fw_read_exit_free_skb:
	kfree_skb(*skb);
fw_read_exit:
	return r;
}

static int nxp_nci_i2c_nci_read(struct nxp_nci_i2c_phy *phy,
				struct sk_buff **skb)
{
	struct nci_ctrl_hdr header; /* May actually be a data header */
	struct i2c_client *client = phy->i2c_dev;
	int r;

	r = i2c_master_recv(client, (u8 *) &header, NCI_CTRL_HDR_SIZE);
	if (r < 0) {
		goto nci_read_exit;
	} else if (r != NCI_CTRL_HDR_SIZE) {
		nfc_err(&client->dev, "Incorrect header length: %u\n", r);
		r = -EBADMSG;
		goto nci_read_exit;
	}

	*skb = alloc_skb(NCI_CTRL_HDR_SIZE + header.plen, GFP_KERNEL);
	if (*skb == NULL) {
		r = -ENOMEM;
		goto nci_read_exit;
	}

	skb_put_data(*skb, (void *)&header, NCI_CTRL_HDR_SIZE);

	if (!header.plen)
		return 0;

	r = i2c_master_recv(client, skb_put(*skb, header.plen), header.plen);
	if (r < 0) {
		goto nci_read_exit_free_skb;
	} else if (r != header.plen) {
		nfc_err(&client->dev,
			"Invalid frame payload length: %u (expected %u)\n",
			r, header.plen);
		r = -EBADMSG;
		goto nci_read_exit_free_skb;
	}

	return 0;

nci_read_exit_free_skb:
	kfree_skb(*skb);
nci_read_exit:
	return r;
}

static irqreturn_t nxp_nci_i2c_irq_thread_fn(int irq, void *phy_id)
{
	struct nxp_nci_i2c_phy *phy = phy_id;
	struct i2c_client *client = phy->i2c_dev;
	struct nxp_nci_info *info = nci_get_drvdata(phy->ndev);

	struct sk_buff *skb = NULL;
	int r = 0;

	/*
	 * There is no error path for missing pointers here, and that is on
	 * purpose: the handler is only installed at the very end of
	 * nxp_nci_i2c_probe(), after phy->ndev points at a registered nci_dev
	 * and nci_set_drvdata() has run; the IRQ is not shared, so it can only
	 * fire for this client; and nxp_nci_i2c_remove() releases the IRQ
	 * before the nci_dev is unregistered or freed.  The former
	 * WARN_ON_ONCE()/IRQ_NONE tail was unreachable, and had it ever run it
	 * would have reported IRQ_NONE for a non-shared line, which can get
	 * the IRQ disabled.
	 */
	mutex_lock(&info->info_lock);

	if (READ_ONCE(phy->hard_fault) != 0)
		goto exit_irq_handled;

	switch (info->mode) {
	case NXP_NCI_MODE_NCI:
		r = nxp_nci_i2c_nci_read(phy, &skb);
		break;
	case NXP_NCI_MODE_FW:
		r = nxp_nci_i2c_fw_read(phy, &skb);
		break;
	case NXP_NCI_MODE_COLD:
		/* The controller is powered down, so its IRQ line floats and an
		 * edge can arrive at any time.  That is not a transfer error:
		 * latching -EREMOTEIO here would poison the next session, whose
		 * first write would then be rejected without ever reaching the
		 * bus.
		 */
		goto exit_irq_handled;
	}

	if (r == -EREMOTEIO) {
		WRITE_ONCE(phy->hard_fault, r);
		if (info->mode == NXP_NCI_MODE_FW)
			nxp_nci_fw_recv_frame(phy->ndev, NULL);
	}
	if (r < 0) {
		nfc_err(&client->dev, "Read failed with error %d\n", r);
		goto exit_irq_handled;
	}

	/* COLD returned above, so only NCI and FW can reach this point. */
	if (info->mode == NXP_NCI_MODE_FW)
		nxp_nci_fw_recv_frame(phy->ndev, skb);
	else
		nci_recv_frame(phy->ndev, skb);

exit_irq_handled:
	mutex_unlock(&info->info_lock);
	return IRQ_HANDLED;
}

static const struct acpi_gpio_params firmware_gpios = { 1, 0, false };
static const struct acpi_gpio_params enable_gpios = { 2, 0, false };

static const struct acpi_gpio_mapping acpi_nxp_nci_gpios[] = {
	{ "enable-gpios", &enable_gpios, 1 },
	{ "firmware-gpios", &firmware_gpios, 1 },
	{ }
};

static int nxp_nci_i2c_probe(struct i2c_client *client)
{
	struct device *dev = &client->dev;
	struct nxp_nci_i2c_phy *phy;
	unsigned long irqflags;
	int r;

	if (!i2c_check_functionality(client->adapter, I2C_FUNC_I2C)) {
		nfc_err(&client->dev, "Need I2C_FUNC_I2C\n");
		return -ENODEV;
	}

	phy = devm_kzalloc(&client->dev, sizeof(struct nxp_nci_i2c_phy),
			   GFP_KERNEL);
	if (!phy)
		return -ENOMEM;

	phy->i2c_dev = client;
	i2c_set_clientdata(client, phy);

	r = devm_acpi_dev_add_driver_gpios(dev, acpi_nxp_nci_gpios);
	if (r)
		dev_dbg(dev, "Unable to add GPIO mapping table\n");

	phy->gpiod_en = devm_gpiod_get(dev, "enable", GPIOD_OUT_LOW);
	if (IS_ERR(phy->gpiod_en)) {
		nfc_err(dev, "Failed to get EN gpio\n");
		return PTR_ERR(phy->gpiod_en);
	}

	phy->gpiod_fw = devm_gpiod_get_optional(dev, "firmware", GPIOD_OUT_LOW);
	if (IS_ERR(phy->gpiod_fw)) {
		nfc_err(dev, "Failed to get FW gpio\n");
		return PTR_ERR(phy->gpiod_fw);
	}

	r = nxp_nci_probe(phy, &client->dev, &i2c_phy_ops,
			  NXP_NCI_I2C_MAX_PAYLOAD, &phy->ndev);
	if (r < 0)
		return r;

	/*
	 * ACPI platforms may report incorrect IRQ trigger types
	 * (e.g. level-high), which can lead to interrupt storms.
	 *
	 * Use the historically stable rising-edge trigger for ACPI devices.
	 *
	 * On non-ACPI systems (e.g. Device Tree), prefer the firmware-
	 * provided trigger type, falling back to rising-edge if not set.
	 */
	if (ACPI_COMPANION(dev)) {
		irqflags = IRQF_TRIGGER_RISING;
	} else {
		irqflags = irq_get_trigger_type(client->irq);
		if (!irqflags)
			irqflags = IRQF_TRIGGER_RISING;
	}

	r = request_threaded_irq(client->irq, NULL,
				 nxp_nci_i2c_irq_thread_fn,
				 irqflags | IRQF_ONESHOT,
				 NXP_NCI_I2C_DRIVER_NAME, phy);
	if (r < 0) {
		nfc_err(&client->dev, "Unable to register IRQ handler\n");
		/*
		 * nxp_nci_probe() has already published the nci_dev through
		 * nci_register_device(), so /dev/nfcN is visible to userspace.
		 * Returning the error here without tearing it down would leave
		 * a registered nci_dev whose drvdata points at this phy and at
		 * the devres-allocated info, both of which the driver core
		 * frees as soon as probe fails: the next open()/DEV_UP would
		 * dereference freed memory, and a re-probe would register a
		 * second nfcN next to the stale one.
		 *
		 * No IRQ has been installed yet, so there is nothing to
		 * release; the controller is still in COLD mode because probe
		 * never opened a session, hence nxp_nci_remove() only
		 * unregisters and frees the nci_dev (and cannot block in the
		 * NCI reset path of nci_close_device()).
		 */
		nxp_nci_remove(phy->ndev);
	}

	return r;
}

static void nxp_nci_i2c_remove(struct i2c_client *client)
{
	struct nxp_nci_i2c_phy *phy = i2c_get_clientdata(client);

	/* The threaded handler dereferences phy->ndev, so the interrupt has to
	 * be released before nxp_nci_remove() unregisters and frees that
	 * nci_dev.  free_irq() waits for a running handler (__free_irq() ->
	 * __synchronize_irq() + kthread_stop_put()), so after this line the
	 * IRQ thread can no longer touch phy.
	 *
	 * The price is that, when the controller is up, nci_close_device()
	 * inside nxp_nci_remove() issues a CORE_RESET that nothing can answer
	 * any more: it waits out NCI_RESET_TIMEOUT (5 s) and then completes.
	 * That is a bounded delay during unbind, not a hang.  The reverse
	 * order (unregister before free_irq) would let the handler run against
	 * destroyed NCI workqueues, which is not recoverable.
	 */
	free_irq(client->irq, phy);
	nxp_nci_remove(phy->ndev);
}

static const struct i2c_device_id nxp_nci_i2c_id_table[] = {
	{ "nxp-nci_i2c" },
	{}
};
MODULE_DEVICE_TABLE(i2c, nxp_nci_i2c_id_table);

static const struct of_device_id of_nxp_nci_i2c_match[] = {
	{ .compatible = "nxp,nxp-nci-i2c", },
	{}
};
MODULE_DEVICE_TABLE(of, of_nxp_nci_i2c_match);

#ifdef CONFIG_ACPI
static const struct acpi_device_id acpi_id[] = {
	{ "NXP1001" },
	{ "NXP1002" },
	{ "NXP7471" },
	{ }
};
MODULE_DEVICE_TABLE(acpi, acpi_id);
#endif

/*
 * No system sleep callbacks, on purpose.
 *
 * The NCI core owns the session state: while nfcN is up it believes the
 * controller has completed CORE_RESET/CORE_INIT, and the link driver has no
 * API to force the session down on resume (nci_close_device() is static, and
 * nci_unregister_device()/nci_register_device() from ->resume() would be far
 * too heavy and could deadlock with an open netlink request).  All this driver
 * could do is power VEN down in ->suspend(), which would leave the core with a
 * session that no longer exists; the first command after resume would then
 * fail with a timeout instead of being retried.
 *
 * A correct implementation needs a measurement of what the TLMM/PMIC actually
 * retains across suspend on lmi (VEN, FIRM and the IRQ line) and then either
 * a core-side "session lost" notification or a driver-side forced close.  A
 * wrong ->suspend() would abort system suspend, and this ABI cannot test that
 * on hardware.  Until then the hardware is left untouched across
 * suspend/resume, which is the pre-existing upstream behaviour: a suspended
 * controller may need DEV_DOWN/DEV_UP after resume, and k30-nfc-tool starts
 * every run with DEV_DOWN for exactly that reason.
 */
static struct i2c_driver nxp_nci_i2c_driver = {
	.driver = {
		   .name = NXP_NCI_I2C_DRIVER_NAME,
		   .acpi_match_table = ACPI_PTR(acpi_id),
		   .of_match_table = of_nxp_nci_i2c_match,
		  },
	.probe = nxp_nci_i2c_probe,
	.id_table = nxp_nci_i2c_id_table,
	.remove = nxp_nci_i2c_remove,
};

module_i2c_driver(nxp_nci_i2c_driver);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("I2C driver for NXP NCI NFC controllers");
MODULE_AUTHOR("Clément Perrochaud <clement.perrochaud@nxp.com>");
MODULE_AUTHOR("Oleg Zhurakivskyy <oleg.zhurakivskyy@intel.com>");
