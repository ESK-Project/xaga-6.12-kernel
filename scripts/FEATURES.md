# MT6895 feature 模块构建

此入口固化本轮最终成功的 29 个 recipe：无线 10、modem/GPS 10、显式 ECCCI HIF 1、ADSP/VOW 2、音频 3、触控/面板 3。路径从脚本所在 `kernel-src` 定位；运行时不读取 diagnostics helper 或历史构建 JSON。recipe、M 目录、最后成功 label 及符号表顺序保存在 `xaga-feature-builds.json`。VOW 使用 `adsp-vow-native-strict-3`；HIF 如实标记由最终父 ECCCI 构建覆盖，未声称另有独立成功构建。

## 前置条件

这是已准备 baseline 之上的严格重建入口，不是干净全树的一键 bootstrap。必须已有匹配的 ARM64 内核配置、生成头、`out/Module.symvers`、`out/vendor-inc`、vendor aggregate 和各 recipe 列出的真实 provider 符号表及 KO。包括 RPS/CCMNI、MDPM、SMPU、connadp/conninfra/connscp、ADSP/VOW/audio IPI、SCP/IPI、SLBC/SDA 等。某些音频/传输依赖表相互引用，`--all` 不解决缺失 baseline/provider，也不生成配置或头文件。

通过 `--baseline DIR`（或 `FEATURE_BASELINE`）显式指定已构建 baseline。其 `android-modules/modules.load` 与 `vendor-dlkm-root/lib/modules/modules.load` 给出允许从 vendor aggregate 导入的真实发布模块名。支持有或没有 `.ko` 后缀的 load 条目；没有硬编码某个时间戳 artifact 集合。baseline、当前核心与 provider 必须相互匹配，表内 owner 仍指向其他工作区时应重建 baseline，不能把旧表直接视为可用。

## 用法

在 `kernel-src` 下执行（绝对脚本路径也可，当前目录不影响树内路径）：

```sh
BASELINE=/absolute/path/to/built-baseline
python3 scripts/build-feature-module.py --list
python3 scripts/build-feature-module.py --all --plan --baseline "$BASELINE"
bash scripts/build.sh features ccci-util --plan --baseline "$BASELINE"
```

`--plan` 只读取、验证并打印 JSON，不调用 Kbuild，不创建锁、日志、合并符号表或输出目录。它检查全部 recipe ID/目标目录/Kbuild、配置与准备头、baseline load 列表、必需表、真实 provider KO、owner 冲突，并输出将执行的命令、输入顺序、SHA256、排除计数和唯一 label。空的子目录符号表可合法由父构建持有导出，仍记录其 0 行数；核心表必须非空。此预检不代替 modpost、当前核心 CRC 总审计、打包审核或设备验证。

确认允许重建后，去掉 `--plan` 执行一个 recipe；或选择 `--all` 按 manifest 顺序重建：

```sh
python3 scripts/build-feature-module.py ccci-util --baseline "$BASELINE" --label-prefix local-review --jobs 12
python3 scripts/build-feature-module.py --all --baseline "$BASELINE" --label-prefix local-all
```

默认证据输出到 `kernel-src/logs/features/`，可用 `--log-dir` 指定其他位置。默认前缀含 UTC 微秒；同一前缀下各 recipe ID 唯一，不覆盖已有 `.log/.json/.symvers`。实际构建持有 `/tmp/xaga-vendor-build.lock`，先检查所有输入再运行 Kbuild，每个 recipe 重新读取符号表以使用先前构建的新导出；遇错即停。 metadata 记录完整命令、受控环境、配置/核心/准备头/manifest/baseline 列表/有序符号表的 SHA256 和退出码。不会改写共享 vendor aggregate 或输入表来凑齐符号；Kbuild 会正常更新所选 M 目录的自身产物和 Module.symvers。

## 三个常见错误

1. **非空 `KBUILD_MODPOST_WARN=0` 仍会启用 warn。** 新入口没有 `--warn`，始终向 make 传空的 `KBUILD_MODPOST_WARN=`，缺符号必须失败。`build.sh` 的 `MODPOST_WARN` 默认空，仅字面 `1` 才开启旧 bring-up 告警路径。
2. **`-Iout/vendor-inc` 会遮蔽模块自己的同名头。** 新入口与 `build.sh` 的扁平兜底目录使用 `-idirafter`，保留模块局部头的优先级；新入口不重建扁平目录。
3. **重复符号表或错误 SoC 会制造假成功/错误 ABI。** 新入口固定 `MTK_PLATFORM=mt6895`、ARM64/LLVM；不同 recipe 保留最终成功记录中的表顺序，同一路径去重按最后一次出现的位置保留，保持旧 helper 的后表优先语义。排除核心、当前 M 自身和未启用的 MMP 实现；vendor aggregate 仅允许 baseline load 集合中的模块。相同符号出现不同真实 owner 时直接失败；同 owner 后表覆盖的来源写入 metadata。不要混入别的平台表或把任意目录的全部 symvers 无差别拼接。

旧 `build.sh all/vendor` target 的结构保留，其历史两遍构建、整树 aggregate 与重复导出局限仍存在；它们不是此 feature 验收入口。`features` 在生成 include 目录之前 early exec 到新脚本，因此 `features --plan` 没有旧入口的头目录副作用。脚本仅恢复模块构建 recipe。即使 strict modpost 成功，发布前仍必须由 `build-feature-images.py` 对 required ELF 与当前核心 CRC 执行全阶段审计；重建不会自动更新已经 pin 住的 publication hash，也不表示 modem、Wi-Fi/BT、音频或 GNSS 已经通过设备运行验收。

## 当前运行验证状态

此前正常启动已发现 audio IPI 读取未初始化 DMA 等待队列的 Oops，源码现已包含保护修补并通过隔离严格构建与 ABI 检查；尚未打包刷入和实机复测。ADSP-V2 最早初始化失败原因仍待正常启动日志确认。[运行状态与验证边界](../docs/xaga-feature-runtime-status.md)记录已知故障、保护范围和后续证据需求。
