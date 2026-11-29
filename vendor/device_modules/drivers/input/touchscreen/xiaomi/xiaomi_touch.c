// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Xiaomi TouchFeature vendor HAL ABI, ported from XagaForge d39a26127ca3.
 * The public nodes, int[256] ioctl layout and mode numbers are retained.
 * Callback removal, user copies and mapped raw buffers are bounded for 6.12.
 */
#include <linux/compat.h>
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/proc_fs.h>
#include <linux/rtc.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include "xiaomi_touch.h"

#define RAW_SIZE (PAGE_SIZE * 12)
#define EVENT_COUNT 512
#define TOUCH_IDS 2

struct touch_event {
	struct timespec64 time;
	unsigned int slot;
	int state;
};

/* Storage has module lifetime, including across platform unbind. Open misc
 * files and VMAs pin THIS_MODULE, so none can outlive the raw allocation.
 * The callback lock is never taken by controller IRQ/event notifications.
 */
static struct {
	struct xiaomi_touch_interface *provider[TOUCH_IDS];
	struct class *class;
	struct device *dev;
	struct proc_dir_entry *events_proc;
	bool online;
	bool initializing;
	int command[TOUCH_IDS][MAX_BUF_SIZE];
	int command_size[TOUCH_IDS];
	char command_data[MAX_BUF_SIZE];
	size_t command_data_size;
	int thp_param[7];
	int palm, prox, suspend, fod;
	int click_count;
	bool raw_enabled, delta_enabled;
	void *raw_data;
	void *raw_buf;
	size_t raw_len[RAW_BUF_NUM];
	unsigned int raw_head, raw_tail, raw_count;
	struct touch_event events[EVENT_COUNT];
	unsigned int event_head;
	int slot_state[MAX_TOUCH_ID];
} touch;
static DEFINE_MUTEX(callback_lock);
static DEFINE_MUTEX(state_lock);
static DEFINE_SPINLOCK(raw_lock);
static DEFINE_SPINLOCK(event_lock);
static bool doubleclick;

void tp_enable_doubleclick(bool state)
{
	WRITE_ONCE(doubleclick, state);
}
EXPORT_SYMBOL_GPL(tp_enable_doubleclick);

bool is_tp_doubleclick_enable(void)
{
	return READ_ONCE(doubleclick);
}
EXPORT_SYMBOL_GPL(is_tp_doubleclick_enable);

int xiaomitouch_is_ready(void)
{
	return READ_ONCE(touch.online) ? 0 : -EPROBE_DEFER;
}
EXPORT_SYMBOL_GPL(xiaomitouch_is_ready);

int xiaomitouch_register_modedata(int id, struct xiaomi_touch_interface *data)
{
	int ret = 0;

	if (id < 0 || id >= TOUCH_IDS || !data)
		return -EINVAL;
	mutex_lock(&callback_lock);
	if (!touch.online)
		ret = -EPROBE_DEFER;
	else if (touch.provider[id])
		ret = -EBUSY;
	else
		touch.provider[id] = data;
	mutex_unlock(&callback_lock);
	return ret;
}
EXPORT_SYMBOL_GPL(xiaomitouch_register_modedata);

void xiaomitouch_unregister_modedata(int id, struct xiaomi_touch_interface *data)
{
	if (id < 0 || id >= TOUCH_IDS)
		return;
	mutex_lock(&callback_lock);
	if (touch.provider[id] == data)
		touch.provider[id] = NULL;
	mutex_unlock(&callback_lock);
}
EXPORT_SYMBOL_GPL(xiaomitouch_unregister_modedata);

static int touch_notify(const char *name)
{
	int ret = 0;

	mutex_lock(&state_lock);
	if (touch.online)
		sysfs_notify(&touch.dev->kobj, NULL, name);
	else
		ret = -ENODEV;
	mutex_unlock(&state_lock);
	return ret;
}

static int touch_update_value(int *dest, int value, const char *name)
{
	int ret = 0;

	mutex_lock(&state_lock);
	if (!touch.online) {
		ret = -ENODEV;
	} else if (*dest != value) {
		WRITE_ONCE(*dest, value);
		sysfs_notify(&touch.dev->kobj, NULL, name);
	}
	mutex_unlock(&state_lock);
	return ret;
}

