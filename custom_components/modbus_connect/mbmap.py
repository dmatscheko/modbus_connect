"""Convert mbmap register maps into device files.

mbmap is an open JSON format for the register map of one device model
(https://github.com/nobrega8/mbmap-library, SPEC.md). This module turns one map
into the integration's own device-file format, so a device that has a map there
can be set up without typing its register list.

Pure Python without Home Assistant imports (like ``codec`` and ``planner``): the
config flow uses it for the online import, ``support/converter/mbmap`` for the
command line, and it is tested standalone. It trusts nothing in a map: every
value is type-checked, and a register that cannot be represented is left out
with a note rather than converted wrongly.

What becomes what
-----------------
* ``coil`` / ``discrete`` -> ``switch`` / ``binary_sensor``; a write-only coil
  becomes a ``button`` when its name reads like a command, else a ``switch``.
* a ``bool`` bit of a register -> ``binary_sensor`` / ``switch`` (``mask``).
* a number -> ``sensor``; writable -> ``number``, or ``select`` with an ``enum``.
  A missing ``write_min`` / ``write_max`` is filled from what the data type (or
  bit field) can hold, so a writable register stays writable.
* a write-only register -> ``number`` / ``select`` with ``static_value``.
* ``string`` -> ``sensor``, writable -> ``text``.
* ``scale`` / ``offset`` -> ``multiplier`` / ``offset``; ``byte_order`` /
  ``word_order`` -> ``swap``; ``bit`` / ``bits`` -> ``mask``; ``enum`` -> ``map``.
* ``sentinels`` -> ``invalid_values``.
* ``scale_factor`` -> an ``internal`` value and exponent register plus a
  ``template:`` sensor that multiplies them.
* ``role`` ``firmware`` / ``serial`` -> ``device.sw_version`` / ``serial_number``.
* ``read_alone`` / ``read_group`` -> ``device.split_before``.
* ``group`` -> an entity group, so a large map does not flood Home Assistant.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import yaml

MBMAP_VERSION = 2
FILE_PREFIX = "mbmap-"

# A device with this many entities or fewer gets no group switches at all.
SMALL_DEVICE = 30
# Groups are enabled in file order until about this many entities are shown.
ENTITY_BUDGET = 80

TABLES = ("holding", "input", "coil", "discrete")
_BIT_TABLES = ("coil", "discrete")
_WRITABLE_TABLES = ("holding", "coil")

# type -> (bits, signed); floats carry signed=None.
_TYPES: dict[str, tuple[int, bool | None]] = {
    "int16": (16, True),
    "uint16": (16, False),
    "int32": (32, True),
    "uint32": (32, False),
    "int64": (64, True),
    "uint64": (64, False),
    "float32": (32, None),
    "float64": (64, None),
}
# A register read is at most 125 words, which also bounds a string.
_MAX_WORDS = 125
# The open side of a float setting without a declared limit.
_FLOAT_LIMIT = 1e12
# Above this many steps a slider is useless; Home Assistant then shows a box.
_SLIDER_STEPS = 200
# Exponents outside this range are a broken reading, not a scale.
_MAX_EXPONENT = 12

# A write-only coil with such a name is pressed, not switched.
_COMMAND_NAME = re.compile(
    r"\b(reset|clear|start|stop|restart|reboot|trigger|acknowledge|ack|save|store|"
    r"restore|load|apply|execute|erase|delete|test|sync|command|cmd|pulse)\b",
    re.IGNORECASE,
)

# A write-only text with such a name is typed hidden.
_SECRET_NAME = re.compile(r"password|passwd|passphrase|\bpin\b|secret", re.IGNORECASE)

# Names a template may not shadow (the keys are template variables).
_RESERVED_KEYS = frozenset(
    {"values", "key", "none", "true", "false", "and", "or", "not", "if", "else", "in",
     "is", "for", "now", "utcnow", "states", "range", "namespace"}
)

# Spellings found in maps -> the unit Home Assistant knows.
_UNIT_ALIASES = {
    "VAr": "var", "VAR": "var", "Var": "var", "kVAr": "kvar", "kVAR": "kvar",
    "KVAR": "kvar", "MVAr": "Mvar", "MVAR": "Mvar",
    "VArh": "varh", "VARh": "varh", "kVArh": "kvarh", "kVARh": "kvarh",
    "deg": "°", "degC": "°C", "degF": "°F", "℃": "°C", "℉": "°F",
    "ohm": "Ω", "Ohm": "Ω", "RPM": "rpm", "sec": "s", "Sec": "s",
    "hours": "h", "Hours": "h", "hour": "h", "minutes": "min", "mins": "min",
    "days": "d", "day": "d", "l": "L", "l/h": "L/h", "l/min": "L/min", "l/s": "L/s",
    "%RH": "%", "% RH": "%", "%rH": "%",
}
# Placeholders that are not a unit.
_NO_UNIT = frozenset({"", "-", "--", "---", "----", "n/a", "N/A", "none", "None",
                      "integer", "ASCII", "DATETIME", "bool", "enum", "bitmask", "text"})

# unit -> (sensor device class, state class). Only units that name one quantity.
UNIT_CLASSES: dict[str, tuple[str, str]] = {
    "V": ("voltage", "measurement"),
    "mV": ("voltage", "measurement"),
    "kV": ("voltage", "measurement"),
    "A": ("current", "measurement"),
    "mA": ("current", "measurement"),
    "W": ("power", "measurement"),
    "kW": ("power", "measurement"),
    "MW": ("power", "measurement"),
    "VA": ("apparent_power", "measurement"),
    "kVA": ("apparent_power", "measurement"),
    "var": ("reactive_power", "measurement"),
    "kvar": ("reactive_power", "measurement"),
    "Wh": ("energy", "total_increasing"),
    "kWh": ("energy", "total_increasing"),
    "MWh": ("energy", "total_increasing"),
    "GWh": ("energy", "total_increasing"),
    "varh": ("reactive_energy", "total_increasing"),
    "kvarh": ("reactive_energy", "total_increasing"),
    "Hz": ("frequency", "measurement"),
    "kHz": ("frequency", "measurement"),
    "°C": ("temperature", "measurement"),
    "°F": ("temperature", "measurement"),
    "K": ("temperature", "measurement"),
    "s": ("duration", "measurement"),
    "ms": ("duration", "measurement"),
    "min": ("duration", "measurement"),
    "h": ("duration", "measurement"),
    "d": ("duration", "measurement"),
    "bar": ("pressure", "measurement"),
    "mbar": ("pressure", "measurement"),
    "Pa": ("pressure", "measurement"),
    "hPa": ("pressure", "measurement"),
    "kPa": ("pressure", "measurement"),
    "psi": ("pressure", "measurement"),
    "m³/h": ("volume_flow_rate", "measurement"),
    "L/h": ("volume_flow_rate", "measurement"),
    "L/min": ("volume_flow_rate", "measurement"),
    "L/s": ("volume_flow_rate", "measurement"),
    "lx": ("illuminance", "measurement"),
    "dBm": ("signal_strength", "measurement"),
}
# The %RH spellings are humidity; a bare % is not.
_HUMIDITY_UNITS = frozenset({"%RH", "% RH", "%rH"})


_BLIND_BITS = (
    "is a write-only bit field of a register: the other bits cannot be read to keep "
    "them, and writing them as 0 could change other settings (the map could describe "
    "the whole register with 'parts')"
)


class MbmapError(ValueError):
    """The document is not an mbmap map this converter can read."""


class _Skip(Exception):
    """This register cannot be represented; leave it out with this reason."""


@dataclass(frozen=True)
class GroupInfo:
    """One entity group of a converted device."""

    key: str
    label: str
    entities: int


@dataclass(frozen=True)
class Problem:
    """One register the converter left out (``skipped``) or changed, and why."""

    register: str
    reason: str
    skipped: bool
    area: str | None = None
    address: Any = None  # as the map writes it


@dataclass
class Conversion:
    """A converted map: the device file as plain data, and what to tell the user."""

    filename: str
    manufacturer: str
    model: str
    data: dict[str, Any]
    entities: int = 0
    registers: int = 0
    skipped: int = 0
    platforms: dict[str, int] = field(default_factory=dict)
    groups: list[GroupInfo] = field(default_factory=list)
    default_groups: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Every register behind ``notes``, one by one.
    problems: list[Problem] = field(default_factory=list)
    status: str | None = None
    revision: int | None = None
    description: str | None = None
    # Connection defaults of the map, for prefilling a setup dialog.
    connection: dict[str, Any] = field(default_factory=dict)


# --- small helpers -------------------------------------------------------------


def slug(text: str, sep: str = "_") -> str:
    """Lower-case ASCII letters and digits, separated by ``sep``."""
    return re.sub(r"[^a-z0-9]+", sep, text.lower()).strip(sep)


def parse_int(value: Any) -> int | None:
    """An mbmap integer: a JSON integer, or a string in decimal or ``0x`` hex."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text, 16) if text.lower().startswith(("0x", "-0x")) else int(text, 10)
        except ValueError:
            return None
    return None


