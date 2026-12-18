"""Display model for RTT output: line assembly, colours, levels, filters and export layout."""

from datetime import datetime

import pytest

from daplink_tools.ui.rtt_transcript import (
    MAX_LINE,
    AnsiState,
    Entry,
    Packet,
    Transcript,
    detect_level,
    prefix,
)

T0 = datetime(2026, 1, 2, 12, 0, 0, 123000)


def texts(transcript: Transcript) -> list[str]:
    return [entry.text for entry in transcript.entries]


def receive(transcript: Transcript, channel: int, text: str, data: bytes | None = None):
    return transcript.receive(channel, text, text.encode() if data is None else data, T0)


def test_lines_are_assembled_across_packets_and_grow_in_place():
    transcript = Transcript()
    first = receive(transcript, 0, "hel")
    assert [op for op, _ in first] == ["packet", "append"]
    line = first[1][1]
    assert line.open
    second = receive(transcript, 0, "lo\nwor")
    assert [op for op, _ in second] == ["packet", "update", "append"]
    assert second[1][1] is line and not line.open
    assert texts(transcript) == ["hello", "wor"]
    receive(transcript, 0, "ld\n\n")
    assert texts(transcript) == ["hello", "world", ""]  # A newline on its own is an empty line.


def test_interleaved_channels_continue_a_half_line_on_a_new_line():
    transcript = Transcript()
    receive(transcript, 0, "boot ")
    receive(transcript, 1, "tick\n")
    receive(transcript, 0, "done\n")
    assert [(entry.channel, entry.text) for entry in transcript.entries] == [
        (0, "boot "),
        (1, "tick"),
        (0, "done"),
    ]
    assert not any(entry.open for entry in transcript.entries)


def test_a_character_split_across_packets_waits_for_the_rest():
    transcript = Transcript()
    raw = "你好\n".encode()
    # The worker decodes incrementally: the first packet carries bytes but no text yet.
    changes = transcript.receive(0, "", raw[:2], T0)
    assert [op for op, _ in changes] == ["packet"] and not transcript.entries
    transcript.receive(0, "你好\n", raw[2:], T0)
    assert texts(transcript) == ["你好"]
    assert b"".join(packet.data for packet in transcript.packets) == raw


def test_carriage_returns_and_control_characters_are_dropped():
    transcript = Transcript()
    receive(transcript, 0, "a\x01b\tc\r\nnext\r")
    assert texts(transcript) == ["ab\tc", "next"]


def test_ansi_colours_survive_an_escape_sequence_split_across_packets():
    transcript = Transcript()
    assert [op for op, _ in receive(transcript, 0, "\x1b[3")] == ["packet"]
    receive(transcript, 0, "1;1mred\x1b[0m plain\x1b[2K\n")
    entry = transcript.entries[0]
    assert entry.spans == [("red", "red", True), (" plain", None, False)]
    assert entry.colored and entry.level == ""  # Firmware colours win over level detection.


def test_a_stray_escape_before_the_newline_does_not_hold_the_line_open():
    transcript = Transcript()
    receive(transcript, 0, "abc\x1b\n")
    assert texts(transcript) == ["abc"] and not transcript.entries[0].open


def test_ansi_state_skips_256_colour_arguments_and_osc_titles():
    state = AnsiState()
    spans = state.feed("\x1b]0;title\x07\x1b[38;5;196mA\x1b[92mB\x1b[39mC")
    assert spans == [("A", None, False), ("B", "bright_green", False), ("C", None, False)]


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("<err> flash: write failed", "error"),
        ("[00:00:01.250,000] <wrn> ble: no peer", "warning"),
        ("[INF] Demo boot 1; RTT ready", "info"),
        ("[DBG] heartbeat", "debug"),
        ("E: assertion failed", "error"),
        ("W (1234) wifi: retry", "warning"),
        ("ERROR something broke", "error"),
        ("error is just a word here", ""),
        ("hello", ""),
    ],
)
def test_detect_level_understands_common_log_formats(text, level):
    assert detect_level(text) == level


