// SPDX-License-Identifier: GPL-2.0
/*
 * Copyright (c) 2019 MediaTek Inc.
 */

#include <linux/module.h>       /* needed by all modules */
#include <linux/init.h>         /* needed by module macros */
#include <linux/device.h>
#include <linux/debugfs.h>
#include "adsp_logger.h"
#include <linux/io.h>
#include <linux/interrupt.h>
#include <linux/suspend.h>
#include <linux/arm-smccc.h>    /* for Kernel Native SMC API */
#include <linux/soc/mediatek/mtk_sip_svc.h> /* for SMC ID table */
#include "adsp_clk.h"
#include "adsp_timesync.h"
#include "adsp_semaphore.h"
#include "adsp_platform.h"
#include "adsp_platform_driver.h"
#include "adsp_excep.h"
#include "adsp_mbox.h"
#include "adsp_core.h"

#define adsp_smc_send(_opid, _val1, _val2)                   \
({                                                           \
	struct arm_smccc_res res;                            \
	arm_smccc_smc(MTK_SIP_KERNEL_ADSP_CONTROL,           \
		      _opid, _val1, _val2, 0, 0, 0, 0, &res);\
	res.a0;                                              \
})

static int (*ipi_queue_send_msg_handler)(
		uint32_t core_id, /* enum adsp_core_id */
		uint32_t ipi_id,  /* enum adsp_ipi_id */
		void *buf,
		uint32_t len,
		uint32_t wait_ms);

struct adsp_priv *adsp_cores[ADSP_CORE_TOTAL];
struct adspsys_priv *adspsys;
static bool timesync_initialized, exception_initialized, pm_registered;
static bool sys_misc_registered, notify_registered, power_enabled;
static DEFINE_MUTEX(adsp_irq_lock);
static bool irq_requested[ADSP_CORE_TOTAL][ADSP_IRQ_NUM];
static bool irq_wake_enabled[ADSP_CORE_TOTAL][ADSP_IRQ_NUM];
static bool irqs_stopping;

const struct attribute_group *adspsys_attr_groups[] = {
	&adsp_excep_attr_group,
	NULL,
};

/* protect access tcm if set reset flag */
static DEFINE_MUTEX(access_lock);

/* notifier */
static BLOCKING_NOTIFIER_HEAD(adsp_notifier_list);

/* ------------------------------------------------ */
struct adsp_priv *_get_adsp_core(void *ptr, int id)
{
	if (ptr)
		return container_of(ptr, struct adsp_priv, mdev);

	if (id < get_adsp_core_total() && id >= 0)
		return adsp_cores[id];

	return NULL;
}

void set_adsp_state(struct adsp_priv *pdata, int state)
{
	pdata->state = state;
}
EXPORT_SYMBOL(set_adsp_state);

int get_adsp_state(struct adsp_priv *pdata)
{
	return pdata->state;
}
EXPORT_SYMBOL(get_adsp_state);

int is_adsp_ready(u32 cid)
{
	if (unlikely(cid >= get_adsp_core_total()))
		return -EINVAL;

	if (unlikely(!adsp_cores[cid]))
		return -EINVAL;

	return (adsp_cores[cid]->state == ADSP_RUNNING);
}
EXPORT_SYMBOL(is_adsp_ready);

u32 get_adsp_core_total(void)
{
	return adspsys ? adspsys->num_cores : 0;
}
EXPORT_SYMBOL(get_adsp_core_total);

bool is_adsp_system_running(void)
{
	unsigned int id;

	for (id = 0; id < get_adsp_core_total(); id++) {
		if (is_adsp_ready(id) > 0)
			return true;
	}
	return false;
}

int adsp_copy_to_sharedmem(struct adsp_priv *pdata, int id, const void *src,
			   int count)
{
	void __iomem *dst = NULL;
	const struct sharedmem_info *item;

	if (unlikely(!pdata || !pdata->dtcm || count < 0 ||
		     (unsigned int)id >= ADSP_SHAREDMEM_NUM))
		return 0;

	item = pdata->mapping_table + id;
	if (item->offset)
		dst = pdata->dtcm + pdata->dtcm_size - item->offset;

	if (unlikely(!dst || !src))
		return 0;

	if (count > item->size)
		count = item->size;

	memcpy_toio(dst, src, count);

	return count;
}
EXPORT_SYMBOL(adsp_copy_to_sharedmem);

