"""CMSIS-SVD register descriptions, flattened for the register viewer (docs/fault-api.md#外设寄存器svd).

The XML is parsed once with the standard library; each peripheral is expanded into a flat list of
registers only when it is first shown (nrf54l15.svd has 183 peripherals). Expansion follows CMSIS-SVD 1.3:
``derivedFrom`` on peripherals, clusters, registers, fields and enumerated values; ``dim`` arrays of
registers and clusters; size, access, reset value and mask inherited from the device down to registers;
the three ways to give a field's bits; default and write-only enumerated values. No Qt, no target access.
"""

from __future__ import annotations

import importlib.util
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .models import ToolError

INVALID = "SVD_INVALID"
MAX_SVD_SIZE = 64 * 1024 * 1024
UNREADABLE_ACCESS = {"write-only", "writeOnce"}
INHERITED = ("size", "access", "resetValue", "resetMask")
BUILTIN_ZIP = ("debug", "svd", "svd_data.zip")  # Inside the pyocd package.


def _invalid(message: str, path, line: int | None = None) -> ToolError:
    details = {"path": str(path)}
    if line is not None:
        details["line"] = line
    return ToolError(message, code=INVALID, details=details)


def _text(element, tag: str, default: str | None = None) -> str | None:
    child = element.find(tag) if element is not None else None
    if child is None or child.text is None:
        return default
    return " ".join(child.text.split())


def _number(text: str | None, path, what: str) -> int | None:
    """An SVD scaled non-negative integer: decimal, 0x hex, 0b or # binary."""
    if text is None:
        return None
    value = text.strip().lower()
    try:
        if value.startswith("#"):
            return int(value[1:], 2)
        if value.startswith("0b"):
            return int(value[2:], 2)
        return int(value, 0)
    except ValueError:
        raise _invalid(f"SVD 中{what}不是数字：{text}", path) from None


def _strip_namespaces(root) -> None:
    for element in root.iter():
        if isinstance(element.tag, str) and "}" in element.tag:
            element.tag = element.tag.split("}", 1)[1]


def builtin_zip() -> Path | None:
    """pyOCD's zip of the SVDs of its built-in targets, found without importing pyOCD."""
    spec = importlib.util.find_spec("pyocd")
    for folder in (spec.submodule_search_locations or []) if spec else []:
        candidate = Path(folder).joinpath(*BUILTIN_ZIP)
        if candidate.is_file():
            return candidate
    return None


def load_builtin(name: str) -> SvdDevice:
    """An SVD pyOCD ships (``info.svd.name``, e.g. nrf54l15.svd)."""
    archive = builtin_zip()
    label = f"pyocd:{name}"
    if archive is None:
        raise _invalid("找不到 pyOCD 自带的 SVD（svd_data.zip）", label)
    try:
        with zipfile.ZipFile(archive) as bundle:
            data = bundle.read(name)
    except KeyError:
        raise _invalid(f"pyOCD 自带的 SVD 中没有 {name}", label) from None
    except (OSError, zipfile.BadZipFile) as exc:
        raise _invalid(f"无法读取 pyOCD 自带的 SVD：{exc}", label) from exc
    return parse_svd(data, label)


def load_svd(path: str | Path) -> SvdDevice:
    path = Path(path)
    try:
        if path.stat().st_size > MAX_SVD_SIZE:
            raise _invalid("SVD 文件超过 64 MiB", path)
        data = path.read_bytes()
    except OSError as exc:
        raise _invalid(f"无法读取 SVD 文件：{exc.strerror or exc}", path) from exc
    return parse_svd(data, path)


def parse_svd(data: bytes, source) -> SvdDevice:
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        line = exc.position[0] if getattr(exc, "position", None) else None
        raise _invalid(f"SVD 文件的 XML 有误：{exc}", source, line) from None
    _strip_namespaces(root)
    if root.tag != "device":
        raise _invalid("不是 SVD 文件（根元素不是 device）", source)
    if root.find("peripherals") is None or _text(root, "name") is None:
        raise _invalid("SVD 文件缺少必需的元素（name 或 peripherals）", source)
    return SvdDevice(root, source)


