import struct

import pytest

from daplink_tools.core.models import Segment
from daplink_tools.core.partitions import (
    MCUBOOT_MAGIC,
    covered_bytes,
    find_partition_file,
    image_partitions,
    load_partitions,
    mcuboot_images,
    partition_role,
    partitions_for,
)

# What the Partition Manager of nRF Connect SDK writes for MCUboot, TF-M and an application.
PARTITIONS = """\
app:
  address: 0x23000
  end_address: 0xa1000
  region: flash_primary
  size: 0x7e000
EMPTY_0:
  address: 0xfe000
  end_address: 0x100000
  region: flash_primary
  size: 0x2000
external_flash:
  address: 0x0
  end_address: 0x800000
  region: external_flash
  size: 0x800000
mcuboot:
  address: 0x0
  end_address: 0xc000
  region: flash_primary
  size: 0xc000
mcuboot_pad:
  address: 0xc000
  end_address: 0xc800
  region: flash_primary
  size: 0x800
mcuboot_primary:
  address: 0xc000
  end_address: 0xa1000
  orig_span: &id001
  - mcuboot_pad
  - tfm
  - app
  region: flash_primary
  size: 0x95000
  span: *id001
mcuboot_secondary:
  address: 0xa1000
  end_address: 0xfe000
  region: flash_primary
  size: 0x5d000
otp:
  address: 0xffd500
  end_address: 0xffd9fc
  region: otp
  size: 0x4fc
sram_primary:
  address: 0x2000f000
  end_address: 0x20040000
  region: sram_primary
  size: 0x31000
tfm:
  address: 0xc800
  end_address: 0x23000
  region: flash_primary
  size: 0x16800
tfm_its:
  address: 0x100000
  end_address: 0x102000
  inside:
  - tfm_storage
  region: flash_primary
  size: 0x2000
"""


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("mcuboot", "boot"),
        ("b0", "boot"),
        ("s1_pad", "boot"),
        ("mcuboot_pad", "app"),  # The primary image's MCUboot header.
        ("app", "app"),
        ("tfm", "secure"),
        ("spm", "secure"),
        ("tfm_its", "storage"),
        ("tfm_otp_nv_counters", "storage"),
        ("mcuboot_secondary", "slot"),
        ("mcuboot_scratch", "slot"),
        ("settings_storage", "storage"),
        ("mcu_kv_storage", "storage"),
        ("nvs_storage", "storage"),
        ("littlefs_storage", "storage"),
        ("otp", "other"),
        ("provision", "boot"),
        ("custom_area", "other"),
    ],
)
def test_partition_roles_follow_the_names_the_partition_manager_uses(name, role):
    assert partition_role(name) == role


def test_only_leaf_partitions_in_the_cpu_address_space_are_kept(tmp_path):
    path = tmp_path / "partitions.yml"
    path.write_text(PARTITIONS, encoding="utf-8")
    partitions = load_partitions(path)
    # No span groups, no RAM, no external flash, no filled-in free space; in address order.
    assert [p["name"] for p in partitions] == [
        "mcuboot",
        "mcuboot_pad",
        "tfm",
        "app",
        "mcuboot_secondary",
        "tfm_its",
        "otp",
    ]
    assert partitions[3] == {
        "name": "app",
        "address": 0x23000,
        "size": 0x7E000,
        "region": "flash_primary",
        "role": "app",
    }


def test_other_domains_partitions_are_added_and_a_broken_one_is_skipped(tmp_path):
    (tmp_path / "partitions.yml").write_text(PARTITIONS, encoding="utf-8")
    (tmp_path / "partitions_CPUNET.yml").write_text(
        "app:\n  address: 0x1008000\n  region: flash_primary\n  size: 0x30000\n"
        "mcuboot:\n  address: 0x1000000\n  region: flash_primary\n  size: 0x8000\n",
        encoding="utf-8",
    )
    (tmp_path / "partitions_broken.yml").write_text("[not a table", encoding="utf-8")
    partitions = load_partitions(tmp_path / "partitions.yml")
    assert [(p["name"], p["address"]) for p in partitions[-2:]] == [
        ("mcuboot", 0x1000000),
        ("app", 0x1008000),
    ]


def test_the_table_is_found_beside_the_image_or_a_few_folders_above(tmp_path):
    build = tmp_path / "project" / "build"
    zephyr = build / "app" / "zephyr"
    zephyr.mkdir(parents=True)
    (build / "partitions.yml").write_text(PARTITIONS, encoding="utf-8")
    assert find_partition_file(build / "merged.hex") == (build / "partitions.yml").resolve()
    assert find_partition_file(zephyr / "zephyr.hex") == (build / "partitions.yml").resolve()
    deep = zephyr / "a" / "b" / "c"
    deep.mkdir(parents=True)
    assert find_partition_file(deep / "image.hex") is None  # Too far away to be this build's.