int adsp_copy_from_sharedmem(struct adsp_priv *pdata, int id, void *dst,
			     int count)
{
	void __iomem *src = NULL;
	const struct sharedmem_info *item;

	if (unlikely(!pdata || !pdata->dtcm || count < 0 ||
		     (unsigned int)id >= ADSP_SHAREDMEM_NUM))
		return 0;

	item = pdata->mapping_table + id;
	if (item->offset)
		src = pdata->dtcm + pdata->dtcm_size - item->offset;

	if (unlikely(!dst || !src))
		return 0;

	if (count > item->size)
		count = item->size;

	memcpy_fromio(dst, src, count);

	return count;
}
EXPORT_SYMBOL(adsp_copy_from_sharedmem);

void hook_ipi_queue_send_msg_handler(
	int (*send_msg_handler)(
		uint32_t core_id, /* enum adsp_core_id */
		uint32_t ipi_id,  /* enum adsp_ipi_id */
		void *buf,
		uint32_t len,
		uint32_t wait_ms))
{
	ipi_queue_send_msg_handler = send_msg_handler;
}
EXPORT_SYMBOL(hook_ipi_queue_send_msg_handler);

void unhook_ipi_queue_send_msg_handler(void)
{
	ipi_queue_send_msg_handler = NULL;
}
EXPORT_SYMBOL(unhook_ipi_queue_send_msg_handler);

enum adsp_ipi_status adsp_push_message(enum adsp_ipi_id id, void *buf,
			unsigned int len, unsigned int wait_ms,
			unsigned int core_id)
{
	int ret = -1;

	/* send msg to queue */
	if (ipi_queue_send_msg_handler)
		ret = ipi_queue_send_msg_handler(core_id, id, buf, len, wait_ms);
	else
		ret = adsp_send_message(id, buf, len, wait_ms, core_id);

	return (ret == 0) ? ADSP_IPI_DONE : ADSP_IPI_ERROR;
}
EXPORT_SYMBOL(adsp_push_message);

enum adsp_ipi_status adsp_send_message(enum adsp_ipi_id id, void *buf,
			unsigned int len, unsigned int wait,
			unsigned int core_id)
{
	struct adsp_priv *pdata = NULL;
	struct mtk_ipi_msg msg = {0};

	if (core_id >= get_adsp_core_total() || !buf ||
	    (unsigned int)id >= ADSP_NR_IPI ||
	    len > SHARE_BUF_SIZE - sizeof(msg.ipihd))
		return ADSP_IPI_ERROR;

	pdata = get_adsp_core_by_id(core_id);

	if (!pdata || get_adsp_state(pdata) != ADSP_RUNNING) {
		pr_notice("%s, adsp not enabled, id=%d", __func__, id);
		return ADSP_IPI_ERROR;
	}

	/* system is going to suspend, reject the following msg */
	if (id == ADSP_IPI_DVFS_SUSPEND)
		set_adsp_state(pdata, ADSP_SUSPENDING);

	msg.ipihd.id = id;
	msg.ipihd.len = len;
	msg.ipihd.options = 0xffff0000;
	msg.ipihd.reserved = 0xdeadbeef;
	msg.data = buf;

	return adsp_mbox_send(pdata->send_mbox, &msg, wait);
}
EXPORT_SYMBOL(adsp_send_message);

static irqreturn_t adsp_irq_top_handler(int irq, void *data)
{
	struct irq_t *pdata = (struct irq_t *)data;

	adsp_mt_clr_spm(pdata->cid);
	if (!pdata->clear_irq)
		return IRQ_NONE;

	pdata->clear_irq(pdata->cid);

	if (pdata->irq_cb)
		pdata->irq_cb(irq, pdata->data, pdata->cid);

	/* wake up bottom half if necessary */
	return pdata->thread_fn ? IRQ_WAKE_THREAD : IRQ_HANDLED;
}

static irqreturn_t adsp_irq_bottom_thread(int irq, void *data)
{
	struct irq_t *pdata = (struct irq_t *)data;

	pdata->thread_fn(irq, pdata->data, pdata->cid);
	return IRQ_HANDLED;
}

