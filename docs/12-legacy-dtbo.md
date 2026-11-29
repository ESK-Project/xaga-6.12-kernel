# Xaga legacy DTBO

Build `xaga_legacy_compat.dtb` to use the original 5.10 DTBO with Linux
6.12. The legacy builder puts the base in `vendor_boot.img` and leaves
the DTBO partition alone.

## Inputs

- 6.12 base at `3c31a43268688b6f3621b9e331095d31386dfb48`.
- XagaForge 17.0 at `d39a26127ca3491573aeb3d13073450df356e0ea`.
  Built `mt6895.dts` and `xaga.dts` under
  `arch/arm64/boot/dts/vendor/mediatek`, including the checked-in
  DrvGen files.
- Stock DTBOs from HyperOS `OS2.0.12.0.ULOCNXM` and
  `v1.2-xaga-os4.0.5.0`. Both use a v0 Android DT table with one entry
  at offset 64, a 2,048-byte page size, and zero ID, revision and custom
  fields. Both contain the same 81,241-byte overlay at index 0.

The stock overlay differs from the XagaForge build in fingerprint states,
camera sensor names, display error pinctrl and charging tables.

## Compatibility changes

- Reuse the board nodes for the eight missing symbols
  `fingerprint`, `tboard_thermistor4` through `tboard_thermistor8`,
  `xagapro_PCM` and `xagapro_charger`.
- Declare `/soc/gpio` before `/soc/gpio@10005000` so libfdt attaches the
  SIM mapping to the intended node.
- Let the overlay supply `ports/port`, the panel endpoints and
  `gate_ic@11`. Keep the 6.12 DSI and MIPI TX power domains and display
  providers. LK selects the panel through `remote-endpoint` and supplies
  `atag,videolfb`. The legacy panel name starts at byte 20, where the
  6.12 layout adds `firstEXDMA`.
- Set the three Novatek CS delays to 1,000 ns and use the USB2 PHY.
- Translate legacy MT6363 VIN3 from `0x15` to `0x19` for the
  backlight thermistor. The overlay writes `0x15` after the base loads,
  so the ADC driver handles the translation when `xaga,legacy-vin3` is
  set.
- Keep the 6.12 provider bindings, the r54 protected-memory layout and
  `xaga,dt-ver` for the GPUEB driver. The r54 allocator uses GPR 6,
  a zero GMPU offset and 4 MiB. The legacy allocator's 4 MiB offset and
  16 MiB size would select a different physical range.

## Offline validation

```sh
export OUT=/tmp/xaga-dtb-check
scripts/dtb.sh all
scripts/dtb.sh legacy
scripts/check-dtb.sh --merged "$OUT/reference.dtb"
python3 scripts/mkdtimg.py dump "$STOCK_DTBO" --extract "$OUT/stock"
scripts/check-dtb.sh legacy "$STOCK_DTBO" --index 0 \
    --ufdt "$UFDT_APPLY" --merged "$OUT/candidate.dtb"
uv run python scripts/dt-compare.py compare "$OUT/reference.dtb" "$OUT/candidate.dtb"
```

Both stock overlays merged with DTC 1.8.1's `fdtoverlay` and Android 12 libufdt.
Their merged trees were semantically identical across the two engines.
Each entry had 76 external symbols, 208 external offsets and 147 local
offsets. Both engines resolved the five repeated fingerprint states
without changing base phandles.

The normal 6.12 merge and the candidate differed by four added paths,
two removed paths and 18 changed paths. FDT reservations matched.
Existing SIM interrupt-width and composite camera graph diagnostics
remain. Both original DTBO files retained their SHA-256 hashes.

LK overlay application and live panel selection still need device
validation.

## Host tests

Install Python 3.14 and the project dependencies with `uv sync`. Run the
DT and packaging tests with `uv run pytest tests/dt tests/packaging`.
