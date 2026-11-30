#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Observe actual Recovery readiness, then exercise real keypad and touch input."""
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess
import time
from PIL import Image, ImageChops

proof = {"acceptance_passed": False, "commands": []}
f = None

def command(name, arguments=None):
    request = {"execute": name, "id": len(proof["commands"])}
    if arguments is not None:
        request["arguments"] = arguments
    f.write((json.dumps(request) + "\n").encode())
    while True:
        reply = json.loads(f.readline())
        if reply.get("id") == request["id"]:
            proof["commands"].append({"request": request, "reply": reply})
            if "error" in reply:
                raise RuntimeError(reply)
            return reply["return"]

def capture(name):
    command("screendump", {"filename": name, "format": "png"})
    return Image.open(name).convert("RGB")

def ocr(name, tsv=False):
    args = ["tesseract", name, "stdout", "--psm", "11"] + (["tsv"] if tsv else [])
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL)

def changed(a, b):
    d = ImageChops.difference(a, b).crop((0, 650, 1080, 2400))
    return {"bbox_relative_to_y650": d.getbbox(), "pixels": d.convert("L").point(lambda v: 1 if v else 0).histogram()[1]}

def key(value):
    command("send-key", {"keys": [{"type": "qcode", "data": value}], "hold-time": 150})
    time.sleep(2)  # Bounded GUI transition wait, not a background-job poll.

def touch(x, y, down):
    events = [{"type": "abs", "data": {"axis": "x", "value": round(x * 32767 / 1079)}}, {"type": "abs", "data": {"axis": "y", "value": round(y * 32767 / 2459)}}, {"type": "btn", "data": {"down": down, "button": "left"}}]
    command("input-send-event", {"events": events})

try:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if Path("serial.log").exists() and "skyward: the settings are kept" in Path("serial.log").read_text(errors="replace"):
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Recovery never reported initial UI settings readiness")
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(15)
    s.connect("qmp.sock")
    f = s.makefile("rwb", buffering=0)
    f.readline()
    command("qmp_capabilities")
    before = capture("immediate-main-menu.png")
    proof["initial_ocr"] = ocr("immediate-main-menu.png")
    assert "Skyward" in proof["initial_ocr"] and "Redmi" in proof["initial_ocr"], proof["initial_ocr"]
    proof["volume_attempts"] = []
    for attempt in range(3):
        key("volumedown")
        after = capture("immediate-volume-down.png")
        proof["volume_attempts"].append(changed(before, after))
        if proof["volume_attempts"][-1]["pixels"] > 1000:
            break
    proof["volume_menu_change"] = changed(before, after)
    proof["volume_navigation_passed"] = proof["volume_menu_change"]["pixels"] > 1000
    rows = [row.split("\t") for row in ocr("immediate-volume-down.png", True).splitlines()[1:]]
    wlan = next(row for row in rows if len(row) == 12 and row[-1].strip() == "WLAN")
    x = int(wlan[6]) + int(wlan[8]) / 2
    y = int(wlan[7]) + int(wlan[9]) / 2
    proof["touch_target_from_actual_OCR"] = {"text": "WLAN", "x": x, "y": y}
    touch(x, y, True)
    time.sleep(0.25)
    touch(x, y, False)
    time.sleep(2)
    page = capture("immediate-WLAN-page.png")
    proof["wlan_page_ocr"] = ocr("immediate-WLAN-page.png")
    proof["touch_menu_change"] = changed(after, page)
    proof["touch_navigation_passed"] = proof["touch_menu_change"]["pixels"] > 10000 and "Redmi" not in proof["wlan_page_ocr"] and "WLAN" in proof["wlan_page_ocr"]
    proof["acceptance_passed"] = proof["volume_navigation_passed"] and proof["touch_navigation_passed"]
    assert proof["acceptance_passed"], proof
finally:
    Path("immediate-interaction-evidence.json").write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps({k: v for k, v in proof.items() if k != "commands"}, indent=2), flush=True)
