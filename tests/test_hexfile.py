import io
import random

import pytest
from intelhex import IntelHex

from daplink_tools.core.hexfile import format_hex, parse_hex
from daplink_tools.core.models import Segment, ToolError


def record(kind: int, offset: int, data: bytes) -> str:
    body = bytes([len(data), offset >> 8, offset & 0xFF, kind]) + data
    return ":" + (body + bytes([-sum(body) & 0xFF])).hex().upper()


def test_written_records_follow_the_backup_layout():
    text = format_hex([Segment(0x0001FFF8, bytes(range(24)))]).decode("ascii")
    lines = text.split("\r\n")
    # 16-byte aligned records, a new 04 record at the 64 KiB boundary, CRLF, an end record.
    assert lines == [
        record(4, 0, b"\x00\x01"),
        record(0, 0xFFF8, bytes(range(8))),
        record(4, 0, b"\x00\x02"),
        record(0, 0x0000, bytes(range(8, 24))),
        ":00000001FF",
        "",
    ]


def test_reading_matches_intelhex_on_sparse_images():
    generator = random.Random(7)
    for _ in range(50):
        image = IntelHex()
        for _ in range(generator.randint(1, 5)):
            address = generator.choice([0, 0xFFF8, 0x1FFFF, 0x00FFD000, generator.randrange(1 << 24)])
            image.puts(address, generator.randbytes(generator.randint(1, 200)))
        stream = io.StringIO()
        image.write_hex_file(stream)
        expected = [
            Segment(start, image.tobinstr(start=start, size=end - start)) for start, end in image.segments()
        ]
        assert parse_hex(stream.getvalue()) == expected
        assert parse_hex(format_hex(expected).decode("ascii")) == expected


def test_segment_addresses_and_start_records_are_understood():
    text = "\n".join(
        [
            record(2, 0, b"\x10\x00"),  # Segment base 0x10000.
            record(0, 0x0010, b"\xaa\xbb"),
            record(3, 0, b"\x00\x00\x00\x00"),
            record(5, 0, b"\x00\x00\x01\x00"),
            ":00000001FF",
            record(0, 0, b"\xcc"),  # After the end record: ignored, as other tools do.
        ]
    )
    assert parse_hex(text) == [Segment(0x10010, b"\xaa\xbb")]


@pytest.mark.parametrize(
    "line,message",
    [
        ("garbage", "不是 HEX 记录"),
        (":0Z", "非十六进制"),
        (":0100000000", "长度"),
        (":0100000001FF", "校验和"),
        (record(6, 0, b"\x00"), "记录类型 06"),
        (record(4, 0, b"\x00"), "地址记录"),
    ],
)
def test_broken_records_are_reported_by_line(line, message):
    with pytest.raises(ToolError, match=message):
        parse_hex(f"{record(0, 0, b'1')}\n{line}\n")
    with pytest.raises(ToolError, match="第 2 行"):
        parse_hex(f"{record(0, 0, b'1')}\n{line}\n")


def test_data_given_twice_for_one_address_is_refused():
    with pytest.raises(ToolError, match="0x00000001"):
        parse_hex("\n".join([record(0, 0, b"abc"), record(0, 1, b"x")]))


def test_writing_refuses_overlapping_or_unsorted_segments():
    with pytest.raises(ToolError, match="重叠"):
        format_hex([Segment(16, b"ab"), Segment(0, b"cd")])
