// SPDX-License-Identifier: GPL-2.0
// Copyright (c) 2011-2017, The Linux Foundation. All rights reserved.
// Copyright (c) 2018, Linaro Limited

#include <linux/atomic.h>
#include <linux/completion.h>
#include <linux/device/driver.h>
#include <linux/refcount.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/wait.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/sched.h>
#include <linux/of.h>
#include <linux/of_platform.h>
#include <linux/jiffies.h>
#include <linux/workqueue.h>
#include <linux/soc/qcom/apr.h>
#include "q6core.h"
#include "q6dsp-errno.h"

#define Q6_READY_TIMEOUT_MS 100
#define Q6_READY_MIN_DELAY_MS 100U
#define Q6_READY_MAX_DELAY_MS 1000U
#define AVCS_CMD_ADSP_EVENT_GET_STATE		0x0001290C
#define AVCS_CMDRSP_ADSP_EVENT_GET_STATE	0x0001290D
#define AVCS_GET_VERSIONS       0x00012905
#define AVCS_GET_VERSIONS_RSP   0x00012906
#define AVCS_CMD_GET_FWK_VERSION	0x001292c
#define AVCS_CMDRSP_GET_FWK_VERSION	0x001292d

struct avcs_svc_info {
	uint32_t service_id;
	uint32_t version;
} __packed;

struct avcs_cmdrsp_get_version {
	uint32_t build_id;
	uint32_t num_services;
	struct avcs_svc_info svc_api_info[];
} __packed;

/* for ADSP2.8 and above */
struct avcs_svc_api_info {
	uint32_t service_id;
	uint32_t api_version;
	uint32_t api_branch_version;
} __packed;

struct avcs_cmdrsp_get_fwk_version {
	uint32_t build_major_version;
	uint32_t build_minor_version;
	uint32_t build_branch_version;
	uint32_t build_subbranch_version;
	uint32_t num_services;
	struct avcs_svc_api_info svc_api_info[];
} __packed;

struct q6core {
	struct apr_device *adev;
	refcount_t users;
	struct completion released;
	wait_queue_head_t wait;
	struct mutex lock;
	/* Protect transaction state shared with the APR callback and teardown. */
	spinlock_t response_lock;
	struct delayed_work ready_work;
	unsigned int ready_delay_ms;
	bool ready;
	bool dying;
	bool waiting;
	bool completed;
	u32 token;
	u32 command_opcode;
	u32 response_opcode;
	u32 status;
	int result;
	u32 avcs_state;
	struct avcs_cmdrsp_get_fwk_version *fwk_version;
	struct avcs_cmdrsp_get_version *svc_version;
	bool is_version_requested;
};

/* Protect both publication and reference acquisition, including callbacks. */
static DEFINE_SPINLOCK(q6core_lock);
static struct q6core *g_core;
/* Do not reuse the previous service instance's tokens after SSR. */
static atomic_t q6core_token = ATOMIC_INIT(0);

static struct q6core *q6core_get(struct apr_device *adev)
{
	struct q6core *core;
	unsigned long flags;

	spin_lock_irqsave(&q6core_lock, flags);
	core = g_core;
	if (core && (!adev || core->adev == adev))
		refcount_inc(&core->users);
	else
		core = NULL;
	spin_unlock_irqrestore(&q6core_lock, flags);

	return core;
}

static void q6core_put(struct q6core *core)
{
	if (refcount_dec_and_test(&core->users))
		complete(&core->released);
}

