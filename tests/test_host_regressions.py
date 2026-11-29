from pathlib import Path
import subprocess
import sys

import pytest


TESTS = [
    "gpu/gpufreq_legacy.py",
    "display/test-xaga-layering-abi.py",
    "display/test-xaga-ovl-blend.py",
    "display/test-xaga-plane-modifiers.py",
    "display/test-xaga-pq-abi.py",
    "nfc/p73_open.py",
    "rtc/mt6685.py",
]


@pytest.mark.parametrize("test_script", TESTS)
def test_host_regression(test_script: str) -> None:
    script = Path(__file__).parent / test_script
    subprocess.run([sys.executable, script], check=True)
