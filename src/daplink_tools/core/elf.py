"""Read-only symbols, DWARF variables and types of an ELF (docs/watch-api.md#elf).

Nothing here talks to the target or to Qt. The window calls it on a background thread: ``load_elf``
checks the file and builds the quick index (the symbol table and the variables at the top of each
compilation unit), then ``ElfFile.scan_full`` adds the static variables inside functions. Types are
described when first used. Parsed files are kept by SHA256, so loading the same contents again, from
any path, reuses the index and the described types.

The whole file is read into memory once (at most 64 MiB): the SHA256 and the parse then see the same
bytes, and no handle stays open to block the next build from replacing the file.
"""

from __future__ import annotations

import bisect
import hashlib
import io
import posixpath
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from .models import ToolError

MAX_ELF_SIZE = 64 * 1024 * 1024  # The same limit as the RTT control-block lookup.
INVALID = "ELF_INVALID"
CACHE_SIZE = 4
DW_OP_ADDR, DW_OP_ADDRX, DW_OP_PLUS_UCONST = 0x03, 0xA1, 0x23
QUALIFIERS = {
    "DW_TAG_const_type",
    "DW_TAG_volatile_type",
    "DW_TAG_restrict_type",
    "DW_TAG_atomic_type",
    "DW_TAG_packed_type",
    "DW_TAG_shared_type",
    "DW_TAG_immutable_type",
}
RECORDS = {"DW_TAG_structure_type": "struct", "DW_TAG_class_type": "struct", "DW_TAG_union_type": "union"}
SCOPE_TAGS = {"DW_TAG_subprogram", "DW_TAG_lexical_block"}
SIGNED_ENCODINGS = {0x05, 0x06, 0x0D}  # DW_ATE_signed, signed_char, signed_fixed
UNSIGNED_ENCODINGS = {0x01, 0x07, 0x08, 0x0E, 0x10}  # address, unsigned, unsigned_char, unsigned_fixed, UTF
INTEGER_SIZES = {1, 2, 4, 8}
BLOCK_FORMS = {"DW_FORM_exprloc", "DW_FORM_block1", "DW_FORM_block2", "DW_FORM_block4", "DW_FORM_block"}
CONSTANT_FORMS = {"DW_FORM_data1": 1, "DW_FORM_data2": 2, "DW_FORM_data4": 4, "DW_FORM_data8": 8}


@dataclass(frozen=True)
class Symbol:
    """A function or data object of the symbol table."""

    name: str
    address: int
    size: int
    kind: str  # "function" or "object"
    binding: str  # "global", "local" or "weak"


@dataclass(frozen=True)
class Variable:
    """A variable with a fixed address (``DW_OP_addr``): global, static in a file, or static in a function."""

    base: str  # The identifier: "calls"
    function: str  # The enclosing function for scope "function", else ""
    unit: str  # File name of the compilation unit: "sample.c"
    scope: str  # "global", "file" or "function"
    address: int
    line: int | None
    die: int  # .debug_info offset of the DIE that carries DW_AT_type
    unit_offset: int
    decl_file: int | None


@dataclass
class TypeInfo:
    """A described type. ``public()`` is the ``type`` object of docs/watch-api.md#观察项."""

    kind: str
    name: str | None
    size: int
    signed: bool = False  # enum
    values: dict | None = None  # enum: str(value) -> name
    count: int = 0  # array
    element: TypeInfo | None = None  # array
    die: int = 0  # struct / union: where the members are
    incomplete: bool = False  # Only declared (struct foo;), so its members and size are unknown

    def public(self) -> dict:
        if self.kind == "array":
            out = {"kind": "array"}
            if self.name:
                out["name"] = self.name
            out.update(count=self.count, size=self.size, element=self.element.public())
            return out
        out = {"kind": self.kind, "name": self.name or self.kind, "size": self.size}
        if self.kind == "enum":
            out.update(signed=self.signed, values=dict(self.values or {}))
        return out


@dataclass(frozen=True)
class Member:
    """A member of a struct or union, as an offset from the start of its parent."""

    name: str | None  # None: an anonymous struct or union, whose members are reached as the parent's
    offset: int
    type: TypeInfo
    bits: tuple[int, int] | None = None  # A bit-field: (offset from the low bit of ``span`` bytes, width)
    span: int = 0  # The bytes a bit-field covers; otherwise the size of ``type``