int update_palm_sensor_value(int value)
{
	if (value != 0 && value != 1)
		return -EINVAL;
	return touch_update_value(&touch.palm, value, "palm_sensor");
}
EXPORT_SYMBOL_GPL(update_palm_sensor_value);

int update_prox_sensor_value(int value)
{
	if (value != 0 && value != 1)
		return -EINVAL;
	return touch_update_value(&touch.prox, value, "prox_sensor");
}
EXPORT_SYMBOL_GPL(update_prox_sensor_value);

int xiaomi_touch_set_suspend_state(int state)
{
	if (state < XIAOMI_TOUCH_RESUME || state > XIAOMI_TOUCH_LP2)
		return -EINVAL;
	return touch_update_value(&touch.suspend, state, "suspend_state");
}
EXPORT_SYMBOL_GPL(xiaomi_touch_set_suspend_state);

int update_fod_press_status(int value)
{
	if (value != 0 && value != 1)
		return -EINVAL;
	return touch_update_value(&touch.fod, value, "fod_press_status");
}
EXPORT_SYMBOL_GPL(update_fod_press_status);

int notify_gesture_single_tap(void)
{
	return touch_notify("gesture_single_tap_state");
}
EXPORT_SYMBOL_GPL(notify_gesture_single_tap);

int update_clicktouch_raw(void)
{
	return touch_notify("clicktouch_raw");
}
EXPORT_SYMBOL_GPL(update_clicktouch_raw);

int update_touch_rawdata(void)
{
	return touch_notify("update_rawdata");
}
EXPORT_SYMBOL_GPL(update_touch_rawdata);

int copy_touch_rawdata(char *data, int len)
{
	unsigned long flags;

	if (!data || len <= 0 || len > RAW_SIZE)
		return -EINVAL;
	if (!READ_ONCE(touch.online))
		return -ENODEV;
	spin_lock_irqsave(&raw_lock, flags);
	memcpy(touch.raw_buf + touch.raw_tail * RAW_SIZE, data, len);
	touch.raw_len[touch.raw_tail] = len;
	touch.raw_tail = (touch.raw_tail + 1) % RAW_BUF_NUM;
	if (touch.raw_count == RAW_BUF_NUM)
		touch.raw_head = (touch.raw_head + 1) % RAW_BUF_NUM;
	else
		touch.raw_count++;
	spin_unlock_irqrestore(&raw_lock, flags);
	return 0;
}
EXPORT_SYMBOL_GPL(copy_touch_rawdata);

static void touch_command(int id, int cmd, int result, int mode,
			  int value, const int *values)
{
	int *out = touch.command[id];

	out[0] = cmd;
	out[1] = result;
	out[2] = mode;
	if (cmd == SET_CUR_VALUE || cmd == SET_LONG_VALUE)
		out[3] = value;
	if (cmd == SET_LONG_VALUE)
		memcpy(out + 4, values, value * sizeof(int));
	touch.command_size[id] = cmd == RESET_MODE ? 3 :
		cmd == SET_CUR_VALUE ? 4 : 4 + value;
	touch_notify("touch_thp_cmd");
}

void thp_send_cmd_to_hal(int cmd, int value)
{
	mutex_lock(&callback_lock);
	if (touch.online)
		touch_command(0, SET_CUR_VALUE, 0, cmd, value, NULL);
	mutex_unlock(&callback_lock);
}
EXPORT_SYMBOL_GPL(thp_send_cmd_to_hal);