int adsp_threaded_irq_registration(u32 core_id, u32 irq_id,
				   void *handler, void *thread_fn, void *data)
{
	struct adsp_priv *pdata;
	struct irq_t *info;
	int ret;

	if (core_id >= ADSP_CORE_TOTAL || irq_id >= ADSP_IRQ_NUM ||
	    (!handler && !thread_fn))
		return -EINVAL;
	mutex_lock(&adsp_irq_lock);
	pdata = get_adsp_core_by_id(core_id);
	if (!pdata || irqs_stopping) {
		ret = -ESHUTDOWN;
		goto UNLOCK;
	}
	if (irq_requested[core_id][irq_id]) {
		ret = -EBUSY;
		goto UNLOCK;
	}
	info = &pdata->irq[irq_id];
	info->cid = core_id;
	info->irq_cb = handler;
	info->thread_fn = thread_fn;
	info->data = data;
	ret = devm_request_threaded_irq(pdata->dev, info->seq,
					adsp_irq_top_handler,
					thread_fn ? adsp_irq_bottom_thread : NULL,
					IRQF_TRIGGER_HIGH, pdata->name, info);
	if (ret)
		goto CLEAR_CALLBACKS;
	ret = enable_irq_wake(info->seq);
	if (ret) {
		devm_free_irq(pdata->dev, info->seq, info);
		goto CLEAR_CALLBACKS;
	}
	irq_requested[core_id][irq_id] = true;
	irq_wake_enabled[core_id][irq_id] = true;
	goto UNLOCK;

CLEAR_CALLBACKS:
	info->irq_cb = NULL;
	info->thread_fn = NULL;
	info->data = NULL;
UNLOCK:
	mutex_unlock(&adsp_irq_lock);
	return ret;
}
EXPORT_SYMBOL_GPL(adsp_threaded_irq_registration);

void adsp_irq_unregistration(u32 core_id, u32 irq_id)
{
	struct adsp_priv *pdata;
	struct irq_t *info;

	if (core_id >= ADSP_CORE_TOTAL || irq_id >= ADSP_IRQ_NUM)
		return;
	mutex_lock(&adsp_irq_lock);
	pdata = get_adsp_core_by_id(core_id);
	if (!pdata || !irq_requested[core_id][irq_id])
		goto UNLOCK;
	info = &pdata->irq[irq_id];
	if (irq_wake_enabled[core_id][irq_id])
		disable_irq_wake(info->seq);
	/* Match device and dev_id; devm_free_irq waits for both IRQ contexts
	 * before the audio consumer is permitted to free its data.
	 */
	devm_free_irq(pdata->dev, info->seq, info);
	irq_requested[core_id][irq_id] = false;
	irq_wake_enabled[core_id][irq_id] = false;
	info->irq_cb = NULL;
	info->thread_fn = NULL;
	info->data = NULL;
	if (irq_id == ADSP_IRQ_WDT_ID)
		pdata->wdt_registered = false;
UNLOCK:
	mutex_unlock(&adsp_irq_lock);
}
EXPORT_SYMBOL_GPL(adsp_irq_unregistration);

void adsp_register_notify(struct notifier_block *nb)
{
	blocking_notifier_chain_register(&adsp_notifier_list, nb);
}
EXPORT_SYMBOL(adsp_register_notify);

void adsp_unregister_notify(struct notifier_block *nb)
{
	blocking_notifier_chain_unregister(&adsp_notifier_list, nb);
}
EXPORT_SYMBOL(adsp_unregister_notify);

void adsp_extern_notify_chain(enum ADSP_NOTIFY_EVENT event)
{
#ifdef CFG_RECOVERY_SUPPORT
	blocking_notifier_call_chain(&adsp_notifier_list, event, NULL);
#endif
}

/* user-space event notify */
static int adsp_user_event_notify(struct notifier_block *nb,
				  unsigned long event, void *ptr)
{
	struct device *dev = adspsys->mdev.this_device;
	int ret = 0;

	if (!dev)
		return NOTIFY_DONE;

	switch (event) {
	case ADSP_EVENT_STOP:
		ret = kobject_uevent(&dev->kobj, KOBJ_OFFLINE);
		break;
	case ADSP_EVENT_READY:
		ret = kobject_uevent(&dev->kobj, KOBJ_ONLINE);
		break;
	default:
		pr_info("%s, ignore event %lu", __func__, event);
		break;
	}

	if (ret)
		pr_info("%s, uevnet(%lu) fail, ret %d", __func__, event, ret);

	return NOTIFY_OK;
}

