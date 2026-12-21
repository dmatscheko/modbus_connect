"""Convert mbmap register maps into device files.

mbmap is an open JSON format for the register map of one device model
(https://github.com/nobrega8/mbmap-library, SPEC.md). This module turns one map
into the integration's own device-file format, so a device that has a map there
can be set up without typing its register list.

Pure Python without Home Assistant imports (like ``codec`` and ``planner``): the
setup dialog uses it for the online import, ``support/converter/mbmap`` for the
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
* ``sentinels`` -> ``invalid_values``, their labels in a comment.
* ``scale_factor`` -> an ``internal`` value and exponent register plus a
  ``template:`` sensor that multiplies them; writable, a ``number`` that
  writes the inverse.
* a write-only bit field of a register -> no entity; it is written into the
  file as a comment under a warning (enabled, it would write the register's
  other bits as 0).
* ``role`` ``firmware`` / ``serial`` -> ``device.sw_version`` / ``serial_number``.
* ``read_alone`` / ``read_group`` -> ``device.split_before``.
* ``group`` -> an entity group, so a large map does not flood Home Assistant.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any

from ..models import RESERVED_ENTITY_KEYS, fits_float, int_range
from .augment import COMMENTS, DISABLED
from .base import (
    CatalogEntry,
    Conversion,
    ConvertError,
    GroupInfo,
    Importer,
    Problem,
    one_line,
    slug,
)

MBMAP_VERSION = 2
FILE_PREFIX = "mbmap-"
URL = "https://github.com/nobrega8/mbmap-library"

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
SUFFIX = ".mbmap.json"
# The longest entity key and entity name taken over from a map.
_MAX_KEY = 64
_MAX_NAME = 120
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
_RESERVED_KEYS = RESERVED_ENTITY_KEYS | frozenset(
    {"none", "true", "false", "and", "or", "not", "if", "else", "in",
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
    "them, and writing them as 0 could change other settings, so it is left in the "
    "file as a comment under a warning"
)
# Above each such entity in the file. It has to leave no doubt.
_BLIND_WARNING = (
    'DANGER - DISABLED ON PURPOSE. "{name}" is {bits} of a register that can only be '
    "written and never read. Once enabled, every write sends the whole register: this "
    "field as chosen and ALL OTHER BITS AS 0. That overwrites the other settings held in "
    "the same register, and what they were before cannot be read back or restored. Remove "
    'the "# " in front of the lines below only if you know what every bit of this '
    "register does and accept that."
)


class MbmapError(ConvertError):
    """The document is not an mbmap map this converter can read."""


# What is said about a register whose access the map's area cannot give it.
_READ_ONLY_AREA = "is writable in the map but lies in a read-only area: read-only"
_WRITE_ONLY = "can only be written, in an area that cannot be written"
_NO_ROOM = (
    "has a reference value the register cannot hold (too long or out of range): "
    "the value is left out, so the device is not checked against it"
)


class _Skip(Exception):
    """This register cannot be represented; leave it out with this reason."""


class _Blind(_Skip):
    """A write-only bit field: left out, and kept in the file as a comment.
    ``entity`` is what writes it, the whole register at once."""

    def __init__(self, entity: dict[str, Any], bit: int, width: int) -> None:
        super().__init__(_BLIND_BITS)
        self.entity = entity
        self.bit = bit
        self.width = width


# --- small helpers -------------------------------------------------------------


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
        # Entities that go into the file as comments, each under a warning.
        self.disabled: dict[str, dict[str, dict[str, Any]]] = {}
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
            _text(r["scale_factor"])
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
        # A key is part of entity ids and unique ids; a paragraph of text in a
        # map's name field must not become one.
        base = slug(name)[:_MAX_KEY].strip("_") or "register"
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
        if len(name) > _MAX_NAME:
            self.note(f"has a name longer than {_MAX_NAME} characters: shortened", name[:40] + "…")
            name = name[: _MAX_NAME - 1].rstrip() + "…"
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

    def _sentinels(self, raw: Any) -> dict[str, dict[int, str]]:
        """Per type, the reserved raw values and what the map calls them."""
        out: dict[str, dict[int, str]] = {}
        if not isinstance(raw, dict):
            return out
        for type_name, table in raw.items():
            spec = _TYPES.get(type_name)
            if spec is None or spec[1] is None or not isinstance(table, dict):
                continue
            bits, signed = spec
            values: dict[int, str] = {}
            for key, label in table.items():
                value = parse_int(key)
                if value is None:
                    continue
                # 0xFFFF on an int16 is written as the bit pattern; make it -1.
                if signed and 1 << (bits - 1) <= value < 1 << bits:
                    value -= 1 << bits
                lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
                if lo <= value <= hi:
                    values.setdefault(value, (_text(label) if isinstance(label, str) else None) or "")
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
                if isinstance(skip, _Blind):
                    self._disable(reg, name, skip)

    def _disable(self, reg: dict[str, Any], name: str, blind: _Blind) -> None:
        """Keep a write-only bit field in the file as a comment: the user can
        turn it on, and is told what that does."""
        entity = blind.entity
        bits = (
            f"bit {blind.bit}" if blind.width == 1
            else f"bits {blind.bit}-{blind.bit + blind.width - 1}"
        )
        entity["_warning"] = _BLIND_WARNING.format(name=one_line(name), bits=bits)
        key = self.new_key(name)
        entity["ha"]["name"] = self.unique_name(name, reg)
        self.disabled.setdefault(reg["area"], {})[key] = entity

    @staticmethod
    def _whole_register_switch(entity: dict[str, Any], bit: int) -> dict[str, Any]:
        """A switch that writes one bit of a register that cannot be read: on
        is that bit alone, off is 0."""
        entity.pop("mask", None)
        entity["on_value"] = 1 << bit
        entity["static_value"] = False
        entity[COMMENTS] = {
            "on_value": f"bit {bit} alone: every other bit of the register is written as 0"
        }
        entity["ha"] = {"platform": "switch", "entity_category": "config"}
        return entity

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
            entity, platform = self._bit(name, area, address, access)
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
        self._reference(reg, entity, area)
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

    def _reference(self, reg: dict[str, Any], entity: dict[str, Any], area: str) -> None:
        """What a device this map fits holds in the register: the map's
        ``reference``, and for the register with the role ``model`` the codes
        or names of the map's ``models``. Both are raw values."""
        if reg.get("access") == "W" or "static_value" in entity or "read_register" in entity:
            return  # not read
        kind = (
            "bool" if area in _BIT_TABLES
            else "string" if entity.get("type") == "string"
            else "float" if str(entity.get("type", "")).startswith("float")
            else "int"
        )
        values: list[Any] = []
        given = _reference_value(reg.get("reference"), kind)
        if given is not None:
            values.append(given)
        if reg.get("role") == "model":
            values += [v for v in self._model_values(reg, entity, kind) if v not in values]
        # A value the register cannot hold could never be found in it, and the
        # device file would be refused for it: without it the map still loads.
        fitting = [v for v in values if _fits(entity, kind, v)]
        if len(fitting) < len(values):
            self.note(_NO_ROOM, _text(reg.get("name")) or "register")
        values = fitting
        if len(values) == 1:
            entity["reference"] = values[0]
        elif values:
            entity["reference"] = values

    def _model_values(self, reg: dict[str, Any], entity: dict[str, Any], kind: str) -> list[Any]:
        """The raw values of the model register that stand for one of the map's
        ``models``. A map without ``models`` names no device to compare with:
        its ``model`` is a name for people, often of a whole series."""
        models = [m.casefold() for item in _as_list(self.doc.get("models")) if (m := _text(item))]
        if not models:
            return []
        if kind == "string":
            return [m for item in _as_list(self.doc.get("models")) if (m := _text(item))]
        if kind != "int":
            return []
        table = entity.get("map")
        if isinstance(table, dict):
            # A label often says more than the model's name ("X 3.0M-12" for
            # the model "X 3.0M"), so one may hold the other.
            return [
                code for code, label in table.items()
                if any(m in str(label).casefold() or str(label).casefold() in m for m in models)
            ]
        return [code for m in models if (code := parse_int(m)) is not None]

    # -- bits --

    def _bit(
        self, name: str, area: str, address: int, access: str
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
        if access == "W":
            raise _Skip(_WRITE_ONLY)
        if access != "R":
            self.note(_READ_ONLY_AREA, name)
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
                raise _Skip(_WRITE_ONLY)
            if bit is not None:
                # Setting one bit needs the other bits, which cannot be read here.
                raise _Blind(self._whole_register_switch(entity, bit), bit, 1)
            entity["static_value"] = False
        elif access == "RW" and area != "holding":
            self.note(_READ_ONLY_AREA, name)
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
                raise _Skip(_WRITE_ONLY)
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
            self.note(_READ_ONLY_AREA, name)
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
        if bit is not None:
            if signed is None:
                # A float has no bits to pick, and the whole value would be wrong.
                raise _Skip("is a bit field of a float register")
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
        labels = self.sentinels.get(type_name, {})
        values = sorted(set(labels) - set(table or ()))
        if values and "mask" not in entity:
            entity["invalid_values"] = values
            # A value that is filtered shows as unknown; say here what it stood for.
            named = [f"{value} = {labels[value]}" for value in values if labels[value]]
            if named:
                entity[COMMENTS] = {"invalid_values": ", ".join(named)}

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

    def _sensor_ha(self, reg: dict[str, Any], scale: float, mapped: bool) -> dict[str, Any]:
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

    def _number_ha(
        self, reg: dict[str, Any], name: str, type_name: str, width: int | None,
        scale: float, offset: float,
    ) -> tuple[dict[str, Any], float, float]:
        """The Home Assistant block of a writable number, and its limits."""
        signed = _TYPES[type_name][1]
        low, high, declared = self._limits(reg, type_name, width, scale, offset)
        if not declared:
            self.note(
                "is writable without both limits in the map: the range is what its "
                "data type can hold, so check the device's manual before writing",
                name,
            )
        # A whole number steps by 1, a float by a thousandth, a scaled value by its scale.
        step: float | int = 1 if signed is not None else 0.001
        if scale != 1:
            # A scale below what _tidy keeps would round to a step of 0.
            step = _tidy(abs(scale)) or abs(scale)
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
        return ha, low, high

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
            raise _Skip(_WRITE_ONLY)
        if access == "RW" and area != "holding":
            self.note(_READ_ONLY_AREA, name)
        if access == "R" or area != "holding":
            entity["ha"] = self._sensor_ha(reg, scale, bool(table))
            return entity, "sensor"

        # Writable from here on.
        if "mask" in entity:
            if access == "W":
                assert width is not None
                raise self._blind_field(reg, entity, type_name, width, table, scale, offset)
            if _TYPES[type_name][0] != 16:
                self.note("is a writable bit field wider than one register: read-only", name)
                entity["ha"] = self._sensor_ha(reg, scale, bool(table))
                return entity, "sensor"
            entity["read_modify_write"] = True
        entity.pop("invalid_values", None)  # a setting is written, not filtered
        if table:
            if access == "W":
                entity["static_value"] = next(iter(table.values()))
            entity["ha"] = {"platform": "select", "entity_category": "config"}
            return entity, "select"

        ha, low, high = self._number_ha(reg, name, type_name, width, scale, offset)
        if access == "W":
            entity["static_value"] = min(max(0, low), high)
        entity["ha"] = ha
        return entity, "number"

    def _blind_field(
        self, reg: dict[str, Any], entity: dict[str, Any], type_name: str, width: int,
        table: dict[int, str] | None, scale: float, offset: float,
    ) -> _Skip:
        """A write-only bit field as an entity that writes the whole register,
        the field at its place and 0 around it."""
        if _TYPES[type_name][0] != 16:
            return _Skip("is a write-only bit field wider than one register")
        mask = entity.pop("mask")
        shift = (mask & -mask).bit_length() - 1
        where = f"the field shifted to bits {shift}-{shift + width - 1}, 0 in every other bit"
        if table:
            codes = {code << shift: label for code, label in table.items() if 0 <= code < 1 << width}
            if not codes:
                return _Skip("is a write-only bit field with a table that does not fit it")
            entity["map"] = codes
            entity["static_value"] = next(iter(codes.values()))
            entity[COMMENTS] = {"static_value": f"what is written is {where}"}
            entity["ha"] = {"platform": "select", "entity_category": "config"}
            return _Blind(entity, shift, width)
        if width == 1:
            for key in ("multiplier", "offset"):
                entity.pop(key, None)
            return _Blind(self._whole_register_switch(entity, shift), shift, 1)
        low, high, _declared = self._limits(reg, type_name, width, scale, offset)
        # Not rounded like other numbers: each value must come out whole again,
        # and dividing by a power of two adds no noise.
        multiplier = scale / (1 << shift)
        entity["multiplier"] = int(multiplier) if multiplier.is_integer() else multiplier
        entity[COMMENTS] = {"multiplier": f"what is written is {where}"}
        entity["static_value"] = min(max(0, low), high)
        ha: dict[str, Any] = {
            "platform": "number", "entity_category": "config",
            "min": low, "max": high, "step": _tidy(abs(scale)), "mode": "box",
        }
        raw_unit = _text(reg.get("unit"))
        if raw_unit and raw_unit not in _NO_UNIT:
            ha["unit_of_measurement"] = _UNIT_ALIASES.get(raw_unit, raw_unit)
        entity["ha"] = ha
        return _Blind(entity, shift, width)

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
        internal registers: a sensor, or a number that applies the inverse when
        it is written. The exponent register may come later in the file, so the
        templates are finished in :meth:`finish`."""
        if access == "W":
            raise _Skip("is write-only with a scale factor register")
        signed = _TYPES[type_name][1]
        entity, width = self._shape(reg, address, type_name)
        writable = access == "RW" and area == "holding"
        if access == "RW" and not writable:
            self.note(_READ_ONLY_AREA, name)
        elif writable and width is not None:
            # The inverse would have to be merged into the register's other bits.
            self.note("is a writable bit field with a scale factor register: read-only", name)
            writable = False
        entity["internal"] = True
        if signed is not None:
            self._invalid_values(entity, type_name, None)
        scale = _number(reg.get("scale"), 1) or 1
        offset = _number(reg.get("offset"), 0)
        raw_key = self.new_key(name, "_raw")
        key = self.new_key(name)
        self.tables[area][raw_key] = entity
        if writable:
            ha = self._scaled_number_ha(reg, name, type_name, scale, offset)
        else:
            ha = self._sensor_ha(reg, 1, False)
        ha["name"] = self.unique_name(name, reg)
        template = {
            "_pending": (raw_key, _text(reg["scale_factor"]), _tidy(scale), _tidy(offset), name, reg),
            "ha": ha,
        }
        self._add_visible(reg, template)
        self.templates[key] = template
        self.platforms[ha["platform"]] += 1

    def _scaled_number_ha(
        self, reg: dict[str, Any], name: str, type_name: str, scale: float, offset: float
    ) -> dict[str, Any]:
        """The Home Assistant block of a writable number whose scale is a
        register. The exponent is not known here, so a limit the map does not
        give is what the type can hold at an exponent of 3, and any step down to
        a thousandth of the scale can be entered."""
        integer = _TYPES[type_name][1] is not None
        low, high, declared = self._limits(
            reg, type_name, None, scale * 1000 if integer else scale, offset
        )
        if not declared:
            self.note(
                "is writable with a scale factor register and without both limits in the "
                "map: the range is the widest its data type can hold, so check the "
                "device's manual before writing",
                name,
            )
        ha: dict[str, Any] = {
            "platform": "number",
            "entity_category": "config",
            "min": low,
            "max": high,
            "step": _tidy(abs(scale) * 0.001),
            "mode": "box",
        }
        raw_unit = _text(reg.get("unit"))
        if raw_unit and raw_unit not in _NO_UNIT:
            ha["unit_of_measurement"] = _UNIT_ALIASES.get(raw_unit, raw_unit)
        return ha

    # -- the whole file --

    def _drop_scaled(self, key: str, raw_key: str, name: str, reg: dict[str, Any]) -> None:
        """Take back a sensor whose scale factor register cannot be used."""
        template = self.templates.pop(key)
        self.visible.remove(template)
        self.platforms[template["ha"]["platform"]] -= 1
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

    def _finish_scaled(self) -> None:
        """Give every value with a scale factor register its template, now
        that all registers are known: how it is read, and for a number how it is
        written (raw = (value - offset) / (scale * 10^exponent))."""
        for key in list(self.templates):
            template = self.templates[key]
            raw_key, exponent_name, scale, offset, name, reg = template.pop("_pending")
            exponent_key = self.exponent_keys.get(exponent_name)
            if exponent_key is None:
                # No usable exponent register: the value cannot be scaled.
                self._drop_scaled(key, raw_key, name, reg)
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
            if template["ha"]["platform"] != "number":
                continue
            inverse = "value" if offset == 0 else f"(value - {offset})"
            inverse += f" / (10 ** {exponent_key}" + ("" if scale == 1 else f" * {scale}") + ")"
            if _TYPES[reg["type"]][1] is not None:
                inverse = f"({inverse}) | round | int"
            template["set_value"] = {
                "entity": raw_key,
                "value": (
                    f"{{{{ {inverse} if {exponent_key} is number "
                    f"and {exponent_key} | abs <= {_MAX_EXPONENT} else none }}}}"
                ),
            }

    def _device(self, vendor: str, model: str) -> dict[str, Any]:
        """The ``device:`` block."""
        doc = self.doc
        device: dict[str, Any] = {"manufacturer": vendor, "model": model, "untested": True}
        connection = self._connection()
        if connection:
            device["connection"] = connection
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
        return device

    def finish(self) -> Conversion:
        self._finish_scaled()
        entities = len(self.visible)
        if entities == 0:
            raise MbmapError("no register of the map could be converted")

        doc = self.doc
        vendor = _text(doc.get("vendor")) or "Unknown"
        model = _text(doc.get("model")) or "Unknown"
        device = self._device(vendor, model)
        groups, default_groups = self._groups(device)

        data: dict[str, Any] = {"device": device}
        for table in TABLES:
            if self.tables[table]:
                data[table] = self.tables[table]
        if self.templates:
            data["template"] = self.templates
        if self.disabled:
            data[DISABLED] = self.disabled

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
            documents=self._documents(),
            source_notes=[text for note in _as_list(doc.get("notes")) if (text := _text(note))],
        )

    def _documents(self) -> list[str]:
        """The map's ``source`` and ``sources``, one line each."""
        lines = [text] if (text := _text(self.doc.get("source"))) else []
        for item in _as_list(self.doc.get("sources")):
            title = _text(item.get("title")) if isinstance(item, dict) else None
            if title is None:
                continue
            parts = [title]
            if version := _text(item.get("version")):
                parts.append(f"version {version}")
            if date := _text(item.get("date")):
                parts.append(date)
            line = ", ".join(parts)
            url = _text(item.get("url"))
            if url and url.startswith(("http://", "https://")) and " " not in url:
                line += f": {url}"
            if note := _text(item.get("note")):
                line += f" ({note})"
            lines.append(line)
        return lines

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
        """The map's connection defaults as ``device.connection``; a value the
        device file format does not take is left out."""
        doc = self.doc
        out: dict[str, Any] = {}
        if doc.get("protocol") in ("tcp", "rtu", "tcp+rtu"):
            out["protocol"] = doc["protocol"]
        unit_id = parse_int(doc.get("unit_id"))
        if unit_id is not None and 0 <= unit_id <= 255:
            out["modbus_id"] = unit_id
        port = parse_int(doc.get("port"))
        if port is not None and 1 <= port <= 65535:
            out["port"] = port
        baudrate = parse_int(doc.get("baudrate"))
        if baudrate is not None and 0 < baudrate <= 10_000_000:
            out["baudrate"] = baudrate
        if parse_int(doc.get("databits")) in (7, 8):
            out["bytesize"] = parse_int(doc.get("databits"))
        if doc.get("parity") in ("N", "E", "O"):
            out["parity"] = doc["parity"]
        if parse_int(doc.get("stopbits")) in (1, 2):
            out["stopbits"] = parse_int(doc.get("stopbits"))
        return out


def _reference_value(value: Any, kind: str) -> Any:
    """A register's ``reference`` as the device file takes it, or None when it
    does not fit the register's type."""
    if kind == "bool":
        return value if isinstance(value, bool) else None
    if kind == "string":
        return _text(value)
    if isinstance(value, bool):
        return None
    if kind == "float":
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    return parse_int(value)


def _fits(entity: dict[str, Any], kind: str, value: Any) -> bool:
    """Whether the register of ``entity`` can hold a reference value."""
    typ = entity.get("type", "uint16")
    if kind == "string":
        return len(value.strip()) <= 2 * int(entity.get("count") or 1)
    if kind == "float":
        return fits_float(typ, value)
    if kind == "int":
        mask = entity.get("mask")
        if isinstance(mask, int) and mask > 0:
            return bool(0 <= value <= mask >> ((mask & -mask).bit_length() - 1))
        lo, hi = int_range(typ)
        return bool(lo <= value <= hi)
    return True


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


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
                filename=filename_for(path),
                status=_text(item.get("status")) or "unknown",
                registers=parse_int(item.get("registers")) or 0,
                description=_text(item.get("description")) or "",
            )
        )
    if not entries:
        raise MbmapError("the library index lists no usable map")
    return sorted(entries, key=lambda e: (e.vendor.lower(), e.model.lower(), e.path))


