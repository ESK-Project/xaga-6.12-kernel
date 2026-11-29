/* SPDX-License-Identifier: GPL-2.0-only */
/* Xiaomi TouchFeature ABI, based on XagaForge d39a26127ca3. */
#ifndef _XIAOMI_TOUCH_H
#define _XIAOMI_TOUCH_H

#include <linux/types.h>
#include <linux/ioctl.h>

#define VALUE_TYPE_SIZE 6
#define MAX_BUF_SIZE 256
#define MAX_TOUCH_ID 10
#define RAW_BUF_NUM 4
#define THP_CMD_BASE 1000

enum suspend_state {
	XIAOMI_TOUCH_RESUME = 0,
	XIAOMI_TOUCH_SUSPEND,
	XIAOMI_TOUCH_LP1,
	XIAOMI_TOUCH_LP2,
};

/* The vendor HAL passes an int[256]; command selection uses _IOC_NR(). */
enum MODE_CMD {
	SET_CUR_VALUE = 0,
	GET_CUR_VALUE,
	GET_DEF_VALUE,
	GET_MIN_VALUE,
	GET_MAX_VALUE,
	GET_MODE_VALUE,
	RESET_MODE,
	SET_LONG_VALUE,
};

enum MODE_TYPE {
	Touch_Game_Mode = 0,
	Touch_Active_MODE = 1,
	Touch_UP_THRESHOLD = 2,
	Touch_Tolerance = 3,
	Touch_Aim_Sensitivity = 4,
	Touch_Tap_Stability = 5,
	Touch_Expert_Mode = 6,
	Touch_Edge_Filter = 7,
	Touch_Panel_Orientation = 8,
	Touch_Report_Rate = 9,
	Touch_Fod_Enable = 10,
	Touch_Aod_Enable = 11,
	Touch_Resist_RF = 12,
	Touch_Idle_Time = 13,
	Touch_Doubletap_Mode = 14,
	Touch_Grip_Mode = 15,
	Touch_FodIcon_Enable = 16,
	Touch_Nonui_Mode = 17,
	Touch_Debug_Level = 18,
	Touch_Power_Status = 19,
	Touch_Mode_NUM = 20,
	THP_LOCK_SCAN_MODE = THP_CMD_BASE,
	THP_FOD_DOWNUP_CTL,
	THP_SELF_CAP_SCAN,
	THP_REPORT_POINT_SWITCH,
	THP_HAL_INIT_READY,
};

struct xiaomi_touch_interface {
	int touch_mode[Touch_Mode_NUM][VALUE_TYPE_SIZE];
	int (*setModeValue)(int mode, int value);
	int (*setModeLongValue)(int mode, int value_len, int *value);
	int (*getModeValue)(int mode, int value_type);
	int (*getModeAll)(int mode, int *value);
	int (*resetMode)(int mode);
	int (*prox_sensor_read)(void);
	int (*prox_sensor_write)(int on);
	int (*palm_sensor_read)(void);
	int (*palm_sensor_write)(int on);
	int (*get_touch_rx_num)(void);
	int (*get_touch_tx_num)(void);
	int (*get_touch_x_resolution)(void);
	int (*get_touch_y_resolution)(void);
	int (*enable_touch_raw)(int en);
	int (*enable_clicktouch_raw)(int count);
	int (*enable_touch_delta)(bool en);
	u8 (*panel_vendor_read)(void);
	u8 (*panel_color_read)(void);
	u8 (*panel_display_read)(void);
	char (*touch_vendor_read)(void);
};

/* Callbacks run under the framework registration mutex. Unregister before
 * releasing any driver state; it waits for all ioctl/sysfs callbacks to finish.
 * Event notification helpers use a separate lock and may be called with the
 * controller's mutex held. No callback is retained after unregister returns.
 */
int xiaomitouch_register_modedata(int id, struct xiaomi_touch_interface *data);
void xiaomitouch_unregister_modedata(int id, struct xiaomi_touch_interface *data);
int xiaomitouch_is_ready(void);
int update_palm_sensor_value(int value);
int update_prox_sensor_value(int value);
int xiaomi_touch_set_suspend_state(int state);
void last_touch_events_collect(int slot, int state);
int copy_touch_rawdata(char *data, int len);
int update_touch_rawdata(void);
int update_clicktouch_raw(void);
int notify_gesture_single_tap(void);
int update_fod_press_status(int value);
void thp_send_cmd_to_hal(int cmd, int value);

/* Shared by the controller and l16 panels; owned by xiaomi_touch.ko so that
 * neither panel needs to depend on a controller that itself depends on DRM.
 */
void tp_enable_doubleclick(bool state);
bool is_tp_doubleclick_enable(void);

#endif
