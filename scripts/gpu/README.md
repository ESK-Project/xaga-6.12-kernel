# Xaga GPU stack

The MT6895 Mali-G610 driver uses the complete r54p1-11eac0 implementation from OPPO's Android 16 and Linux 6.12 source. The driver, existing `libGLES_mali.so` and `mali_csffw.bin` use r54p1 and UK 1.38. Source and local changes are documented in `vendor/mediatek/kernel_modules/gpu/mali-r54/SOURCE.md`.

Build the kernel and vendor modules first, then run:

```sh
CLANG=<LLVM22 root> bash scripts/build-gpu.sh
```

The script collects GED, MDPM, QoS, Mali, MGM, protected allocator, GPUFREQ wrapper and MT6895 platform modules in `out/vb-modules/`. GPUEB, SSPM, PBM and other dependencies come from the same kernel's vendor build. The build uses the current kernel and vendor Module.symvers and fails for missing exports. `xaga-gpu-stage.names` lists the Android GPU module order.

## Legacy GPUEB protocol

Stock GPUEB firmware uses the 5.10/r32 protocol. `gpufreq_xaga_legacy.c` translates its 32-byte IPI frames, command and limiter numbers, 0x400-byte shared state and separate debug area to the 6.12 GPUFREQ API. It validates acknowledgements, OPP counts and array bounds. The adapter is enabled on MT6895 when the root has `xaga,dt-ver`.

```sh
python3 tests/gpu/gpufreq_legacy.py
```

On hardware, GPU/STACK reported 6/40 working OPPs and 6/42 signed OPPs. GED bound and Mali initialized CSF firmware. Later fixes preserved the core probe result when optional QoS statistics were absent and restored the 18 gralloc_extra regions required by the phone's userspace.

## Legacy display ABI

The stock HWC uses ioctl `0xc0806445` with a 128-byte layering header and 60-byte layers. The Xaga adapter converts three display heads, layers and MML data to native structures and converts results back. Native ioctl handling and DRM permission checks remain in place.

```sh
python3 tests/display/test-xaga-layering-abi.py
CLANG=<LLVM22 root> bash scripts/build-vendor-one.sh drivers/gpu/drm/mediatek/mediatek_v2
```

The test exercises conversion, dispatch, MML, results, errors and cleanup. On v3 hardware HWC and SurfaceFlinger stayed up, but atomic commits failed with EINVAL because modifier `0x0a00000000000001` was missing from the plane list.

The MT6895 Xaga plane declares LINEAR and the four combinations of the legacy premultiplied and secure modifier bits. Vendor byte 0x0a overlaps the upstream AMLOGIC namespace, so the public fourcc header stays unchanged.

```sh
python3 tests/display/test-xaga-plane-modifiers.py
```

The test checks the driver list and board selection against `drm_plane_has_format`. On v4 hardware atomic commits succeeded and the lock screen and desktop displayed. eSE was suspended temporarily during diagnosis. Subsequent tests restored both services and confirmed successful SPI communication. See `scripts/nfc/README.md`.

## Legacy PQ HAL

The stock PQ HAL uses ioctls `0xc1d05700/01` and `0xc1c05702/03`. The MML adapter recognizes them on MT6895 when `xaga,dt-ver` is present. It translates legacy task, frame, parameter and result layouts while preserving the native path. It clears the new clarity and DC flags in legacy result padding.

`tests/display/test-xaga-pq-abi.py` checks guarded buffer boundaries, result pointers, parameter strides, board selection and native dispatch. Clang 22 build and module symbol and CRC checks passed. On v6 hardware all four PQ threads waited in `wait_next_sub_task` without retry logs, and the user confirmed working display and touch.
