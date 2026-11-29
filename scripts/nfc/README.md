# Xaga NXP NFC and eSE first-stage modules

The v4 device reached the lock screen and desktop with two eSE services temporarily suspended. HWC atomic commits succeeded and `boot_completed=1`. Restoring `vendor.secure_element` alone caused another hang.

Syscall tracing showed two `/dev/p73` opens failing with ENOENT, followed by a `TEE_IOC_INVOKE` call that did not return. The TA OPEN_SESSION had succeeded. The p73 driver implements ENBLE_SPI_CLK and DISABLE_SPI_CLK using the MTK SPI clock interface. The nxp_i2c driver supplies imported symbols including nfc_ese_pwr.

The reference DTBO has nxp,p61 under spi1 and qcom,nq-nci under I2C, matching the drivers and pinctrl properties. Both modules were enabled but missing from modules.load. First-stage packaging loads nxp_i2c before p73 and retains the device tree, TEE firmware and decryption code.

The p73 driver matches the I2C controller by DT compatible because its device name is N-0028. It returns ENODEV when the controller is missing or unbound and releases its cached device reference on removal.

```sh
CLANG=<LLVM22 root> bash scripts/build-nfc.sh
python3 tests/nfc/p73_open.py
```

When manually packaging the reference layout, append `xaga-nfc-stage.names` to Android's modules.load and regenerate modules.dep. The normal layered packaging includes both modules in its first-stage allowlists.

On v5 hardware, both modules loaded at approximately 2.4 seconds with the correct ownership and nfc_device labels on `/dev/p73` and `/dev/nq-nci`. At approximately 56.9 seconds, SPI clock ioctls, eSE SEND/RECV and session closure succeeded. Both eSE services remained running for over two minutes, `boot_completed=1`, and the user confirmed working display and touch.
