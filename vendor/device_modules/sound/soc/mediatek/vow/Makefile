# SPDX-License-Identifier: GPL-2.0

# scp vow include path
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/sound/soc/mediatek/common
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/sound/soc/mediatek/vow

ifneq ($(CONFIG_MTK_TINYSYS_SCP_SUPPORT),)
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/scp/include
endif
DSP_VERSION := $(subst ",,$(CONFIG_MTK_VOW_DSP_VERSION))
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/vow/$(DSP_VERSION)
subdir-ccflags-y += -I$(DEVICE_MODULES_PATH)/drivers/misc/mediatek/scp/rv
ifeq ($(DSP_VERSION),ver02)
subdir-ccflags-y += -DMTK_VOW_USE_IPI_NOTIFIER
endif

obj-$(CONFIG_MTK_VOW_SUPPORT) += mtk-scp-vow.o
