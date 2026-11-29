# MT6895 feature 当前运行状态

当前源码包含功能栈恢复以及 audio IPI DMA 队列未就绪保护。严格编译和 ELF/CRC 校验已经完成；最新保护修补尚未打包刷入或进行正常启动复测。由于当前无法实机验证，本次提交只保存源码和证据结论，不代表完整设备功能验收。

## 已确认的启动故障

此前功能镜像在正常启动约 21.002923 秒触发 Oops：`prepare_to_wait_event+0x84/0x178` 读取地址 `ffffffffffffffe8`。模块 Build ID、成品重定位和保存寄存器共同确认，音频读取路径等待了尚未初始化的 `g_hal_dma_queue.queue_wq`。当 ADSP/DMA 初始化不成功时，驱动仍注册读取设备，原读取入口没有就绪检查。相关栈段在 minidump 中为零，未恢复出完整调用栈或实际进程名。

转储模块表包含 ADSP common、SCP 和音频 consumer，但没有 ADSP-V2 平台模块，音频侧报告 ADSP `total=0`。V2 的同步初始化/启动失败会撤销 platform drivers 并清空 system 指针；最早失败的具体 errno 未保留，不能进一步断言某个时钟、固件或保留内存分支就是本次原因。当前 Recovery 的 live DT 禁用了 adspsys 且缺少共享内存描述，这仅反映 Recovery 条件，不能替代正常启动证据。

## 已提交的保护修补

- 队列 spinlock 与 waithead 静态一次初始化，后续 DMA 初始化不重置已有等待者。
- 队列缓冲全部分配成功才发布 ready；未就绪 read 在进入锁和等待前返回 `-ENODEV`。内部 read 使用 `ssize_t` 正确传播负错误。
- IRQ producer 在 spinlock 内检查 ready；读消费和缓冲区生命周期用私有 mutex 序列化，阻塞等待不持该 mutex。
- 扩容保留排队数据；分配失败仅回收本次资源；多个 DSP 共用的队列只在最后有效 DMA 池退出时撤销并唤醒等待者。
- 未更改 wire 消息布局、ioctl 编号或已有导出 ABI。

## 已完成的静态验证

验证基于 `6a8485f6c` 内核基线及本轮工作树，内核为 `6.12.38-4k`。

- 隔离 audio-ipi 严格构建退出码 0，编译/modpost warning 和 error 均为 0，未启用 KBUILD_MODPOST_WARN。
- 新模块 58 个强导入、59 条 modversion 均匹配真实 provider；8 个导出符号及 CRC 与原模块一致。
- 仅替换该模块后的 430 模块联合检查覆盖 24,484 项导入；Android 第一阶段 9,802 项、Recovery 第一阶段 7,985 项，均无静态审计问题。
- 成品反汇编确认 ready 检查和 `-ENODEV` 返回位于首次 `prepare_to_wait_event` 调用之前；静态 waithead 的 next/prev 重定位构成有效空链表。
- 候选模块 Build ID：`83f76e48d162929178a59e50ea662c3a72af8804`。
- 未 strip 候选 SHA-256：`f3ff1593c839e086875567087ffcb5a3a7c0816ba50179fa4ec9c6e855a3a82d`。
- strip 候选 SHA-256：`4b184d6dc3b73fb81c15715ca9819108da8f8d724624cc3f517d45acc5f3bf60`。

这些检查不证明正常启动恢复或 ADSP 音频可用。合并其他配置/源码改动后，应重新生成匹配的内核和 provider 基线，再严格重建及审计，不能把上述候选与任意新内核混用。

## 后续恢复验证时

先保留正常启动最早阶段的 ADSP-V2 插入返回值、system/core probe、rollback/READY 日志，以及正常模式 live DT 的 adspsys 状态和共享内存属性。修补后的正常启动和完整音频功能仍需实机确认。触摸及音量键已接受的行为应作为回归基线。

[功能构建入口](../scripts/FEATURES.md)描述严格重建流程。publication manifest 是此前镜像的固定输入快照，仍钉住旧模块哈希；重建新模块后必须更新相应输入、重新执行全阶段审计，不能把其中的 ready 字段理解为设备运行验收通过。