struct notifier_block adsp_uevent_notifier = {
	.notifier_call = adsp_user_event_notify,
	.priority = AUDIO_HAL_FEATURE_PRI,
};

#if IS_ENABLED(CONFIG_PM)
static int adsp_pm_suspend_prepare(void)
{
	int cid = 0, ret = 0;
	struct adsp_priv *pdata = NULL;

	for (cid = get_adsp_core_total() - 1; cid >= 0; cid--) {
		pdata = adsp_cores[cid];

		if (pdata->state == ADSP_RUNNING) {
			ret = flush_suspend_work(pdata->id);

			pr_info("%s, flush_suspend_work ret %d, cid %d",
				__func__, ret, cid);
		}
	}

	if (is_adsp_system_running()) {
		adsp_timesync_suspend(APTIME_FREEZE);
		pr_info("%s, time sync freeze", __func__);

		adsp_smc_send(MTK_ADSP_KERNEL_OP_ENTER_LP, 0, 0);
	}

	return NOTIFY_DONE;
}

static int adsp_pm_post_suspend(void)
{
	if (is_adsp_system_running()) {
		adsp_timesync_resume();
		pr_info("%s, time sync unfreeze", __func__);

		adsp_smc_send(MTK_ADSP_KERNEL_OP_LEAVE_LP, 0, 0);
	}

	return NOTIFY_DONE;
}

static int adsp_pm_event(struct notifier_block *notifier,
			 unsigned long pm_event, void *unused)
{
	switch (pm_event) {
	case PM_POST_HIBERNATION:
		pr_notice("[ADSP] %s: reboot\n", __func__);
		adsp_reset();
		return NOTIFY_DONE;
	case PM_SUSPEND_PREPARE:
		return adsp_pm_suspend_prepare();
	case PM_POST_SUSPEND:
		return adsp_pm_post_suspend();
	}
	return NOTIFY_OK;
}

static struct notifier_block adsp_pm_notifier_block = {
	.notifier_call = adsp_pm_event,
	.priority = 0,
};
#endif

void adsp_select_clock_mode(enum adsp_clk_mode mode)
{
	if (adspsys)
		adspsys->clk_ops.select(mode);
}

int adsp_enable_clock(void)
{
	return adspsys ? adspsys->clk_ops.enable() : 0;
}

void adsp_disable_clock(void)
{
	if (adspsys)
		adspsys->clk_ops.disable();
}

void switch_adsp_power(bool on)
{
	if (on && !power_enabled) {
		if (adsp_enable_clock())
			return;
		adsp_select_clock_mode(CLK_DEFAULT_INIT);
		power_enabled = true;
	} else if (!on && power_enabled) {
		adsp_select_clock_mode(CLK_LOW_POWER);
		adsp_disable_clock();
		power_enabled = false;
	}
}

void adsp_latch_dump_region(bool en)
{
	/* MUST! latch/unlatch region symmetric */
	if (en) {
		mutex_lock(&access_lock);
		adsp_smc_send(MTK_ADSP_KERNEL_OP_CFG_LATCH, true, 0);
	} else {
		adsp_smc_send(MTK_ADSP_KERNEL_OP_CFG_LATCH, false, 0);
		mutex_unlock(&access_lock);
	}
}

void adsp_core_start(u32 cid)
{
	mutex_lock(&access_lock);
	adsp_smc_send(MTK_ADSP_KERNEL_OP_CORE_START, cid, 0);
	mutex_unlock(&access_lock);
}

void adsp_core_stop(u32 cid)
{
	adsp_smc_send(MTK_ADSP_KERNEL_OP_CORE_STOP, cid, 0);
}

int adsp_reset(void)
{
#ifdef CFG_RECOVERY_SUPPORT
	int ret = 0, cid = 0;
	struct adsp_priv *pdata;

	if (!is_adsp_axibus_idle()) {
		pr_info("%s, adsp_axibus busy try again", __func__);
		return -EAGAIN;
	}

	/* clear adsp cfg */
	adsp_smc_send(MTK_ADSP_KERNEL_OP_SYS_CLEAR, 0, 0);

	/* choose default clk mux */
	adsp_select_clock_mode(CLK_LOW_POWER);
	adsp_select_clock_mode(CLK_DEFAULT_INIT);

	/* reload adsp */
	adsp_smc_send(MTK_ADSP_KERNEL_OP_RELOAD, 0, 0);

	/* restart adsp */
	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];

		reinit_completion(&pdata->done);
		adsp_core_start(cid);
		ret = wait_for_completion_timeout(&pdata->done, HZ);

		if (unlikely(ret == 0)) {
			adsp_core_stop(cid);
			pr_warn("%s, core %d reset timeout\n", __func__, cid);
			return -ETIME;
		}
	}

	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];

		if (pdata->ops->after_bootup)
			pdata->ops->after_bootup(pdata);
	}

	pr_info("[ADSP] reset adsp done\n");