static long touch_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	struct xiaomi_touch_interface *p;
	int buf[MAX_BUF_SIZE];
	int nr = _IOC_NR(cmd), id, mode, value, ret = -EOPNOTSUPP;
	void __user *argp = (void __user *)arg;

	/* Legacy HALs differ in magic/direction/encoded size. The wire payload
	 * is always 256 signed 32-bit ints; retain NR dispatch, not a new ioctl.
	 */
	if (nr > SET_LONG_VALUE)
		return -ENOTTY;
	if (copy_from_user(buf, argp, sizeof(buf)))
		return -EFAULT;
	id = buf[0];
	mode = buf[1];
	value = buf[2];
	if (id < 0 || id >= TOUCH_IDS || mode < 0)
		return -EINVAL;
	/* Four command-header ints are also copied into touch_thp_cmd. */
	if (nr == SET_LONG_VALUE && (value < 0 || value > MAX_BUF_SIZE - 4))
		return -EINVAL;

	mutex_lock(&callback_lock);
	p = touch.provider[id];
	if (!touch.online || !p) {
		ret = -ENODEV;
		goto out;
	}
	switch (nr) {
	case SET_CUR_VALUE:
		if (p->setModeValue)
			ret = buf[0] = p->setModeValue(mode, value);
		break;
	case GET_CUR_VALUE:
	case GET_DEF_VALUE:
	case GET_MIN_VALUE:
	case GET_MAX_VALUE:
		if (p->getModeValue)
			ret = buf[0] = p->getModeValue(mode, nr);
		break;
	case GET_MODE_VALUE:
		if (p->getModeAll)
			ret = p->getModeAll(mode, buf);
		break;
	case RESET_MODE:
		if (p->resetMode)
			ret = buf[0] = p->resetMode(mode);
		break;
	case SET_LONG_VALUE:
		if (p->setModeLongValue)
			ret = p->setModeLongValue(mode, value, buf + 3);
		break;
	}
	if (ret < 0)
		goto out;
	if (nr == SET_CUR_VALUE || nr == RESET_MODE || nr == SET_LONG_VALUE)
		touch_command(id, nr, nr == SET_LONG_VALUE ? id : buf[0],
			      mode, value, buf + 3);
	ret = copy_to_user(argp, buf, sizeof(buf)) ? -EFAULT : 0;
out:
	mutex_unlock(&callback_lock);
	return ret;
}

#ifdef CONFIG_COMPAT
static long touch_compat_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	return touch_ioctl(file, cmd, (unsigned long)compat_ptr(arg));
}
#endif

static int touch_open(struct inode *inode, struct file *file)
{
	if (!READ_ONCE(touch.online))
		return -ENODEV;
	return nonseekable_open(inode, file);
}

static int touch_mmap(struct file *file, struct vm_area_struct *vma)
{
	unsigned long len = vma->vm_end - vma->vm_start;

	if (!READ_ONCE(touch.online))
		return -ENODEV;
	if (vma->vm_flags & VM_EXEC)
		return -EPERM;
	if (vma->vm_pgoff >= RAW_SIZE / PAGE_SIZE ||
	    len > RAW_SIZE - (vma->vm_pgoff << PAGE_SHIFT))
		return -EINVAL;
	vm_flags_clear(vma, VM_MAYEXEC);
	vm_flags_set(vma, VM_DONTEXPAND | VM_DONTDUMP);
	return remap_vmalloc_range(vma, touch.raw_data, vma->vm_pgoff);
}

static const struct file_operations touch_fops = {
	.owner = THIS_MODULE,
	.open = touch_open,
	.unlocked_ioctl = touch_ioctl,
#ifdef CONFIG_COMPAT
	.compat_ioctl = touch_compat_ioctl,
#endif
	.mmap = touch_mmap,
	/* A NULL llseek returns -ESPIPE on 6.12; no_llseek was removed. */
};
static struct miscdevice touch_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "xiaomi-touch",
	.fops = &touch_fops,
};

enum touch_node {
	PALM, PROX, PANEL_VENDOR, PANEL_COLOR, PANEL_DISPLAY, TOUCH_VENDOR,
	TX_NUM, RX_NUM, X_RES, Y_RES, SUSPEND, FOD, SINGLE_TAP,
	RAW_ENABLE, DELTA_ENABLE, CLICK, RAW_UPDATE, COMMAND, COMMAND_DATA,
	THP_DOWN, THP_UP, THP_MOVE, THP_ISLAND, THP_SMOOTH, THP_DUMP, THP_NOISE,
};
struct touch_attr {
	struct device_attribute attr;
	enum touch_node node;
};

