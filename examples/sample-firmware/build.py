"""Build sample.elf with arm-none-eabi-gcc (Arm GNU Toolchain 14.3 was used for the committed file).

    python examples/sample-firmware/build.py [path-to-arm-none-eabi-gcc]

Paths in the debug information are mapped to "." and "/toolchain", so the ELF does not depend on
where the repository or the toolchain is installed. Afterwards update the addresses and hashes in
examples/watch-api.json and examples/fault-api.json.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FLAGS = [
    "-mcpu=cortex-m33",
    "-mthumb",
    "-mfloat-abi=soft",
    "-O1",
    "-g",
    "-fno-inline",
    "-fno-common",
    "-ffreestanding",
    "-nostdlib",
    "-Wall",
    "-Wextra",
]


def main(argv: list[str]) -> int:
    gcc = argv[1] if len(argv) > 1 else shutil.which("arm-none-eabi-gcc")
    if not gcc:
        print("arm-none-eabi-gcc not found; pass its path", file=sys.stderr)
        return 1
    toolchain = Path(gcc).resolve().parent.parent
    output = HERE / "sample.elf"
    command = [
        gcc,
        *FLAGS,
        f"-ffile-prefix-map={HERE}=.",
        f"-ffile-prefix-map={HERE.as_posix()}=.",
        f"-ffile-prefix-map={toolchain}=/toolchain",
        f"-ffile-prefix-map={toolchain.as_posix()}=/toolchain",
        "-T",
        "sample.ld",
        "-o",
        output.name,
        "sample.c",
    ]
    subprocess.run(command, cwd=HERE, check=True)
    print(
        f"{output.name}  {output.stat().st_size} bytes  sha256 {hashlib.sha256(output.read_bytes()).hexdigest()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
