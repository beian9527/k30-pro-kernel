// SPDX-License-Identifier: GPL-2.0-only
/*
 * Generic driver for NXP NCI NFC chips
 *
 * Copyright (C) 2014  NXP Semiconductors  All rights reserved.
 *
 * Authors: Clément Perrochaud <clement.perrochaud@nxp.com>
 *
 * Derived from PN544 device driver:
 * Copyright (C) 2012  Intel Corporation. All rights reserved.
 */

#include <linux/delay.h>
#include <linux/module.h>
#include <linux/nfc.h>

#include <net/nfc/nci_core.h>

#include "nxp-nci.h"

#define NXP_NCI_HDR_LEN	4

#define NXP_NCI_NFC_PROTOCOLS (NFC_PROTO_JEWEL_MASK | \
			       NFC_PROTO_MIFARE_MASK | \
			       NFC_PROTO_FELICA_MASK | \
			       NFC_PROTO_ISO14443_MASK | \
			       NFC_PROTO_ISO14443_B_MASK | \
			       NFC_PROTO_NFC_DEP_MASK)

#define NXP_NCI_RF_PLL_UNLOCKED_NTF nci_opcode_pack(NCI_GID_RF_MGMT, 0x21)
#define NXP_NCI_RF_TXLDO_ERROR_NTF nci_opcode_pack(NCI_GID_RF_MGMT, 0x23)

static int nxp_nci_open(struct nci_dev *ndev)
{
	struct nxp_nci_info *info = nci_get_drvdata(ndev);
	int r = 0;

	mutex_lock(&info->info_lock);

	if (info->removing) {
		r = -ENODEV;
		goto open_exit;
	}

	if (info->mode != NXP_NCI_MODE_COLD) {
		r = -EBUSY;
		goto open_exit;
	}

	if (info->phy_ops->set_mode)
		r = info->phy_ops->set_mode(info->phy_id, NXP_NCI_MODE_NCI);

	info->mode = NXP_NCI_MODE_NCI;

open_exit:
	mutex_unlock(&info->info_lock);
	return r;
}

static int nxp_nci_close(struct nci_dev *ndev)
{
	struct nxp_nci_info *info = nci_get_drvdata(ndev);
	int r = 0;

	mutex_lock(&info->info_lock);

	if (info->removing) {
		r = -ENODEV;
		goto close_exit;
	}

	if (info->phy_ops->set_mode)
		r = info->phy_ops->set_mode(info->phy_id, NXP_NCI_MODE_COLD);

	info->mode = NXP_NCI_MODE_COLD;

close_exit:
	mutex_unlock(&info->info_lock);
	return r;
}

static int nxp_nci_send(struct nci_dev *ndev, struct sk_buff *skb)
{
	struct nxp_nci_info *info = nci_get_drvdata(ndev);
	int r;

	/* ->send() runs under ndev->req_lock (or from the NCI workqueues), so
	 * it must not take info_lock: the lock order is req_lock -> info_lock
	 * (nci_close_device() calls ops->close() with req_lock held).  A plain
	 * READ_ONCE() is enough to observe the removal flag without creating
	 * that inversion.
	 */
	if (READ_ONCE(info->removing)) {
		kfree_skb(skb);
		return -ENODEV;
	}

	if (!info->phy_ops->write) {
		kfree_skb(skb);
		return -EOPNOTSUPP;
	}

	if (info->mode != NXP_NCI_MODE_NCI) {
		kfree_skb(skb);
		return -EINVAL;
	}

	r = info->phy_ops->write(info->phy_id, skb);
	if (r < 0) {
		kfree_skb(skb);
		return r;
	}

	consume_skb(skb);
	return 0;
}

static int nxp_nci_rf_pll_unlocked_ntf(struct nci_dev *ndev,
				       struct sk_buff *skb)
{
	nfc_err(&ndev->nfc_dev->dev,
		"PLL didn't lock. Missing or unstable clock?\n");

	return 0;
}

static int nxp_nci_rf_txldo_error_ntf(struct nci_dev *ndev,
				      struct sk_buff *skb)
{
	nfc_err(&ndev->nfc_dev->dev,
		"RF transmitter couldn't start. Bad power and/or configuration?\n");

	return 0;
}

static const struct nci_driver_ops nxp_nci_core_ops[] = {
	{
		.opcode = NXP_NCI_RF_PLL_UNLOCKED_NTF,
		.ntf = nxp_nci_rf_pll_unlocked_ntf,
	},
	{
		.opcode = NXP_NCI_RF_TXLDO_ERROR_NTF,
		.ntf = nxp_nci_rf_txldo_error_ntf,
	},
};

static const struct nci_ops nxp_nci_ops = {
	.open = nxp_nci_open,
	.close = nxp_nci_close,
	.send = nxp_nci_send,
	.fw_download = nxp_nci_fw_download,
	.core_ops = nxp_nci_core_ops,
	.n_core_ops = ARRAY_SIZE(nxp_nci_core_ops),
};

