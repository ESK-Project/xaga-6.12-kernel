import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def test_vendor_dlkm_files_have_selinux_labels(tmp_path: Path) -> None:
    layers = tmp_path / "layers"
    layers.mkdir()
    pool = tmp_path / "pool"
    pool.mkdir()
    module = pool / "example.ko"
    subprocess.run(
        ["cc", "-c", "-x", "c", "-o", module, "-"],
        input=b'const char vermagic[] __attribute__((section(".modinfo"))) = "vermagic=6.12-test";\n'
              b'struct version { unsigned long crc; char name[56]; };\n'
              b'const struct version versions[] __attribute__((section("__versions"))) = '
              b'{{ 1, "module_layout" }};\n',
        check=True,
    )
    subprocess.run(["objcopy", "--alt-machine-code=183", module], check=True)
    (layers / "stage1.files").write_text("")
    (layers / "stage2.files").write_text(f"{module}\n")
    (layers / "stage1.names").write_text("")
    (layers / "stage2.names").write_text("example\n")
    (layers / "excluded.txt").write_text("")
    symvers = tmp_path / "Module.symvers"
    symvers.write_text("0x1\tmodule_layout\tvmlinux\tEXPORT_SYMBOL\n")
    env = os.environ.copy()
    env.update(IMAGES_OUT=str(tmp_path / "images"), LAYERS=str(layers), NM="nm",
               POOL=str(pool), SYMVERS=str(symvers))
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