static int q6core_callback(struct apr_device *adev, const struct apr_resp_pkt *data)
{
	struct q6core *core = q6core_get(adev);
	const struct aprv2_ibasic_rsp_result_t *result;
	const struct apr_hdr *hdr = &data->hdr;
	unsigned long flags;
	int ret = 0;

	if (!core)
		return 0;

	spin_lock_irqsave(&core->response_lock, flags);
	if (core->dying || !core->waiting || core->completed ||
	    hdr->token != core->token)
		goto out;

	if (hdr->opcode == APR_BASIC_RSP_RESULT) {
		if (data->payload_size < (int)sizeof(*result) || !data->payload) {
			ret = -EPROTO;
			goto done;
		}
		result = data->payload;
		if (result->opcode != core->command_opcode)
			goto out;
		/* Successful ACKs precede the dedicated response payload. */
		if (!result->status)
			goto out;
		core->status = result->status;
		goto done;
	}

	if (hdr->opcode != core->response_opcode)
		goto out;

	switch (hdr->opcode) {
	case AVCS_CMDRSP_GET_FWK_VERSION: {
		const struct avcs_cmdrsp_get_fwk_version *fwk;
		size_t len;

		if (data->payload_size < (int)sizeof(*fwk) || !data->payload) {
			ret = -EPROTO;
			break;
		}
		fwk = data->payload;
		if (fwk->num_services > (data->payload_size - sizeof(*fwk)) /
					sizeof(fwk->svc_api_info[0])) {
			ret = -EPROTO;
			break;
		}
		len = struct_size(fwk, svc_api_info, fwk->num_services);
		core->fwk_version = kmemdup(fwk, len, GFP_ATOMIC);
		if (!core->fwk_version)
			ret = -ENOMEM;
		break;
	}
	case AVCS_GET_VERSIONS_RSP: {
		const struct avcs_cmdrsp_get_version *v;
		size_t len;

		if (data->payload_size < (int)sizeof(*v) || !data->payload) {
			ret = -EPROTO;
			break;
		}
		v = data->payload;
		if (v->num_services > (data->payload_size - sizeof(*v)) /
				      sizeof(v->svc_api_info[0])) {
			ret = -EPROTO;
			break;
		}
		len = struct_size(v, svc_api_info, v->num_services);
		core->svc_version = kmemdup(v, len, GFP_ATOMIC);
		if (!core->svc_version)
			ret = -ENOMEM;
		break;
	}
	case AVCS_CMDRSP_ADSP_EVENT_GET_STATE:
		if (data->payload_size < (int)sizeof(core->avcs_state) || !data->payload) {
			ret = -EPROTO;
			break;
		}
		memcpy(&core->avcs_state, data->payload, sizeof(core->avcs_state));
		break;
	default:
		goto out;
	}

done:
	core->result = ret;
	WRITE_ONCE(core->completed, true);
	wake_up(&core->wait);
out:
	spin_unlock_irqrestore(&core->response_lock, flags);
	q6core_put(core);
	return ret;
}

/* Caller holds core->lock, serializing requests and version cache access. */
static int q6core_query(struct q6core *core, u32 command, u32 response)
{
	struct apr_pkt pkt = {};
	unsigned long flags;
	u32 status = 0;
	int ret;

	pkt.hdr.hdr_field = APR_HDR_FIELD(APR_MSG_TYPE_SEQ_CMD,
					APR_HDR_LEN(APR_HDR_SIZE), APR_PKT_VER);
	pkt.hdr.pkt_size = APR_HDR_SIZE;
	pkt.hdr.opcode = command;

	spin_lock_irqsave(&core->response_lock, flags);
	if (core->dying) {
		spin_unlock_irqrestore(&core->response_lock, flags);
		ret = -ENODEV;
		goto out;
	}
	core->token = atomic_inc_return(&q6core_token);
	if (!core->token)
		core->token = atomic_inc_return(&q6core_token);
	pkt.hdr.token = core->token;
	core->command_opcode = command;
	core->response_opcode = response;
	core->status = 0;
	core->result = 0;
	core->avcs_state = 0;
	core->waiting = true;
	WRITE_ONCE(core->completed, false);
	spin_unlock_irqrestore(&core->response_lock, flags);

	ret = apr_send_pkt(core->adev, &pkt);
	if (ret >= 0)
		wait_event_timeout(core->wait, READ_ONCE(core->completed) ||
				   READ_ONCE(core->dying),
				   msecs_to_jiffies(Q6_READY_TIMEOUT_MS));

	spin_lock_irqsave(&core->response_lock, flags);
	core->waiting = false;
	if (core->dying) {
		ret = -ENODEV;
	} else if (ret >= 0) {
		if (!core->completed)
			ret = -ETIMEDOUT;
		else if (core->status == ADSP_EUNSUPPORTED)
			ret = -EOPNOTSUPP;
		else if (command == AVCS_CMD_ADSP_EVENT_GET_STATE &&
			 (core->status == ADSP_EBUSY || core->status == ADSP_ENOTREADY))
			ret = -EAGAIN;
		else if (core->status)
			ret = -EINVAL;
		else
			ret = core->result;
	}
	status = core->status;
	spin_unlock_irqrestore(&core->response_lock, flags);

out:
	if (ret < 0 && ret != -EOPNOTSUPP &&
	    (command == AVCS_CMD_GET_FWK_VERSION || command == AVCS_GET_VERSIONS))
		dev_warn(&core->adev->dev,
			 "version query failed: command %#x token %#x response %#x DSP status %#x: %d\n",
			 command, pkt.hdr.token, response, status, ret);

	return ret;
}