def test_level_follows_the_line_as_it_grows():
    transcript = Transcript()
    receive(transcript, 0, "[")
    receive(transcript, 0, "ERR] disk\n")
    assert transcript.entries[0].level == "error"


def test_a_runaway_line_is_split():
    transcript = Transcript()
    receive(transcript, 0, "x" * (MAX_LINE + 10) + "\n")
    assert [len(text) for text in texts(transcript)] == [MAX_LINE, 10]


def test_history_is_capped_and_an_evicted_half_line_is_not_continued():
    transcript = Transcript(max_lines=2)
    receive(transcript, 0, "old\n")
    receive(transcript, 0, "half")
    transcript.note("note one", "info", T0)
    transcript.note("note two", "info", T0)  # Evicts "half" while it is still open.
    receive(transcript, 0, " rest\n")
    assert texts(transcript) == ["note two", " rest"]


def test_clear_and_reset_stream_start_fresh_lines():
    transcript = Transcript()
    receive(transcript, 0, "\x1b[31mhalf")
    transcript.clear()
    receive(transcript, 0, "after clear\n")
    assert texts(transcript) == ["after clear"]
    assert transcript.entries[0].spans[0][1] == "red"  # Clearing the view keeps the colour state.
    receive(transcript, 0, "\x1b[31mred")
    transcript.reset_stream()  # Rebind: the firmware may have restarted.
    receive(transcript, 0, "plain\n")
    assert texts(transcript)[-2:] == ["red", "plain"]
    assert transcript.entries[-1].spans == [("plain", None, False)]


def test_packets_are_bounded_by_count_and_bytes():
    transcript = Transcript()
    transcript.receive(0, "", bytes(600_000), T0)
    transcript.receive(0, "", bytes(600_000), T0)
    assert len(transcript.packets) == 1  # 1.2 MB would exceed the 1 MiB kept for the HEX view.


def test_visibility_by_channel_and_filter():
    transcript = Transcript()
    receive(transcript, 0, "Boot OK\n")
    receive(transcript, 1, "[DBG] heartbeat\n")
    transcript.sent(0, "help", b"help\n", T0)
    transcript.note("开始采集", "info", T0)
    assert transcript.lines(channel=0, timestamps=False, channels=False) == ["Boot OK", "› help", "开始采集"]
    assert transcript.lines(needle="boot", timestamps=False, channels=False) == ["Boot OK"]
    packet = transcript.packets[0]
    assert Transcript.visible(packet, 0, "") and not Transcript.visible(packet, 1, "")
    assert not Transcript.visible(packet, None, "boot")  # Raw packets never match a text filter.


def test_export_lines_use_the_terminal_columns():
    transcript = Transcript()
    receive(transcript, 0, "boot ok\n")
    transcript.sent(0, "help", b"help\n", T0)
    transcript.note("开始采集", "info", T0)
    assert transcript.lines() == [
        "12:00:00.123   0   boot ok",
        "12:00:00.123   0 › help",
        "12:00:00.123   ·   开始采集",
    ]
    assert transcript.lines(timestamps=False) == [" 0   boot ok", " 0 › help", " ·   开始采集"]


def test_hex_lines_indent_continuation_rows_under_the_first():
    transcript = Transcript()
    transcript.receive(3, "", b"0123456789abcdefXY", T0)
    first, second = transcript.hex_lines()
    head = "12:00:00.123   3   "
    assert first == head + "30 31 32 33 34 35 36 37 38 39 61 62 63 64 65 66  0123456789abcdef"
    assert second == " " * len(head) + "58 59".ljust(47) + "  XY"
    assert transcript.hex_lines(channel=3, timestamps=False, channels=False)[0].startswith("30 31")


def test_prefix_styles_name_the_channel_colour():
    rx = Entry(1, "rx", T0, 2)
    tx = Packet(2, "tx", T0, 0, b"x")
    note = Entry(3, "sys", T0)
    assert prefix(rx, False, True) == [(" 2", "channel2"), ("   ", "tx")]
    assert prefix(tx, True, False) == [("12:00:00.123  ", "time"), ("› ", "tx")]
    assert prefix(note, False, True) == [(" ·   ", "muted")]