#endif
	return 0;
}

static void adsp_ready_ipi_handler(int id, void *data, unsigned int len)
{
	unsigned int cid;
	struct adsp_priv *pdata;

	if (!data || len < sizeof(cid))
		return;
	cid = *(unsigned int *)data;
	pdata = get_adsp_core_by_id(cid);

	if (unlikely(!pdata))
		return;

	if (!pdata || get_adsp_state(pdata) != ADSP_RUNNING) {
		set_adsp_state(pdata, ADSP_RUNNING);
		complete(&pdata->done);
	}
}

static void adsp_suspend_ipi_handler(int id, void *data, unsigned int len)
{
	unsigned int cid;
	struct adsp_priv *pdata;

	if (!data || len < sizeof(cid))
		return;
	cid = *(unsigned int *)data;
	pdata = get_adsp_core_by_id(cid);

	if (unlikely(!pdata))
		return;

	complete(&pdata->done);
}

static int adsp_system_init(void)
{
	int ret = 0;

	if (!adspsys)
		return -EFAULT;

	adsp_hardware_init(adspsys);

	/* ipi of ready/suspend ack */
	adsp_ipi_registration(ADSP_IPI_ADSP_A_READY,
			      adsp_ready_ipi_handler,
			      "adsp_ready");
	adsp_ipi_registration(ADSP_IPI_DVFS_SUSPEND,
			      adsp_suspend_ipi_handler,
			      "adsp_suspend_ack");

	/* time sync with adsp */
	adsp_timesync_init();
	timesync_initialized = true;

	/* hw semaphore */
	adsp_semaphore_init(adspsys->desc->semaphore_ways,
			    adspsys->desc->semaphore_ctrl,
			    adspsys->desc->semaphore_retry);

	/* exception init */
	adspsys->workq = alloc_workqueue("adsp_wq", WQ_UNBOUND | WQ_HIGHPRI, 0);
	if (!adspsys->workq)
		return -ENOMEM;
	init_waitqueue_head(&adspsys->waitq);
	ret = init_adsp_exception_control(adspsys->dev, adspsys->workq, &adspsys->waitq);
	if (ret)
		return ret;
	exception_initialized = true;

#if IS_ENABLED(CONFIG_PM)
	ret = register_pm_notifier(&adsp_pm_notifier_block);
	if (ret)
		return ret;
	pm_registered = true;
#endif
	/* register misc device */
	adspsys->mdev.minor = MISC_DYNAMIC_MINOR;
	adspsys->mdev.name = "adsp";
	adspsys->mdev.fops = &adspsys_file_ops;
	adspsys->mdev.groups = adspsys_attr_groups;

	ret = misc_register(&adspsys->mdev);
	if (ret)
		return ret;
	sys_misc_registered = true;

	/* kernel event to userspace */
	adsp_register_notify(&adsp_uevent_notifier);
	notify_registered = true;

	return ret;
}

int adsp_system_bootup(void)
{
	int ret = 0, cid = 0;
	struct adsp_priv *pdata;

	if (!adspsys)
		return -ENODEV;
	for (cid = 0; cid < get_adsp_core_total(); cid++)
		if (!adsp_cores[cid])
			return -ENODEV;

	ret = adsp_system_init();
	if (ret)
		goto ERROR;

	switch_adsp_power(true);
	if (!power_enabled) {
		ret = -EIO;
		goto ERROR;
	}
	adsp_smc_send(MTK_ADSP_KERNEL_OP_SYS_CLEAR, 0, 0);

	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];
		if (unlikely(!pdata)) {
			ret = -EFAULT;
			goto ERROR;
		}

		ret = pdata->ops->initialize(pdata);
		if (unlikely(ret)) {
			pr_warn("%s, initialize %d is fail\n", __func__, cid);
			goto ERROR;
		}

		reinit_completion(&pdata->done);
		adsp_core_start(cid);
		ret = wait_for_completion_timeout(&pdata->done, 2 * HZ);

		if (unlikely(ret == 0)) {
			adsp_core_stop(cid);
			pr_warn("%s, core %d boot_up timeout\n", __func__, cid);
			ret = -ETIME;
			goto ERROR;
		}
	}

	adsp_register_feature(SYSTEM_FEATURE_ID); /* regi for trigger suspend */

	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];

		if (pdata->ops->after_bootup)
			pdata->ops->after_bootup(pdata);
	}

	adsp_deregister_feature(SYSTEM_FEATURE_ID);
	pr_info("%s done\n", __func__);
	return 0;

