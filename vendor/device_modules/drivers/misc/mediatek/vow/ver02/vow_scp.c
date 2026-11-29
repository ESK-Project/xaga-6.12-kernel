// SPDX-License-Identifier: GPL-2.0
/*
 *  vow_scp.c  --  VoW SCP
 *
 *  Copyright (c) 2020 MediaTek Inc.
 *  Author: Michael HSiao <michael.hsiao@mediatek.com>
 */

/*****************************************************************************
 * Header Files
 *****************************************************************************/
#include <linux/delay.h>
#include "vow_scp.h"
#include <linux/mutex.h>
#include <linux/interrupt.h>

static DEFINE_MUTEX(vow_ipi_send_lock);
static_assert(sizeof(struct vow_ipi_send_info) == 9 * sizeof(u32));
static_assert(sizeof(struct vow_ipi_receive_info) == 26 * sizeof(u32));
static_assert(sizeof(struct vow_ipi_ack_info) == 2 * sizeof(u32));
static_assert(offsetof(struct vow_ipi_send_info, payload) == 8);
#include "vow.h"
#include "vow_assert.h"
#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
#include "scp.h"
#endif

#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
static int vow_ipi_recv_handler(unsigned int id,
				void *prdata,
				void *data,
				unsigned int len);
static int vow_ipi_ack_handler(unsigned int id,
			       void *prdata,
			       void *data,
			       unsigned int len);
#endif

unsigned int ipi_ack_return;
unsigned int ipi_ack_id;
unsigned int ipi_ack_data;

struct vow_ipi_receive_info vow_ipi_receive;
struct vow_ipi_ack_info vow_ipi_send_ack;
void (*ipi_rx_handle)(unsigned int a, void *b);
bool (*ipi_tx_ack_handle)(unsigned int a, unsigned int b);

/*****************************************************************************
 * Function
 ****************************************************************************/
unsigned int vow_check_scp_status(void)
{
#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
	return is_scp_ready(SCP_A_ID);
#else
	return 0;
#endif
}

static bool vow_rx_registered, vow_ack_registered;

void vow_ipi_unregister(void)
{
#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
	struct mtk_mbox_pin_recv *rx, *ack;
	int rx_irq, ack_irq;

	if (!vow_rx_registered && !vow_ack_registered)
		return;
	rx = scp_ipidev.table[IPI_IN_AUDIO_VOW_1].pin_recv;
	ack = scp_ipidev.table[IPI_IN_AUDIO_VOW_ACK_1].pin_recv;
	rx_irq = scp_ipidev.mbdev->info_table[rx->mbox].irq_num;
	ack_irq = scp_ipidev.mbdev->info_table[ack->mbox].irq_num;
	/* The generic unregister clears buffer pointers without IRQ draining.
	 * Quiesce the real mailbox IRQs before removing our endpoint callbacks.
	 */
	disable_irq(rx_irq);
	if (ack_irq != rx_irq)
		disable_irq(ack_irq);
	if (vow_rx_registered)
		mtk_ipi_unregister(&scp_ipidev, IPI_IN_AUDIO_VOW_1);
	if (vow_ack_registered)
		mtk_ipi_unregister(&scp_ipidev, IPI_IN_AUDIO_VOW_ACK_1);
	vow_rx_registered = vow_ack_registered = false;
	ipi_rx_handle = NULL;
	ipi_tx_ack_handle = NULL;
	if (ack_irq != rx_irq)
		enable_irq(ack_irq);
	enable_irq(rx_irq);
#endif
}

int vow_ipi_register(void (*ipi_rx_call)(unsigned int, void *),
		     bool (*ipi_tx_ack_call)(unsigned int, unsigned int))
{
#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
	int ret;

	if (!scp_ipidev.ipi_inited || !scp_ipidev.table || !scp_ipidev.mbdev)
		return -EPROBE_DEFER;
	if (!scp_ipidev.table[IPI_IN_AUDIO_VOW_1].pin_recv ||
	    !scp_ipidev.table[IPI_IN_AUDIO_VOW_ACK_1].pin_recv)
		return -ENODEV;
	ipi_rx_handle = ipi_rx_call;
	ipi_tx_ack_handle = ipi_tx_ack_call;
	ret = mtk_ipi_register(&scp_ipidev, IPI_IN_AUDIO_VOW_1,
			vow_ipi_recv_handler, NULL, &vow_ipi_receive);
	if (ret)
		return ret;
	vow_rx_registered = true;
	ret = mtk_ipi_register(&scp_ipidev, IPI_IN_AUDIO_VOW_ACK_1,
			vow_ipi_ack_handler, NULL, &vow_ipi_send_ack);
	if (ret) {
		vow_ipi_unregister();
		return ret;
	}
	vow_ack_registered = true;
	return 0;
#else
	return -EOPNOTSUPP;
#endif
}

#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
static int vow_ipi_recv_handler(unsigned int id,
				void *prdata,
				void *data,
				unsigned int len)
{
	struct vow_ipi_receive_info *ipi_info =
		(struct vow_ipi_receive_info *)data;

	if (!data || !ipi_rx_handle || len < VOW_IPI_HEADER_LENGTH)
		return -EINVAL;
	ipi_rx_handle(ipi_info->msg_id, (void *)ipi_info->msg_data);
	return 0;
}

