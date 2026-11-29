import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def test_vendor_dlkm_files_have_selinux_labels(tmp_path: Path) -> None:
    layers = tmp_path / "layers"
    layers.mkdir()
    module = tmp_path / "example.ko"
    subprocess.run(
        ["cc", "-c", "-x", "c", "-o", module, "-"],
        input=b"int example;\n",
        check=True,
    )
    (layers / "stage2.files").write_text(f"{module}\n")
    env = os.environ.copy()
    env.update(IMAGES_OUT=str(tmp_path / "images"), LAYERS=str(layers), NM="nm")
    subprocess.run([ROOT / "scripts/pack-all.sh", "vendor_dlkm"], env=env, check=True)

    image = tmp_path / "images/vendor_dlkm.img"
    assert b"u:object_r:vendor_file:s0" in image.read_bytes()
    for path in ("/", "/lib", "/lib/modules", "/lib/modules/example.ko", "/lib/modules/modules.load"):
        result = subprocess.run(
            ["dump.erofs", f"--path={path}", image],
            capture_output=True,
            text=True,
            check=True,
        )
        match = re.search(r"Xattr size:\s*(\d+)", result.stdout)
        assert match and int(match.group(1)) > 0, path