static ssize_t touch_attr_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	enum touch_node node = container_of(attr, struct touch_attr, attr)->node;
	struct xiaomi_touch_interface *p;
	unsigned long flags;
	ssize_t ret = -EOPNOTSUPP;
	int value;

	mutex_lock(&callback_lock);
	p = touch.provider[0];
	if (!touch.online) {
		ret = -ENODEV;
		goto out;
	}
	if (node == COMMAND) {
		ret = touch.command_size[0] * sizeof(int);
		memcpy(buf, touch.command[0], ret);
		goto out;
	}
	if (node == COMMAND_DATA) {
		ret = touch.command_data_size;
		memcpy(buf, touch.command_data, ret);
		goto out;
	}
	if (node >= THP_DOWN && node <= THP_NOISE) {
		value = touch.thp_param[node - THP_DOWN];
		goto number;
	}
	switch (node) {
	case PALM:
		value = READ_ONCE(touch.palm);
		break;
	case PROX:
		value = READ_ONCE(touch.prox);
		break;
	case SUSPEND:
		value = READ_ONCE(touch.suspend);
		break;
	case FOD:
		value = READ_ONCE(touch.fod);
		break;
	case SINGLE_TAP:
		value = 1;
		break; /* event token, as in vendor ABI */
	case RAW_ENABLE:
		value = touch.raw_enabled;
		break;
	case DELTA_ENABLE:
		value = touch.delta_enabled;
		break;
	case CLICK:
		value = touch.click_count;
		break;
	case RAW_UPDATE:
		spin_lock_irqsave(&raw_lock, flags);
		value = touch.raw_count;
		if (value) {
			memset(touch.raw_data, 0, RAW_SIZE);
			memcpy(touch.raw_data, touch.raw_buf + touch.raw_head * RAW_SIZE,
			       touch.raw_len[touch.raw_head]);
			touch.raw_head = (touch.raw_head + 1) % RAW_BUF_NUM;
			touch.raw_count--;
		}
		spin_unlock_irqrestore(&raw_lock, flags);
		break;
	default:
		if (!p) {
			ret = -ENODEV;
			goto out;
		}
		switch (node) {
		case PANEL_VENDOR:
			if (p->panel_vendor_read)
				ret = sysfs_emit(buf, "%c", p->panel_vendor_read());
			goto out;
		case PANEL_COLOR:
			if (p->panel_color_read)
				ret = sysfs_emit(buf, "%c", p->panel_color_read());
			goto out;
		case PANEL_DISPLAY:
			if (p->panel_display_read)
				ret = sysfs_emit(buf, "%c", p->panel_display_read());
			goto out;
		case TOUCH_VENDOR:
			if (p->touch_vendor_read)
				ret = sysfs_emit(buf, "%c", p->touch_vendor_read());
			goto out;
		case TX_NUM:
			if (!p->get_touch_tx_num)
				goto out;
			value = p->get_touch_tx_num();
			break;
		case RX_NUM:
			if (!p->get_touch_rx_num)
				goto out;
			value = p->get_touch_rx_num();
			break;
		case X_RES:
			if (!p->get_touch_x_resolution)
				goto out;
			value = p->get_touch_x_resolution();
			break;
		case Y_RES:
			if (!p->get_touch_y_resolution)
				goto out;
			value = p->get_touch_y_resolution();
			break;
		default:
			goto out;
		}
		if (value < 0) {
			ret = value;
			goto out;
		}
	}
number:
	ret = sysfs_emit(buf, "%d\n", value);
out:
	mutex_unlock(&callback_lock);
	return ret;
}

static int touch_parse_command(const char *buf, size_t count)
{
	char *copy, *cursor, *token;
	int values[MAX_BUF_SIZE], n = 0, ret = 0;

	copy = kstrndup(buf, count, GFP_KERNEL);
	if (!copy)
		return -ENOMEM;
	cursor = copy;
	while ((token = strsep(&cursor, " ,\t\n"))) {
		if (!*token)
			continue;
		if (n == MAX_BUF_SIZE) {
			ret = -E2BIG;
			goto out;
		}
		ret = kstrtoint(token, 10, &values[n]);
		if (ret)
			goto out;
		n++;
	}
	if (!n) {
		ret = -EINVAL;
		goto out;
	}
	memcpy(touch.command[0], values, n * sizeof(int));
	touch.command_size[0] = n;
	touch_notify("touch_thp_cmd");
out:
	kfree(copy);
	return ret;
}

