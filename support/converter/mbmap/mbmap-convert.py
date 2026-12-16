#!/usr/bin/env python3
"""Convert mbmap register maps to modbus_connect device files.

mbmap is an open JSON format for the register map of one device model
(https://github.com/nobrega8/mbmap-library, SPEC.md). Run this with the
project's Python (it validates its output through the integration's schema,
which imports Home Assistant):

    .venv/bin/python support/converter/mbmap/mbmap-convert.py \
        MAP.mbmap.json [MORE.mbmap.json ...] -o OUTPUT_DIR
    .venv/bin/python support/converter/mbmap/mbmap-convert.py MAP_DIR -o OUTPUT_DIR

Each map becomes <vendor>-<model>.yaml in OUTPUT_DIR, marked ``untested: true``.
The result is a starting point to check and adjust, for
<ha_config>/modbus_connect/ or for an owned ``device.yaml``. It is never written
into the bundled device_configs/ directory.

What does not convert is skipped with a warning, never converted wrongly:
scale_factor registers, and a register that can only be written (outside coils).
A register that is writable but has no write_min and write_max, or a writable bit
field wider than one bit, is converted read-only. Sentinel values, reference
values, firmware ranges, identity registers, ``parts`` and ``function_reads`` are
not read.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

_COMMON = Path(__file__).resolve().parents[1] / "_common"
_aug_spec = importlib.util.spec_from_file_location("augment", _COMMON / "augment.py")
augment = importlib.util.module_from_spec(_aug_spec)
_aug_spec.loader.exec_module(augment)

MBMAP_VERSION = 2
MAX_REGISTER_READ = 125

AREA_TO_TABLE = {"coil": "coil", "discrete": "discrete", "input": "input", "holding": "holding"}

# mbmap type -> modbus_connect type (uint16 is the default and is left out).
TYPES = {
    "int16": "int16",
    "uint16": None,
    "int32": "int32",
    "uint32": "uint32",
    "int64": "int64",
    "uint64": "uint64",
    "float32": "float32",
    "float64": "float64",
}

# unit -> (device_class, state_class). Only units that name one quantity.
UNIT_CLASSES: dict[str, tuple[str, str]] = {
    "V": ("voltage", "measurement"),
    "A": ("current", "measurement"),
    "W": ("power", "measurement"),
    "kW": ("power", "measurement"),
    "VA": ("apparent_power", "measurement"),
    "var": ("reactive_power", "measurement"),
    "Hz": ("frequency", "measurement"),
    "°C": ("temperature", "measurement"),
    "kWh": ("energy", "total_increasing"),
    "Wh": ("energy", "total_increasing"),
}


def warn(filename: str, message: str) -> None:
    print(f"  WARNING {filename}: {message}", file=sys.stderr)


class SkipRegister(Exception):
    """This register cannot be represented; skip it with a warning."""


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "register"


def _swap(register: dict, file_byte: str, file_word: str, type_name: str | None) -> str | None:
    """byte_order/word_order -> swap. Word order only means something for 32/64-bit values."""
    little_bytes = register.get("byte_order", file_byte) == "little"
    wide = type_name in ("int32", "uint32", "int64", "uint64", "float32", "float64")
    little_words = wide and register.get("word_order", file_word) == "little"
    return {
        (False, False): None,
        (True, False): "byte",
        (False, True): "word",
        (True, True): "word_byte",
    }[(little_bytes, little_words)]


def _enum_table(register: dict, enums: dict, filename: str, name: str) -> dict[int, str] | None:
    enum = register.get("enum")
    if isinstance(enum, str):
        enum = enums.get(enum)
        if enum is None:
            warn(filename, f"{name}: translation table '{register['enum']}' not found, ignored")
    if not isinstance(enum, dict):
        return None
    table: dict[int, str] = {}
    for key, label in enum.items():
        try:
            table[int(key)] = str(label)
        except ValueError:
            warn(filename, f"{name}: enum key {key!r} is not an integer, ignored")
    return table or None


def _precision(scale: float) -> int | None:
    text = f"{scale:.10f}".rstrip("0")
    decimals = len(text.split(".")[1]) if "." in text else 0
    return decimals if 0 < decimals <= 6 else None


def convert_register(
    register: dict, doc: dict, address_base: int, filename: str
) -> tuple[str, dict[str, Any]]:
    """One mbmap register -> (table, entity fields). Raises SkipRegister."""
    name = register["name"]
    area = register["area"]
    table = AREA_TO_TABLE[area]
    type_name = register["type"]
    access = register.get("access", "R")
    wire_address = register["address"] - address_base
    if not 0 <= wire_address <= 65535:
        raise SkipRegister(f"address {register['address']} is outside 0-65535")
    if "scale_factor" in register:
        raise SkipRegister("a scale_factor register is not supported")
    is_bit_table = table in ("coil", "discrete")
    if access == "W" and not is_bit_table:
        raise SkipRegister("a write-only register cannot be polled")

    entity: dict[str, Any] = {"address": wire_address}
    ha: dict[str, Any] = {"name": name}
    writable = access in ("W", "RW") and table in ("holding", "coil")

    if is_bit_table:
        if writable and access == "W":
            entity["write_value"] = True
            ha["platform"] = "button"
        elif writable:
            ha["platform"] = "switch"
        else:
            ha["platform"] = "binary_sensor"
        entity["ha"] = ha
        return table, entity

    enums = doc.get("enums") or {}
    table_map = _enum_table(register, enums, filename, name)
    bit = register.get("bit")
    bits = register.get("bits", 1)

    if type_name == "bool":
        if bit is None:
            raise SkipRegister("a bool in a register needs a bit")
        entity["mask"] = 1 << bit
        ha["platform"] = "switch" if writable else "binary_sensor"
        if writable:
            entity["read_modify_write"] = True
    elif type_name == "string":
        entity["type"] = "string"
        entity["count"] = register.get("length", 1)
        swap = _swap(register, doc.get("byte_order", "big"), "big", None)
        if swap:
            entity["swap"] = swap
        ha["platform"] = "sensor"
    else:
        converted = TYPES[type_name]
        if converted:
            entity["type"] = converted
        swap = _swap(
            register, doc.get("byte_order", "big"), doc.get("word_order", "big"), type_name
        )
        if swap:
            entity["swap"] = swap
        if bit is not None:
            entity["mask"] = ((1 << bits) - 1) << bit
        scale = register.get("scale", 1)
        offset = register.get("offset", 0)
        if table_map and (scale != 1 or offset != 0):
            warn(filename, f"{name}: a translation table with a scale or offset, table ignored")
            table_map = None
        if scale != 1:
            entity["multiplier"] = scale
        if offset != 0:
            entity["offset"] = offset
        ha["platform"] = "sensor"
        if writable:
            _make_writable(register, entity, ha, table_map, bit is not None and bits > 1,
                           filename, name)
        if ha["platform"] == "sensor":
            unit = register.get("unit")
            if unit:
                ha["unit_of_measurement"] = unit
                classes = UNIT_CLASSES.get(unit)
                if classes:
                    ha["device_class"], ha["state_class"] = classes
            precision = _precision(scale) if scale != 1 else None
            if precision is not None and "unit_of_measurement" in ha:
                ha["precision"] = precision

    if table_map and type_name != "bool":
        entity["map"] = table_map
    entity["ha"] = ha
    return table, entity


def _make_writable(
    register: dict, entity: dict, ha: dict, table_map: dict[int, str] | None,
    wide_bit_field: bool, filename: str, name: str,
) -> None:
    """Turn a polled numeric register into a number or select when that is safe."""
    if wide_bit_field:
        warn(filename, f"{name}: a writable bit field wider than one bit is read-only here")
        return
    if "mask" in entity:
        entity["read_modify_write"] = True
    if table_map:
        if len(set(table_map.values())) == len(table_map):
            ha["platform"] = "select"
            return
        warn(filename, f"{name}: translation table labels are not unique, read-only here")
        entity.pop("read_modify_write", None)
        return
    low, high = register.get("write_min"), register.get("write_max")
    if low is None or high is None:
        warn(filename, f"{name}: no write_min and write_max, read-only here")
        entity.pop("read_modify_write", None)
        return
    ha["platform"] = "number"
    ha["min"] = low
    ha["max"] = high
    if "multiplier" in entity:
        ha["step"] = entity["multiplier"]
    if "mask" not in entity:
        entity.pop("read_modify_write", None)


def convert_device(doc: dict, filename: str) -> dict[str, Any]:
    """The whole mbmap document -> a tagged intermediate for the augment library."""
    if doc.get("mbmap") != MBMAP_VERSION:
        raise ValueError(f"only mbmap version {MBMAP_VERSION} is read, this file says {doc.get('mbmap')!r}")
    registers = doc.get("registers")
    if not isinstance(registers, list):
        raise ValueError("no 'registers' array")

    device: dict[str, Any] = {
        "manufacturer": doc.get("vendor", "Unknown"),
        "model": doc.get("model", "Unknown"),
        "untested": True,
    }
    if isinstance(doc.get("unit_id"), int):
        device["modbus_id"] = doc["unit_id"]
    if isinstance(doc.get("max_read_registers"), int):
        device["max_register_read"] = min(doc["max_read_registers"], MAX_REGISTER_READ)

    address_base = doc.get("address_base", 0)
    ir = augment.intermediate(device)
    keys: set[str] = set()
    names: set[str] = set()
    group_labels: dict[str, str] = {}
    grouped = any(isinstance(r, dict) and r.get("group") for r in registers)
    for index, register in enumerate(registers):
        label = register.get("name", f"register {index + 1}") if isinstance(register, dict) else "?"
        try:
            if not isinstance(register, dict):
                raise SkipRegister("not an object")
            table, entity = convert_register(register, doc, address_base, filename)
        except (SkipRegister, KeyError) as err:
            reason = f"missing required key {err}" if isinstance(err, KeyError) else str(err)
            warn(filename, f"{label}: {reason}, skipped")
            continue

        ha = entity["ha"]
        if ha["name"] in names:
            ha["name"] = f"{ha['name']} ({register['address']})"
        names.add(ha["name"])
        key = slug(register["name"])
        while key in keys:
            key += "_"
        keys.add(key)
        if grouped:
            group = register.get("group")
            group_key = slug(group) if group else "basic"
            if group:
                group_labels.setdefault(group_key, group)
            entity["groups"] = [group_key]
        augment.add_entity(ir, table, key, tags={f"table:{table}"}, **entity)
    # The switch name derives from the key; a label is only needed where it differs.
    group_labels = {k: v for k, v in group_labels.items() if k.replace("_", " ").capitalize() != v}
    if group_labels:
        ir["device"]["group_labels"] = group_labels
    return ir


def convert_file(path: Path, out_dir: Path) -> int:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
        ir = convert_device(doc, path.name)
    except (ValueError, OSError) as err:
        warn(path.name, f"{err}, skipped")
        return 0
    device = ir["device"]
    out = out_dir / f"{slug(device['manufacturer'])}-{slug(device['model'])}.yaml".replace("_", "-")
    text = augment.emit(
        ir,
        f"Converted from the mbmap file '{path.name}'. Untested: check every entity "
        "against the device before relying on it.",
    )
    try:
        augment.validate(text, out.name)
    except Exception as err:  # the schema's DeviceSchemaError (imported lazily there)
        warn(path.name, f"the conversion is not a valid device file, skipped: {err}")
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    count = sum(len(ir.get(table, ())) for table in augment.TABLES)
    print(f"  {path.name}: {count} entities -> {out}")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("inputs", nargs="+", type=Path, help=".mbmap.json files or directories")
    parser.add_argument("-o", "--out", type=Path, default=Path("converted"),
                        help="output directory (default: ./converted)")
    args = parser.parse_args(argv)

    files: list[Path] = []
    for inp in args.inputs:
        if inp.is_dir():
            files.extend(sorted(inp.rglob("*.mbmap.json")))
        elif inp.is_file():
            files.append(inp)
        else:
            print(f"not found: {inp}", file=sys.stderr)
            return 1

    total = 0
    for path in files:
        total += convert_file(path, args.out)
    print(f"Converted {len(files)} file(s), {total} entities.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
