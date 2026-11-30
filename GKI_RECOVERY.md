# Xaga 官方 Google GKI：Recovery 验收与复现

本次目标是使用未修改的官方 Google GKI，在 xaga-qemu 上启动可交互的 Recovery。验收所用的上游同步基线为 a37a567144bae52d2ac785e4f927aca58fcbac99。本次验收覆盖固定 GKI/KMI 和 157 个 Recovery 模块；完整 Android 启动、全部 430 个历史 vendor 模块、实机、CTS/VTS 尚未覆盖。

## 固定输入

| 输入 | 固定值 |
| --- | --- |
| 官方 GKI | 6.12.38-android16-5-g501f58f107ab-ab13974591-4k，ARM64 / 4 KiB / KMI 5 |
| 运行 Image SHA-256 | 77bf0848e2a8d6bf76fadafd8386c608f63f87681adb2c63af41906fa73d7304 |
| common 精确源码 | 501f58f107abffc12890886764a1be3641742660 |
| 官方 prebuilts 提交 | 53f5d249d8ca2d350a65cdf8e8131599b1c9f9e0，build 13974591 |
| 编译器 | Clang 19.0.1 / r536225，LLVM b3a530ec6537146650e42be89f1089e9a3588460 |
| 模拟器基线 | Cyber-Mobile/xaga-qemu，xaga 分支，44555b7，加本次硬件语义修正 |
| 原 ROM | OS2.0.12.0.ULOCNXM / Android 14 |
| Recovery UI | 现有 Skyward 0.5.1 二进制，SHA-256 36a815d0fa927ef7b98aa39033de54c1f88ee2e0b69f9093eb2a7a9c0687ed4a |