/**
 * q6core_get_svc_api_info() - Get version number of a service.
 *
 * @svc_id: service id of the service.
 * @ainfo: Valid struct pointer to fill svc api information.
 *
 * Return: zero on success and error code on failure or unsupported
 */
int q6core_get_svc_api_info(int svc_id, struct q6core_svc_api_info *ainfo)
{
	struct q6core *core;
	int i, ret = -ENOTSUPP;

	if (!ainfo)
		return -EINVAL;
	core = q6core_get(NULL);
	if (!core)
		return -ENODEV;

	mutex_lock(&core->lock);
	if (!core->is_version_requested) {
		ret = q6core_query(core, AVCS_CMD_GET_FWK_VERSION,
				   AVCS_CMDRSP_GET_FWK_VERSION);
		if (ret == -EOPNOTSUPP)
			ret = q6core_query(core, AVCS_GET_VERSIONS, AVCS_GET_VERSIONS_RSP);
		if (ret && ret != -EOPNOTSUPP)
			goto out;
		core->is_version_requested = true;
		if (core->fwk_version)
			dev_info(&core->adev->dev,
				 "AVCS firmware %u.%u.%u.%u, %u services\n",
				 core->fwk_version->build_major_version,
				 core->fwk_version->build_minor_version,
				 core->fwk_version->build_branch_version,
				 core->fwk_version->build_subbranch_version,
				 core->fwk_version->num_services);
	}

	ret = -ENOTSUPP;
	if (core->fwk_version) {
		for (i = 0; i < core->fwk_version->num_services; i++) {
			struct avcs_svc_api_info *info;

			info = &core->fwk_version->svc_api_info[i];
			if (svc_id != info->service_id)
				continue;

			ainfo->api_version = info->api_version;
			ainfo->api_branch_version = info->api_branch_version;
			dev_info(&core->adev->dev, "service %#x API %#x branch %#x\n",
				 svc_id, ainfo->api_version, ainfo->api_branch_version);
			ret = 0;
			break;
		}
	} else if (core->svc_version) {
		for (i = 0; i < core->svc_version->num_services; i++) {
			struct avcs_svc_info *info;

			info = &core->svc_version->svc_api_info[i];
			if (svc_id != info->service_id)
				continue;

			ainfo->api_version = info->version;
			ainfo->api_branch_version = 0;
			ret = 0;
			break;
		}
	}
out:
	mutex_unlock(&core->lock);
	q6core_put(core);
	return ret;
}
EXPORT_SYMBOL_GPL(q6core_get_svc_api_info);

/**
 * q6core_is_adsp_ready() - Get status of adsp
 * @adev: APR consumer checking its transport's CORE
 *
 * Return: true when the current CORE instance has confirmed readiness.
 */
bool q6core_is_adsp_ready(struct apr_device *adev)
{
	struct q6core *core = q6core_get(NULL);
	bool ready;

	if (!core)
		return false;

	ready = core->adev->dev.parent == adev->dev.parent &&
		READ_ONCE(core->ready) && !READ_ONCE(core->dying);
	q6core_put(core);
	return ready;
}
EXPORT_SYMBOL_GPL(q6core_is_adsp_ready);