def test_a_table_that_places_none_of_the_image_is_not_used(tmp_path):
    (tmp_path / "partitions.yml").write_text(PARTITIONS, encoding="utf-8")
    image = str(tmp_path / "merged.hex")
    inside = [{"address": 0x0, "length": 0x100}, {"address": 0xC000, "length": 0x20000}]
    found = partitions_for([image], inside)
    assert found["partition_file"] == str((tmp_path / "partitions.yml").resolve())
    assert covered_bytes(inside, found["partitions"]) == 0x20100
    assert partitions_for([image], [{"address": 0x30000000, "length": 4}]) == {}
    assert partitions_for([str(tmp_path / "elsewhere" / "deeper" / "x" / "y" / "z.hex")], inside) == {}


def test_a_broken_table_is_reported_not_raised(tmp_path):
    (tmp_path / "partitions.yml").write_text("app: [1, 2\n", encoding="utf-8")
    found = partitions_for([str(tmp_path / "merged.hex")], [{"address": 0, "length": 4}])
    assert set(found) == {"partition_error"} and "partitions.yml" in found["partition_error"]


def test_without_a_table_the_mcuboot_image_tells_the_application_from_the_bootloader(signed_image):
    # The magic number inside the application, where its code checks images, is not a second image.
    app = signed_image(b"\x5a" * 0x1000 + MCUBOOT_MAGIC.to_bytes(4, "little") + bytes(0x3FC))
    segments = [Segment(0x0, b"\x01" * 0x100), Segment(0xC000, app), Segment(0xFFD000, b"\x02" * 4)]
    partitions = image_partitions(segments)
    assert [(p["name"], p["address"], p["size"], p["role"]) for p in partitions] == [
        ("引导程序", 0x0, 0xC000, "boot"),  # Up to the image: MCUboot owns the space in front of its slot.
        ("应用镜像", 0xC000, len(app), "app"),
    ]
    assert "1.2.3+4" in partitions[1]["note"] and "0x200" in partitions[1]["note"]
    assert image_partitions([Segment(0xC000, app)])[0]["name"] == "应用镜像"  # The signed image alone.


def test_an_image_counts_only_with_its_tlv_area(signed_image):
    fake = struct.pack("<IIHHII", MCUBOOT_MAGIC, 0, 0x200, 0, 0x100, 0) + bytes(0x400)
    assert mcuboot_images([Segment(0x40000, fake)]) == []
    signed = signed_image(b"\x5a" * 0x100, version=(2, 0, 1, 7), protected=b"\x50\x00\x04\x00abcd")
    cut = signed[:-1]  # The last byte of the TLV area is missing.
    assert mcuboot_images([Segment(0x10000, cut)]) == []
    assert mcuboot_images([Segment(0x10000, signed)]) == [
        {"address": 0x10000, "size": len(signed), "header_size": 0x200, "version": "2.0.1+7"}
    ]
    # A header split from its code across two pieces of the file still reads.
    pieces = [Segment(0x10000, signed[:0x20]), Segment(0x10020, signed[0x20:])]
    assert mcuboot_images(pieces)[0]["size"] == len(signed)


def test_a_table_beside_the_image_wins_over_what_the_image_tells(tmp_path, signed_image):
    data = [Segment(0x0, b"\x01" * 0x100), Segment(0xC000, signed_image(b"\x5a" * 0x100))]
    segments = [{"address": s.address, "length": len(s.data)} for s in data]
    image = str(tmp_path / "merged.hex")
    found = partitions_for([image], segments, data)
    assert found["partitions_inferred"] and "partition_file" not in found
    (tmp_path / "partitions.yml").write_text(PARTITIONS, encoding="utf-8")
    found = partitions_for([image], segments, data)
    assert "partitions_inferred" not in found and found["partitions"][0]["name"] == "mcuboot"
    (tmp_path / "partitions.yml").write_text("app: [1, 2\n", encoding="utf-8")
    found = partitions_for([image], segments, data)
    assert found["partition_error"] and found["partitions_inferred"]  # Said, and the image still tells.


@pytest.mark.parametrize(
    ("address", "code"),
    [(0xD000, 0x100), (0xC000, 0x96000)],  # In no slot of the table; past the end of its primary slot.
)
def test_the_table_of_another_firmware_in_the_same_folder_is_not_used(tmp_path, signed_image, address, code):
    (tmp_path / "partitions.yml").write_text(PARTITIONS, encoding="utf-8")
    data = [Segment(0x0, b"\x01" * 0x100), Segment(address, signed_image(bytes(code)))]
    segments = [{"address": s.address, "length": len(s.data)} for s in data]
    found = partitions_for([str(tmp_path / "other.hex")], segments, data)
    assert "partition_file" not in found and found["partitions_inferred"]
    assert "不是这个固件的分区表" in found["partition_mismatch"]
