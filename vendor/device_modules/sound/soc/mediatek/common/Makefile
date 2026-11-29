# SPDX-License-Identifier: GPL-2.0

ifeq ($(CONFIG_MTK_GCOV_KERNEL),y)
GCOV_PROFILE := y
endif
DSP_VERSION := hifi3_v2

subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/audio_ipi/include
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/adsp/include
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/scp/include
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/scp/rv
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/power_throttling
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/sound/soc/mediatek/ultrasound/ultra_common

# Shared AFE implementation used by the MT6895 platform and machine drivers.
obj-$(CONFIG_DEVICE_MODULES_SND_SOC_MEDIATEK) += snd-soc-mtk-common.o
snd-soc-mtk-common-y := mtk-afe-platform-driver.o mtk-afe-fe-dai.o \
	mtk-mmap-ion.o mtk-usb-offload-ops.o
ifneq ($(CONFIG_MTK_ECCCI_DRIVER),)
snd-soc-mtk-common-y += mtk-usip.o
endif
ifneq ($(CONFIG_SND_SOC_MTK_SRAM),)
snd-soc-mtk-common-y += mtk-sram-manager.o
endif
ifneq ($(CONFIG_SND_SOC_MTK_SMART_PHONE),)
snd-soc-mtk-common-y += mtk-sp-pcm-ops.o mtk-afe-debug.o
endif

# Display VP notifier and the machine/amp bridge are separate providers.
obj-$(CONFIG_SND_SOC_MTK_SMART_PHONE) += mtk-afe-external.o mtk-sp-spk-amp.o

# Independent Bluetooth voice transport provider from the remote branch.
obj-$(CONFIG_DEVICE_MODULES_SND_SOC_MTK_BTCVSD) += mtk-btcvsd.o