static int vow_ipi_ack_handler(unsigned int id,
			       void *prdata,
			       void *data,
			       unsigned int len)
{
	struct vow_ipi_ack_info *ipi_info =
		(struct vow_ipi_ack_info *)data;

	if (!data || !ipi_tx_ack_handle || len < VOW_IPI_ACK_LENGTH)
		return -EINVAL;
	ipi_tx_ack_handle(ipi_info->msg_id, ipi_info->msg_data);
	ipi_ack_return = ipi_info->msg_need_ack;
	ipi_ack_id = ipi_info->msg_id;
	ipi_ack_data = ipi_info->msg_data;
	return 0;
}
#endif

int vow_ipi_send(unsigned int msg_id,
		  unsigned int payload_len,
		  unsigned int *payload,
		  unsigned int need_ack)
{
#if IS_ENABLED(CONFIG_MTK_TINYSYS_SCP_SUPPORT)
	bool ret = false;
	int ipi_result = -1;
	unsigned int retry_time = VOW_IPI_SEND_CNT_TIMEOUT;
	unsigned int retry_cnt = 0;
	unsigned int ack_time = VOW_IPI_WAIT_ACK_TIMEOUT;
	unsigned int ack_cnt = 0;
	unsigned int msg_need_ack = 0;
	unsigned int resend_cnt = 0;
	struct vow_ipi_send_info ipi_data = {0};

	if (msg_id > U8_MAX || payload_len > VOW_IPI_SEND_BUFFER_LENGTH ||
	    (payload_len && !payload) || need_ack > VOW_IPI_NEED_ACK)
		return IPI_SCP_SEND_FAIL;

	if (!vow_check_scp_status()) {
		VOWDRV_DEBUG("SCP is off, bypass send ipi id(%d)\n", msg_id);
		return IPI_SCP_SEND_FAIL;
	}
	if (vow_service_GetScpRecoverStatus() == true) {
		VOWDRV_DEBUG("scp is recovering, then break\n");
		return IPI_SCP_SEND_FAIL;
	}

	/* Serialize the ACK state shared by all native clients. */
	mutex_lock(&vow_ipi_send_lock);
	/* clear send buffer */
	memset(&ipi_data.payload[0], 0,
		sizeof(unsigned int) * VOW_IPI_SEND_BUFFER_LENGTH);

	resend_cnt = 0;
	msg_need_ack = need_ack;
	ipi_data.msg_id = msg_id;
	ipi_data.msg_need_ack = msg_need_ack;
	ipi_data.param1 = 0;
	ipi_data.param2 = 0;
	ipi_data.msg_length = payload_len;

	if (payload > 0) {
		/* have payload */
		memcpy(&ipi_data.payload[0], payload,
		       sizeof(unsigned int) * payload_len);
	}

RESEND_IPI:
	if (resend_cnt == VOW_IPI_RESEND_TIMES) {
		VOWDRV_DEBUG("%s(), resend over time, drop id:%d\n",
			__func__, msg_id);
		goto UNLOCK;
	}
	/* ipi ack reset */
	ipi_ack_return = 0;
	ipi_ack_id = 0xFF;
	ipi_ack_data = 0;

	for (retry_cnt = 0; retry_cnt <= retry_time; retry_cnt++) {
		ipi_result = mtk_ipi_send(&scp_ipidev,
					  IPI_OUT_AUDIO_VOW_1,
					  0,
					  &ipi_data,
					  VOW_IPI_HEADER_LENGTH + VOW_IPI_SEND_BUFFER_LENGTH,
					  0);
		if (ipi_result == IPI_ACTION_DONE) {
			if (retry_cnt != 0) {
				VOWDRV_DEBUG("%s(), ipi_id(%d) succeed after retry cnt =%d\n",
						 __func__,
						 msg_id,
						 retry_cnt);
			}
			break;
		} else {
			if (retry_cnt == retry_time) { // already retry max times
				VOWDRV_DEBUG("%s() ERROR, ipi_id(%d) Fail %d after retry cnt =%d\n",
						 __func__,
						 msg_id,
						 ipi_result,
						 retry_cnt);
			}
		}
		if (vow_service_GetScpRecoverStatus() == true) {
			VOWDRV_DEBUG("scp is recovering, then break\n");
			break;
		}
		msleep(VOW_WAITCHECK_INTERVAL_MS);
	}

	if (ipi_result == IPI_ACTION_DONE) {
		if (need_ack == VOW_IPI_NEED_ACK) {
			for (ack_cnt = 0; ack_cnt <= ack_time; ack_cnt++) {
				if ((ipi_ack_return == VOW_IPI_ACK_BACK) &&
				    (ipi_ack_id == msg_id)) {
					/* ack back */
					break;
				}
				if (ack_cnt >= ack_time) {
					/* no ack */
					VOWDRV_DEBUG("%s(), no ack\n",
						__func__);
					resend_cnt++;
					goto RESEND_IPI;
				}
				msleep(VOW_WAITCHECK_INTERVAL_MS);
			}
		}
		VOWDRV_DEBUG("%s(), ipi_id(%d) pass\n", __func__, msg_id);
		ret = true;
	}
UNLOCK:
	mutex_unlock(&vow_ipi_send_lock);
	return ret ? IPI_SCP_SEND_PASS : IPI_SCP_SEND_FAIL;
#else
	(void) msg_id;
	(void) payload_len;
	(void) payload;
	(void) need_ack;
	VOWDRV_DEBUG("%s(), vow: SCP no support\n\r", __func__);
	return IPI_SCP_SEND_FAIL;
#endif
}
EXPORT_SYMBOL_GPL(vow_ipi_send);