static ssize_t touch_attr_store(struct device *dev, struct device_attribute *attr,
				const char *buf, size_t count)
{
	enum touch_node node = container_of(attr, struct touch_attr, attr)->node;
	struct xiaomi_touch_interface *p;
	unsigned long flags;
	int value, ret;

	mutex_lock(&callback_lock);
	p = touch.provider[0];
	if (!touch.online) {
		ret = -ENODEV;
		goto out;
	}
	if (node == COMMAND) {
		ret = touch_parse_command(buf, count);
		goto out;
	}
	if (node == COMMAND_DATA) {
		if (count > sizeof(touch.command_data)) {
			ret = -E2BIG;
			goto out;
		}
		memcpy(touch.command_data, buf, count);
		touch.command_data_size = count;
		ret = touch_notify("touch_thp_cmd_data");
		goto out;
	}
	if (node == RAW_UPDATE) {
		ret = touch_notify("update_rawdata");
		goto out;
	}
	ret = kstrtoint(buf, 10, &value);
	if (ret)
		goto out;
	if (node >= THP_DOWN && node <= THP_NOISE) {
		if (value < 0) {
			ret = -EINVAL;
			goto out;
		}
		touch.thp_param[node - THP_DOWN] = value;
		ret = touch_notify(attr->attr.name);
		goto out;
	}
	if (!p) {
		ret = -ENODEV;
		goto out;
	}
	if ((node != CLICK && value != 0 && value != 1) || value < 0) {
		ret = -EINVAL;
		goto out;
	}
	ret = -EOPNOTSUPP;
	switch (node) {
	case PALM:
		if (p->palm_sensor_write)
			ret = p->palm_sensor_write(value);
		break;
	case PROX:
		if (p->prox_sensor_write)
			ret = p->prox_sensor_write(value);
		break;
	case RAW_ENABLE:
		if (p->enable_touch_raw)
			ret = p->enable_touch_raw(value);
		if (ret >= 0) {
			touch.raw_enabled = value;
			spin_lock_irqsave(&raw_lock, flags);
			touch.raw_head = touch.raw_tail = touch.raw_count = 0;
			spin_unlock_irqrestore(&raw_lock, flags);
		}
		break;
	case DELTA_ENABLE:
		if (p->enable_touch_delta)
			ret = p->enable_touch_delta(value);
		if (ret >= 0)
			touch.delta_enabled = value;
		break;
	case CLICK:
		if (p->enable_clicktouch_raw)
			ret = p->enable_clicktouch_raw(value);
		if (ret >= 0)
			touch.click_count = value;
		break;
	default:
		break;
	}
out:
	mutex_unlock(&callback_lock);
	return ret < 0 ? ret : count;
}

#define TOUCH_ATTR_RW(_name, _node) \
	static struct touch_attr attr_##_name = { \
		.attr = __ATTR(_name, 0664, touch_attr_show, touch_attr_store), .node = _node }
#define TOUCH_ATTR_RO(_name, _node) \
	static struct touch_attr attr_##_name = { \
		.attr = __ATTR(_name, 0444, touch_attr_show, NULL), .node = _node }
TOUCH_ATTR_RW(palm_sensor, PALM);
TOUCH_ATTR_RW(prox_sensor, PROX);
TOUCH_ATTR_RO(panel_vendor, PANEL_VENDOR);
TOUCH_ATTR_RO(panel_color, PANEL_COLOR);
TOUCH_ATTR_RO(panel_display, PANEL_DISPLAY);
TOUCH_ATTR_RO(touch_vendor, TOUCH_VENDOR);
TOUCH_ATTR_RO(touch_thp_tx_num, TX_NUM);
TOUCH_ATTR_RO(touch_thp_rx_num, RX_NUM);
TOUCH_ATTR_RO(touch_thp_x_resolution, X_RES);
TOUCH_ATTR_RO(touch_thp_y_resolution, Y_RES);
TOUCH_ATTR_RO(suspend_state, SUSPEND);
TOUCH_ATTR_RO(fod_press_status, FOD);
TOUCH_ATTR_RO(gesture_single_tap_state, SINGLE_TAP);
TOUCH_ATTR_RW(enable_touch_raw, RAW_ENABLE);
TOUCH_ATTR_RW(enable_touch_delta, DELTA_ENABLE);
TOUCH_ATTR_RW(clicktouch_raw, CLICK);
TOUCH_ATTR_RW(update_rawdata, RAW_UPDATE);
TOUCH_ATTR_RW(touch_thp_cmd, COMMAND);
TOUCH_ATTR_RW(touch_thp_cmd_data, COMMAND_DATA);
TOUCH_ATTR_RW(touch_thp_downthd, THP_DOWN);
TOUCH_ATTR_RW(touch_thp_upthd, THP_UP);
TOUCH_ATTR_RW(touch_thp_movethd, THP_MOVE);
TOUCH_ATTR_RW(touch_thp_islandthd, THP_ISLAND);
TOUCH_ATTR_RW(touch_thp_smooth, THP_SMOOTH);
TOUCH_ATTR_RW(touch_thp_dump, THP_DUMP);
TOUCH_ATTR_RW(touch_thp_noisefilter, THP_NOISE);