@dataclass
class _Index:
    """What one parse of the file found; shared by every ElfFile with the same SHA256."""

    data: bytes
    little: bool
    entry: int
    symbols: list[Symbol]
    dwarf_version: int | None = None
    units: int = 0
    lines: bool = False
    cfi: bool = False
    dwarf_error: str = ""
    stage: str = "quick"
    variables: dict[str, list[Variable]] = field(default_factory=dict)  # by identifier
    functions: dict[str, list[int]] = field(default_factory=dict)  # by name: DIE offsets
    unaddressable: dict[str, str] = field(default_factory=dict)  # identifier -> why it cannot be watched
    lock: threading.RLock = field(default_factory=threading.RLock)
    elf: object = None  # ELFFile over ``data``, for the lazy lookups; used under ``lock``
    dwarf: object = None
    types: dict[int, TypeInfo] = field(default_factory=dict)
    members: dict[int, list[Member]] = field(default_factory=dict)
    files: dict[int, list[str]] = field(default_factory=dict)  # unit offset -> file names, line-table order
    line_version: dict[int, int] = field(default_factory=dict)
    places: list[tuple[int, int, str]] | None = None  # (address, size, name), for symbolize()


_cache: OrderedDict[str, _Index] = OrderedDict()
_cache_lock = threading.Lock()


def _invalid(message: str, path: Path) -> ToolError:
    return ToolError(message, code=INVALID, details={"path": str(path)})