class SvdDevice:
    """A parsed SVD: the device summary, the peripheral list and, on demand, a peripheral's registers."""

    def __init__(self, root, source):
        self.root, self.source = root, source
        self.name = _text(root, "name") or ""
        self.cpu = _text(root.find("cpu"), "name")
        self.width = _number(_text(root, "width"), source, "width") or 32
        self._elements: dict[str, object] = {}
        for element in root.find("peripherals").findall("peripheral"):
            name = _text(element, "name")
            if name:
                self._elements.setdefault(name, element)
        self._expanded: dict[str, dict] = {}
        self._summaries: list[dict] | None = None
        self._named_enums: dict | None = None

    def _enum_sets(self) -> dict:
        """Named ``enumeratedValues`` anywhere in the device, for ``derivedFrom`` on them."""
        if self._named_enums is None:
            self._named_enums = {}
            for block in self.root.iter("enumeratedValues"):
                name = _text(block, "name")
                if name:
                    self._named_enums.setdefault(name, block)
        return self._named_enums

    @property
    def peripheral_names(self) -> list[str]:
        return list(self._elements)

    def summary(self) -> dict:
        return {"name": self.name, "cpu": self.cpu, "width": self.width, "peripherals": self.peripheral_names}

    def peripherals(self) -> list[dict]:
        """Name, base, group, description and derived_from of every peripheral, for the list."""
        if self._summaries is None:
            out = []
            for name in self._elements:
                element = self._resolved(name)
                out.append(
                    {
                        "name": name,
                        "base": _number(_text(element, "baseAddress"), self.source, "baseAddress") or 0,
                        "group": _text(element, "groupName"),
                        "description": _text(element, "description") or "",
                        "derived_from": self._elements[name].get("derivedFrom"),
                    }
                )
            self._summaries = out
        return self._summaries

    def _resolved(self, name: str, depth: int = 0):
        """The peripheral's element with ``derivedFrom`` applied: the base, then what it writes itself."""
        element = self._elements.get(name)
        if element is None:
            raise _invalid(f"SVD 中没有外设 {name}", self.source)
        base_name = element.get("derivedFrom")
        if not base_name:
            return element
        if depth > 8 or base_name not in self._elements:
            raise _invalid(f"外设 {name} 派生自不存在的外设 {base_name}", self.source)
        return _merge(self._resolved(base_name, depth + 1), element)

    def peripheral(self, name: str) -> dict:
        """``{"base", "derived_from", "group", "registers"}`` (docs/fault-api.md, sample ``svd.peripherals``)."""
        if name not in self._expanded:
            element = self._resolved(name)
            base = _number(_text(element, "baseAddress"), self.source, "baseAddress") or 0
            defaults = {key: _text(self.root, key) for key in INHERITED}
            defaults = _inherit(defaults, element)
            registers: list[dict] = []
            block = element.find("registers")
            if block is not None:
                self._walk(block, name, base, defaults, registers)
            registers.sort(key=lambda register: register["address"])  # Stable: alternates keep their order.
            self._expanded[name] = {
                "base": base,
                "derived_from": self._elements[name].get("derivedFrom"),
                "group": _text(element, "groupName"),
                "registers": registers,
            }
        return self._expanded[name]

    # --- clusters and registers -------------------------------------------------------------------------

    def _walk(self, container, prefix: str, base: int, defaults: dict, out: list[dict]) -> None:
        siblings = {
            (_text(child, "name") or ""): child for child in container if child.tag in {"register", "cluster"}
        }
        for child in container:
            if child.tag not in {"register", "cluster"}:
                continue
            element = self._derived(child, siblings)
            inherited = _inherit(defaults, element)
            offset = _number(_text(element, "addressOffset", "0"), self.source, "addressOffset") or 0
            for label, step in _instances(element, self.source):
                address = base + offset + step
                path = f"{prefix}.{label}"
                if child.tag == "cluster":
                    self._walk(element, path, address, inherited, out)
                else:
                    out.append(self._register(element, path, address, inherited))

    def _derived(self, element, siblings: dict, depth: int = 0):
        """``derivedFrom`` of a register or cluster: a sibling's name, or a dotted path from the device."""
        base_name = element.get("derivedFrom")
        if not base_name:
            return element
        base = siblings.get(base_name)
        if base is None and "." in base_name:
            base = self._by_path(base_name)
        if base is None or base is element or depth > 8:
            raise _invalid(f"{_text(element, 'name')} 派生自不存在的 {base_name}", self.source)
        return _merge(self._derived(base, siblings, depth + 1), element)

    def _by_path(self, dotted: str):
        parts = dotted.split(".")
        element = self._elements.get(parts[0])
        if element is None:
            return None
        element = self._resolved(parts[0]).find("registers")
        for part in parts[1:]:
            if element is None:
                return None
            element = next(
                (c for c in element if c.tag in {"register", "cluster"} and _text(c, "name") == part), None
            )
        return element

    def _register(self, element, path: str, address: int, inherited: dict) -> dict:
        size = _number(inherited.get("size"), self.source, "size") or self.width
        access = inherited.get("access") or "read-write"
        read_action = _text(element, "readAction")
        fields = []
        block = element.find("fields")
        if block is not None:
            siblings = {(_text(field, "name") or ""): field for field in block.findall("field")}
            for field in block.findall("field"):
                field = (
                    _merge(siblings[field.get("derivedFrom")], field)
                    if field.get("derivedFrom") in siblings
                    else field
                )
                fields.extend(self._fields(field, siblings))
        return {
            "path": path,
            "address": address,
            "size": size,
            "access": access,
            "reset": _number(inherited.get("resetValue"), self.source, "resetValue") or 0,
            "read_action": read_action,
            "readable": access not in UNREADABLE_ACCESS,
            "fields": fields,
        }

    def _fields(self, field, siblings: dict) -> list[dict]:
        name = _text(field, "name") or ""
        lsb, width = _bits(field, self.source)
        enums = self._enums(field, siblings)
        out = []
        for label, step in _instances(field, self.source):
            entry = {"name": label or name, "lsb": lsb + step, "width": width}
            if enums:
                entry["enums"] = enums
            out.append(entry)
        return out

    def _enums(self, field, siblings: dict) -> list[dict]:
        """The enumerated values used to show a read value (not those for writes only)."""
        for block in field.findall("enumeratedValues"):
            source = block
            derived = block.get("derivedFrom")
            if derived:
                source = self._enum_sets().get(derived.split(".")[-1], block)
            if (_text(block, "usage") or _text(source, "usage") or "read-write") == "write":
                continue
            values = []
            for item in source.findall("enumeratedValue"):
                label = _text(item, "name") or ""
                if (_text(item, "isDefault") or "").lower() in {"true", "1"}:
                    values.append({"default": True, "name": label})
                    continue
                raw = _text(item, "value")
                body = (raw or "").lower()
                body = body[2:] if body.startswith(("0x", "0b")) else body.lstrip("#")
                if raw is None or "x" in body:
                    continue  # A value with don't-care bits matches several values; not shown.
                values.append({"value": _number(raw, self.source, "value"), "name": label})
            if values:
                return values
        return []