static struct attribute *touch_attrs[] = {
#define TOUCH_ATTR_ENTRY(_name) (&attr_##_name.attr.attr)
	TOUCH_ATTR_ENTRY(palm_sensor), TOUCH_ATTR_ENTRY(prox_sensor),
	TOUCH_ATTR_ENTRY(panel_vendor), TOUCH_ATTR_ENTRY(panel_color),
	TOUCH_ATTR_ENTRY(panel_display), TOUCH_ATTR_ENTRY(touch_vendor),
	TOUCH_ATTR_ENTRY(touch_thp_tx_num), TOUCH_ATTR_ENTRY(touch_thp_rx_num),
	TOUCH_ATTR_ENTRY(touch_thp_x_resolution), TOUCH_ATTR_ENTRY(touch_thp_y_resolution),
	TOUCH_ATTR_ENTRY(suspend_state), TOUCH_ATTR_ENTRY(fod_press_status),
	TOUCH_ATTR_ENTRY(gesture_single_tap_state), TOUCH_ATTR_ENTRY(enable_touch_raw),
	TOUCH_ATTR_ENTRY(enable_touch_delta), TOUCH_ATTR_ENTRY(clicktouch_raw),
	TOUCH_ATTR_ENTRY(update_rawdata), TOUCH_ATTR_ENTRY(touch_thp_cmd),
	TOUCH_ATTR_ENTRY(touch_thp_cmd_data), TOUCH_ATTR_ENTRY(touch_thp_downthd),
	TOUCH_ATTR_ENTRY(touch_thp_upthd), TOUCH_ATTR_ENTRY(touch_thp_movethd),
	TOUCH_ATTR_ENTRY(touch_thp_islandthd), TOUCH_ATTR_ENTRY(touch_thp_smooth),
	TOUCH_ATTR_ENTRY(touch_thp_dump), TOUCH_ATTR_ENTRY(touch_thp_noisefilter), NULL,
};
ATTRIBUTE_GROUPS(touch);

void last_touch_events_collect(int slot, int state)
{
	struct touch_event *event;
	unsigned long flags;

	if (slot < 0 || slot >= MAX_TOUCH_ID || !READ_ONCE(touch.online))
		return;
	state = !!state;
	spin_lock_irqsave(&event_lock, flags);
	if (touch.slot_state[slot] == state)
		goto out;
	touch.slot_state[slot] = state;
	event = &touch.events[touch.event_head];
	event->slot = slot;
	event->state = state ? 1 : 2;
	ktime_get_real_ts64(&event->time);
	touch.event_head = (touch.event_head + 1) % EVENT_COUNT;
out:
	spin_unlock_irqrestore(&event_lock, flags);
}
EXPORT_SYMBOL_GPL(last_touch_events_collect);

static int touch_events_show(struct seq_file *m, void *v)
{
	struct touch_event *events;
	unsigned long flags;
	unsigned int head, i;
	struct rtc_time tm;

	events = kmalloc_array(EVENT_COUNT, sizeof(*events), GFP_KERNEL);
	if (!events)
		return -ENOMEM;
	spin_lock_irqsave(&event_lock, flags);
	memcpy(events, touch.events, sizeof(touch.events));
	head = touch.event_head;
	spin_unlock_irqrestore(&event_lock, flags);
	for (i = 0; i < EVENT_COUNT; i++) {
		struct touch_event *e = &events[(head + i) % EVENT_COUNT];

		if (!e->state)
			continue;
		rtc_time64_to_tm(e->time.tv_sec, &tm);
		seq_printf(m, "%d-%02d-%02d %02d:%02d:%02d.%09lu UTC Finger (%2u) %s\n",
			   tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
			   tm.tm_hour, tm.tm_min, tm.tm_sec, e->time.tv_nsec,
			   e->slot, e->state == 1 ? "P" : "R");
	}
	kfree(events);
	return 0;
}