# --- public API ----------------------------------------------------------------


def filename_for(source: str) -> str:
    """The device file a map is saved as when no sources folder claims it:
    mbmap-<vendor folder>-<file name>.yaml. The library keeps one folder per
    vendor, and two maps of one vendor and model must not share a name."""
    folder, _, name = source.rpartition("/")
    folder = folder.rpartition("/")[2]
    for suffix in (SUFFIX, ".json"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    stem = "-".join(part for part in (slug(folder, "-"), slug(name, "-")) if part)
    return f"{FILE_PREFIX}{stem or 'device'}"[:120] + ".yaml"


def parse(data: bytes) -> Any:
    """The JSON document of a map file."""
    try:
        return json.loads(data.decode("utf-8-sig"))
    except ValueError as err:
        raise MbmapError(f"not readable as JSON: {one_line(str(err))}") from err


def convert(doc: Any, source: str | None = None) -> Conversion:
    """Convert one parsed mbmap document. ``source`` is its path in the library
    (``maps/<vendor>/<file>``), which names the result. Raises MbmapError when
    it is not a map of the supported version or nothing in it can be converted."""
    if not isinstance(doc, dict):
        raise MbmapError("the map is not a JSON object")
    version = doc.get("mbmap")
    if isinstance(version, bool) or version != MBMAP_VERSION:
        raise MbmapError(f"only mbmap version {MBMAP_VERSION} is read, this map says {version!r}")
    converter = _Converter(doc)
    converter.convert()
    conversion = converter.finish()
    if source:
        conversion.filename = filename_for(source)
    return conversion


IMPORTER = Importer(
    key="mbmap",
    tag="mbmap",
    title="the mbmap library",
    url=URL,
    suffixes=(".mbmap.json",),
    parse=parse,
    convert=convert,
    file_id=lambda folder, name: f"maps/{folder}/{name}",
    caution=(
        "check the device's manual before writing to it: the library's maps are",
        "mostly written from documentation, not tested on hardware.",
    ),
)