int nxp_nci_probe(void *phy_id, struct device *pdev,
		  const struct nxp_nci_phy_ops *phy_ops,
		  unsigned int max_payload,
		  struct nci_dev **ndev)
{
	struct nxp_nci_info *info;
	int r;

	info = devm_kzalloc(pdev, sizeof(struct nxp_nci_info), GFP_KERNEL);
	if (!info)
		return -ENOMEM;

	info->phy_id = phy_id;
	info->phy_ops = phy_ops;
	info->max_payload = max_payload;
	INIT_WORK(&info->fw_info.work, nxp_nci_fw_work);
	init_completion(&info->fw_info.cmd_completion);
	mutex_init(&info->info_lock);

	if (info->phy_ops->set_mode) {
		r = info->phy_ops->set_mode(info->phy_id, NXP_NCI_MODE_COLD);
		if (r < 0)
			return r;
	}

	info->mode = NXP_NCI_MODE_COLD;

	info->ndev = nci_allocate_device(&nxp_nci_ops, NXP_NCI_NFC_PROTOCOLS,
					 NXP_NCI_HDR_LEN, 0);
	if (!info->ndev)
		return -ENOMEM;

	nci_set_parent_dev(info->ndev, pdev);
	nci_set_drvdata(info->ndev, info);
	r = nci_register_device(info->ndev);
	if (r < 0) {
		nci_free_device(info->ndev);
		return r;
	}

	*ndev = info->ndev;
	return r;
}
EXPORT_SYMBOL(nxp_nci_probe);

/*
 * Locking and memory lifetime for teardown
 * ----------------------------------------
 * nci_unregister_device() must be called without info_lock.  When the
 * controller is up it runs nci_close_device(), which calls ops->close() with
 * ndev->req_lock held, and nxp_nci_close() takes info_lock.  Calling
 * nci_unregister_device() while holding info_lock therefore makes the same
 * task take info_lock twice (here and in the close callback) and the unbind
 * hangs forever - the device cannot even be recovered by rmmod because the
 * driver is built in.
 *
 * The teardown is therefore split in three steps:
 *
 *  1. Publish ->removing under info_lock.  Every NCI callback (open, close,
 *     send, fw_download) and the firmware work item refuse to touch phy_id
 *     once the flag is visible, so no new data is queued after this point.
 *  2. Drain the firmware work item *outside* info_lock.  nxp_nci_fw_work()
 *     takes info_lock itself, so cancel_work_sync() under the lock would
 *     deadlock against the very work it waits for.  Step 1 guarantees that
 *     the work cannot be re-queued while it is drained.
 *  3. Power the controller down under info_lock, then unregister and free the
 *     nci_dev outside of it so that the close callback can take info_lock on
 *     its own.  A pending firmware download is completed here as well: the
 *     work item was drained in step 2, and nxp_nci_fw_work_complete() expects
 *     info_lock (its other caller, nxp_nci_fw_work(), holds it).
 *
 * nci_unregister_device() ends with nci_close_device(), which flushes the
 * cmd/tx workqueues and takes req_lock; once it returns no ->send() can still
 * be running.  That is what makes it safe for the driver core to release the
 * devres allocations (the i2c phy and this info) right after ->remove()
 * returns: nothing can reach phy_id any more.
 *
 * Note on cost: while the controller is up, nci_close_device() issues a
 * CORE_RESET and the caller's link layer has already released the IRQ (see
 * nxp_nci_i2c_remove()), so that request waits out NCI_RESET_TIMEOUT (5 s)
 * before the close callback runs.  It is a bounded delay, not a hang, and the
 * alternative (unregistering before free_irq()) would let the threaded IRQ
 * handler run against a destroyed nci_dev.
 */
void nxp_nci_remove(struct nci_dev *ndev)
{
	struct nxp_nci_info *info = nci_get_drvdata(ndev);

	/* Step 1: stop new callbacks and new work from being issued. */
	mutex_lock(&info->info_lock);
	WRITE_ONCE(info->removing, true);
	mutex_unlock(&info->info_lock);

	/* Step 2: drain the firmware work item without holding info_lock. */
	cancel_work_sync(&info->fw_info.work);

	/* Step 3: power down under info_lock, then unregister outside of it. */
	mutex_lock(&info->info_lock);

	if (info->mode == NXP_NCI_MODE_FW) {
		/* nxp_nci_fw_work_complete() expects info_lock (the work item
		 * holds it when calling) and powers the controller down itself,
		 * so there is no extra set_mode() here.
		 */
		nxp_nci_fw_work_complete(info, -ESHUTDOWN);
	} else if (info->phy_ops->set_mode) {
		info->phy_ops->set_mode(info->phy_id, NXP_NCI_MODE_COLD);
		info->mode = NXP_NCI_MODE_COLD;
	}

	mutex_unlock(&info->info_lock);

	nci_unregister_device(ndev);
	nci_free_device(ndev);
}
EXPORT_SYMBOL(nxp_nci_remove);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("NXP NCI NFC driver");
MODULE_AUTHOR("Clément Perrochaud <clement.perrochaud@nxp.com>");