static int touch_probe(struct platform_device *pdev)
{
	int ret;

	mutex_lock(&callback_lock);
	if (touch.dev || touch.initializing) {
		mutex_unlock(&callback_lock);
		return -EBUSY;
	}
	touch.initializing = true;
	mutex_unlock(&callback_lock);
	/* Publish offline nodes without the callback lock. A failed group
	 * creation may drain an operation on a partially created attribute.
	 */
	touch.class = class_create("touch");
	if (IS_ERR(touch.class)) {
		ret = PTR_ERR(touch.class);
		touch.class = NULL;
		goto out;
	}
	/* Keep the original class path and dev_t, used by vendor uevent rules. */
	touch.dev = device_create_with_groups(touch.class, NULL, 'T', NULL,
					     touch_groups, "touch_dev");
	if (IS_ERR(touch.dev)) {
		ret = PTR_ERR(touch.dev);
		touch.dev = NULL;
		goto class_err;
	}
	touch.events_proc = proc_create_single("last_touch_events", 0444, NULL, touch_events_show);
	if (!touch.events_proc) {
		ret = -ENOMEM;
		goto device_err;
	}
	mutex_lock(&callback_lock);
	mutex_lock(&state_lock);
	WRITE_ONCE(touch.online, true);
	mutex_unlock(&state_lock);
	ret = misc_register(&touch_misc);
	if (ret) {
		mutex_lock(&state_lock);
		WRITE_ONCE(touch.online, false);
		mutex_unlock(&state_lock);
	}
	if (!ret)
		touch.initializing = false;
	mutex_unlock(&callback_lock);
	if (!ret)
		return 0;
	proc_remove(touch.events_proc);
device_err:
	device_destroy(touch.class, 'T');
	touch.dev = NULL;
class_err:
	class_destroy(touch.class);
	touch.class = NULL;
out:
	mutex_lock(&callback_lock);
	touch.initializing = false;
	mutex_unlock(&callback_lock);
	return ret;
}

static void touch_remove(struct platform_device *pdev)
{
	mutex_lock(&callback_lock);
	mutex_lock(&state_lock);
	WRITE_ONCE(touch.online, false);
	mutex_unlock(&state_lock);
	memset(touch.provider, 0, sizeof(touch.provider));
	tp_enable_doubleclick(false);
	mutex_unlock(&callback_lock);
	misc_deregister(&touch_misc);
	proc_remove(touch.events_proc);
	device_destroy(touch.class, 'T');
	class_destroy(touch.class);
	mutex_lock(&callback_lock);
	touch.dev = NULL;
	touch.class = NULL;
	mutex_unlock(&callback_lock);
}

static const struct of_device_id touch_of_match[] = {
	{ .compatible = "xiaomi-touch" }, { }
};
MODULE_DEVICE_TABLE(of, touch_of_match);
static struct platform_driver touch_driver = {
	.probe = touch_probe,
	.remove = touch_remove,
	.driver = {
		.name = "xiaomi-touch",
		.of_match_table = touch_of_match,
		.suppress_bind_attrs = true,
	},
};

static int __init touch_init(void)
{
	int ret;

	touch.raw_data = vmalloc_user(RAW_SIZE);
	if (!touch.raw_data)
		return -ENOMEM;
	touch.raw_buf = vzalloc(RAW_SIZE * RAW_BUF_NUM);
	if (!touch.raw_buf) {
		vfree(touch.raw_data);
		return -ENOMEM;
	}
	ret = platform_driver_register(&touch_driver);
	if (ret) {
		vfree(touch.raw_buf);
		vfree(touch.raw_data);
	}
	return ret;
}

static void __exit touch_exit(void)
{
	platform_driver_unregister(&touch_driver);
	vfree(touch.raw_buf);
	vfree(touch.raw_data);
}
module_init(touch_init);
module_exit(touch_exit);
MODULE_DESCRIPTION("Xiaomi TouchFeature vendor HAL interface");
MODULE_LICENSE("GPL");