static int q6core_retry_consumer(struct device *dev, void *data)
{
	struct q6core *core = data;

	if (dev->parent != core->adev->dev.parent)
		return 0;

	switch (to_apr_device(dev)->svc_id) {
	case APR_SVC_AFE:
	case APR_SVC_ASM:
	case APR_SVC_ADM:
		driver_deferred_probe_trigger_device(dev);
		break;
	}
	return 0;
}

static void q6core_check_ready(struct work_struct *work)
{
	struct q6core *core = container_of(to_delayed_work(work), struct q6core, ready_work);
	bool ready;
	int ret;

	mutex_lock(&core->lock);
	ret = q6core_query(core, AVCS_CMD_ADSP_EVENT_GET_STATE,
			   AVCS_CMDRSP_ADSP_EVENT_GET_STATE);
	/* Older firmware does not implement the readiness query. */
	ready = ret == -EOPNOTSUPP || (!ret && core->avcs_state);
	WRITE_ONCE(core->ready, ready);
	mutex_unlock(&core->lock);

	if (READ_ONCE(core->dying))
		return;

	if (ready) {
		bus_for_each_dev(&aprbus, NULL, core, q6core_retry_consumer);
	} else if (!ret || ret == -EBUSY || ret == -EAGAIN ||
		   ret == -ETIMEDOUT || ret == -ENOTCONN) {
		schedule_delayed_work(&core->ready_work, msecs_to_jiffies(core->ready_delay_ms));
		core->ready_delay_ms = min(core->ready_delay_ms * 2, Q6_READY_MAX_DELAY_MS);
	}
}

static int q6core_probe(struct apr_device *adev)
{
	struct q6core *core;
	unsigned long flags;

	core = kzalloc(sizeof(*core), GFP_KERNEL);
	if (!core)
		return -ENOMEM;

	mutex_init(&core->lock);
	spin_lock_init(&core->response_lock);
	refcount_set(&core->users, 1);
	init_completion(&core->released);
	init_waitqueue_head(&core->wait);
	core->adev = adev;
	INIT_DELAYED_WORK(&core->ready_work, q6core_check_ready);
	core->ready_delay_ms = Q6_READY_MIN_DELAY_MS;

	spin_lock_irqsave(&q6core_lock, flags);
	if (g_core) {
		spin_unlock_irqrestore(&q6core_lock, flags);
		kfree(core);
		return -EBUSY;
	}
	dev_set_drvdata(&adev->dev, core);
	g_core = core;
	spin_unlock_irqrestore(&q6core_lock, flags);

	schedule_delayed_work(&core->ready_work, 0);
	return 0;
}

static void q6core_exit(struct apr_device *adev)
{
	struct q6core *core;
	unsigned long flags;

	spin_lock_irqsave(&q6core_lock, flags);
	core = dev_get_drvdata(&adev->dev);
	g_core = NULL;
	dev_set_drvdata(&adev->dev, NULL);
	spin_unlock_irqrestore(&q6core_lock, flags);

	spin_lock_irqsave(&core->response_lock, flags);
	WRITE_ONCE(core->dying, true);
	wake_up(&core->wait);
	spin_unlock_irqrestore(&core->response_lock, flags);

	cancel_delayed_work_sync(&core->ready_work);
	q6core_put(core);
	wait_for_completion(&core->released);
	kfree(core->fwk_version);
	kfree(core->svc_version);
	kfree(core);
}

#ifdef CONFIG_OF
static const struct of_device_id q6core_device_id[]  = {
	{ .compatible = "qcom,q6core" },
	{},
};
MODULE_DEVICE_TABLE(of, q6core_device_id);
#endif

static struct apr_driver qcom_q6core_driver = {
	.probe = q6core_probe,
	.remove = q6core_exit,
	.callback = q6core_callback,
	.driver = {
		.name = "qcom-q6core",
		.of_match_table = of_match_ptr(q6core_device_id),
	},
};

module_apr_driver(qcom_q6core_driver);
MODULE_DESCRIPTION("q6 core");
MODULE_LICENSE("GPL v2");