官方来源：[Google prebuilts](https://android.googlesource.com/kernel/prebuilts/6.12/arm64/+/53f5d249d8ca2d350a65cdf8e8131599b1c9f9e0/)、[精确 common 源码](https://android.googlesource.com/kernel/common/+/501f58f107abffc12890886764a1be3641742660/)、[xaga-qemu](https://github.com/Cyber-Mobile/xaga-qemu/tree/xaga)。实际输入指纹由 [inputs.lock.json](scripts/gki-recovery/inputs.lock.json) 锁定，入口执行前会校验。

官方内核使用编译器打包 build 12833971；本机取得的是相同 LLVM 修订的打包 build 12701618。因此编译器修订匹配，但工具链整包不是逐字节相同。

## ABI 与模块边界

旧模块的 vermagic、module_layout 和大量符号 CRC 与所选官方 GKI 不匹配。新的闭包包含 146 个重新编译的 vendor 模块、8 个从精确 common 源码编译的可选驱动，以及原封不动的 3 个 Google 签名模块 mii、usbnet、usbserial。

构建使用官方 IKCONFIG、6933 个对应 kheaders 文件、实际 Image 的导出表和 CRC。核心配置及公共结构体头文件保持不变；vendor 私有配置单独提供，仅列出的 vendor 协议头优先于公共头。最终链接保留真正的 modpost、MODVERSIONS、gendwarfksyms、CFI 和命名空间检查。打包还检查实际 Image 的 590 个受保护导出、9265 个允许导入、模块结构体大小与 BTF。

下载的官方 vmlinux 与实际启动 Image 的 BTF 字符串表不同。准备阶段提取实际 Image 的 BTF，建立仅供模块构建的载体。原始 Image、vmlinux、System.map 和 common 源码保持不变；该载体不进入交付镜像。

移出的 8 个可选 seed 为：8250_mtk、cqhci、drm_display_helper、isee、mt6359p_battery、mtk-uart-apdma、mtk_wdt、rpmb-core。入口要求遗漏集合精确等于这 8 项，闭包正好 157 项，没有强导入缺口或符号所有权冲突。

广泛对象收集可能因闭包外对象而链接失败，日志明确记录。这个阶段仅用于取得真实对象。最终闭包链接必须成功，不能以收集阶段的退出码作为兼容通过证明。

## Recovery 与模拟器

使用原 ROM 的通用 init ramdisk，以及与当前 6.12 驱动相配的 DTB/DTBO。可见 UI 是现有 Skyward DRM Recovery。原 ROM Recovery 的旧 fbdev 显示路径不适用于这份官方 GKI，因此本次没有宣称其原厂 UI 已通过。

Skyward 二进制未修改，仅在模拟器 profile 中删除本来就是可选项的 haptics 配置；其余非模块 Recovery 文件一致。诊断启动额外采集原生 getevent、进程和挂载信息，最终镜像没有这些诊断服务。

模拟器新增修复由实际寄存器和 DMA 行为驱动：

- MediaTek TTBR 中 PA[34:32] 的打包高位及高地址页表/叶子映射。
- GCE READ_S 源操作数位域、48 位 GPR 地址拼接，以及经过 MDP M4U 的实际数据 DMA。翻译失败产生错误中断。
- SPI 完成中断掩码、FINISH/PAUSE 状态、读清、复位取消，以及跨 FIFO 分包的软件片选和硬件 PAUSE/RESUME 片选保持。

既有触摸、键盘和 PMIC 按键驱动，以及 NVT/键盘模拟模型未修改。GCE、SPI、M4U 共 11 个实际 qtest 用例通过。SPI 分包测试实际向 NVT 外设写入并读回数据，没有以 UI 像素替代硬件测试。

供应商 API 修改由 [补丁 54](scripts/patches/54-exact-gki-vendor-api.sh) 保留，支持重复运行及只读的 `--check`。构建入口的 `wire-check` 会校验该补丁已完整应用。

模拟器修复及三个 qtest 源码以 [完整 QEMU 补丁](scripts/gki-recovery/xaga-qemu-recovery.patch) 收录在本仓库。对 xaga-qemu 基线 `44555b758834330f386543f785499f369355cf43` 应用：

~~~bash
git -C qemu-xaga apply --check ../kernel-src/scripts/gki-recovery/xaga-qemu-recovery.patch
git -C qemu-xaga apply ../kernel-src/scripts/gki-recovery/xaga-qemu-recovery.patch
~~~

## 在当前工作区复现

需要保留官方 prebuilts、干净的精确 common checkout、固定编译器、原 ROM、冻结的 6.12 基础镜像及 DTBO、合法取得的 LUA 输入和已有原始测试盘。准备阶段还使用现有 vendor 输出中的本机 fixdep、modpost、gendwarfksyms：复制前校验其对应 C/H 源码与精确 common 一致，不复用旧 ARM64 对象或模块。原 vendor 配置指纹也被锁定。

系统工具需要 Python 3.11+、make、clang、本机 libelf/zlib 开发依赖、pahole、avbtool、openssl、lz4、erofs-utils。交互证据工具需要 Pillow 与 tesseract。

入口为 [build-google-gki-recovery.py](scripts/build-google-gki-recovery.py)。在工作区根目录执行，输出目录必须是新目录：

~~~bash
python3 kernel-src/scripts/build-google-gki-recovery.py --case diagnostics/xaga-gki-your-new-build --seed-from diagnostics/xaga-gki-recovery-20261130T160355Z --rom-images /home/zhaoqing412/pt/port/xaga_images_OS2.0.12.0.ULOCNXM_14.0/images --base-images artifacts/xaga-feature-repair/final-6a8485f6c-20261129T052446Z --base-disk diagnostics/xaga-gki-recovery-20261130T160355Z/google-gki-old-vendor-repro/lu2.img --dtbo artifacts/xaga-full-6a8485f6c-20261129T025825Z/dtbo.img --stage all
~~~

也可按 audit、prepare、helpers、collect、select、link、images、disk 分阶段运行。prepare 只接受新输出，不在失败目录隐式续建。每条命令记录参数、退出码、输入锁摘要和阶段状态。

磁盘阶段只修改新建测试盘：校验 GPT 边界、LP 几何与元数据校验和，向两个 boot/vendor_boot/dtbo/vbmeta 槽写入并回读，对 vendor_dlkm_a 的真实 LP 线性 extent 写入并回读。测试盘使用 SHA256_RSA2048 工程 AVB 密钥和 flags=0，实际验证签名与哈希；bootloader 和锁状态不变。这不代表 OEM 生产签名信任。

QEMU 使用 512 字节 BootROM GPT 视图。在独立运行目录执行下列第一条命令，再在同一目录另起终端执行第二条；自动化应将 QEMU 放进受管理后台任务。

~~~bash
MTK_BOOT_MODE=2 MTK_TOUCH=1 MTK_USBDEV=1 MTK_LU2_SNAP=1 /home/zhaoqing412/pt/xaga6-12/qemu-xaga/build/qemu-system-aarch64 -M mt6895,preloader=/home/zhaoqing412/pt/xaga6-12/diagnostics/xaga-gki-recovery-20261130T160355Z/firmware/LUA_1,gpt=/home/zhaoqing412/pt/xaga6-12/diagnostics/xaga-gki-recovery-20261130T160355Z/firmware/gpt-brom-512.bin,data=/home/zhaoqing412/pt/xaga6-12/diagnostics/xaga-gki-clean-preparation-v4/google-gki-recovery/lu2.img,entry-bytes=3072 -m 6G -smp 8 -display none -monitor none -accel tcg,thread=multi,tb-size=2048 -serial file:serial.log -qmp unix:qmp.sock,server=on,wait=off
python3 /home/zhaoqing412/pt/xaga6-12/kernel-src/scripts/gki-recovery/check-recovery-interaction.py
~~~

Unix socket 路径需足够短。交互检查等待 Recovery 实际就绪日志，截取真实 scanout，以 OCR 定位 WLAN，再通过原生输入事件点击；同时要求明显像素变化和对应页面文字。音量检查允许最多三次真实按键，以覆盖首次焦点落在裁剪区上方的情况。

Skyward 空闲时会正常熄屏并暂停触摸。延迟检查先通过原生电源键唤醒，再继续触摸交互，不能将全黑帧直接当作崩溃。冷启动首个 Recovery 进程可能在 DRM 节点出现前启动，日志中会有一次 card0 不存在错误，随后由现有 init 服务重启机制恢复；最终就绪后页面提交与输入正常。

## 验收证据

本仓库收录以下精简记录，详细日志和镜像保留在交付包中：

- [验收摘要](scripts/gki-recovery/validation/summary.json)：固定官方 Image、模块组成、挂载与 11 项硬件回归统计。
- [独立复建后的冷启动交互](scripts/gki-recovery/validation/cold-boot-interaction.json)：实际 QMP 请求与响应、菜单 OCR、音量焦点和触摸进入 WLAN 的像素差异。
- [独立复建后 308 秒的唤醒与三轮导航](scripts/gki-recovery/validation/reproduced-soak.json)，以及 [前一版 1625 秒后的交互](scripts/gki-recovery/validation/earlier-27-minute-soak.json)。页面导航不代表 Wi-Fi 射频或联网可用。
- [源码指纹对照](scripts/gki-recovery/validation/source-comparison.json)：12840 个 vendor 源文件/符号链接与已审查的启动源码一致。
- [boot 打包审计](scripts/gki-recovery/validation/boot-audit.json) 和 [生成的构建支持输入](scripts/gki-recovery/validation/generated-support.json)。
- 硬件回归原始日志：[GCE 4 项](scripts/gki-recovery/validation/mtk-gce-test.log)、[SPI 3 项](scripts/gki-recovery/validation/mtk-spi-test.log)、[M4U 4 项](scripts/gki-recovery/validation/mtk-iommu-test.log)。

原生诊断还记录 Recovery 进程、event0/1/2、BTN_TOUCH 按下/抬起和 MT 坐标，确认 157 个模块实际加载，vendor、vendor_dlkm 等逻辑分区通过 EROFS 挂载。完整诊断串口日志位于本地交付包，不将底层分区数据、密钥或构建产物提交进源码仓库。

不同输出路径可能进入模块元数据，因此不宣称两次模块或 vendor 镜像逐字节相同；原始官方 Image 与 boot 镜像相同。复建产物使用自己的启动证据。工程 AVB 每次生成新密钥，也不保证外层签名逐字节相同。