def _merge(base, derived):
    """``base`` with the children ``derived`` writes itself replacing those of the same tag.

    The children are shared, not copied: nothing changes an element once the file is parsed, and copying
    whole peripherals made listing nrf54l15.svd take a second.
    """
    merged = ElementTree.Element(
        base.tag, {key: value for key, value in base.attrib.items() if key != "derivedFrom"}
    )
    own = {child.tag for child in derived}
    merged.extend(child for child in base if child.tag not in own)
    merged.extend(derived)
    return merged


def _inherit(defaults: dict, element) -> dict:
    out = dict(defaults)
    for key in INHERITED:
        value = _text(element, key)
        if value is not None:
            out[key] = value
    return out


def _instances(element, source) -> list[tuple[str, int]]:
    """(name, offset) of each instance of a ``dim`` array, or of the single element.

    ``NAME[%s]`` keeps the brackets (an array: NAME[0], NAME[1]); a bare ``%s`` is replaced by the index
    or the ``dimIndex`` names (a list: CH0, CH1 or CHA, CHB).
    """
    name = _text(element, "name") or ""
    count = _number(_text(element, "dim"), source, "dim")
    if not count:
        return [(name.replace("[%s]", "").replace("%s", ""), 0)]
    step = _number(_text(element, "dimIncrement", "0"), source, "dimIncrement") or 0
    labels = _dim_index(_text(element, "dimIndex"), count)
    return [(name.replace("%s", label), index * step) for index, label in enumerate(labels)]


def _dim_index(text: str | None, count: int) -> list[str]:
    if not text:
        return [str(i) for i in range(count)]
    text = text.strip()
    match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", text)
    if match:
        first, last = int(match.group(1)), int(match.group(2))
        return [str(i) for i in range(first, last + 1)][:count]
    match = re.fullmatch(r"([A-Z])\s*-\s*([A-Z])", text)
    if match:
        first, last = ord(match.group(1)), ord(match.group(2))
        return [chr(i) for i in range(first, last + 1)][:count]
    labels = [part.strip() for part in text.split(",")]
    return (labels + [str(i) for i in range(len(labels), count)])[:count]


def _bits(field, source) -> tuple[int, int]:
    offset = _text(field, "bitOffset")
    if offset is not None:
        return _number(offset, source, "bitOffset") or 0, _number(
            _text(field, "bitWidth", "1"), source, "bitWidth"
        ) or 1
    lsb, msb = _text(field, "lsb"), _text(field, "msb")
    if lsb is not None and msb is not None:
        low, high = _number(lsb, source, "lsb") or 0, _number(msb, source, "msb") or 0
        return low, high - low + 1
    bit_range = _text(field, "bitRange")
    match = re.fullmatch(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", bit_range or "")
    if match:
        high, low = int(match.group(1)), int(match.group(2))
        return low, high - low + 1
    raise _invalid(f"字段 {_text(field, 'name')} 没有位置（bitOffset、lsb/msb 或 bitRange）", source)


def field_value(value: int, field: dict) -> int:
    return (value >> field["lsb"]) & ((1 << field["width"]) - 1)


def enum_name(field: dict, value: int) -> str | None:
    """The enumerated name of a field value, the default one when no other matches, or None."""
    enums = field.get("enums") or []
    for item in enums:
        if item.get("value") == value:
            return item["name"]
    return next((item["name"] for item in enums if item.get("default")), None)