def load_elf(path: str | Path) -> ElfFile:
    """Check ``path`` and build the quick index; ``ElfFile.scan_full`` completes it.

    Raises ToolError with code ELF_INVALID when the file is unreadable, not a 32-bit ARM ELF or over 64 MiB.
    Damaged debug information is not fatal: the summary then reports ``dwarf_error``, and the symbol
    table is still usable.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
        if size > MAX_ELF_SIZE:
            raise _invalid(f"ELF 文件超过 64 MiB（{size:,} 字节）", path)
        data = path.read_bytes()
    except OSError as exc:
        raise _invalid(f"无法读取 ELF 文件：{exc.strerror or exc}", path) from exc
    sha256 = hashlib.sha256(data).hexdigest()
    with _cache_lock:
        index = _cache.get(sha256)
        if index is not None:
            _cache.move_to_end(sha256)
    if index is None:
        index = _parse(data, path)
        with _cache_lock:
            _cache[sha256] = index
            while len(_cache) > CACHE_SIZE:
                _cache.popitem(last=False)
    return ElfFile(path, sha256, index)


def _parse(data: bytes, path: Path) -> _Index:
    from elftools.common.exceptions import ELFError
    from elftools.elf.elffile import ELFFile

    if data[:4] != b"\x7fELF":
        raise _invalid("不是 ELF 文件", path)
    try:
        elf = ELFFile(io.BytesIO(data))
        if elf.elfclass != 32:
            raise _invalid(f"只支持 32 位 ELF（此文件为 {elf.elfclass} 位）", path)
        if elf["e_machine"] != "EM_ARM":
            raise _invalid(f"只支持 ARM 的 ELF（此文件的机器类型为 {elf['e_machine']}）", path)
        symbols = _symbols(elf)
        index = _Index(data, elf.little_endian, elf["e_entry"], symbols, elf=elf)
    except ToolError:
        raise
    except (ELFError, ValueError, KeyError, IndexError, OSError, AssertionError) as exc:
        raise _invalid(f"ELF 文件已损坏：{exc}", path) from exc
    except Exception as exc:  # pyelftools reports damaged files with assorted exceptions.
        raise _invalid(f"ELF 文件已损坏：{type(exc).__name__}: {exc}", path) from exc
    try:
        # has_dwarf_info() is also true for a lone .eh_frame; variables need .debug_info.
        if elf.get_section_by_name(".debug_info") is not None:
            index.dwarf = elf.get_dwarf_info()
            index.lines = elf.get_section_by_name(".debug_line") is not None
            index.cfi = bool(index.dwarf.has_CFI() or index.dwarf.has_EH_CFI())
            _scan(index, _scanner(data), full=False)
        else:
            index.stage = "full"  # Nothing more to find.
    except Exception as exc:
        index.dwarf, index.dwarf_version, index.units, index.lines = None, None, 0, False
        index.variables, index.functions, index.unaddressable = {}, {}, {}
        index.dwarf_error = f"{type(exc).__name__}: {exc}"
        index.stage = "full"
    return index


def _symbols(elf) -> list[Symbol]:
    from elftools.elf.sections import SymbolTableSection

    found = []
    for section in elf.iter_sections():
        if not isinstance(section, SymbolTableSection) or section.name != ".symtab":
            continue
        for symbol in section.iter_symbols():
            kind = symbol["st_info"]["type"]
            if kind not in {"STT_FUNC", "STT_OBJECT"} or not symbol.name:
                continue
            binding = symbol["st_info"]["bind"].removeprefix("STB_").lower()
            found.append(
                Symbol(
                    symbol.name,
                    symbol["st_value"],
                    symbol["st_size"],
                    "function" if kind == "STT_FUNC" else "object",
                    binding,
                )
            )
    found.sort(key=lambda s: (s.address, s.name))
    return found


# --- DWARF walking ------------------------------------------------------------------------------


def _text(value) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def _attribute(die, name: str):
    """``name`` on ``die`` or on the DIE it completes (DW_AT_specification, DW_AT_abstract_origin)."""
    for _ in range(8):
        attr = die.attributes.get(name)
        if attr is not None:
            return attr, die
        origin = die.attributes.get("DW_AT_specification") or die.attributes.get("DW_AT_abstract_origin")
        if origin is None:
            return None, die
        die = die.get_DIE_from_attribute(origin.name)
    return None, die


def _name(die) -> str | None:
    attr, _ = _attribute(die, "DW_AT_name")
    return _text(attr.value) if attr is not None else None


def _type_of(die):
    attr = die.attributes.get("DW_AT_type")
    return die.get_DIE_from_attribute("DW_AT_type") if attr is not None else None


def _basename(name: str) -> str:
    return posixpath.basename(name.replace("\\", "/"))


def _address(index: _Index, dwarf, unit, die) -> int | None:
    """The fixed address of a variable, or None (a location list, a register, optimized out)."""
    attr = die.attributes.get("DW_AT_location")
    if attr is None or attr.form not in BLOCK_FORMS:
        return None
    expression = bytes(attr.value)
    width = unit["address_size"]
    if len(expression) == 1 + width and expression[0] == DW_OP_ADDR:
        return int.from_bytes(expression[1:], "little" if index.little else "big")
    if expression and expression[0] == DW_OP_ADDRX:
        number, shift, position = 0, 0, 1
        while position < len(expression):
            byte = expression[position]
            number |= (byte & 0x7F) << shift
            shift, position = shift + 7, position + 1
            if not byte & 0x80:
                break
        if position == len(expression):
            return dwarf.get_addr(unit, number)
    return None


def _why_not(die) -> str:
    if "DW_AT_const_value" in die.attributes:
        return "已被编译器优化为常量，没有地址"
    if "DW_AT_location" in die.attributes:
        return "的位置不固定（位置列表或寄存器），不能观察"
    return "没有地址（只有声明，或已被优化掉）"


def _scanner(data: bytes):
    """A parser for one scan. What it caches goes away with it, and the lookups on the shared parser
    are not held up meanwhile."""
    from elftools.elf.elffile import ELFFile

    return ELFFile(io.BytesIO(data)).get_dwarf_info()


def _forget(unit) -> None:
    """Drop the DIEs a unit cached while it was walked, all but its top one.

    pyelftools keeps every DIE it parses until its parser goes away; walking all the functions of a
    5.5 MB Zephyr ELF would otherwise peak near 370 MB. Without these attributes (another pyelftools
    version) nothing is dropped, which costs memory only.
    """
    dies, offsets = getattr(unit, "_dielist", None), getattr(unit, "_diemap", None)
    if isinstance(dies, list) and isinstance(offsets, list) and len(dies) == len(offsets) > 1:
        del dies[1:], offsets[1:]


def _scan(index: _Index, dwarf, full: bool) -> None:
    """Index the variables: the top of each unit; with ``full`` also the statics inside functions."""
    variables: dict[str, list[Variable]] = {}
    functions: dict[str, list[int]] = {}
    unaddressable: dict[str, str] = {}
    seen: set[tuple[str, str, int]] = set()
    version, units = 0, 0

    def add(die, unit, unit_name: str, function: str) -> None:
        base = _name(die)
        if not base:
            return
        address = _address(index, dwarf, unit, die)
        if address is None:
            if not function and "DW_AT_declaration" not in die.attributes:
                unaddressable.setdefault(base, _why_not(die))
            return
        key = (base, function, address)
        if key in seen:
            return
        seen.add(key)
        _, typed = _attribute(die, "DW_AT_type")
        external, _ = _attribute(die, "DW_AT_external")
        line, _ = _attribute(die, "DW_AT_decl_line")
        decl_file, _ = _attribute(die, "DW_AT_decl_file")
        scope = "function" if function else ("global" if external is not None and external.value else "file")
        variables.setdefault(base, []).append(
            Variable(
                base,
                function,
                unit_name,
                scope,
                address,
                line.value if line is not None else None,
                typed.offset,
                unit.cu_offset,
                decl_file.value if decl_file is not None else None,
            )
        )

    def walk(die, unit, unit_name: str, function: str, depth: int) -> None:
        for child in die.iter_children():
            if child.tag == "DW_TAG_variable":
                add(child, unit, unit_name, function)
            elif child.tag in SCOPE_TAGS and child.has_children and depth < 32:
                inner = (_name(child) or function) if child.tag == "DW_TAG_subprogram" else function
                walk(child, unit, unit_name, inner, depth + 1)

    for unit in dwarf.iter_CUs():
        units += 1
        version = max(version, unit["version"])
        top = unit.get_top_DIE()
        unit_name = _basename(_name(top) or "")
        for child in top.iter_children():
            if child.tag == "DW_TAG_variable":
                add(child, unit, unit_name, "")
            elif child.tag == "DW_TAG_subprogram":
                name = _name(child)
                if name and "DW_AT_declaration" not in child.attributes:
                    functions.setdefault(name, []).append(child.offset)
                if full and child.has_children:
                    walk(child, unit, unit_name, name or "", 1)
        _forget(unit)
    with index.lock:
        index.variables, index.functions, index.unaddressable = variables, functions, unaddressable
        index.dwarf_version, index.units = version or None, units
        if full:
            index.stage = "full"
            index.places = None


# --- the loaded file ----------------------------------------------------------------------------


class ElfFile:
    """One loaded ELF: summary, search, variables and types. Safe to use from several threads."""

    def __init__(self, path: Path, sha256: str, index: _Index):
        self.path, self.sha256, self._index = path, sha256, index
        self.name = path.name

    @property
    def size(self) -> int:
        return len(self._index.data)

    @property
    def endian(self) -> str:
        return "little" if self._index.little else "big"

    @property
    def stage(self) -> str:
        return self._index.stage

    @property
    def has_dwarf(self) -> bool:
        return self._index.dwarf is not None

    @property
    def symbols(self) -> list[Symbol]:
        return self._index.symbols

    def summary(self) -> dict:
        index = self._index
        variables = sum(len(found) for found in index.variables.values())
        out = {
            "name": self.name,
            "size": self.size,
            "sha256": self.sha256,
            "machine": "ARM",
            "class": 32,
            "endian": self.endian,
            "entry": index.entry,
            "dwarf": {"version": index.dwarf_version, "units": index.units} if index.dwarf else None,
            "lines": index.lines,
            "cfi": index.cfi,
            "symbols": {
                "functions": sum(s.kind == "function" for s in index.symbols),
                "objects": sum(s.kind == "object" for s in index.symbols),
            },
            "variables": variables,
            "stage": index.stage,
        }
        if index.dwarf_error:
            out["dwarf_error"] = index.dwarf_error
        return out

    def scan_full(self) -> ElfFile:
        """Add the static variables inside functions (seconds on a large firmware). Idempotent."""
        index = self._index
        if index.stage == "full" or index.dwarf is None:
            return self
        _scan(index, _scanner(index.data), full=True)
        return self

    # --- variables ------------------------------------------------------------------------------

    def candidates(self, base: str, qualifiers: list[str] | tuple[str, ...] = ()) -> list[Variable]:
        """Variables named ``base`` that match ``file::`` and/or ``function::`` qualifiers."""
        found = list(self._index.variables.get(base, ()))
        for qualifier in qualifiers:
            found = [v for v in found if qualifier in {v.function, v.unit}]
        return found

    def pick(self, base: str, qualifiers: list[str] | tuple[str, ...] = ()) -> list[Variable]:
        """What a name means: one variable, or the candidates when it is ambiguous (empty: none).

        Unqualified, the single global wins over statics of the same name, as it does in C outside their
        file or function.
        """
        found = self.candidates(base, qualifiers)
        if len(found) > 1 and not qualifiers:
            globals_ = [v for v in found if v.scope == "global"]
            if len({v.address for v in globals_}) == 1:
                return globals_[:1]
        if len({(v.address, v.function) for v in found}) == 1:
            return found[:1]
        return found

    def display_name(self, variable: Variable) -> str:
        """The shortest name that ``pick`` resolves to exactly this variable."""
        if variable.function:
            options = ([variable.function], [variable.unit, variable.function])
        else:
            options = ([], [variable.unit])
        for qualifiers in options:
            if self.pick(variable.base, qualifiers) == [variable]:
                return "::".join([*qualifiers, variable.base])
        return "::".join([*options[-1], variable.base])

    def unaddressable(self, base: str) -> str | None:
        return self._index.unaddressable.get(base)

    def local_kind(self, function: str, base: str) -> str | None:
        """What ``base`` is inside ``function``: "local" (a parameter or a variable without a fixed
        address), "static" (one with an address: found here before the full scan), or None."""
        index = self._index
        if index.dwarf is None:
            return None
        with index.lock:
            for offset in index.functions.get(function, ()):
                stack = [index.dwarf.get_DIE_from_refaddr(offset)]
                while stack:
                    die = stack.pop()
                    for child in die.iter_children():
                        if (
                            child.tag in {"DW_TAG_variable", "DW_TAG_formal_parameter"}
                            and _name(child) == base
                        ):
                            fixed = _address(index, index.dwarf, child.cu, child) is not None
                            return "static" if fixed else "local"
                        if child.tag == "DW_TAG_lexical_block":
                            stack.append(child)
        return None

    def variable_type(self, variable: Variable) -> TypeInfo:
        index = self._index
        with index.lock:
            die = index.dwarf.get_DIE_from_refaddr(variable.die)
            return self._describe(_type_of(die))

    def source(self, variable: Variable) -> dict:
        """``source`` of an item from this variable (docs/watch-api.md#观察项)."""
        return {
            "kind": "dwarf",
            "variable": self.display_name(variable),
            "file": self._file(variable) or variable.unit,
            "line": variable.line,
            "elf_sha256": self.sha256,
        }

    def _file(self, variable: Variable) -> str | None:
        index = self._index
        if variable.decl_file is None or index.dwarf is None:
            return None
        with index.lock:
            names = index.files.get(variable.unit_offset)
            if names is None:
                names, version = [], 5
                try:
                    unit = index.dwarf.get_CU_at(variable.unit_offset)
                    program = index.dwarf.line_program_for_CU(unit)
                    if program is not None:
                        version = program["version"]
                        names = [_basename(_text(entry.name)) for entry in program["file_entry"]]
                except Exception:
                    names = []
                index.files[variable.unit_offset], index.line_version[variable.unit_offset] = names, version
            # The line table's own version decides: before 5 the first file is number 1.
            position = variable.decl_file - (1 if index.line_version[variable.unit_offset] < 5 else 0)
        return names[position] if 0 <= position < len(names) else None

    def symbol(self, name: str) -> Symbol | None:
        """The data object of the symbol table with this exact name."""
        return next((s for s in self._index.symbols if s.kind == "object" and s.name == name), None)

    # --- search ---------------------------------------------------------------------------------

    def search(self, query: str, limit: int = 200) -> list[dict]:
        """Variables, then data objects and functions without debug information, whose name contains
        ``query`` (case ignored); exact names first. See docs/watch-api.md#搜索."""
        needle = query.strip().lower()
        known = set()
        hits: list[tuple[tuple, object, str]] = []
        for found in list(self._index.variables.values()):
            for variable in found:
                known.add(variable.address)
                if needle not in f"{variable.unit}::{variable.function}::{variable.base}".lower():
                    continue
                name = self.display_name(variable)
                if needle in name.lower():
                    hits.append((self._rank(name, variable.base, needle, 0), variable, name))
        for symbol in self._index.symbols:
            if symbol.kind == "object" and (symbol.address in known or not symbol.size):
                # The same object as a variable above (GCC names statics calls.0, calls.1), or a value
                # with nothing to read (Zephyr emits its Kconfig options as objects of size 0).
                continue
            if needle in symbol.name.lower():
                hits.append((self._rank(symbol.name, symbol.name, needle, 1), symbol, symbol.name))
        hits.sort(key=lambda hit: hit[0])
        results = []
        for _, entry, name in hits[: max(0, limit)]:
            if isinstance(entry, Variable):
                try:
                    info = self.variable_type(entry)
                    type_name, size = type_label(info.public()), info.size
                except Exception:
                    type_name, size = "", 0
                results.append(
                    {
                        "name": name,
                        "kind": "variable",
                        "address": entry.address,
                        "size": size,
                        "type": type_name,
                        "scope": entry.scope,
                        "file": self._file(entry) or entry.unit,
                        "line": entry.line,
                    }
                )
            else:
                results.append(
                    {
                        "name": name,
                        "kind": entry.kind,
                        "address": entry.address,
                        "size": entry.size,
                        "scope": "file" if entry.binding == "local" else "global",
                    }
                )
        return results

    @staticmethod
    def _rank(name: str, base: str, needle: str, group: int) -> tuple:
        lowered, base_lowered = name.lower(), base.lower()
        if lowered == needle:
            order = 0
        elif base_lowered == needle:
            order = 1
        elif base_lowered.startswith(needle) or lowered.startswith(needle):
            order = 2
        else:
            order = 3
        return order, group, lowered, name

    def symbolize(self, address: int) -> str | None:
        """``name`` or ``name+0x10`` when ``address`` falls inside a known variable or data object."""
        index = self._index
        places = index.places
        if places is None:
            names = {}
            for found in list(index.variables.values()):
                for variable in found:
                    names.setdefault(variable.address, self.display_name(variable))
            places = sorted(
                (s.address, s.size, names.get(s.address, s.name))
                for s in index.symbols
                if s.kind == "object" and s.size
            )
            index.places = places
        position = bisect.bisect_right(places, (address, float("inf"), "")) - 1
        if position < 0:
            return None
        start, size, name = places[position]
        if not start <= address < start + size:
            return None
        return name if address == start else f"{name}+0x{address - start:X}"

    # --- types ----------------------------------------------------------------------------------

    def members(self, info: TypeInfo) -> list[Member]:
        """The members of a struct or union, in declaration order."""
        if info.kind not in {"struct", "union"} or info.incomplete:
            return []
        index = self._index
        with index.lock:
            cached = index.members.get(info.die)
            if cached is None:
                record = index.dwarf.get_DIE_from_refaddr(info.die)
                cached = [
                    self._member(child) for child in record.iter_children() if child.tag == "DW_TAG_member"
                ]
                index.members[info.die] = cached
            return cached

    def _member(self, die) -> Member:
        info = self._describe(_type_of(die))
        location = die.attributes.get("DW_AT_data_member_location")
        base = 0
        if location is not None:
            if isinstance(location.value, int):
                base = location.value
            elif location.value and location.value[0] == DW_OP_PLUS_UCONST:  # DWARF 2: an expression
                number, shift = 0, 0
                for byte in location.value[1:]:
                    number |= (byte & 0x7F) << shift
                    shift += 7
                    if not byte & 0x80:
                        break
                base = number
        width = die.attributes.get("DW_AT_bit_size")
        if width is None:
            return Member(_name(die), base, info, None, info.size)
        width = width.value
        little = self._index.little
        if "DW_AT_data_bit_offset" in die.attributes:  # DWARF 4 and later
            first = base * 8 + die.attributes["DW_AT_data_bit_offset"].value
        elif "DW_AT_bit_offset" in die.attributes:  # DWARF 2 and 3: from the high bit of a storage unit
            storage = (
                die.attributes["DW_AT_byte_size"].value if "DW_AT_byte_size" in die.attributes else info.size
            )
            offset = die.attributes["DW_AT_bit_offset"].value
            first = base * 8 + (storage * 8 - offset - width if little else offset)
        else:
            first = base * 8
        start, shift = divmod(first, 8)
        span = (shift + width + 7) // 8
        # Big-endian bit numbers count from the high bit of the first byte.
        low = shift if little else span * 8 - shift - width
        return Member(_name(die), start, info, (low, width), span)

    def _describe(self, die, depth: int = 0) -> TypeInfo:
        """Describe a type DIE (None: void). Call with the lock held."""
        if die is None:
            return TypeInfo("bytes", "void", 0)
        cache = self._index.types
        cached = cache.get(die.offset)
        if cached is not None:
            return cached
        if depth > 32:
            raise ToolError("类型嵌套过深，无法解析")
        target, typedef = die, None
        for _ in range(64):
            if target is None:
                break
            if target.tag == "DW_TAG_typedef":
                typedef = typedef or _name(target)
            elif target.tag not in QUALIFIERS:
                break
            target = _type_of(target)
        info = self._describe_target(target, typedef, depth)
        cache[die.offset] = info
        return info

    def _describe_target(self, die, typedef: str | None, depth: int) -> TypeInfo:
        if die is None:
            return TypeInfo("bytes", typedef or "void", 0)
        tag = die.tag
        size_attr = die.attributes.get("DW_AT_byte_size")
        size = size_attr.value if size_attr is not None and isinstance(size_attr.value, int) else None
        if tag == "DW_TAG_base_type":
            return TypeInfo(_base_kind(die, size or 0), typedef or _name(die), size or 0)
        if tag == "DW_TAG_enumeration_type":
            return self._enum(die, typedef, size or 4)
        if tag in {"DW_TAG_pointer_type", "DW_TAG_reference_type", "DW_TAG_rvalue_reference_type"}:
            width = size or die.cu["address_size"]
            return TypeInfo("pointer", typedef or _pointer_name(_type_of(die)), width)
        if tag == "DW_TAG_array_type":
            dims = [_count(child) for child in die.iter_children() if child.tag == "DW_TAG_subrange_type"]
            element = self._describe(_type_of(die), depth + 1)
            for count in reversed(dims[1:] or []):
                element = TypeInfo("array", None, count * element.size, count=count, element=element)
            count = dims[0] if dims else 0
            return TypeInfo("array", typedef, count * element.size, count=count, element=element)
        if tag in RECORDS:
            kind = RECORDS[tag]
            name = typedef or (f"{kind} {_name(die)}" if _name(die) else f"{kind}（匿名）")
            incomplete = "DW_AT_declaration" in die.attributes or size is None
            return TypeInfo(kind, name, size or 0, die=die.offset, incomplete=incomplete)
        if tag == "DW_TAG_subroutine_type":
            return TypeInfo("bytes", typedef or "函数", 0)
        return TypeInfo("bytes", typedef or _name(die) or tag.removeprefix("DW_TAG_"), size or 0)

    def _enum(self, die, typedef: str | None, size: int) -> TypeInfo:
        underlying = _type_of(die)
        signed = False
        for _ in range(16):
            if underlying is None or underlying.tag == "DW_TAG_base_type":
                break
            underlying = _type_of(underlying)
        if underlying is not None and "DW_AT_encoding" in underlying.attributes:
            signed = underlying.attributes["DW_AT_encoding"].value in SIGNED_ENCODINGS
        values: dict[str, str] = {}
        raw = []
        for child in die.iter_children():
            if child.tag != "DW_TAG_enumerator" or "DW_AT_const_value" not in child.attributes:
                continue
            attr = child.attributes["DW_AT_const_value"]
            raw.append((attr.form, attr.value, _name(child) or "?"))
            signed = signed or (isinstance(attr.value, int) and attr.value < 0)
        for form, value, name in raw:
            width = CONSTANT_FORMS.get(form)
            if signed and width and value >= 1 << (width * 8 - 1):
                value -= 1 << (width * 8)  # A negative value stored as a plain constant.
            values.setdefault(str(value), name)
        name = typedef or (f"enum {_name(die)}" if _name(die) else "enum（匿名）")
        return TypeInfo("enum", name, size, signed=signed, values=values)


def _count(subrange) -> int:
    count = subrange.attributes.get("DW_AT_count")
    if count is not None and isinstance(count.value, int):
        return count.value
    upper = subrange.attributes.get("DW_AT_upper_bound")
    if upper is None or not isinstance(upper.value, int):
        return 0  # A flexible array member, or a bound only known at run time
    lower = subrange.attributes.get("DW_AT_lower_bound")
    return max(
        0, upper.value - (lower.value if lower is not None and isinstance(lower.value, int) else 0) + 1
    )


def _base_kind(die, size: int) -> str:
    encoding = die.attributes["DW_AT_encoding"].value if "DW_AT_encoding" in die.attributes else 0
    if encoding == 0x02:  # DW_ATE_boolean
        return "bool" if size in INTEGER_SIZES else "bytes"
    if encoding == 0x04:  # DW_ATE_float
        return {4: "f32", 8: "f64"}.get(size, "bytes")
    if _name(die) == "char" and size == 1:
        return "char"
    if size in INTEGER_SIZES and encoding in SIGNED_ENCODINGS:
        return f"i{size * 8}"
    if size in INTEGER_SIZES and encoding in UNSIGNED_ENCODINGS:
        return f"u{size * 8}"
    return "bytes"


def _pointer_name(target) -> str:
    """The C spelling of a pointer to ``target``: ``struct sensor *``, ``char **``, ``void (*)()``."""
    inner = _type_name(target)
    if inner.endswith(")"):
        return inner
    return inner + ("*" if inner.endswith("*") else " *")


def _type_name(die, depth: int = 0) -> str:
    """The C name of a type, typedef names first; qualifiers left out."""
    while die is not None and die.tag in QUALIFIERS:
        die = _type_of(die)
    if die is None:
        return "void"
    if depth > 16:
        return "…"
    tag = die.tag
    if tag in {"DW_TAG_typedef", "DW_TAG_base_type"}:
        return _name(die) or "?"
    if tag in RECORDS or tag == "DW_TAG_enumeration_type":
        keyword = RECORDS.get(tag, "enum")
        return f"{keyword} {_name(die)}" if _name(die) else f"{keyword}（匿名）"
    if tag in {"DW_TAG_pointer_type", "DW_TAG_reference_type", "DW_TAG_rvalue_reference_type"}:
        target = _type_of(die)
        while target is not None and target.tag in QUALIFIERS:
            target = _type_of(target)
        if target is not None and target.tag == "DW_TAG_subroutine_type":
            return f"{_type_name(_type_of(target), depth + 1)} (*)()"
        inner = _type_name(target, depth + 1)
        return inner + ("*" if inner.endswith("*") else " *")
    if tag == "DW_TAG_array_type":
        return _type_name(_type_of(die), depth + 1) + "[]"
    if tag == "DW_TAG_subroutine_type":
        return f"{_type_name(_type_of(die), depth + 1)} ()"
    return _name(die) or tag.removeprefix("DW_TAG_")


def type_label(info: dict) -> str:
    """A short name for a public ``type`` object: ``uint32_t``, ``int16_t[16]``, ``uint8_t[4][3]``."""
    if info["kind"] == "array":
        if info.get("name"):
            return info["name"]
        dims, element = [], info
        while element["kind"] == "array" and not (element.get("name") and element is not info):
            dims.append(element["count"])
            element = element["element"]
        return type_label(element) + "".join(f"[{count}]" for count in dims)
    return info.get("name") or info["kind"]


def clear_cache() -> None:
    """Forget every parsed file (tests)."""
    with _cache_lock:
        _cache.clear()