ERROR:
	pr_info("%s fail ret(%d)\n", __func__, ret);
	return ret;
}
EXPORT_SYMBOL(adsp_system_bootup);

/* Stop asynchronous users before the platform driver's devres are released. */
void adsp_system_shutdown(void)
{
	int cid, irq_id;
	struct adsp_priv *pdata;

	mutex_lock(&adsp_irq_lock);
	irqs_stopping = true;
	mutex_unlock(&adsp_irq_lock);
	if (!adspsys)
		return;
	if (notify_registered) {
		adsp_extern_notify_chain(ADSP_EVENT_STOP);
		adsp_unregister_notify(&adsp_uevent_notifier);
		notify_registered = false;
	}
#if IS_ENABLED(CONFIG_PM)
	if (pm_registered) {
		unregister_pm_notifier(&adsp_pm_notifier_block);
		pm_registered = false;
	}
#endif
	if (timesync_initialized) {
		adsp_timesync_stop();
		timesync_initialized = false;
	}
	adsp_mbox_stop();
	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];
		if (!pdata)
			continue;
		set_adsp_state(pdata, ADSP_RESET);
		for (irq_id = 0; irq_id < ADSP_IRQ_NUM; irq_id++)
			adsp_irq_unregistration(cid, irq_id);
	}
	if (adspsys->workq)
		wake_up(&adspsys->waitq);
	if (exception_initialized) {
		deinit_adsp_exception_control();
		exception_initialized = false;
	}
	for (cid = 0; cid < get_adsp_core_total(); cid++) {
		pdata = adsp_cores[cid];
		if (!pdata)
			continue;
		if (pdata->log_ctrl)
			cancel_delayed_work_sync(&pdata->log_ctrl->work);
		deinit_adsp_feature_control(cid);
		if (pdata->misc_registered)
			misc_deregister(&pdata->mdev);
		debugfs_remove(pdata->debugfs);
		kfree(pdata->log_ctrl);
		pdata->log_ctrl = NULL;
		if (power_enabled)
			adsp_core_stop(cid);
	}
	adsp_ipi_unregistration(ADSP_IPI_ADSP_A_READY);
	adsp_ipi_unregistration(ADSP_IPI_DVFS_SUSPEND);
	adsp_ipi_unregistration(ADSP_IPI_LOGGER_INIT);
	adsp_ipi_unregistration(ADSP_IPI_SLB_INIT);
	if (sys_misc_registered) {
		misc_deregister(&adspsys->mdev);
		sys_misc_registered = false;
	}
	if (adspsys->workq) {
		destroy_workqueue(adspsys->workq);
		adspsys->workq = NULL;
	}
	switch_adsp_power(false);
	for (cid = 0; cid < ADSP_CORE_TOTAL; cid++)
		adsp_cores[cid] = NULL;
}
EXPORT_SYMBOL(adsp_system_shutdown);

void register_adspsys(struct adspsys_priv *mt_adspsys)
{
	mutex_lock(&adsp_irq_lock);
	adspsys = mt_adspsys;
	irqs_stopping = !mt_adspsys;
	mutex_unlock(&adsp_irq_lock);
	pr_info("%s(), %p done\n", __func__, mt_adspsys);
}
EXPORT_SYMBOL(register_adspsys);

void register_adsp_core(struct adsp_priv *pdata)
{
	adsp_cores[pdata->id] = pdata;
	pr_info("%s(), id %d, %p done\n", __func__, pdata->id, pdata);
}
EXPORT_SYMBOL(register_adsp_core);

MODULE_AUTHOR("Chien-Wei Hsu <Chien-Wei.Hsu@mediatek.com>");
MODULE_DESCRIPTION("MTK AUDIO DSP Device Driver");
MODULE_LICENSE("GPL v2");
