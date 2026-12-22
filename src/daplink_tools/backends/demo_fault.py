"""The simulated core of the demo backend, for fault analysis and the register viewer (docs/fault-api.md).

The values reproduce examples/fault-api.json: ``FAULT`` is scenario usage_fault (UsageFault, division by zero
in scale(), the CPU spinning in UsageFault_Handler), ``RUNNING`` is scenario running (in app_step). The demo
scenario ``fault`` starts in FAULT with the sample firmware in Flash; the others start in RUNNING. A reset
leaves FAULT for RUNNING. tests/test_fault_worker.py checks these values against the example.
"""

from __future__ import annotations

CORE = {"name": "Cortex-M33", "architecture": "ARMv8-M Mainline", "security_extension": True, "fpu": True}
# The load image of examples/sample-firmware/sample.elf (vectors, .text, .rodata, then .data's load copy).
SAMPLE_IMAGE = bytes.fromhex(
    "00000420e70000004b0000004d0000004f00000051000000530000005500000000000000000000000000000057000000"
    "5700000000000000570000005700000090fbf1f0704700687047fee7fee7fee7fee7fee7fee7fee738b50446064b1d68"
    "01351d60b0f90000fff7eaff05f0030504eb4504608138bd7000002038b50146124c636801336360a3680133a360a368"
    "0f4d2b60a36843f3000303f014030833e818fff7d9ffa36803f00f0304eb4304a0812b797f2b00d038bd4ff0c040fff7"
    "c2ff024ad36a0344d362f5e7700000200000002010b504242046fff7cfff013404f00704f8e708b5fff7f4ff312e342e"
    "32000000000001000000580100000000ac41390054015601570158010000b0ff00000000a0c012000000000000000000"
    "00000800002000000000000000000040354001000000010100000000000000000000000000000000e03fd6ffffffffff"
    "ffff0102030405060708090a0b0c0000ac41"
)
FAULT = {
    "registers": {
        "r0": 344,
        "r1": 0,
        "r2": 0,
        "r3": 536871024,
        "r4": 536870920,
        "r5": 8,
        "r6": 0,
        "r7": 0,
        "r8": 0,
        "r9": 0,
        "r10": 0,
        "r11": 0,
        "r12": 0,
        "sp": 537132976,
        "lr": 4294967289,
        "pc": 82,
        "xpsr": 16777222,
        "msp": 537132976,
        "psp": 0,
        "control": 0,
        "primask": 0,
        "basepri": 0,
        "faultmask": 0,
        "msp_s": 537132976,
        "psp_s": 0,
        "msp_ns": 0,
        "psp_ns": 0,
        "msplim_s": 0,
        "psplim_s": 0,
    },
    "system": {
        "cpuid": 1091555860,
        "icsr": 2054,
        "vtor": 0,
        "aircr": 4194631680,
        "ccr": 529,
        "shcsr": 983048,
        "cfsr": 33554432,
        "hfsr": 0,
        "dfsr": 1,
        "mmfar": 0,
        "bfar": 0,
        "afsr": 0,
        "sfsr": 0,
        "sfar": 0,
        "dhcsr": 1245187,
        "demcr": 16777216,
        "fpccr": 3221225472,
    },
    "system_ns": {"vtor": 0, "ccr": 513, "shcsr": 0, "cfsr": 0, "mmfar": 0},
    "stack": (
        0x2003FFB0,
        bytes.fromhex(
            "58010000000000000000000070000020000000006d0000004000000000000001080000007000002000000020a7000000000000000000000000000000df00000000000000ed00000000000000ffffffff"
        ),
    ),
}
RUNNING = {
    "registers": {
        "r0": 5,
        "r1": 5,
        "r2": 0,
        "r3": 42,
        "r4": 536871024,
        "r5": 0,
        "r6": 0,
        "r7": 0,
        "r8": 0,
        "r9": 0,
        "r10": 0,
        "r11": 0,
        "r12": 0,
        "sp": 537133024,
        "lr": 223,
        "pc": 136,
        "xpsr": 16777216,
        "msp": 537133024,
        "psp": 0,
        "control": 0,
        "primask": 0,
        "basepri": 0,
        "faultmask": 0,
        "msp_s": 537133024,
        "psp_s": 0,
        "msp_ns": 0,
        "psp_ns": 0,
        "msplim_s": 0,
        "psplim_s": 0,
    },
    "system": {
        "cpuid": 1091555860,
        "icsr": 0,
        "vtor": 0,
        "aircr": 4194631680,
        "ccr": 529,
        "shcsr": 983040,
        "cfsr": 0,
        "hfsr": 0,
        "dfsr": 1,
        "mmfar": 0,
        "bfar": 0,
        "afsr": 0,
        "sfsr": 0,
        "sfar": 0,
        "dhcsr": 1245187,
        "demcr": 16777216,
        "fpccr": 3221225472,
    },
    "system_ns": {"vtor": 0, "ccr": 513, "shcsr": 0, "cfsr": 0, "mmfar": 0},
    "stack": (0x2003FFE0, bytes.fromhex("000000000500000000000000df00000000000000ed00000000000000ffffffff")),
}
# Peripheral registers of examples/sample-device.svd (address: 32-bit value); other addresses in a block read 0.
PERIPHERALS = {
    0x00FFC304: 0x5A3C9E01,
    0x00FFC308: 0x7F21D4B6,
    0x00FFC31C: 0x54B15,
    0x40011140: 0x1,
    0x40011144: 0x0,
    0x40011148: 0x1,
    0x4001114C: 0x0,
    0x40011400: 0x301,
    0x40011504: 0x0,
    0x40011508: 0x3,
    0x40011510: 0x4,
    0x40011540: 0x7A12,
    0x40011544: 0x0,
    0x40011548: 0xF424,
    0x4001154C: 0x0,
    0x40020480: 0x0,
    0x40020500: 0x6,
    0x40020504: 0x8,
    0x40020518: 0x41,
    0x40030520: 0x20000080,
    0x40030524: 0x10,
    0x40030540: 0x0,
    0x40030544: 0x0,
}
# (start, end) of the peripheral blocks; an address outside them and outside memory is a bus fault.
BLOCKS = (
    (0x00FFC000, 0x00FFD000),
    (0x40010000, 0x40012000),
    (0x40020000, 0x40021000),
    (0x40030000, 0x40031000),
)
