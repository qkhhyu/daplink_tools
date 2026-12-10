import io
import struct

import pytest
from intelhex import IntelHex

from daplink_tools.core.images import load_image, validated_segments
from daplink_tools.core.models import Segment, ToolError


def test_sparse_hex_does_not_fill_holes(tmp_path):
    ih = IntelHex()
    ih[0], ih[0x1000] = 0xAA, 0xBB
    stream = io.StringIO()
    ih.write_hex_file(stream)
    path = tmp_path / "固件.hex"
    path.write_text(stream.getvalue(), encoding="utf-8")
    image = load_image(str(path))
    assert image.segments == (Segment(0, b"\xaa"), Segment(0x1000, b"\xbb"))
    assert image.size == 2


def test_bin_requires_explicit_address(tmp_path):
    path = tmp_path / "data.bin"
    path.write_bytes(b"1234")
    with pytest.raises(ToolError, match="基地址"):
        load_image(str(path))


def test_invalid_hex_is_actionable(tmp_path):
    path = tmp_path / "broken.hex"
    path.write_text(":garbage")
    with pytest.raises(ToolError, match="解析"):
        load_image(str(path))


def test_overlapping_segments_are_rejected():
    with pytest.raises(ToolError, match="重叠"):
        validated_segments([Segment(0, b"1234"), Segment(3, b"ab")])


def test_elf_loads_physical_file_bytes_and_excludes_bss(tmp_path):
    # Minimal ARM ELF32: one PT_LOAD with p_filesz=4, p_memsz=16.
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    header = ident + struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, 52, 0, 0, 52, 32, 1, 40, 0, 0)
    program = struct.pack("<IIIIIIII", 1, 84, 0x20000000, 0x1000, 4, 16, 5, 4)
    path = tmp_path / "test.elf"
    path.write_bytes(header + program + b"ABCD")
    assert load_image(str(path)).segments == (Segment(0x1000, b"ABCD"),)
