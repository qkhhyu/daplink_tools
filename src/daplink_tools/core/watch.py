"""Watch items: expressions resolved against an ELF, manual addresses, and decoding (docs/watch-api.md).

An *item* is the plain object of docs/watch-api.md#观察项: expression, address, size, type, endian,
source and, for a bit-field, bits. Nothing here talks to the target. ``resolve`` and ``expand`` take an
ElfFile (core/elf.py); everything else works on items alone, so the window can decode and format the
samples without the ELF.
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass

from .models import ToolError, number

MAX_ITEMS = 64
MAX_ITEM_BYTES = 1024
MAX_TOTAL_BYTES = 4096
KIND_SIZES = {
    "u8": 1,
    "u16": 2,
    "u32": 4,
    "u64": 8,
    "i8": 1,
    "i16": 2,
    "i32": 4,
    "i64": 8,
    "f32": 4,
    "f64": 8,
    "bool": 1,
    "char": 1,
    "pointer": 4,
}
MANUAL_KINDS = (*KIND_SIZES, "bytes")
RECORD_KINDS = {"struct", "union"}
INVALID, NOT_FOUND, AMBIGUOUS = "EXPRESSION_INVALID", "SYMBOL_NOT_FOUND", "SYMBOL_AMBIGUOUS"

# A name: up to two qualifiers (a file such as sample.c, a function) and an identifier.
HEAD = re.compile(r"\s*((?:[^:\[\]\s]+::){0,2})([A-Za-z_]\w*)")
ACCESS = re.compile(r"\s*(?:\.\s*([A-Za-z_]\w*)|\[\s*(0[xX][0-9A-Fa-f]+|[0-9]+)\s*\])")
POINTER = re.compile(r"\s*(->|\*)")


def _invalid(message: str, position: int | None = None) -> ToolError:
    return ToolError(message, code=INVALID, details={} if position is None else {"position": position})


@dataclass
class _Node:
    """A resolved expression on its way to an item; ``info`` is a core.elf.TypeInfo."""

    expression: str
    address: int
    info: object
    size: int
    source: dict
    bits: tuple[int, int] | None = None


# --- resolving ----------------------------------------------------------------------------------


def resolve(elf, expression: str) -> dict:
    """The item for ``expression`` (docs/watch-api.md#表达式). A struct or union is returned whole;
    ``expand`` turns it into leaves."""
    return _item(elf, _resolve(elf, expression))


def expand(elf, expression: str, limit: int = MAX_ITEMS) -> tuple[list[dict], int]:
    """The leaves of ``expression``: its members for a struct or union, the elements of an array of
    them; any other array is one leaf. Returns the first ``limit`` leaves and how many there are."""
    leaves: list[_Node] = []
    total = _leaves(elf, _resolve(elf, expression), leaves, limit, 0)
    return [_item(elf, node) for node in leaves], total


def children(elf, expression: str) -> list[dict]:
    """One level of the type tree below ``expression``: members, or the elements of an array of structs.

    Each entry is ``{"expression", "type", "kind", "address", "size", "leaf"}``, ``type`` a short name.
    """
    from .elf import type_label

    node = _resolve(elf, expression)
    return [
        {
            "expression": child.expression,
            "type": type_label(child.info.public()),
            "kind": child.info.kind,
            "address": child.address,
            "size": child.size,
            "leaf": not _branches(child),
        }
        for child in _children(elf, node)
    ]


def _item(elf, node: _Node) -> dict:
    item = {
        "expression": node.expression,
        "address": node.address,
        "size": node.size,
        "type": node.info.public(),
        "endian": elf.endian,
        "source": node.source,
    }
    if node.bits is not None:
        item["bits"] = {"offset": node.bits[0], "size": node.bits[1]}
    return item


def _resolve(elf, expression: str) -> _Node:
    text = expression if isinstance(expression, str) else ""
    stripped = text.strip()
    if not stripped:
        raise _invalid("请输入变量名或表达式")
    if stripped[0] in "*&":
        raise _invalid(
            "不支持指针解引用和取地址（*、&）：可以观察指针本身，或按地址添加", text.index(stripped[0])
        )
    head = HEAD.match(text)
    if head is None:
        position = len(text) - len(text.lstrip())
        if stripped[0].isdigit():
            raise _invalid("表达式须以变量名开头；按地址观察请用“手动添加”", position)
        raise _invalid(f"第 {position + 1} 个字符起无法识别：{stripped[:16]}", position)
    qualifiers = [part.strip() for part in head.group(1).split("::") if part.strip()]
    base = head.group(2)
    name = "::".join([*qualifiers, base])
    node = _variable(elf, name, base, qualifiers)
    position = head.end()
    while position < len(text) and text[position:].strip():
        access = ACCESS.match(text, position)
        if access is None:
            pointer = POINTER.match(text, position)
            start = position + len(text[position:]) - len(text[position:].lstrip())
            if pointer is not None:
                raise _invalid(
                    f"不支持指针解引用（->、*）：可以观察 {node.expression} 本身，或按地址添加", start
                )
            raise _invalid(f"第 {start + 1} 个字符起无法识别：{text[start : start + 16]}", start)
        start = access.start() + len(access.group(0)) - len(access.group(0).lstrip())
        if node.bits is not None:
            raise _invalid(f"{node.expression} 是位域，不能再取成员或下标", start)
        if access.group(1) is not None:
            node = _member(elf, node, access.group(1), start)
        else:
            node = _element(node, int(access.group(2), 0), start)
        position = access.end()
    return node


def _variable(elf, name: str, base: str, qualifiers: list[str]) -> _Node:
    found = elf.pick(base, qualifiers)
    if len(found) == 1:
        variable = found[0]
        info = elf.variable_type(variable)
        return _Node(name, variable.address, info, info.size, elf.source(variable))
    if found:
        names = sorted(elf.display_name(v) for v in found)
        places = {"function" if v.function else "file" for v in found}
        where = {"function": "所在函数", "file": "所在文件"}.get(places.pop(), "") if len(places) == 1 else ""
        raise ToolError(
            f"{name} 有 {len(names)} 个：{'、'.join(names)}，请写明{where or '所在文件或函数'}",
            code=AMBIGUOUS,
            details={"candidates": names},
        )
    inside = elf.local_kind(qualifiers[0], base) if len(qualifiers) == 1 else None
    if inside == "local":
        raise _invalid(f"{name} 是局部变量，没有固定地址，不能观察")
    if not qualifiers:
        reason = elf.unaddressable(base)
        if reason:
            raise _invalid(f"{base} {reason}")
        symbol = next((s for s in elf.symbols if s.name == base), None)
        if symbol is not None and symbol.kind == "function":
            raise _invalid(f"{base} 是函数，不能观察")
        if symbol is not None:
            if not symbol.size:
                raise _invalid(f"符号 {base} 没有大小，请按地址添加")
            source = {"kind": "symtab", "symbol": base, "elf_sha256": elf.sha256}
            return _Node(name, symbol.address, _bytes_info(symbol.size), symbol.size, source)
    hint = "（函数内的静态变量还在扫描）" if elf.stage != "full" or inside == "static" else ""
    raise ToolError(f"找不到变量 {name}{hint}", code=NOT_FOUND, details={"name": name})


def _bytes_info(size: int):
    from .elf import TypeInfo

    return TypeInfo("bytes", "bytes", size)


def _member(elf, node: _Node, name: str, position: int) -> _Node:
    info = node.info
    if info.kind not in RECORD_KINDS:
        if info.kind == "bytes" and node.source.get("kind") == "symtab":
            raise _invalid(f"{node.expression} 没有类型信息，不能取成员；可以手选类型后观察", position)
        raise _invalid(f"{node.expression} 不是结构体或联合体，没有成员 {name}", position)
    if info.incomplete:
        raise _invalid(f"{node.expression} 的类型只有声明，看不到成员", position)
    found = _find_member(elf, info, name)
    if found is None:
        raise _invalid(f"{node.expression} 没有成员 {name}", position)
    offset, member = found
    child = _Node(
        f"{node.expression}.{name}",
        node.address + offset + member.offset,
        member.type,
        member.span if member.bits else member.type.size,
        node.source,
        member.bits,
    )
    return child


def _find_member(elf, info, name: str, depth: int = 0):
    """(extra offset, member): anonymous structs and unions lend their members to the parent (C11)."""
    members = elf.members(info)
    for member in members:
        if member.name == name:
            return 0, member
    if depth < 8:
        for member in members:
            if member.name is None and member.type.kind in RECORD_KINDS:
                found = _find_member(elf, member.type, name, depth + 1)
                if found is not None:
                    return member.offset + found[0], found[1]
    return None


def _element(node: _Node, index: int, position: int) -> _Node:
    info = node.info
    if info.kind != "array":
        if info.kind == "bytes" and node.source.get("kind") == "symtab":
            raise _invalid(f"{node.expression} 没有类型信息，不能取下标；可以手选类型后观察", position)
        raise _invalid(f"{node.expression} 不是数组", position)
    if info.count == 0:
        raise _invalid(f"{node.expression} 的长度未知，不能按下标观察", position)
    if index >= info.count:
        raise _invalid(f"下标 {index} 超出范围（0–{info.count - 1}）", position)
    element = info.element
    return _Node(
        f"{node.expression}[{index}]", node.address + index * element.size, element, element.size, node.source
    )


def _innermost(info):
    while info.kind == "array" and info.element is not None:
        info = info.element
    return info


def _branches(node: _Node) -> bool:
    """Whether ``node`` is expanded further: a struct or union, or an array of them."""
    if node.bits is not None:
        return False
    return node.info.kind in RECORD_KINDS or (
        node.info.kind == "array" and _innermost(node.info).kind in RECORD_KINDS
    )


def _children(elf, node: _Node) -> list[_Node]:
    info = node.info
    if info.kind == "array":
        return [_element(node, index, 0) for index in range(info.count)]
    if info.incomplete:
        raise _invalid(f"{node.expression} 的类型只有声明，看不到成员")
    found = []
    for member in elf.members(info):
        address = node.address + member.offset
        if member.name is None:
            # An anonymous struct or union: its members are named as the parent's.
            inner = _Node(node.expression, address, member.type, member.type.size, node.source)
            if member.type.kind in RECORD_KINDS:
                found += _children(elf, inner)
            continue
        size = member.span if member.bits else member.type.size
        found.append(
            _Node(f"{node.expression}.{member.name}", address, member.type, size, node.source, member.bits)
        )
    return found


def _leaves(elf, node: _Node, out: list[_Node], limit: int, depth: int) -> int:
    if not _branches(node):
        if node.size <= 0:
            return 0  # Nothing to read: a zero-length array, an empty struct.
        if len(out) < limit:
            out.append(node)
        return 1
    if depth > 16:
        raise _invalid(f"{node.expression} 嵌套过深，请观察其中的成员")
    return sum(_leaves(elf, child, out, limit, depth + 1) for child in _children(elf, node))


# --- items without an ELF -----------------------------------------------------------------------


def manual_item(address, kind: str, count=1, endian: str = "little") -> dict:
    """An item at a typed address (docs/watch-api.md 手动添加). ``count`` makes an array; for ``bytes``
    it is the length."""
    address = number(address, "地址")
    item = {"expression": f"0x{address:08X}", "address": address, "source": {"kind": "manual"}}
    return _typed(item, kind, count, endian)


def retype(item: dict, kind: str, count=1, endian: str | None = None) -> dict:
    """``item`` read as another type, at the same address and with the same source (a symbol-table
    entry has only a size; its type is chosen by hand)."""
    base = {key: item[key] for key in ("expression", "address", "source")}
    return _typed(base, kind, count, endian or item.get("endian", "little"))


def _typed(item: dict, kind: str, count, endian: str) -> dict:
    if kind not in MANUAL_KINDS:
        raise ToolError(f"不支持的类型：{kind}")
    if endian not in {"little", "big"}:
        raise ToolError("字节序只能是 little 或 big")
    count = number(count, "数量")
    if not 1 <= count <= MAX_ITEM_BYTES:
        raise ToolError(f"数量必须在 1 到 {MAX_ITEM_BYTES} 之间")
    if kind == "bytes":
        info = {"kind": "bytes", "name": "bytes", "size": count}
    else:
        element = {"kind": kind, "name": kind, "size": KIND_SIZES[kind]}
        size = count * element["size"]
        info = element if count == 1 else {"kind": "array", "count": count, "size": size, "element": element}
    if info["size"] > MAX_ITEM_BYTES:
        raise ToolError(f"每项不能超过 {MAX_ITEM_BYTES} 字节（当前 {info['size']} 字节）")
    if item["address"] + info["size"] > 1 << 32:
        raise ToolError("地址范围超过 32 位地址空间")
    return {
        "expression": item["expression"],
        "address": item["address"],
        "size": info["size"],
        "type": info,
        "endian": endian,
        "source": item["source"],
    }


def refresh(elf, item: dict) -> dict:
    """``item`` resolved again in another build of the firmware; manual items stay as they are.

    Raises the error of ``resolve`` when the expression no longer resolves. A symbol-table item keeps
    the type chosen for it when the symbol's size has not changed.
    """
    kind = item.get("source", {}).get("kind")
    if kind == "manual":
        return item
    fresh = resolve(elf, item["expression"])
    if kind == "symtab" and fresh["source"].get("kind") == "symtab" and item["type"]["kind"] != "bytes":
        symbol = elf.symbol(item["source"].get("symbol", ""))
        if symbol is not None and symbol.size == item["size"]:
            return {**item, "address": fresh["address"], "source": fresh["source"]}
    return fresh


def check_items(items: list[dict]) -> None:
    """The limits of one watch: 1–64 items, each 1–1024 bytes, together at most 4096."""
    if not items:
        raise ToolError("请先添加要观察的变量")
    if len(items) > MAX_ITEMS:
        raise ToolError(f"一次最多观察 {MAX_ITEMS} 项（当前 {len(items)} 项）")
    for item in items:
        if not 1 <= item["size"] <= MAX_ITEM_BYTES:
            raise ToolError(f"{item['expression']} 有 {item['size']} 字节，每项须为 1–{MAX_ITEM_BYTES} 字节")
    total = sum(item["size"] for item in items)
    if total > MAX_TOTAL_BYTES:
        raise ToolError(f"观察项合计 {total} 字节，超过 {MAX_TOTAL_BYTES} 字节的上限")


def ranges(items: list[dict]) -> list[dict]:
    """The ``ranges`` of ``watch_start`` for these items, in the same order."""
    return [{"address": f"0x{item['address']:08X}", "length": item["size"]} for item in items]


def split(items: list[dict], data: bytes) -> list[bytes]:
    """A sample's ``data`` cut into the bytes of each item (they are concatenated in item order)."""
    parts, position = [], 0
    for item in items:
        parts.append(data[position : position + item["size"]])
        position += item["size"]
    return parts


# --- decoding -----------------------------------------------------------------------------------


def decode(item: dict, raw: bytes):
    """The value of ``item`` in ``raw`` (docs/watch-api.md#解码).

    Integers and pointers give int, floats float, bool True/False (an int when the byte is neither 0
    nor 1), enums ``{"value", "name"}`` (name None when undefined), char a one-character str, char
    arrays the text before the first NUL, other arrays lists, ``bytes`` (and records) bytes.
    """
    info = item["type"]
    order = item.get("endian", "little")
    bits = item.get("bits")
    if bits:
        width = bits["size"]
        value = (int.from_bytes(raw, order) >> bits["offset"]) & ((1 << width) - 1)
        if _signed(info) and width and value >> (width - 1):
            value -= 1 << width
        return _from_int(info, value)
    return _decode(info, bytes(raw), order)


def _signed(info: dict) -> bool:
    return info["kind"].startswith("i") or (info["kind"] == "enum" and bool(info.get("signed")))


def _from_int(info: dict, value: int):
    kind = info["kind"]
    if kind == "enum":
        return {"value": value, "name": info.get("values", {}).get(str(value))}
    if kind == "bool":
        return value == 1 if value in (0, 1) else value
    if kind == "char":
        return chr(value & 0xFF)
    return value


def _decode(info: dict, raw: bytes, order: str):
    kind = info["kind"]
    if kind == "array":
        element = info["element"]
        if element["kind"] == "char":
            return raw[: info["count"]].split(b"\0", 1)[0].decode("utf-8", "backslashreplace")
        step = element["size"]
        return [_decode(element, raw[i * step : (i + 1) * step], order) for i in range(info["count"])]
    if kind in {"f32", "f64"}:
        return struct.unpack(("<" if order == "little" else ">") + ("f" if kind == "f32" else "d"), raw)[0]
    if kind == "char":
        return raw[:1].decode("latin-1")
    if kind in {"bytes", "struct", "union"}:
        return raw
    return _from_int(info, int.from_bytes(raw, order, signed=_signed(info)))


# --- presenting ---------------------------------------------------------------------------------


def format_value(item: dict, value, *, hex_mode: bool = False, symbolize=None, limit: int = 16) -> str:
    """``value`` as the variable page shows it (docs/watch-api.md#观察项 显示).

    ``symbolize(address)`` names the variable a pointer points into; ``limit`` caps array elements.
    """
    info = item["type"]
    width = item["bits"]["size"] if item.get("bits") else info["size"] * 8
    return _format(info, value, hex_mode, symbolize, width, limit)


def _format(info: dict, value, hex_mode: bool, symbolize, width: int, limit: int) -> str:
    kind = info["kind"]
    if kind == "array":
        if isinstance(value, str):
            return _quote(value)
        element = info["element"]
        parts = [_format(element, v, hex_mode, symbolize, element["size"] * 8, limit) for v in value[:limit]]
        more = f", …（共 {len(value)} 个）" if len(value) > limit else ""
        return "[" + ", ".join(parts) + more + "]"
    if kind in {"f32", "f64"}:
        return float_text(value, kind)
    if kind == "bool":
        if value is True or value is False:
            return "true" if value else "false"
        return f"true（原值 {value}）"
    if kind == "enum":
        return value["name"] if value["name"] else f"{value['value']}（未定义）"
    if kind == "char":
        return _quote(value, "'")
    if kind == "pointer":
        text = f"0x{value:08X}"
        place = symbolize(value) if symbolize and value else None
        return f"{text} → {place}" if place else text
    if kind in {"bytes", "struct", "union"}:
        return " ".join(f"{byte:02X}" for byte in value)
    if hex_mode:
        return f"0x{value & ((1 << width) - 1):0{max(1, (width + 3) // 4)}X}"
    return str(value)


def float_text(value: float, kind: str = "f64") -> str:
    """7 significant digits for f32, 15 for f64; nan and inf as they are."""
    if math.isnan(value) or math.isinf(value):
        return str(value)
    return f"{value:.7g}" if kind == "f32" else f"{value:.15g}"


def _quote(text: str, mark: str = '"') -> str:
    parts = []
    for ch in text:
        if ch in {mark, "\\"}:
            parts.append("\\" + ch)
        else:
            parts.append(ch if ch.isprintable() else _escape(ch))
    return mark + "".join(parts) + mark


def _escape(ch: str) -> str:
    return {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\0": "\\0"}.get(ch, f"\\x{ord(ch):02X}")


def numeric(item: dict, value):
    """Something to plot: a float for a scalar, a list of floats for an array (row by row), None for
    text and raw bytes."""
    info = item["type"]
    if info["kind"] == "array":
        if isinstance(value, str):
            return None
        return [_number(_innermost_dict(info), v) for v in _flatten(value)]
    return _number(info, value)


def _innermost_dict(info: dict) -> dict:
    while info["kind"] == "array":
        info = info["element"]
    return info


def _flatten(value):
    for entry in value:
        if isinstance(entry, list):
            yield from _flatten(entry)
        else:
            yield entry


def _number(info: dict, value):
    kind = info["kind"]
    if kind == "enum":
        return float(value["value"])
    if kind == "char":
        return float(ord(value)) if value else None
    if kind in {"bytes", "struct", "union"} or isinstance(value, (str, bytes)):
        return None
    return float(value)


def plottable(item: dict) -> bool:
    """Whether ``item`` gives numbers to plot (char arrays and raw bytes do not)."""
    info = _innermost_dict(item["type"])
    if item["type"]["kind"] == "array" and info["kind"] == "char":
        return False
    return info["kind"] not in {"bytes", "struct", "union"}


# --- recording ----------------------------------------------------------------------------------


def columns(item: dict) -> list[str]:
    """The CSV columns of ``item``: one, or ``expression[i]`` per element (char arrays stay one column
    of text)."""
    return [item["expression"] + suffix for suffix in _suffixes(item["type"])]


def _suffixes(info: dict) -> list[str]:
    if info["kind"] != "array" or info["element"]["kind"] == "char":
        return [""]
    inner = _suffixes(info["element"])
    return [f"[{index}]{suffix}" for index in range(info["count"]) for suffix in inner]


def cells(item: dict, value) -> list[str]:
    """``value`` as CSV fields, one per column: enums as numbers, bool 0/1, nan and inf as text,
    pointers and bytes in hex."""
    return list(_cells(item["type"], value))


def _cells(info: dict, value):
    kind = info["kind"]
    if kind == "array":
        if info["element"]["kind"] == "char":
            yield value
        else:
            for entry in value:
                yield from _cells(info["element"], entry)
    elif kind in {"f32", "f64"}:
        yield str(value) if math.isnan(value) or math.isinf(value) else repr(value)
    elif kind == "bool":
        yield "1" if value is True else "0" if value is False else str(value)
    elif kind == "enum":
        yield str(value["value"])
    elif kind == "char":
        yield str(ord(value)) if value else "0"
    elif kind == "pointer":
        yield f"0x{value:08X}"
    elif kind in {"bytes", "struct", "union"}:
        yield value.hex().upper()
    else:
        yield str(value)