def _number(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return value if math.isfinite(value) else default


def _tidy(value: float) -> float | int:
    """Drop binary noise (0.1 * 3) and write whole numbers as integers."""
    value = round(value, 10)
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**63:
        return int(value)
    return value


def _decimals(scale: float) -> int | None:
    """Decimal places a multiplier produces (0.01 -> 2); None when not decimal."""
    text = f"{abs(scale):.10f}".rstrip("0")
    places = len(text.split(".")[1]) if "." in text else 0
    return places if 0 < places <= 6 else None


def one_line(value: str) -> str:
    """``value`` on one line: line breaks, tabs and other control characters
    become single spaces. Text of a map is untrusted; a line break in a name
    must not start a new line in a comment header or in a dialog."""
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return one_line(value) or None


# --- the converter -------------------------------------------------------------


class _Converter:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        registers = doc.get("registers")
        if not isinstance(registers, list):
            raise MbmapError("the map has no 'registers' list")
        self.registers: list[Any] = registers
        self.base = 1 if parse_int(doc.get("address_base")) == 1 else 0
        self.byte_order = doc.get("byte_order", "big")
        self.word_order = doc.get("word_order", "big")
        enums = doc.get("enums")
        self.enums: dict[str, Any] = enums if isinstance(enums, dict) else {}
        self.sentinels = self._sentinels(doc.get("sentinels"))

        self.tables: dict[str, dict[str, dict[str, Any]]] = {t: {} for t in TABLES}
        self.templates: dict[str, dict[str, Any]] = {}
        self.keys: set[str] = set()
        self.names: set[str] = set()
        self.notes: Counter[str] = Counter()
        self.examples: dict[str, list[str]] = {}
        self.platforms: Counter[str] = Counter()
        self.visible: list[dict[str, Any]] = []  # every entity a user would see
        self.split: dict[str, set[int]] = {}
        self.firmware_keys: list[str] = []
        self.serial_key: str | None = None
        self.skipped = 0
        self.problems: list[Problem] = []
        self.current: Any = None  # the register being converted, for note()

        # scale_factor names an exponent register by its name; the first register
        # of that name counts. Those registers are read but not shown.
        self.exponent_names = {
            r["scale_factor"]
            for r in registers
            if isinstance(r, dict) and isinstance(r.get("scale_factor"), str)
        }
        self.exponent_keys: dict[str, str] = {}

    # -- bookkeeping --

    def note(self, message: str, name: str, skipped: bool = False) -> None:
        reg = self.current if isinstance(self.current, dict) else {}
        area = reg.get("area")
        self.problems.append(
            Problem(name, message, skipped, area if isinstance(area, str) else None,
                    reg.get("address"))
        )
        self.notes[message] += 1
        examples = self.examples.setdefault(message, [])
        if len(examples) < 3:
            examples.append(name)

    def new_key(self, name: str, suffix: str = "") -> str:
        base = slug(name) or "register"
        if base[0].isdigit():
            base = f"r_{base}"
        base += suffix
        if base in _RESERVED_KEYS:
            base += "_value"
        key, n = base, 1
        while key in self.keys:
            n += 1
            key = f"{base}_{n}"
        self.keys.add(key)
        return key

    def unique_name(self, name: str, reg: dict[str, Any]) -> str:
        low, high = _text(reg.get("firmware_min")), _text(reg.get("firmware_max"))
        if low and high:
            name = f"{name} (firmware {low} to {high})"
        elif low:
            name = f"{name} (firmware {low} or newer)"
        elif high:
            name = f"{name} (firmware up to {high})"
        candidate, n = name, 1
        while candidate.lower() in self.names:
            n += 1
            candidate = f"{name} ({n})"
        self.names.add(candidate.lower())
        return candidate

    def _sentinels(self, raw: Any) -> dict[str, set[int]]:
        out: dict[str, set[int]] = {}
        if not isinstance(raw, dict):
            return out
        for type_name, table in raw.items():
            spec = _TYPES.get(type_name)
            if spec is None or spec[1] is None or not isinstance(table, dict):
                continue
            bits, signed = spec
            values: set[int] = set()
            for key in table:
                value = parse_int(key)
                if value is None:
                    continue
                # 0xFFFF on an int16 is written as the bit pattern; make it -1.
                if signed and 1 << (bits - 1) <= value < 1 << bits:
                    value -= 1 << bits
                lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
                if lo <= value <= hi:
                    values.add(value)
            if values:
                out[type_name] = values
        return out

    # -- per register --

    def convert(self) -> None:
        for index, reg in enumerate(self.registers):
            name = f"register {index + 1}"
            self.current = reg
            try:
                if not isinstance(reg, dict):
                    raise _Skip("is not an object")
                name = _text(reg.get("name")) or name
                self.register(reg, name)
            except _Skip as skip:
                self.skipped += 1
                self.note(str(skip), name, skipped=True)

    def register(self, reg: dict[str, Any], name: str) -> None:
        if not _text(reg.get("name")):
            raise _Skip("has no name")
        area = reg.get("area")
        if area not in TABLES:
            raise _Skip("has an unknown area")
        type_name = reg.get("type")
        access = reg.get("access", "R")
        if access not in ("R", "W", "RW"):
            raise _Skip("has an unknown access")
        raw_address = parse_int(reg.get("address"))
        if raw_address is None:
            raise _Skip("has no usable address")
        address = raw_address - self.base

        if area in _BIT_TABLES:
            if type_name != "bool":
                raise _Skip("is not a bool, in a coil or discrete area")
            self._check_address(address, 1)
            entity, platform = self._bit(reg, name, area, address, access)
        elif type_name == "bool":
            self._check_address(address, 1)
            entity, platform = self._register_bit(reg, name, area, address, access)
        elif type_name == "string":
            entity, platform = self._string(reg, name, area, address, access)
        elif type_name in _TYPES:
            self._check_address(address, _TYPES[type_name][0] // 16)
            if isinstance(reg.get("scale_factor"), str):
                self._scaled(reg, name, area, address, access, type_name)
                self._read_hints(reg, area, address, _TYPES[type_name][0] // 16)
                return
            if (
                name in self.exponent_names
                and name not in self.exponent_keys
                and self._exponent(reg, name, area, address, type_name)
            ):
                self._read_hints(reg, area, address, _TYPES[type_name][0] // 16)
                return
            entity, platform = self._numeric(reg, name, area, address, access, type_name)
        else:
            raise _Skip("has an unknown type")

        key = self.new_key(name)
        entity["ha"]["name"] = self.unique_name(name, reg)
        self._role(reg, key, entity, platform)
        self._add_visible(reg, entity)
        self.tables[area][key] = entity
        self.platforms[platform] += 1
        words = entity.get("count") or (
            1 if area in _BIT_TABLES or type_name == "bool" else _TYPES[type_name][0] // 16
        )
        self._read_hints(reg, area, address, words)

    def _check_address(self, address: int, words: int) -> None:
        if address < 0 or address + words > 0x10000:
            raise _Skip("has an address outside 0-65535")

    def _add_visible(self, reg: dict[str, Any], entity: dict[str, Any]) -> None:
        label = _text(reg.get("group"))
        entity["_group"] = label
        self.visible.append(entity)

    def _read_hints(self, reg: dict[str, Any], area: str, address: int, words: int) -> None:
        """read_alone / read_group: never join this register with its neighbours.
        Reading a group member on its own is always allowed, so both become a
        block boundary before and after the register."""
        if reg.get("read_alone") is True or _text(reg.get("read_group")):
            hints = self.split.setdefault(area, set())
            hints.add(address)
            if address + words <= 0xFFFF:
                hints.add(address + words)

    def _role(self, reg: dict[str, Any], key: str, entity: dict[str, Any], platform: str) -> None:
        role = reg.get("role")
        if role not in ("model", "firmware", "serial") or "static_value" in entity:
            return
        if platform == "sensor":
            entity["ha"]["entity_category"] = "diagnostic"
        if role == "firmware":
            self.firmware_keys.append(key)
        elif role == "serial" and self.serial_key is None:
            self.serial_key = key

    # -- bits --

    def _bit(
        self, reg: dict[str, Any], name: str, area: str, address: int, access: str
    ) -> tuple[dict[str, Any], str]:
        entity: dict[str, Any] = {"address": address}
        if area == "coil" and access == "W":
            if _COMMAND_NAME.search(name):
                entity["write_value"] = True
                entity["ha"] = {"platform": "button"}
                return entity, "button"
            # Never read; shows what was last written.
            entity["static_value"] = False
            entity["ha"] = {"platform": "switch"}
            return entity, "switch"
        if area == "coil" and access == "RW":
            entity["ha"] = {"platform": "switch"}
            return entity, "switch"
        if access != "R":
            self.note("is writable in the map but lies in a read-only area: read-only", name)
        if access == "W":
            raise _Skip("can only be written, in an area that cannot be written")
        entity["ha"] = {"platform": "binary_sensor"}
        return entity, "binary_sensor"

    def _register_bit(
        self, reg: dict[str, Any], name: str, area: str, address: int, access: str
    ) -> tuple[dict[str, Any], str]:
        entity: dict[str, Any] = {"address": address}
        bit = parse_int(reg.get("bit"))
        if bit is not None:
            if not 0 <= bit <= 15:
                raise _Skip("has a bit outside 0-15")
            entity["mask"] = 1 << bit
        self._swap(reg, entity, wide=False)
        writable = area == "holding" and access != "R"
        if access == "W":
            if area != "holding":
                raise _Skip("can only be written, in an area that cannot be written")
            if bit is not None:
                # Setting one bit needs the other bits, which cannot be read here.
                raise _Skip(_BLIND_BITS)
            entity["static_value"] = False
        elif access == "RW" and area != "holding":
            self.note("is writable in the map but lies in a read-only area: read-only", name)
        if writable:
            if bit is not None:
                entity["read_modify_write"] = True
            entity["ha"] = {"platform": "switch", "entity_category": "config"}
            return entity, "switch"
        entity["ha"] = {"platform": "binary_sensor"}
        return entity, "binary_sensor"

    # -- strings --

    def _string(
        self, reg: dict[str, Any], name: str, area: str, address: int, access: str
    ) -> tuple[dict[str, Any], str]:
        length = parse_int(reg.get("length"))
        if length is None or length < 1:
            raise _Skip("is a string without a length")
        if length > _MAX_WORDS:
            raise _Skip(
                f"is a string longer than {_MAX_WORDS} registers, the most one Modbus read holds"
            )
        self._check_address(address, length)
        entity: dict[str, Any] = {"address": address, "type": "string", "count": length}
        self._swap(reg, entity, wide=False)
        if access == "W":
            if area != "holding":
                raise _Skip("can only be written, in an area that cannot be written")
            # Never read; shows what was last written (a password is not shown).
            entity["static_value"] = ""
            ha: dict[str, Any] = {"platform": "text", "entity_category": "config"}
            if _SECRET_NAME.search(name):
                ha["mode"] = "password"
            entity["ha"] = ha
            return entity, "text"
        if access == "RW" and area == "holding":
            entity["ha"] = {"platform": "text", "entity_category": "config"}
            return entity, "text"
        if access == "RW":
            self.note("is writable in the map but lies in a read-only area: read-only", name)
        entity["ha"] = {"platform": "sensor"}
        return entity, "sensor"

    # -- numbers --

    def _swap(self, reg: dict[str, Any], entity: dict[str, Any], wide: bool) -> None:
        little_bytes = reg.get("byte_order", self.byte_order) == "little"
        little_words = wide and reg.get("word_order", self.word_order) == "little"
        swap = {
            (True, False): "byte",
            (False, True): "word",
            (True, True): "word_byte",
        }.get((little_bytes, little_words))
        if swap:
            entity["swap"] = swap

    def _shape(
        self, reg: dict[str, Any], address: int, type_name: str
    ) -> tuple[dict[str, Any], int | None]:
        """Address, type, swap and bit field; returns the entity and the field width."""
        bits, signed = _TYPES[type_name]
        entity: dict[str, Any] = {"address": address}
        if type_name != "uint16":
            entity["type"] = type_name
        self._swap(reg, entity, wide=bits > 16)
        width: int | None = None
        bit = parse_int(reg.get("bit"))
        if bit is not None and signed is False:
            width = parse_int(reg.get("bits")) or 1
            if bit < 0 or width < 1 or bit + width > bits:
                raise _Skip("has a bit field that does not fit its register")
            if width == bits:
                width = None  # the whole register
            else:
                entity["mask"] = ((1 << width) - 1) << bit
        return entity, width

    def _invalid_values(
        self, entity: dict[str, Any], type_name: str, table: dict[int, str] | None
    ) -> None:
        """Sentinel values of the type; an enum label for the same value wins."""
        values = self.sentinels.get(type_name, set()) - set(table or ())
        if values and "mask" not in entity:
            entity["invalid_values"] = sorted(values)

    def _enum(self, reg: dict[str, Any], name: str, signed: bool | None) -> dict[int, str] | None:
        enum = reg.get("enum")
        if isinstance(enum, str):
            enum = self.enums.get(enum)
            if enum is None:
                self.note("names a translation table that the map does not have: ignored", name)
        if not isinstance(enum, dict):
            return None
        table: dict[int, str] = {}
        for raw_key, raw_label in enum.items():
            value = parse_int(raw_key)
            label = _text(raw_label) if isinstance(raw_label, str) else None
            if value is None or label is None or (value < 0 and signed is not True):
                continue
            table.setdefault(value, label)
        # A select writes by label, so every label must name one value.
        seen: Counter[str] = Counter(table.values())
        if any(n > 1 for n in seen.values()):
            table = {v: (f"{lbl} ({v})" if seen[lbl] > 1 else lbl) for v, lbl in table.items()}
        return table or None

    def _sensor_ha(
        self, reg: dict[str, Any], scale: float, mapped: bool, type_name: str
    ) -> dict[str, Any]:
        ha: dict[str, Any] = {"platform": "sensor"}
        if mapped:
            return ha
        raw_unit = _text(reg.get("unit"))
        if raw_unit is None or raw_unit in _NO_UNIT:
            return ha
        unit = _UNIT_ALIASES.get(raw_unit, raw_unit)
        ha["unit_of_measurement"] = unit
        classes = ("humidity", "measurement") if raw_unit in _HUMIDITY_UNITS else UNIT_CLASSES.get(unit)
        if classes:
            ha["device_class"], ha["state_class"] = classes
        else:
            ha["state_class"] = "measurement"
        precision = _decimals(scale) if scale != 1 else None
        if precision is not None:
            ha["precision"] = precision
        return ha

    def _limits(
        self, reg: dict[str, Any], type_name: str, width: int | None, scale: float, offset: float
    ) -> tuple[float | int, float | int, bool]:
        """min / max of a writable number in engineering units, and whether the
        map gave both. A missing side is what the type or bit field can hold."""
        bits, signed = _TYPES[type_name]
        if signed is None:
            raw_lo, raw_hi = -_FLOAT_LIMIT, _FLOAT_LIMIT
        elif width is not None:
            raw_lo, raw_hi = 0, (1 << width) - 1
        elif signed:
            raw_lo, raw_hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        else:
            raw_lo, raw_hi = 0, (1 << bits) - 1
        a, b = raw_lo * scale + offset, raw_hi * scale + offset
        type_lo, type_hi = min(a, b), max(a, b)
        low, high = _limit(reg.get("write_min")), _limit(reg.get("write_max"))
        declared = low is not None and high is not None
        lo = type_lo if low is None else low
        hi = type_hi if high is None else high
        if lo > hi:
            lo, hi, declared = type_lo, type_hi, False
        return _tidy(lo), _tidy(hi), declared

    def _numeric(
        self, reg: dict[str, Any], name: str, area: str, address: int, access: str, type_name: str
    ) -> tuple[dict[str, Any], str]:
        _bits, signed = _TYPES[type_name]
        entity, width = self._shape(reg, address, type_name)
        scale = _number(reg.get("scale"), 1) or 1
        offset = _number(reg.get("offset"), 0)
        table = self._enum(reg, name, signed if width is None else False)
        if table:
            # A translation table is compared with the raw value.
            entity["map"] = table
        else:
            if scale != 1:
                entity["multiplier"] = scale
            if offset != 0:
                entity["offset"] = offset
        if signed is not None:
            self._invalid_values(entity, type_name, table)

        if access == "W" and area != "holding":
            raise _Skip("can only be written, in an area that cannot be written")
        if access == "RW" and area != "holding":
            self.note("is writable in the map but lies in a read-only area: read-only", name)
        if access == "R" or area != "holding":
            entity["ha"] = self._sensor_ha(reg, scale, bool(table), type_name)
            return entity, "sensor"

        # Writable from here on.
        if "mask" in entity:
            if access == "W":
                raise _Skip(_BLIND_BITS)
            if _TYPES[type_name][0] != 16:
                self.note("is a writable bit field wider than one register: read-only", name)
                entity["ha"] = self._sensor_ha(reg, scale, bool(table), type_name)
                return entity, "sensor"
            entity["read_modify_write"] = True
        entity.pop("invalid_values", None)  # a setting is written, not filtered
        if table:
            if access == "W":
                entity["static_value"] = next(iter(table.values()))
            entity["ha"] = {"platform": "select", "entity_category": "config"}
            return entity, "select"

        low, high, declared = self._limits(reg, type_name, width, scale, offset)
        if not declared:
            self.note(
                "is writable without both limits in the map: the range is what its "
                "data type can hold, so check the device's manual before writing",
                name,
            )
        step: float | int = _tidy(abs(scale)) if scale != 1 else (1 if signed is not None else 0.001)
        ha: dict[str, Any] = {
            "platform": "number",
            "entity_category": "config",
            "min": low,
            "max": high,
            "step": step,
        }
        if (high - low) / step > _SLIDER_STEPS:
            ha["mode"] = "box"
        raw_unit = _text(reg.get("unit"))
        if raw_unit and raw_unit not in _NO_UNIT:
            ha["unit_of_measurement"] = _UNIT_ALIASES.get(raw_unit, raw_unit)
        if access == "W":
            entity["static_value"] = min(max(0, low), high)
        entity["ha"] = ha
        return entity, "number"

    # -- scale factors --

    def _exponent(
        self, reg: dict[str, Any], name: str, area: str, address: int, type_name: str
    ) -> bool:
        """A register that others name as their scale_factor: read, not shown.
        False when it cannot serve as one (it is then an ordinary register)."""
        signed = _TYPES[type_name][1]
        if signed is None or parse_int(reg.get("bit")) is not None or "scale_factor" in reg:
            return False
        if reg.get("access", "R") == "W":
            return False
        entity: dict[str, Any] = {"address": address, "internal": True}
        if type_name != "uint16":
            entity["type"] = type_name
        self._swap(reg, entity, wide=_TYPES[type_name][0] > 16)
        self._invalid_values(entity, type_name, None)
        key = self.new_key(name)
        self.exponent_keys[name] = key
        self.tables[area][key] = entity
        return True

    def _scaled(
        self, reg: dict[str, Any], name: str, area: str, address: int, access: str, type_name: str
    ) -> None:
        """value = raw * 10^exponent * scale + offset, as a template over two
        internal registers. The exponent register may come later in the file, so
        the template is finished in :meth:`finish`."""
        if access == "W":
            raise _Skip("is write-only with a scale factor register")
        if access == "RW":
            self.note("is writable with a scale factor register: read-only", name)
        signed = _TYPES[type_name][1]
        entity, _width = self._shape(reg, address, type_name)
        entity["internal"] = True
        if signed is not None:
            self._invalid_values(entity, type_name, None)
        scale = _number(reg.get("scale"), 1) or 1
        offset = _number(reg.get("offset"), 0)
        raw_key = self.new_key(name, "_raw")
        key = self.new_key(name)
        self.tables[area][raw_key] = entity
        ha = self._sensor_ha(reg, 1, False, type_name)
        ha["name"] = self.unique_name(name, reg)
        template = {
            "_pending": (raw_key, reg["scale_factor"], _tidy(scale), _tidy(offset), name, reg),
            "ha": ha,
        }
        self._add_visible(reg, template)
        self.templates[key] = template
        self.platforms["sensor"] += 1

    # -- the whole file --

    def finish(self) -> Conversion:
        for key in list(self.templates):
            template = self.templates[key]
            raw_key, exponent_name, scale, offset, name, reg = template.pop("_pending")
            exponent_key = self.exponent_keys.get(exponent_name)
            if exponent_key is None:
                # No usable exponent register: the value cannot be scaled.
                del self.templates[key]
                self.visible.remove(template)
                self.platforms["sensor"] -= 1
                for entities_of_table in self.tables.values():
                    entities_of_table.pop(raw_key, None)
                self.skipped += 1
                self.current = reg
                self.note(
                    "names a scale factor register that the map does not have (or one "
                    "that cannot be an exponent)",
                    name,
                    skipped=True,
                )
                continue
            value = f"{raw_key} * 10 ** {exponent_key}"
            if scale != 1:
                value += f" * {scale}"
            if offset != 0:
                value = f"{value} + {offset}"
            template["state"] = (
                f"{{{{ ({value}) | round(6) if {raw_key} is number and {exponent_key} is number "
                f"and {exponent_key} | abs <= {_MAX_EXPONENT} else none }}}}"
            )

        entities = len(self.visible)
        if entities == 0:
            raise MbmapError("no register of the map could be converted")

        doc = self.doc
        vendor = _text(doc.get("vendor")) or "Unknown"
        model = _text(doc.get("model")) or "Unknown"
        device: dict[str, Any] = {"manufacturer": vendor, "model": model, "untested": True}
        unit_id = parse_int(doc.get("unit_id"))
        if unit_id is not None and 0 <= unit_id <= 255:
            device["modbus_id"] = unit_id
        max_read = parse_int(doc.get("max_read_registers"))
        device["max_register_read"] = max_read if max_read and 1 <= max_read <= 125 else 125
        if self.firmware_keys:
            device["sw_version"] = ".".join(f"{{{{ {key} }}}}" for key in self.firmware_keys)
        if self.serial_key:
            device["serial_number"] = f"{{{{ {self.serial_key} }}}}"
        if self.split:
            device["split_before"] = {
                table: sorted(addresses) for table, addresses in self.split.items()
            }

        groups, default_groups = self._groups(device)

        data: dict[str, Any] = {"device": device}
        for table in TABLES:
            if self.tables[table]:
                data[table] = self.tables[table]
        if self.templates:
            data["template"] = self.templates

        status = _text(doc.get("x_status"))
        revision = parse_int(doc.get("revision"))
        return Conversion(
            filename=f"{FILE_PREFIX}{slug(vendor, '-') or 'device'}-{slug(model, '-') or 'model'}"[:120]
            + ".yaml",
            manufacturer=vendor,
            model=model,
            data=data,
            entities=entities,
            registers=len(self.registers),
            skipped=self.skipped,
            platforms={k: v for k, v in sorted(self.platforms.items()) if v},
            groups=groups,
            default_groups=default_groups,
            notes=self._note_lines(),
            problems=self.problems,
            status=status,
            revision=revision,
            description=_text(doc.get("description")),
            connection=self._connection(),
        )

    def _groups(self, device: dict[str, Any]) -> tuple[list[GroupInfo], list[str]]:
        """Turn the maps' display groups into entity groups. A small device gets
        none (every entity is shown); a large one starts with its first groups."""
        labels = [entity.pop("_group") for entity in self.visible]
        if len(self.visible) <= SMALL_DEVICE or not any(labels):
            return [], []
        order: dict[str, str] = {}  # key -> label, in file order
        key_of: dict[str, str] = {}
        counts: Counter[str] = Counter()
        for entity, label in zip(self.visible, labels, strict=True):
            label = label or "Other"
            key = key_of.get(label)
            if key is None:
                base = slug(label) or "group"
                # 'basic' is the integration's always-on group; keep it switchable.
                base = "basic_values" if base == "basic" else base
                key, n = base, 1
                while key in order:
                    n += 1
                    key = f"{base}_{n}"
                key_of[label] = key
                order[key] = label
            entity["groups"] = [key]
            counts[key] += 1
        custom = {k: v for k, v in order.items() if k.replace("_", " ").capitalize() != v}
        if custom:
            device["group_labels"] = custom
        groups = [GroupInfo(key, label, counts[key]) for key, label in order.items()]
        defaults: list[str] = []
        shown = 0
        for group in groups:
            if defaults and shown + group.entities > ENTITY_BUDGET:
                continue
            defaults.append(group.key)
            shown += group.entities
        if len(defaults) < len(groups):
            device["default_groups"] = defaults
        return groups, defaults

    def _note_lines(self) -> list[str]:
        lines = []
        for message, count in self.notes.most_common():
            examples = ", ".join(self.examples[message])
            more = ", …" if count > len(self.examples[message]) else ""
            lines.append(f"{count} x {message} ({examples}{more})")
        return lines

    def _connection(self) -> dict[str, Any]:
        doc = self.doc
        out: dict[str, Any] = {}
        port = parse_int(doc.get("port"))
        if port is not None and 1 <= port <= 65535:
            out["port"] = port
        baudrate = parse_int(doc.get("baudrate"))
        if baudrate is not None and baudrate > 0:
            out["baudrate"] = baudrate
        if doc.get("parity") in ("N", "E", "O"):
            out["parity"] = doc["parity"]
        if parse_int(doc.get("databits")) in (7, 8):
            out["bytesize"] = parse_int(doc.get("databits"))
        if parse_int(doc.get("stopbits")) in (1, 2):
            out["stopbits"] = parse_int(doc.get("stopbits"))
        if doc.get("protocol") in ("tcp", "rtu"):
            out["protocol"] = doc["protocol"]
        return out


def _limit(value: Any) -> float | None:
    """A write_min / write_max of the map, when it is a finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


# --- the library's index -------------------------------------------------------

# maps/<vendor>/<model>.mbmap.json, lowercase slugs (the library's own rule). The
# path goes into a URL and names the saved file, so nothing else is accepted.
_INDEX_PATH = re.compile(r"^maps/([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9._-]*)\.mbmap\.json$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class CatalogEntry:
    """One map of the library, as its index lists it."""

    path: str
    sha256: str
    vendor: str
    model: str
    status: str
    registers: int
    description: str

    @property
    def filename(self) -> str:
        """The device file this map is saved as: mbmap-<vendor>-<model>.yaml."""
        match = _INDEX_PATH.match(self.path)
        assert match is not None  # parse_index only keeps matching paths
        return f"{FILE_PREFIX}{match[1]}-{slug(match[2], '-')}"[:120] + ".yaml"


def parse_index(doc: Any) -> list[CatalogEntry]:
    """The usable entries of the library's index.json, sorted by vendor and model.
    Entries with an unexpected path or checksum are left out. Raises MbmapError
    when the document is not an index."""
    maps = doc.get("maps") if isinstance(doc, dict) else None
    if not isinstance(maps, list):
        raise MbmapError("the library index has no 'maps' list")
    entries: list[CatalogEntry] = []
    for item in maps:
        if not isinstance(item, dict):
            continue
        path, sha256 = item.get("path"), item.get("sha256")
        vendor, model = _text(item.get("vendor")), _text(item.get("model"))
        if (
            not isinstance(path, str)
            or not _INDEX_PATH.match(path)
            or ".." in path
            or not isinstance(sha256, str)
            or not _SHA256.match(sha256)
            or vendor is None
            or model is None
        ):
            continue
        entries.append(
            CatalogEntry(
                path=path,
                sha256=sha256,
                vendor=vendor,
                model=model,
                status=_text(item.get("status")) or "unknown",
                registers=parse_int(item.get("registers")) or 0,
                description=_text(item.get("description")) or "",
            )
        )
    if not entries:
        raise MbmapError("the library index lists no usable map")
    return sorted(entries, key=lambda e: (e.vendor.lower(), e.model.lower(), e.path))


# --- public API ----------------------------------------------------------------


def convert(doc: Any) -> Conversion:
    """Convert one parsed mbmap document. Raises MbmapError when it is not a map
    of the supported version or nothing in it can be converted."""
    if not isinstance(doc, dict):
        raise MbmapError("the map is not a JSON object")
    version = doc.get("mbmap")
    if isinstance(version, bool) or version != MBMAP_VERSION:
        raise MbmapError(f"only mbmap version {MBMAP_VERSION} is read, this map says {version!r}")
    converter = _Converter(doc)
    converter.convert()
    return converter.finish()


def with_default_groups(conversion: Conversion, selected: list[str]) -> dict[str, Any]:
    """The device file data with the user's choice of groups that start enabled.
    Unknown names are ignored; an empty choice keeps the converter's own."""
    known = [g.key for g in conversion.groups]
    chosen = [key for key in known if key in selected]
    data = dict(conversion.data)
    if not known or not chosen:
        return data
    device = dict(data["device"])
    if len(chosen) == len(known):
        device.pop("default_groups", None)  # all of them: the file format's default
    else:
        device["default_groups"] = chosen
    data["device"] = device
    return data


def render_yaml(data: dict[str, Any], header: list[str]) -> str:
    """The device file as YAML text, under ``header`` comment lines. ``device:``
    stays the first key (the device picker reads only down to the next one)."""
    # One comment line per header line, whatever the line holds: text from a
    # map must never leave the comment and become YAML.
    lines = ["".join(c if c.isprintable() else " " for c in line).rstrip() for line in header]
    comment = "".join(f"# {line}\n" if line else "#\n" for line in lines)
    body = yaml.safe_dump(
        data, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100
    )
    return f"{comment}\n{body}" if comment else body


LIBRARY_URL = "https://github.com/nobrega8/mbmap-library"
# Where bundled device files live — and where a user's file must never go.
BUNDLED_DIR = "custom_components/modbus_connect/device_configs/"


def file_header(conversion: Conversion, source: str, location: str | None = None) -> list[str]:
    """The comment lines a saved device file starts with: where it comes from,
    that it is untested, and where it belongs. ``source`` names the map (its
    path in the library, or a file name); ``location`` is the saved file's path
    when it is known."""
    revision = f", revision {conversion.revision}" if conversion.revision else ""
    status = f', status "{conversion.status}"' if conversion.status else ""
    belongs = (
        f"touches it. It belongs here: {location}"
        if location
        else "touches it. It belongs in the modbus_connect folder of the Home Assistant\n"
        "configuration directory."
    )
    lines = [
        f"{conversion.manufacturer} {conversion.model}",
        "",
        f"Imported from the mbmap library ({LIBRARY_URL}):",
        f"  {source}{revision}{status}.",
        "",
        "UNTESTED. Check every entity against the device before relying on it, and",
        "check the device's manual before writing to it: the library's maps are",
        "mostly written from documentation, not tested on hardware.",
        "",
        "This file is yours. Edit it freely; an update of the integration never",
        *belongs.split("\n"),
        f"Do NOT move it into {BUNDLED_DIR}",
        "- that folder is replaced on every update, and the file would be deleted.",
    ]
    if conversion.notes:
        lines += ["", "Notes of the converter:"]
        lines += [f"  - {note}" for note in conversion.notes]
    return lines
