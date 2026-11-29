#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

OUT=$work scripts/dtb.sh legacy
base=$work/xaga_legacy_compat.dtb

for label in fingerprint tboard_thermistor{4..8} xagapro_PCM xagapro_charger; do
    fdtget -t s "$base" /__symbols__ "$label" >/dev/null
done

test "$(fdtget -t s "$base" / xaga,dt-ver)" = K1-compat-fix
adc=$(fdtget -t s "$base" /__symbols__ pmic_adc)
fdtget "$base" "$adc" xaga,legacy-vin3 >/dev/null
test "$(fdtget -t s "$base" "$adc/vin3_open" status)" = disabled
ssusb=$(fdtget -t s "$base" /__symbols__ ssusb)
u2=$(fdtget -t s "$base" /__symbols__ u2port0)
u3=$(fdtget -t s "$base" /__symbols__ u3port0)
test "$(fdtget -t x "$base" "$ssusb" phys)" = "$(fdtget -t x "$base" "$u2" phandle) 3"
test "$(fdtget -t s "$base" "$u3" status)" = disabled
test "$(fdtget -t x "$base" /protected-memory-allocator protected-reserve-size)" = 400000
test "$(fdtget -t x "$base" /protected-memory-allocator gmpu-table-size)" = 0
if fdtget "$base" /chosen atag,videolfb 2>/dev/null ||
   fdtget -l "$base" /soc/dsi@14017000/ports 2>/dev/null; then
    exit 1
fi
for label in dsi_out panel_in1 panel_in2 gate_ic; do
    if fdtget "$base" /__symbols__ "$label" 2>/dev/null; then
        exit 1
    fi
done

if [ "$#" -gt 0 ]; then
    fdtoverlay -i "$base" -o "$work/merged.dtb" "$1"
    merged=$work/merged.dtb
    test "$(fdtget -t s "$merged" "$adc/vin3_open" status)" = disabled
    test "$(fdtget -t x "$merged" /thermal-ntc8 io-channels | cut -d ' ' -f2)" = 15
    dsi=/soc/dsi@14017000
    test "$(fdtget -l "$merged" "$dsi/ports")" = port
    test "$(fdtget -t s "$merged" /__symbols__ dsi_out)" = "$dsi/ports/port/endpoint"
    test "$(fdtget -t x "$merged" "$dsi/ports/port/endpoint" remote-endpoint)" = \
        "$(fdtget -t x "$merged" "$dsi/panel1@0/port/endpoint" phandle)"
    output=$(fdtget -t x "$merged" "$dsi/ports/port/endpoint" phandle)
    for panel in panel1 panel2; do
        test "$(fdtget -t x "$merged" "$dsi/$panel@0/port/endpoint" remote-endpoint)" = "$output"
    done
    fdtget "$merged" /soc/gpio GPIO_SIM1_HOT_PLUG >/dev/null
    fdtget "$merged" /soc/gpio@10005000 gpio_init_default >/dev/null
    spi=$(fdtget -t s "$merged" /__symbols__ spi2)
    for timing in setup hold inactive; do
        test "$(fdtget -t u "$merged" "$spi/novatek@0" "spi-cs-$timing-delay-ns")" = 1000
    done
fi
