"""Parse and validate device YAML files into :class:`DeviceDef`.

Modbus concerns live at the top level of each entity; everything Home
Assistant lives in the ``ha:`` block, which is validated against the real
per-platform ``EntityDescription`` dataclass — any field HA supports (now or
in a future release) can be set there, and typos are rejected with the file
and entity named.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, TypeIs

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntityDescription,
)
from homeassistant.components.button import ButtonDeviceClass, ButtonEntityDescription
from homeassistant.components.climate import ClimateEntityDescription, HVACMode
from homeassistant.components.cover import CoverDeviceClass, CoverEntityDescription
from homeassistant.components.fan import FanEntityDescription
from homeassistant.components.light import LightEntityDescription
from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.components.select import SelectEntityDescription
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntityDescription
from homeassistant.components.text import TextEntityDescription, TextMode
from homeassistant.components.time import TimeEntityDescription
from homeassistant.components.valve import ValveDeviceClass, ValveEntityDescription
from homeassistant.const import UnitOfEnergy, UnitOfTemperature
from homeassistant.helpers.entity import EntityCategory, EntityDescription

from .const import BASIC_GROUP, MODBUS_ID_MAX, MODBUS_ID_MIN
from .models import (
    BIT_TABLES,
    DEFAULT_MAX_GAP,
    DEFAULT_MAX_READ,
    FLOAT_TYPES,
    PLATFORMS,
    RESERVED_ENTITY_KEYS,
    SIGNED_TYPES,
    SWAP_MODES,
    TABLES,
    TEMPLATE_PLATFORMS,
    TYPE_ALIASES,
    TYPE_BITS,
    TYPE_BOOL,
    TYPE_STRING,
    TYPE_TIME,
    TYPE_WIDTH,
    UNSIGNED_INT_TYPES,
    WRITABLE_TABLES,
    DeviceDef,
    EntityDef,
    SwitchTarget,
    TemplateDef,
    WriteTarget,
    derive_name,
    fits_float,
    int_range,
    is_number,
    is_whole,
)

DESCRIPTION_CLASSES: dict[str, type[EntityDescription]] = {
    "sensor": SensorEntityDescription,
    "binary_sensor": BinarySensorEntityDescription,
    "number": NumberEntityDescription,
    "select": SelectEntityDescription,
    "switch": SwitchEntityDescription,
    "text": TextEntityDescription,
    "time": TimeEntityDescription,
    "button": ButtonEntityDescription,
    "valve": ValveEntityDescription,
    # template: section only
    "climate": ClimateEntityDescription,
    "cover": CoverEntityDescription,
    "fan": FanEntityDescription,
    "light": LightEntityDescription,
}

# Friendly YAML names -> EntityDescription field names
HA_ALIASES: dict[str, str] = {
    "unit_of_measurement": "native_unit_of_measurement",
    "unit": "native_unit_of_measurement",
    "min": "native_min_value",
    "max": "native_max_value",
    "step": "native_step",
    "precision": "suggested_display_precision",
    "enabled_by_default": "entity_registry_enabled_default",
}

# Fields coerced into HA enums (typo checking with helpful messages)
_ENUM_FIELDS: dict[str, dict[str, type]] = {
    "sensor": {"device_class": SensorDeviceClass, "state_class": SensorStateClass},
    "binary_sensor": {"device_class": BinarySensorDeviceClass},
    "number": {"device_class": NumberDeviceClass, "mode": NumberMode},
    "switch": {"device_class": SwitchDeviceClass},
    "button": {"device_class": ButtonDeviceClass},
    "text": {"mode": TextMode},
    "cover": {"device_class": CoverDeviceClass},
    "valve": {"device_class": ValveDeviceClass},
}

# What the other ha: fields hold. Home Assistant checks none of it, so a wrong
# one shows up only where it is used. A field not listed here (nor an enum) is
# passed on as it is, so a new field of Home Assistant needs no change here.
# support/build_json_schema.py makes the editor's rules from the same table.
HA_FIELD_KINDS: dict[str, str] = {
    "name": "text",
    "icon": "text",
    "translation_key": "text",
    "native_unit_of_measurement": "text",
    "unit_of_measurement": "text",
    "suggested_unit_of_measurement": "text",
    "pattern": "text",
    "native_min_value": "number",
    "native_max_value": "number",
    "native_step": "number",
    "suggested_display_precision": "integer",
    "native_max": "integer",
    "native_min": "integer",
    "options": "list of texts",
    "entity_registry_enabled_default": "true or false",
    "entity_registry_visible_default": "true or false",
    "force_update": "true or false",
    "assumed_state": "true or false",
    "has_entity_name": "true or false",
    "reports_position": "true or false",
}

_OLD_FORMAT_SECTIONS = {
    "read_write_word",
    "read_only_word",
    "read_write_boolean",
    "read_only_boolean",
}

_MODBUS_KEYS = {
    "address",
    "internal",
    "type",
    "count",
    "swap",
    "sum_scale",
    "mask",
    "multiplier",
    "offset",
    "map",
    "flags",
    "on_value",
    "off_value",
    "write_value",
    "read_register",
    "static_value",
    "optimistic_default",
    "write_multiple",
    "confirm_delay",
    "write_always",
    "rectify_time",
    "read_modify_write",
    "invalid_values",
    "reference",
    "max_change",
    "never_resets",
    "scan_interval",
    "duplicate_as_sensor",
    "groups",
    "ha",
}


class DeviceSchemaError(Exception):
    """A device YAML file is invalid; the message names file and entity."""


class _Ctx:
    """Error-message context (filename + entity key) plus the translation lookup.

    ``localize`` maps a human-facing source string to its translation for the
    target language; it is identity for standalone callers and for files without
    a ``translations:`` block, so single-language files behave exactly as before.
    """

    def __init__(
        self,
        filename: str,
        key: str = "",
        localize: Callable[[str], str] | None = None,
    ) -> None:
        self.filename = filename
        self.key = key
        self.localize: Callable[[str], str] = localize or (lambda text: text)

    def fail(self, message: str) -> DeviceSchemaError:
        where = f"{self.filename}: " if self.filename else ""
        if self.key:
            where += f"entity '{self.key}': "
        return DeviceSchemaError(where + message)


def _parse_translations(ctx: _Ctx, raw: Any) -> dict[str, dict[str, str]]:
    """Parse the optional top-level ``translations:`` block.

    Maps a source string (as written elsewhere in the file, typically English)
    to a ``{language code: text}`` mapping. Absent -> ``{}``, meaning every
    string is used verbatim.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ctx.fail(
            "'translations' must be a non-empty mapping of source text -> "
            "{language: text}"
        )
    out: dict[str, dict[str, str]] = {}
    _reject_yaml_bools(ctx, "translations keys", raw)
    for src, langs in raw.items():
        if not isinstance(src, str) or not src:
            raise ctx.fail(f"translations keys must be non-empty strings, got {src!r}")
        if not isinstance(langs, dict) or not langs:
            raise ctx.fail(
                f"translations[{src!r}] must be a non-empty mapping of "
                "language code -> text"
            )
        entry: dict[str, str] = {}
        # "no" is the language code of Norwegian as well.
        _reject_yaml_bools(ctx, f"translations[{src!r}] language codes", langs)
        _reject_yaml_bools(ctx, f"translations[{src!r}]", langs.values())
        for lang, text in langs.items():
            if not isinstance(lang, str) or not lang.strip():
                raise ctx.fail(
                    f"translations[{src!r}] language codes must be non-empty "
                    f"strings, got {lang!r}"
                )
            if not isinstance(text, str) or not text:
                raise ctx.fail(
                    f"translations[{src!r}][{lang!r}] must be a non-empty string"
                )
            entry[lang] = text
        out[src] = entry
    return out


def make_localizer(
    catalog: dict[str, dict[str, str]], language: str
) -> Callable[[str], str]:
    """Build the source-string -> translation function for ``language``.

    Resolution tries the full language tag, then its primary subtag
    (``de-DE`` -> ``de``), then English; a string that is absent from the
    catalog (and every string when the catalog is empty) is returned unchanged.
    """
    order: list[str] = []
    for lang in (language, language.split("-")[0], "en"):
        if lang and lang not in order:
            order.append(lang)

    def localize(text: str) -> str:
        entry = catalog.get(text)
        if entry is None:
            return text
        for lang in order:
            translated = entry.get(lang)
            if translated is not None:
                return translated
        return text

    return localize


def parse_device(data: Any, filename: str = "", language: str = "en") -> DeviceDef:
    """Validate a loaded YAML document and build a DeviceDef.

    ``language`` selects which entry of each ``translations:`` mapping to use for
    human-facing strings (device model, group labels, entity names, map/flag
    values), falling back to English and then to the source string. It defaults
    to English so standalone callers (the converter, tests) need not pass it.
    """
    ctx = _Ctx(filename)
    try:
        return _parse_device(ctx, data, language)
    except DeviceSchemaError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as err:
        # A YAML shape no check anticipated (a list where a name belongs, ...)
        # is still a bad device file: report it like one, not as a traceback
        # the config flow can only show as "unknown error".
        raise ctx.fail(f"malformed device file ({type(err).__name__}: {err})") from err


def _parse_device(ctx: _Ctx, data: Any, language: str) -> DeviceDef:
    filename = ctx.filename
    if not isinstance(data, dict):
        raise ctx.fail("file does not contain a YAML mapping")
    if _OLD_FORMAT_SECTIONS & set(data):
        raise ctx.fail(
            "this looks like an old modbus_local_gateway device file; "
            "convert it with support/converter/modbus_local_gateway/"
            "modbus_local_gateway-convert.py first"
        )
    unknown = set(data) - {"device", "template", "translations", *TABLES}
    if unknown:
        raise ctx.fail(
            f"unknown top-level keys: {sorted(unknown, key=str)} "
            f"(entities live in {'/'.join(TABLES)} sections)"
        )

    catalog = _parse_translations(ctx, data.get("translations"))
    ctx.localize = make_localizer(catalog, language)

    device = data.get("device")
    if not isinstance(device, dict):
        raise ctx.fail("missing 'device:' section")
    device_fields = _parse_device_block(ctx, device)
    entities = _parse_sections(ctx, data)
    templates = _parse_templates(ctx, data, entities)
    _check_unique_names(ctx, entities, templates)
    _check_unique_ids(ctx, entities, templates)

    declared_groups = {g for e in entities for g in e.groups} | {
        g for t in templates for g in t.groups
    }
    # The reserved "basic" group needs no tags: it is always enabled, so it is
    # a valid default in any grouped file.
    unknown_defaults = (
        set(device_fields["default_groups"]) - declared_groups - {BASIC_GROUP}
    )
    if unknown_defaults:
        raise ctx.fail(
            f"device.default_groups {sorted(unknown_defaults)} name groups no entity "
            f"uses (declared groups: {sorted(declared_groups)})"
        )
    unknown_labels = (
        {g for g, _ in device_fields["group_labels"]} - declared_groups - {BASIC_GROUP}
    )
    if unknown_labels:
        raise ctx.fail(
            f"device.group_labels {sorted(unknown_labels)} name groups no entity "
            f"uses (declared groups: {sorted(declared_groups)})"
        )

    return DeviceDef(
        entities=tuple(entities),
        templates=tuple(templates),
        filename=filename,
        **device_fields,
    )


_SOURCE_KEYS = {"importer": str, "file": str, "revision": int, "checksum": str}


def _check_source(ctx: _Ctx, source: Any) -> None:
    """``device.source``: what an import was made from. The integration only
    compares it with what a later import offers; a device needs none of it."""
    if source is None:
        return
    if not isinstance(source, dict):
        raise ctx.fail("device.source must be a mapping")
    unknown = set(source) - set(_SOURCE_KEYS)
    if unknown:
        raise ctx.fail(
            f"unknown device.source keys: {sorted(unknown, key=str)} (valid: {sorted(_SOURCE_KEYS)})"
        )
    for key, kind in _SOURCE_KEYS.items():
        value = source.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, kind)):
            what = "an integer" if kind is int else "a text"
            raise ctx.fail(f"device.source.{key} must be {what}")


def _parse_device_block(ctx: _Ctx, device: dict[str, Any]) -> dict[str, Any]:
    """Validate the device: section; returns the device-level DeviceDef fields."""
    for required in ("manufacturer", "model"):
        if not isinstance(device.get(required), str) or not device[required]:
            raise ctx.fail(f"device.{required} is required and must be a text (in quotes)")
    unknown = set(device) - {
        "manufacturer",
        "model",
        "max_register_read",
        "max_read_gap",
        "bad_addresses",
        "split_before",
        "scan_interval",
        "min_scan_interval",
        "timeout",
        "retries",
        "request_delay",
        "modbus_id",
        "connection",
        "prefix",
        "sw_version",
        "hw_version",
        "serial_number",
        "default_groups",
        "group_labels",
        "untested",
        "source",
    }
    if unknown:
        raise ctx.fail(f"unknown device keys: {sorted(unknown, key=str)}")
    untested = device.get("untested", False)
    if not isinstance(untested, bool):
        raise ctx.fail("device.untested must be true or false")
    _check_source(ctx, device.get("source"))
    scan_interval = device.get("scan_interval")
    if scan_interval is not None:
        scan_interval = _int_in_range(ctx, "device.scan_interval", scan_interval, 1, 86400)
    min_scan_interval = device.get("min_scan_interval")
    if min_scan_interval is not None:
        min_scan_interval = _int_in_range(
            ctx, "device.min_scan_interval", min_scan_interval, 1, 86400
        )
    timeout = device.get("timeout")
    if timeout is not None:
        timeout = _number_in_range(ctx, "device.timeout", timeout, 0, 60, lo_exclusive=True)
    retries = device.get("retries")
    if retries is not None:
        retries = _int_in_range(ctx, "device.retries", retries, 0, 10)
    request_delay = device.get("request_delay")
    if request_delay is not None:
        request_delay = _number_in_range(ctx, "device.request_delay", request_delay, 0, 5)
    bad_addresses = _parse_address_hints(ctx, device, "bad_addresses")
    boundaries = _parse_address_hints(ctx, device, "split_before")
    connection = _parse_connection(ctx, device)
    prefix = device.get("prefix")
    if prefix is not None and (not isinstance(prefix, str) or not prefix):
        raise ctx.fail("device.prefix must be a non-empty string")
    # Device-info fields are template strings (rendered from the first read).
    info: dict[str, str | None] = {}
    for key in ("sw_version", "hw_version", "serial_number"):
        value = device.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise ctx.fail(f"device.{key} must be a non-empty string (may be a template)")
        info[key] = value
    default_groups = _parse_groups(ctx, "device.default_groups", device.get("default_groups"))
    group_labels = _parse_group_labels(ctx, device.get("group_labels"))
    return {
        "manufacturer": device["manufacturer"],
        "model": ctx.localize(device["model"]),
        "untested": untested,
        "max_read": _int_in_range(ctx, "device.max_register_read",
                                  device.get("max_register_read", DEFAULT_MAX_READ), 1, 2000),
        "max_gap": _int_in_range(ctx, "device.max_read_gap",
                                 device.get("max_read_gap", DEFAULT_MAX_GAP), 0, 1000),
        "bad_addresses": bad_addresses,
        "boundaries": boundaries,
        "scan_interval": scan_interval,
        "min_scan_interval": min_scan_interval,
        "timeout": timeout,
        "retries": retries,
        "request_delay": request_delay,
        **connection,
        "prefix": prefix,
        "default_groups": default_groups,
        "group_labels": group_labels,
        **info,
    }


_CONNECTION_KEYS = (
    "protocol", "modbus_id", "port", "baudrate", "bytesize", "parity", "stopbits"
)
_PROTOCOLS = ("tcp", "rtu", "tcp+rtu")
_PARITIES = ("N", "E", "O")


def _parse_connection(ctx: _Ctx, device: dict[str, Any]) -> dict[str, Any]:
    """The device's factory connection settings: ``device.connection``. They
    only prefill the setup dialog. ``device.modbus_id`` is the older place of
    ``device.connection.modbus_id`` and is still read."""
    block = device.get("connection")
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ctx.fail("device.connection must be a mapping")
    unknown = set(block) - set(_CONNECTION_KEYS)
    if unknown:
        raise ctx.fail(f"unknown device.connection keys: {sorted(unknown, key=str)}")
    if "modbus_id" in device and "modbus_id" in block:
        raise ctx.fail(
            "modbus_id is given twice: keep device.connection.modbus_id, "
            "remove device.modbus_id"
        )
    where = "device.connection"
    modbus_id = block.get("modbus_id")
    if "modbus_id" in device:
        where, modbus_id = "device", device["modbus_id"]
    if modbus_id is not None:
        modbus_id = _int_in_range(
            ctx, f"{where}.modbus_id", modbus_id, MODBUS_ID_MIN, MODBUS_ID_MAX
        )
    port = block.get("port")
    if port is not None:
        port = _int_in_range(ctx, "device.connection.port", port, 1, 65535)
    baudrate = block.get("baudrate")
    if baudrate is not None:
        baudrate = _int_in_range(ctx, "device.connection.baudrate", baudrate, 1, 10_000_000)
    bytesize = block.get("bytesize")
    if bytesize is not None:
        bytesize = _int_in_range(ctx, "device.connection.bytesize", bytesize, 7, 8)
    stopbits = block.get("stopbits")
    if stopbits is not None:
        stopbits = _int_in_range(ctx, "device.connection.stopbits", stopbits, 1, 2)
    parity = block.get("parity")
    if parity is not None:
        if not isinstance(parity, str) or parity.upper() not in _PARITIES:
            raise ctx.fail(f"device.connection.parity must be N, E or O, got {parity!r}")
        parity = parity.upper()
    protocol = block.get("protocol")
    if protocol is not None and protocol not in _PROTOCOLS:
        raise ctx.fail(
            f"device.connection.protocol must be one of {list(_PROTOCOLS)}, got {protocol!r}"
        )
    return {
        "modbus_id": modbus_id,
        "port": port,
        "baudrate": baudrate,
        "bytesize": bytesize,
        "parity": parity,
        "stopbits": stopbits,
        "protocol": protocol,
    }


def _parse_address_hints(
    ctx: _Ctx, device: dict[str, Any], key: str
) -> frozenset[tuple[str, int]]:
    """Parse a ``{table: [addresses]}`` read-planning hint into (table, addr) pairs."""
    raw = device.get(key)
    if raw is None:
        return frozenset()
    if not isinstance(raw, dict) or not raw:
        raise ctx.fail(
            f"device.{key} must be a mapping of table -> address list, "
            f"e.g. {{holding: [5, 7]}}"
        )
    out: set[tuple[str, int]] = set()
    for table, addrs in raw.items():
        if table not in TABLES:
            raise ctx.fail(
                f"device.{key}: unknown table {table!r} (expected one of {list(TABLES)})"
            )
        if not isinstance(addrs, list) or not addrs:
            raise ctx.fail(f"device.{key}.{table} must be a non-empty list of addresses")
        for addr in addrs:
            out.add((table, _int_in_range(ctx, f"device.{key}.{table}", addr, 0, 0xFFFF)))
    return frozenset(out)


def _parse_sections(ctx: _Ctx, data: dict[str, Any]) -> list[EntityDef]:
    """Parse the four table sections into entity definitions."""
    entities: list[EntityDef] = []
    section_of: dict[str, str] = {}
    for section in TABLES:
        block = data.get(section)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise ctx.fail(f"'{section}:' must be a mapping of entity definitions")
        _reject_yaml_bools(ctx, f"entity keys in '{section}:'", block)
        for key, raw in block.items():
            key = str(key)
            if key in RESERVED_ENTITY_KEYS:
                raise ctx.fail(
                    f"entity '{key}' in '{section}:' needs another key: '{key}' is a "
                    "name templates use themselves ('values', 'key()' and the 'value' "
                    "of an action), so the entity could not be seen there"
                )
            if key in section_of:
                raise ctx.fail(
                    f"entity '{key}' is defined in both '{section_of[key]}:' and "
                    f"'{section}:' — keys must be unique across sections"
                )
            section_of[key] = section
            entities.append(
                _parse_entity(_Ctx(ctx.filename, key, ctx.localize), key, raw, section)
            )

    if not entities:
        raise ctx.fail(
            f"no entities defined (add one of the {'/'.join(TABLES)} sections)"
        )
    return entities


# The unique-id suffixes of the entities every device gets besides those of
# its file (the Configuration device), per platform.
_OWN_ENTITY_IDS = {
    "sensor": {"reads_per_refresh", "failed_reads"},
    "binary_sensor": {"read_failures"},
    "button": {"remove_hidden_entities"},
    "switch": {"show_all_entities"},
}


def _check_unique_ids(
    ctx: _Ctx, entities: list[EntityDef], templates: list[TemplateDef]
) -> None:
    """No two entities of one platform may end up with the same unique id.

    A key is the id of its entity, but ids are also made up: ``<key>_sensor``
    for a ``duplicate_as_sensor`` twin, ``group_<name>`` for a group's switch,
    and a few fixed ones. Home Assistant drops the second entity of a pair
    with one id, so such a file would load with an entity missing.
    """
    taken: dict[tuple[str, str], str] = {
        (platform, suffix): "an entity every device has"
        for platform, suffixes in _OWN_ENTITY_IDS.items()
        for suffix in suffixes
    }
    groups = {g for e in entities for g in e.groups} | {g for t in templates for g in t.groups}
    for group in sorted(groups - {BASIC_GROUP}):  # always on, so it has no switch
        taken["switch", f"group_{group}"] = f"the switch of the group '{group}'"

    def claim(platform: str, unique: str, what: str) -> None:
        other = taken.setdefault((platform, unique), what)
        if other is not what:
            raise ctx.fail(
                f"{what} and {other} would both be the {platform} '{unique}'; "
                "rename one of the keys"
            )

    for entity in entities:
        if entity.internal:
            continue
        claim(entity.platform, entity.key, f"entity '{entity.key}'")
        if entity.duplicate_as_sensor:
            claim("sensor", f"{entity.key}_sensor", f"the sensor twin of '{entity.key}'")
    for template in templates:
        claim(template.platform, template.key, f"template '{template.key}'")


def _check_unique_names(
    ctx: _Ctx, entities: list[EntityDef], templates: list[TemplateDef]
) -> None:
    """Every Home Assistant entity of the device must show a distinct name.

    Two entities with the same display name are indistinguishable in the UI
    (Home Assistant suffixes the entity id, never the friendly name), so a
    file that would create that is refused with both keys named. Checked on
    the localized names — a translation collapsing two distinct source names
    into one string fails for that language too.
    """
    seen: dict[str, str] = {}
    items: list[EntityDef | TemplateDef] = [*entities, *templates]
    for item in items:
        if isinstance(item, EntityDef) and item.internal:
            continue  # never becomes an HA entity
        name = item.ha.get("name") or derive_name(item.key)
        other = seen.setdefault(name, item.key)
        if other != item.key:
            raise ctx.fail(
                f"'{other}' and '{item.key}' would both be named {name!r} — "
                "entity display names must be unique within a device"
            )


def _parse_templates(
    ctx: _Ctx, data: dict[str, Any], entities: list[EntityDef]
) -> list[TemplateDef]:
    """Parse the template: section against the already-parsed entities."""
    raw_templates = data.get("template") or {}
    if not isinstance(raw_templates, dict):
        raise ctx.fail("'template:' must be a mapping")
    defs_by_key = {e.key: e for e in entities}
    templates: list[TemplateDef] = []
    _reject_yaml_bools(ctx, "entity keys in 'template:'", raw_templates)
    for key, raw in raw_templates.items():
        key = str(key)
        if key in defs_by_key:
            raise ctx.fail(
                f"template '{key}' collides with an entity of the same name"
            )
        templates.append(
            _parse_template(_Ctx(ctx.filename, key, ctx.localize), key, raw, defs_by_key)
        )
    return templates


def _int_in_range(ctx: _Ctx, name: str, value: Any, lo: int, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise ctx.fail(f"{name} must be an integer between {lo} and {hi}, got {value!r}")
    return value


def _is_number(value: Any) -> TypeIs[float]:
    """A finite int/float — YAML's ``.nan``/``.inf`` are floats too, but NaN
    passes every range comparison and neither is a usable setting."""
    return is_number(value) and math.isfinite(value)


def _number(ctx: _Ctx, name: str, value: Any) -> float:
    if not _is_number(value):
        raise ctx.fail(f"{name} must be a number, got {value!r}")
    return value


def _number_in_range(
    ctx: _Ctx, name: str, value: Any, lo: float, hi: float, *, lo_exclusive: bool = False
) -> float:
    """The float twin of :func:`_int_in_range`: coerce to a number, then require
    it in ``[lo, hi]`` (``lo_exclusive`` makes the lower bound strict)."""
    number = _number(ctx, name, value)
    too_low = number <= lo if lo_exclusive else number < lo
    if too_low or number > hi:
        low = f"> {lo}" if lo_exclusive else f">= {lo}"
        raise ctx.fail(f"{name} must be {low} and <= {hi}, got {value!r}")
    return number


def _reject_yaml_bools(ctx: _Ctx, where: str, texts: Iterable[Any]) -> None:
    """Refuse ``True``/``False`` where a text belongs: YAML 1.1 reads an
    unquoted ``on``/``off``/``yes``/``no`` as a boolean, and taken as a text it
    would be "True"/"False". The one message for this everywhere in a file."""
    for text in texts:
        if isinstance(text, bool):
            words = "on/yes/true" if text else "off/no/false"
            raise ctx.fail(
                f"{where}: an unquoted {words} is a YAML boolean, not a text - "
                f'write it in quotes (e.g. "{"on" if text else "off"}")'
            )


def _require_min_max(ctx: _Ctx, ha: dict[str, Any], noun: str = "numbers") -> None:
    """A number platform is unusable without a range (min and max)."""
    for field in ("native_min_value", "native_max_value"):
        if field not in ha:
            raise ctx.fail(f"{noun} require ha.min and ha.max")


def _display_value(ctx: _Ctx, raw: dict[str, Any], key: str, purpose: str) -> Any:
    """Parse a value the entity shows so a writable control stays usable
    (``static_value`` / ``optimistic_default``): a number, boolean, or string,
    localized if a string (a map label must translate with the map values)."""
    if key not in raw:
        return None
    value = raw[key]
    if not isinstance(value, (int, float, bool, str)):
        raise ctx.fail(f"{key} must be a number, boolean, or string ({purpose})")
    return ctx.localize(value) if isinstance(value, str) else value


def _parse_groups(ctx: _Ctx, name: str, raw: Any) -> tuple[str, ...]:
    """A list of group names (deduped, order preserved); () when absent."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise ctx.fail(f"'{name}' must be a non-empty list of group names")
    seen: dict[str, None] = {}
    _reject_yaml_bools(ctx, f"'{name}'", raw)
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ctx.fail(f"'{name}' entries must be non-empty strings, got {item!r}")
        seen.setdefault(item, None)
    return tuple(seen)


def _parse_group_labels(ctx: _Ctx, raw: Any) -> tuple[tuple[str, str], ...]:
    """Optional ``{group: display label}`` overrides for the group switches; ()
    when absent. Keys are checked against the file's declared groups by the caller."""
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not raw:
        raise ctx.fail("'device.group_labels' must be a non-empty mapping of group -> label")
    out: list[tuple[str, str]] = []
    _reject_yaml_bools(ctx, "device.group_labels", (*raw, *raw.values()))
    for name, label in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ctx.fail(f"device.group_labels keys must be non-empty strings, got {name!r}")
        if not isinstance(label, str) or not label.strip():
            raise ctx.fail(f"device.group_labels[{name!r}] must be a non-empty string label")
        out.append((name, ctx.localize(label)))
    return tuple(out)


def _parse_entity(ctx: _Ctx, key: str, raw: Any, table: str) -> EntityDef:
    if not isinstance(raw, dict):
        raise ctx.fail("entity must be a mapping")
    if "table" in raw:
        raise ctx.fail(
            "'table' is not an entity key — entities are grouped by the "
            f"{'/'.join(TABLES)} sections instead"
        )
    # An unquoted `on:`/`off:` key is a YAML 1.1 *boolean*, not a string — the
    # reason these fields are named on_value/off_value. Catch both spellings of
    # the old name with a pointed hint instead of an "unknown key" puzzle.
    if any(isinstance(k, bool) or k in ("on", "off") for k in raw):
        raise ctx.fail(
            "'on'/'off' are named 'on_value'/'off_value' (unquoted on/off are "
            "YAML booleans, so the short names would need quoting)"
        )
    unknown = set(raw) - _MODBUS_KEYS
    if unknown:
        raise ctx.fail(
            f"unknown keys: {sorted(unknown, key=str)} (Home Assistant fields go under 'ha:')"
        )

    platform, parsed_ha = _parse_platform(ctx, raw)

    address = raw.get("address")
    if address is None:
        raise ctx.fail("'address' is required")
    address = _int_in_range(ctx, "address", address, 0, 0xFFFF)

    typ, count, sum_scale, swap = _parse_shape(ctx, raw, table)
    if address + count > 0x10000:
        raise ctx.fail(
            f"address {address} + count {count} runs past the last address 65535"
        )
    mask, multiplier, offset, value_map, flags = _parse_conversions(
        ctx, raw, typ, count, sum_scale
    )

    read_modify_write = _bool(ctx, raw, "read_modify_write")
    # A type narrower than its register (bit, uint8, int8) is a field of it,
    # just as a mask is: both can be merged into the register's other bits.
    narrow = (
        table not in BIT_TABLES
        and mask is None
        and sum_scale is None
        and TYPE_BITS.get(typ, 16) < 16
    )
    if read_modify_write and not ((mask is not None or narrow) and count == 1):
        raise ctx.fail(
            "'read_modify_write' requires a 'mask' or a type narrower than a "
            "register (bit, uint8, int8), on a single register"
        )

    invalid_values = _parse_invalid_values(ctx, raw.get("invalid_values"), typ, sum_scale)

    max_change = raw.get("max_change")
    if max_change is not None:
        max_change = _number(ctx, "max_change", max_change)
        if max_change < 0:
            raise ctx.fail("max_change must be >= 0")

    scan_interval = raw.get("scan_interval")
    if scan_interval is not None:
        scan_interval = _int_in_range(ctx, "scan_interval", scan_interval, 1, 86400)

    on_value = _on_off(ctx, raw, "on_value")
    off_value = _on_off(ctx, raw, "off_value")

    write_value = _parse_write_value(ctx, raw.get("write_value"))

    read_register = raw.get("read_register")
    if read_register is not None and not isinstance(read_register, str):
        raise ctx.fail("read_register must be a template string, e.g. '{{ other_key }}'")

    write_multiple = _bool(ctx, raw, "write_multiple")
    confirm_delay = raw.get("confirm_delay")
    if confirm_delay is not None:
        confirm_delay = _number_in_range(
            ctx, "confirm_delay", confirm_delay, 0, 10, lo_exclusive=True
        )
    write_always = _bool(ctx, raw, "write_always")
    rectify_time = _bool(ctx, raw, "rectify_time")
    # Values the entity shows so a writable control stays usable; a string here is
    # a map label, so _display_value localizes it in lockstep with the map values.
    static_value = _display_value(
        ctx,
        raw,
        "static_value",
        "the value the entity shows; its presence marks the register write-only",
    )
    optimistic_default = _display_value(
        ctx,
        raw,
        "optimistic_default",
        "the fallback value shown when the register decodes to nothing",
    )

    duplicate_as_sensor = _bool(ctx, raw, "duplicate_as_sensor")
    groups = _parse_groups(ctx, "groups", raw.get("groups"))

    defn = EntityDef(
        key=key,
        platform=platform,
        table=table,
        address=address,
        type=typ,
        count=count,
        swap=swap,
        sum_scale=sum_scale,
        mask=mask,
        multiplier=multiplier,
        offset=offset,
        value_map=value_map,
        flags=flags,
        on_value=on_value,
        off_value=off_value,
        write_value=write_value,
        read_register=read_register,
        static_value=static_value,
        optimistic_default=optimistic_default,
        write_multiple=write_multiple,
        confirm_delay=confirm_delay,
        write_always=write_always,
        rectify_time=rectify_time,
        read_modify_write=read_modify_write,
        invalid_values=invalid_values,
        reference=_parse_reference(
            ctx, raw.get("reference"), table, typ, sum_scale, mask=mask, count=count
        ),
        max_change=max_change,
        never_resets=_bool(ctx, raw, "never_resets"),
        scan_interval=scan_interval,
        duplicate_as_sensor=duplicate_as_sensor,
        # An internal entity is no entity of Home Assistant: no group shows or
        # hides it (it is read when something shown needs it), so its tags
        # must not make a group, and a switch, of their own.
        groups=() if raw.get("internal") is True else groups,
        ha=parsed_ha,
    )
    if defn.reference and not defn.polls:
        raise ctx.fail("'reference' needs a register that is read")
    if (
        narrow
        and "read_modify_write" not in raw
        and table in WRITABLE_TABLES
        and defn.polls
        and (defn.writes or defn.internal)
    ):
        # What is read as a part of the register is written as that part: a
        # write of the whole register would put 0 into the bits around it.
        # Not for a register that is never read (a button, static_value) -
        # there the stated false keeps the whole-register write too.
        defn = replace(defn, read_modify_write=True)
    if not defn.internal:
        _check_platform_semantics(ctx, defn)
    elif defn.write_always and defn.table not in WRITABLE_TABLES:
        # internal entities may be template-action write targets, so the key is
        # valid on them — but only where a write can happen at all
        raise ctx.fail(f"'write_always' needs a writable table, not {defn.table}")
    return defn


def _parse_platform(ctx: _Ctx, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The entity's platform and validated ha: fields; ('internal', {}) for internal."""
    internal = _bool(ctx, raw, "internal")
    ha_raw = raw.get("ha")
    if internal:
        if ha_raw is not None:
            raise ctx.fail(
                "internal entities must not have an 'ha:' block "
                "(they exist only for the template: section)"
            )
        for bad in (
            "on_value", "off_value", "write_value", "static_value",
            "optimistic_default", "write_multiple", "confirm_delay",
        ):
            if raw.get(bad) is not None:
                raise ctx.fail(f"'{bad}' is not valid for internal entities")
        if raw.get("duplicate_as_sensor"):
            raise ctx.fail("'duplicate_as_sensor' is not valid for internal entities")
        # rectify_time is a decode option, so an internal time read-back may carry
        # it; _check_platform_semantics is skipped for internal entities, so the
        # "time only" rule is enforced here on the value type instead.
        if raw.get("rectify_time") is not None and raw.get("type") != "time":
            raise ctx.fail("'rectify_time' is only valid for time entities")
        return "internal", {}

    if not isinstance(ha_raw, dict) or "platform" not in ha_raw:
        raise ctx.fail("'ha:' block with a 'platform:' is required")
    platform = ha_raw["platform"]
    if platform not in PLATFORMS:
        raise ctx.fail(
            f"unknown platform {platform!r}, expected one of {sorted(PLATFORMS)}"
        )
    return platform, _parse_ha(ctx, platform, ha_raw)


def _parse_shape(
    ctx: _Ctx, raw: dict[str, Any], table: str
) -> tuple[str, int, tuple[float, ...] | None, str | None]:
    """Value type, register count, sum_scale weights, and word swap."""
    sum_scale = raw.get("sum_scale")
    if sum_scale is not None:
        if (
            not isinstance(sum_scale, list)
            or not sum_scale
            or not all(_is_number(s) for s in sum_scale)
        ):
            raise ctx.fail("sum_scale must be a non-empty list of numbers")
        sum_scale = tuple(float(s) for s in sum_scale)

    if table in BIT_TABLES:
        typ = raw.get("type", TYPE_BOOL)
        if typ != TYPE_BOOL:
            raise ctx.fail(f"type {typ!r} is not valid for a {table} (bit) table")
        for forbidden in ("swap", "sum_scale", "mask", "multiplier", "offset", "map", "flags"):
            if raw.get(forbidden) is not None:
                raise ctx.fail(f"'{forbidden}' is not valid for a {table} (bit) table")
        count = 1
    else:
        typ = raw.get("type", "uint16")
        if isinstance(typ, str):
            typ = TYPE_ALIASES.get(typ, typ)
        if not isinstance(typ, str) or typ == TYPE_BOOL or (
            typ not in (TYPE_STRING, TYPE_TIME) and typ not in TYPE_BITS
        ):
            raise ctx.fail(
                f"unknown type {typ!r}, expected one of "
                f"{sorted(TYPE_BITS)}, 'string' or 'time'"
            )
        count = _derive_count(ctx, raw, typ, sum_scale)

    swap = raw.get("swap")
    if swap is not None and swap not in SWAP_MODES:
        raise ctx.fail(f"unknown swap {swap!r}, expected one of {sorted(SWAP_MODES)}")
    return typ, count, sum_scale, swap


def _parse_conversions(
    ctx: _Ctx,
    raw: dict[str, Any],
    typ: str,
    count: int,
    sum_scale: tuple[float, ...] | None,
) -> tuple[
    int | None, float | None, float | None, dict[int, str] | None, dict[int, str] | None
]:
    """mask / multiplier / offset / map / flags, plus their combination rules."""
    # A mask or a flag beyond the type's bits would never see one of them set.
    # (A sum_scale value is put together from several registers.)
    bits = TYPE_BITS.get(typ, 16 * count) if sum_scale is None else 16 * count
    mask = raw.get("mask")
    if mask is not None:
        if typ in FLOAT_TYPES or typ == TYPE_STRING:
            raise ctx.fail("'mask' requires an integer type")
        mask = _int_in_range(ctx, "mask", mask, 1, (1 << 16 * count) - 1)
        if mask >> bits:
            raise ctx.fail(
                f"mask {mask:#x} reaches beyond the {bits} bit(s) of type {typ} "
                "(to pick bits of the whole register use a type as wide as it)"
            )

    multiplier = raw.get("multiplier")
    if multiplier is not None:
        multiplier = _number(ctx, "multiplier", multiplier)
        if multiplier == 0:
            raise ctx.fail("multiplier must not be 0")
    offset = raw.get("offset")
    if offset is not None:
        offset = _number(ctx, "offset", offset)

    # A signed register decodes to a negative number, which a map may name.
    value_map = _parse_int_str_map(
        ctx, "map", raw.get("map"), signed=typ in SIGNED_TYPES and mask is None
    )
    flags = _parse_int_str_map(ctx, "flags", raw.get("flags"), max_key=bits - 1)

    numeric_conversions = [
        conv for conv in (mask, multiplier, offset, value_map, flags, sum_scale)
        if conv is not None
    ]
    if typ in (TYPE_STRING, TYPE_TIME) and numeric_conversions:
        raise ctx.fail(f"{typ} cannot be combined with numeric conversions")
    if typ in FLOAT_TYPES and (mask is not None or flags is not None):
        raise ctx.fail("floats cannot be combined with mask/flags")
    if value_map and flags:
        raise ctx.fail("'map' and 'flags' are mutually exclusive")
    if (value_map or flags) and (multiplier is not None or offset is not None):
        raise ctx.fail("'map'/'flags' cannot be combined with multiplier/offset")
    return mask, multiplier, offset, value_map, flags


def _parse_invalid_values(
    ctx: _Ctx, raw: Any, typ: str, sum_scale: tuple[float, ...] | None
) -> frozenset[int]:
    """Raw integer values that mean "no reading" (see EntityDef.invalid_values)."""
    if raw is None:
        return frozenset()
    if typ not in TYPE_BITS or typ in FLOAT_TYPES or sum_scale is not None:
        raise ctx.fail("'invalid_values' needs a plain integer type (no float, string, bit table or sum_scale)")
    if not isinstance(raw, list) or not raw:
        raise ctx.fail("'invalid_values' must be a non-empty list of integers")
    lo, hi = int_range(typ)
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ctx.fail(f"'invalid_values' entries must be integers, got {value!r}")
        if not lo <= value <= hi:
            raise ctx.fail(f"'invalid_values' entry {value} does not fit {typ} ({lo}..{hi})")
    return frozenset(raw)


def _parse_reference(
    ctx: _Ctx, raw: Any, table: str, typ: str, sum_scale: tuple[float, ...] | None,
    *, mask: int | None, count: int,
) -> tuple[int | float | str | bool, ...]:
    """The raw value, or the list of raw values, a fitting device holds in this
    register (see EntityDef.reference). A value the register cannot hold is
    refused: it could never match."""
    if raw is None:
        return ()
    values = raw if isinstance(raw, list) else [raw]
    if not values:
        raise ctx.fail("'reference' must be a value or a non-empty list of values")
    if typ == TYPE_TIME or sum_scale is not None:
        raise ctx.fail("'reference' is not valid for a time or a sum_scale entity")
    if table in BIT_TABLES:
        kind = "true or false"
    elif typ == TYPE_STRING:
        kind = "a text"
    elif typ in FLOAT_TYPES:
        kind = "a number"
    else:
        kind = "an integer"
    for value in values:
        if not _is_reference(value, kind):
            raise ctx.fail(f"'reference' must be {kind} for this register, got {value!r}")
        if kind == "an integer":
            if mask is not None:
                lo, hi, what = 0, mask >> ((mask & -mask).bit_length() - 1), f"mask {mask:#x}"
            else:
                lo, hi = int_range(typ)
                what = typ
            if not lo <= value <= hi:
                raise ctx.fail(f"'reference' value {value} does not fit {what} ({lo}..{hi})")
        elif kind == "a text" and len(value.strip()) > 2 * count:
            raise ctx.fail(
                f"'reference' text {value!r} is longer than the {2 * count} characters "
                f"of {count} register(s)"
            )
        elif kind == "a number" and not fits_float(typ, value):
            raise ctx.fail(f"'reference' value {value} is out of range for {typ}")
    return tuple(values)


def _is_reference(value: Any, kind: str) -> bool:
    if kind == "true or false":
        return isinstance(value, bool)
    if kind == "a text":
        return isinstance(value, str)
    if kind == "a number":
        return _is_number(value)
    return isinstance(value, int) and not isinstance(value, bool)


def _derive_count(
    ctx: _Ctx, raw: dict[str, Any], typ: str, sum_scale: tuple[float, ...] | None
) -> int:
    explicit = raw.get("count")
    if explicit is not None:
        explicit = _int_in_range(ctx, "count", explicit, 1, 125)
    if typ == TYPE_STRING:
        if sum_scale:
            raise ctx.fail("sum_scale is not valid for strings")
        if explicit is None:
            raise ctx.fail("strings require 'count' (registers; 2 characters each)")
        return explicit
    if typ == TYPE_TIME:
        if sum_scale:
            raise ctx.fail("sum_scale is not valid for time")
        if explicit is not None and explicit not in (1, 2):
            raise ctx.fail(
                "time occupies one register (packed hour*256+minute) or two "
                "(hour, then minute)"
            )
        return explicit or 1
    if sum_scale is not None:
        derived = (TYPE_BITS[typ] * len(sum_scale) + 15) // 16
        if explicit is not None and explicit != derived:
            raise ctx.fail(
                f"count {explicit} contradicts sum_scale "
                f"({len(sum_scale)} x {typ} needs {derived})"
            )
        return derived
    derived = TYPE_WIDTH[typ]
    if explicit is not None and explicit != derived:
        raise ctx.fail(f"count {explicit} contradicts type {typ} (needs {derived})")
    return derived


def _bool(ctx: _Ctx, raw: dict[str, Any], name: str) -> bool:
    value = raw.get(name, False)
    if not isinstance(value, bool):
        raise ctx.fail(f"'{name}' must be true or false")
    return value


def _on_off(ctx: _Ctx, raw: dict[str, Any], name: str) -> int | bool | None:
    value = raw.get(name)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    raise ctx.fail(f"'{name}' must be an integer or boolean")


def _parse_write_value(ctx: _Ctx, raw: Any) -> Any:
    """A button's press payload. Three forms:

    * a fixed number/bool, or a single Jinja template string — rendered, then written
      through the entity's codec, so it honours ``type``/``map``/``multiplier``/``count``
      (int32, float, mapped labels, strings all work);
    * a list of numbers and template strings — each written as one raw 16-bit register
      to consecutive addresses in a single FC16 transaction (e.g. an RTC sync).
    """
    if raw is None or isinstance(raw, (int, float, bool)):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            raise ctx.fail("write_value template string must not be empty")
        return raw
    if isinstance(raw, list):
        if not raw:
            raise ctx.fail("write_value list must not be empty")
        items: list[Any] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (int, float, str)):
                raise ctx.fail("write_value list items must be numbers or template strings")
            if isinstance(item, str) and not item.strip():
                raise ctx.fail("write_value template strings must not be empty")
            items.append(item)
        return tuple(items)
    raise ctx.fail(
        "write_value must be a number, boolean, template string, or a list of those"
    )


def _parse_int_str_map(
    ctx: _Ctx, name: str, raw: Any, max_key: int | None = None, signed: bool = False
) -> dict[int, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise ctx.fail(f"'{name}' must be a non-empty mapping of integer -> text")
    out: dict[int, str] = {}
    _reject_yaml_bools(ctx, f"'{name}'", raw.values())
    for k, v in raw.items():
        if isinstance(k, bool) or not isinstance(k, int):
            raise ctx.fail(f"'{name}' keys must be integers, got {k!r}")
        if k < 0 and not signed:
            raise ctx.fail(f"'{name}' keys must be non-negative integers, got {k!r}")
        if max_key is not None and k > max_key:
            raise ctx.fail(
                f"'{name}' key {k} out of range: the value has the bits 0 to {max_key}"
            )
        out[k] = ctx.localize(str(v))
    return out


@cache
def description_fields(desc_cls: type[EntityDescription]) -> frozenset[str]:
    """Field names of an HA EntityDescription class.

    The classes are not plain dataclasses (FrozenOrThawed metaclass), but
    their generated ``__init__`` carries every field as a parameter.
    """
    params = inspect.signature(desc_cls.__init__).parameters
    return frozenset(params) - {"self", "key"}


def _parse_ha(ctx: _Ctx, platform: str, ha_raw: dict[str, Any]) -> dict[str, Any]:
    desc_cls = DESCRIPTION_CLASSES[platform]
    allowed = description_fields(desc_cls)
    enum_fields = _ENUM_FIELDS.get(platform, {})
    out: dict[str, Any] = {}
    for raw_name, value in ha_raw.items():
        if raw_name == "platform":
            continue
        name = HA_ALIASES.get(raw_name, raw_name)
        if name not in allowed:
            # Only offer aliases whose target field this platform actually has.
            aliases = {a for a, target in HA_ALIASES.items() if target in allowed}
            raise ctx.fail(
                f"ha.{raw_name} is not a {platform} entity field "
                f"(valid: {', '.join(sorted(allowed | aliases))})"
            )
        if name == "entity_category" and isinstance(value, str):
            value = _coerce_enum(ctx, f"ha.{raw_name}", value, EntityCategory)
            if value is EntityCategory.CONFIG and platform in ("sensor", "binary_sensor"):
                # Home Assistant refuses to add such an entity; it would load
                # here and then just not be there.
                raise ctx.fail(
                    f"ha.{raw_name}: a {platform} only shows a value, so it cannot be "
                    "'config' (use 'diagnostic', or a platform that can be set)"
                )
        elif name in enum_fields and isinstance(value, str):
            value = _coerce_enum(ctx, f"ha.{raw_name}", value, enum_fields[name])
        elif value is not None:
            _check_ha_kind(
                ctx, f"ha.{raw_name}", value,
                "text" if name == "entity_category" or name in enum_fields
                else HA_FIELD_KINDS.get(name),
            )
        out[name] = value
    # ``name`` is the only free-text, human-facing EntityDescription field.
    if isinstance(out.get("name"), str):
        out["name"] = ctx.localize(out["name"])
    return out


def _check_ha_kind(ctx: _Ctx, where: str, value: Any, kind: str | None) -> None:
    """Refuse an ha: value that is not of the kind its field holds."""
    if kind == "list of texts":
        _str_list(ctx, where, value)
        fits = all(isinstance(item, str) for item in value)
    elif kind == "text":
        _reject_yaml_bools(ctx, where, (value,))
        fits = isinstance(value, str)
    else:
        fits = {
            "number": _is_number(value),
            "integer": is_whole(value),
            "true or false": isinstance(value, bool),
        }.get(kind or "", True)
    if not fits:
        article = "" if kind == "true or false" else "an " if kind == "integer" else "a "
        raise ctx.fail(f"{where} must be {article}{kind}, got {value!r}")


def _coerce_enum(ctx: _Ctx, name: str, value: str, enum_cls: type) -> Any:
    try:
        return enum_cls(value)
    except ValueError:
        valid = ", ".join(sorted(m.value for m in enum_cls))  # type: ignore[attr-defined]
        raise ctx.fail(f"{name}: {value!r} is invalid (valid: {valid})") from None


def _check_platform_semantics(ctx: _Ctx, defn: EntityDef) -> None:
    _check_write_semantics(ctx, defn)
    _check_value_semantics(ctx, defn)


def _check_write_semantics(ctx: _Ctx, defn: EntityDef) -> None:
    """Writability rules: table, button write_value, select map."""
    platform = defn.platform
    if defn.writes and defn.table not in WRITABLE_TABLES:
        raise ctx.fail(f"platform {platform} writes, but table {defn.table} is read-only")

    if platform == "button":
        if defn.write_value is None:
            raise ctx.fail("buttons require 'write_value'")
    elif defn.write_value is not None:
        raise ctx.fail("'write_value' is only valid for buttons")

    # A list write_value writes consecutive registers via FC16, so it needs a register
    # table, not a coil.
    if isinstance(defn.write_value, tuple) and defn.table in BIT_TABLES:
        raise ctx.fail("a list write_value writes registers (FC16); it can't target a coil")

    if defn.writes and (problem := _unwritable(defn)):
        raise ctx.fail(f"this {platform} cannot be written: {problem}")

    # read_register decouples the read side; only meaningful for entities that both
    # write and show a value (number/select/switch/text), not read-only or buttons.
    if defn.read_register is not None and (not defn.writes or platform == "button"):
        raise ctx.fail("'read_register' is only valid on writable, readable platforms")

    # static_value: never-read register, shown from the seed and last write only.
    # optimistic_default: read the register, fall back to the value when it decodes
    # to nothing. Both keep a writable control usable; they cannot combine.
    for name, value in (
        ("static_value", defn.static_value),
        ("optimistic_default", defn.optimistic_default),
    ):
        if value is None:
            continue
        if not defn.writes or platform == "button":
            raise ctx.fail(f"'{name}' is only valid on writable, readable platforms")
        if defn.read_register is not None:
            raise ctx.fail(f"'{name}' and 'read_register' are mutually exclusive")
    if defn.static_value is not None and defn.optimistic_default is not None:
        raise ctx.fail("'static_value' and 'optimistic_default' are mutually exclusive")
    if defn.write_multiple and (not defn.writes or defn.table not in WRITABLE_TABLES):
        raise ctx.fail("'write_multiple' is only valid on writable register platforms")
    if defn.write_multiple and defn.table in BIT_TABLES:
        raise ctx.fail("'write_multiple' applies to register writes, not coils")

    # confirm_delay defers the read-back that follows a write; it needs a write
    # that is actually confirmed from the entity's own register.
    if defn.confirm_delay is not None and (
        not defn.writes
        or platform == "button"
        or defn.read_register is not None
        or defn.static_value is not None
    ):
        raise ctx.fail(
            "'confirm_delay' needs a write confirmed from the entity's own "
            "register (not valid for buttons, read_register, or static_value "
            "entities)"
        )

    # Unchanged writes are skipped only for entities read back from their own
    # register; on the others the opt-out would be a no-op, so it is refused.
    if defn.write_always and (
        not defn.writes
        or platform == "button"
        or defn.read_register is not None
        or defn.static_value is not None
    ):
        raise ctx.fail(
            "'write_always' only applies to writable entities read back from their "
            "own register (buttons, read_register and static_value entities "
            "always write)"
        )

    # A masked write must merge into the register's other bits, which requires
    # read_modify_write; without it every write would fail at runtime. A button
    # with a list write_value bypasses the codec, so the mask is decode-only there.
    if (
        defn.writes
        and defn.mask is not None
        and not defn.read_modify_write
        and not isinstance(defn.write_value, tuple)
    ):
        raise ctx.fail("writable entities with 'mask' require 'read_modify_write: true'")

    if platform == "select" and not defn.value_map:
        raise ctx.fail("selects require 'map' (register value -> option)")


def _check_value_semantics(ctx: _Ctx, defn: EntityDef) -> None:
    """Value shape rules per platform: types, min/max, on/off, flags."""
    platform = defn.platform
    if platform == "text" and defn.type != TYPE_STRING:
        raise ctx.fail("text entities require type 'string'")

    if platform == "time" and defn.type != TYPE_TIME:
        raise ctx.fail("time entities require type 'time'")
    if defn.type == TYPE_TIME and platform != "time":
        raise ctx.fail("type 'time' is only valid for the time platform")
    if defn.rectify_time and platform != "time":
        raise ctx.fail("'rectify_time' is only valid for time entities")

    if platform == "number":
        if defn.table in BIT_TABLES:
            raise ctx.fail(
                f"a number needs a register, not a {defn.table} "
                "(a single bit is a switch or a binary_sensor)"
            )
        if defn.type == TYPE_STRING:
            raise ctx.fail("numbers need a numeric type (use a text entity for strings)")
        _require_min_max(ctx, defn.ha)
        if defn.value_map or defn.flags:
            raise ctx.fail("numbers cannot use map/flags")

    # A valve is either binary (open/close like a switch, the default) or —
    # with ha.reports_position — a 0..100 position control (numeric, no on/off).
    position_valve = platform == "valve" and bool(defn.ha.get("reports_position"))
    if position_valve:
        if defn.table in BIT_TABLES:
            raise ctx.fail("a position valve needs a register, not a coil")
        if defn.on_value is not None or defn.off_value is not None:
            raise ctx.fail(
                "'on_value'/'off_value' are only for binary valves "
                "(remove them or drop ha.reports_position)"
            )
        if defn.type == TYPE_STRING or defn.flags or defn.value_map:
            raise ctx.fail("position valves need a plain numeric value (0-100)")

    if platform in ("switch", "binary_sensor") or (
        platform == "valve" and not position_valve
    ):
        # A 'map' decodes to a label string, which the integer/boolean on/off
        # comparison can never match — the entity would be stuck on.
        if defn.type == TYPE_STRING or defn.flags or defn.value_map:
            raise ctx.fail(
                f"{platform} entities need a plain numeric or bit value (no map/"
                "flags/string; use 'on_value'/'off_value' to pick the raw values)"
            )
    elif not position_valve and (
        defn.on_value is not None or defn.off_value is not None
    ):
        raise ctx.fail(
            "'on_value'/'off_value' are only valid for switch, binary_sensor, "
            "and valve"
        )

    # Reading compares against on_value first; a lone off_value would be used
    # for writing but silently ignored on read (turn-off would show as on).
    if defn.off_value is not None and defn.on_value is None:
        raise ctx.fail("'off_value' requires 'on_value'")

    if defn.flags and platform != "sensor":
        raise ctx.fail("'flags' is only valid for sensors")

    if defn.duplicate_as_sensor and not defn.writes:
        raise ctx.fail("'duplicate_as_sensor' only makes sense for writable platforms")
    if defn.duplicate_as_sensor and defn.platform == "button":
        raise ctx.fail(
            "'duplicate_as_sensor' is not valid for buttons (they never read a value)"
        )

    if defn.writes and platform != "button" and defn.flags is not None:
        raise ctx.fail("flags entities are read-only")


# --- template: section ---------------------------------------------------------
#
# Each template platform is described by a spec: which keys are Jinja
# templates, which are write actions (and of which kind), and which are
# static values handled by a post hook. Action kinds:
#   fixed  - writes a configured 'value' (turn_on, open_cover, ...)
#   value  - writes the value coming from the UI (set_temperature, ...)
#   mapped - writes the UI value, optionally translated by a 'map'


@dataclass(frozen=True)
class _TplSpec:
    req_templates: tuple[str, ...] = ()
    opt_templates: tuple[str, ...] = ()
    req_fixed: tuple[str, ...] = ()
    opt_fixed: tuple[str, ...] = ()
    req_value: tuple[str, ...] = ()
    opt_value: tuple[str, ...] = ()
    req_mapped: tuple[str, ...] = ()
    opt_mapped: tuple[str, ...] = ()
    statics: tuple[str, ...] = ()

    @property
    def allowed(self) -> set[str]:
        return {
            "ha",
            "groups",
            *self.req_templates,
            *self.opt_templates,
            *self.req_fixed,
            *self.opt_fixed,
            *self.req_value,
            *self.opt_value,
            *self.req_mapped,
            *self.opt_mapped,
            *self.statics,
        }


_TEMPLATE_SPECS: dict[str, _TplSpec] = {
    "sensor": _TplSpec(req_templates=("state",), statics=("integrate",)),
    "binary_sensor": _TplSpec(req_templates=("state",)),
    "switch": _TplSpec(req_templates=("state",), req_fixed=("turn_on", "turn_off")),
    "number": _TplSpec(req_templates=("state",), req_value=("set_value",)),
    "select": _TplSpec(
        req_templates=("state",), req_mapped=("select_option",), statics=("options",)
    ),
    "light": _TplSpec(
        req_templates=("state",),
        opt_templates=("brightness",),
        req_fixed=("turn_on", "turn_off"),
        opt_value=("set_brightness",),
    ),
    "fan": _TplSpec(
        req_templates=("state",),
        opt_templates=("percentage", "preset_mode"),
        req_fixed=("turn_on", "turn_off"),
        opt_value=("set_percentage",),
        opt_mapped=("set_preset_mode",),
        statics=("preset_modes",),
    ),
    "cover": _TplSpec(
        opt_templates=("is_closed", "position"),
        opt_fixed=("open_cover", "close_cover", "stop_cover"),
        opt_value=("set_position",),
    ),
    "climate": _TplSpec(
        opt_templates=(
            "current_temperature",
            "target_temperature",
            "hvac_mode",
            "hvac_action",
        ),
        opt_value=("set_temperature",),
        opt_mapped=("set_hvac_mode",),
        statics=("min_temp", "max_temp", "temp_step", "temperature_unit", "hvac_modes"),
    ),
}


def _parse_template(
    ctx: _Ctx, key: str, raw: Any, defs: dict[str, EntityDef]
) -> TemplateDef:
    if not isinstance(raw, dict):
        raise ctx.fail("template entry must be a mapping")
    ha_raw = raw.get("ha")
    if not isinstance(ha_raw, dict) or "platform" not in ha_raw:
        raise ctx.fail("'ha:' block with a 'platform:' is required")
    platform = ha_raw["platform"]
    if platform not in TEMPLATE_PLATFORMS:
        raise ctx.fail(f"template platform must be one of {sorted(TEMPLATE_PLATFORMS)}")

    spec = _TEMPLATE_SPECS[platform]
    unknown = set(raw) - spec.allowed
    if unknown:
        raise ctx.fail(
            f"unknown {platform} template keys: {sorted(unknown, key=str)} "
            f"(valid: {sorted(spec.allowed - {'ha'})})"
        )

    config: dict[str, Any] = {}
    _collect_template_strings(ctx, spec, raw, config)
    _collect_template_actions(ctx, spec, raw, defs, config, platform)

    ha = _parse_ha(ctx, platform, ha_raw)
    post = _TEMPLATE_POST.get(platform)
    if post:
        post(ctx, raw, config, defs, ha)

    groups = _parse_groups(ctx, "groups", raw.get("groups"))
    return TemplateDef(key=key, platform=platform, ha=ha, config=config, groups=groups)


def _collect_template_strings(
    ctx: _Ctx, spec: _TplSpec, raw: dict[str, Any], config: dict[str, Any]
) -> None:
    """Validate and collect the Jinja template fields of a template entry."""
    for name in (*spec.req_templates, *spec.opt_templates):
        if name in raw:
            if not isinstance(raw[name], str):
                raise ctx.fail(f"'{name}' must be a template string")
            config[name] = raw[name]
        elif name in spec.req_templates:
            raise ctx.fail(f"'{name}' (a template string) is required")


def _collect_template_actions(
    ctx: _Ctx,
    spec: _TplSpec,
    raw: dict[str, Any],
    defs: dict[str, EntityDef],
    config: dict[str, Any],
    platform: str,
) -> None:
    """Validate and collect the write actions of a template entry."""
    for kind, names in (
        ("fixed", (*spec.req_fixed, *spec.opt_fixed)),
        ("value", (*spec.req_value, *spec.opt_value)),
        ("mapped", (*spec.req_mapped, *spec.opt_mapped)),
    ):
        required = getattr(spec, f"req_{kind}")
        for name in names:
            if name in raw:
                config[name] = _parse_write_target(ctx, name, raw[name], defs, kind)
            elif name in required:
                raise ctx.fail(f"'{name}' action is required for {platform} templates")


def _parse_write_target(
    ctx: _Ctx, name: str, raw: Any, defs: dict[str, EntityDef], kind: str
) -> WriteTarget | SwitchTarget:
    """A single target, or a ``by``/``cases`` switch picking one at write time."""
    if isinstance(raw, dict) and ("by" in raw or "cases" in raw):
        return _parse_switch_target(ctx, name, raw, defs, kind)
    return _parse_single_target(ctx, name, raw, defs, kind)


def _parse_switch_target(
    ctx: _Ctx, name: str, raw: dict[str, Any], defs: dict[str, EntityDef], kind: str
) -> SwitchTarget:
    unknown = set(raw) - {"by", "cases"}
    if unknown:
        raise ctx.fail(f"'{name}': unknown keys {sorted(unknown, key=str)} (valid: ['by', 'cases'])")
    selector = raw.get("by")
    if not isinstance(selector, str):
        raise ctx.fail(f"'{name}.by' must be a template string selecting a case")
    cases_raw = raw.get("cases")
    if not isinstance(cases_raw, dict) or not cases_raw:
        raise ctx.fail(f"'{name}.cases' must be a non-empty mapping of value -> target")
    _reject_yaml_bools(ctx, f"'{name}.cases' keys", cases_raw)
    cases = {
        str(key): _parse_single_target(ctx, f"{name}.cases.{key}", target, defs, kind)
        for key, target in cases_raw.items()
    }
    return SwitchTarget(selector=selector, cases=cases)


def _parse_single_target(
    ctx: _Ctx, name: str, raw: Any, defs: dict[str, EntityDef], kind: str
) -> WriteTarget:
    if not isinstance(raw, dict) or "entity" not in raw:
        raise ctx.fail(f"'{name}' must be a mapping with an 'entity' key")
    allowed = {"entity"} | ({"value"} if kind in ("fixed", "value") else set())
    allowed |= {"map"} if kind == "mapped" else set()
    unknown = set(raw) - allowed
    if unknown:
        raise ctx.fail(f"'{name}': unknown keys {sorted(unknown, key=str)} (valid: {sorted(allowed)})")

    target = str(raw["entity"])
    defn = defs.get(target)
    if defn is None:
        raise ctx.fail(f"'{name}.entity' references unknown entity '{target}'")
    if defn.table not in WRITABLE_TABLES:
        raise ctx.fail(
            f"'{name}.entity' targets '{target}' in the read-only '{defn.table}:' section"
        )
    _check_target_encodable(ctx, name, target, defn)

    value = raw.get("value")
    template: str | None = None
    if kind == "value" and value is not None:
        # The UI value is not written as it is: a template computes the payload.
        if not isinstance(value, str) or "{{" not in value:
            raise ctx.fail(
                f"'{name}.value' must be a template that computes what is written "
                "from the UI value, e.g. \"{{ value * 10 }}\""
            )
        template, value = value, None
    if kind == "fixed":
        if value is None or not isinstance(value, (int, float, bool, str)):
            raise ctx.fail(
                f"'{name}' needs a 'value' (a number, boolean, or map label) to write"
            )
        if isinstance(value, str):
            # A string payload is an option label of the (possibly translated)
            # target entity, so it localizes in lockstep with the target's map.
            value = ctx.localize(value)
        _check_payload(ctx, f"{name}.value", value, target, defn)

    value_map = raw.get("map")
    if value_map is not None:
        if not isinstance(value_map, dict) or not value_map:
            raise ctx.fail(f"'{name}.map' must be a non-empty mapping")
        _reject_yaml_bools(ctx, f"'{name}.map' keys", value_map)
        # A string payload is an option label of the (possibly translated) target
        # entity, so localize it in lockstep; numbers/bools are written as-is.
        value_map = {
            str(k): ctx.localize(v) if isinstance(v, str) else v
            for k, v in value_map.items()
        }
        for map_key, payload in value_map.items():
            _check_payload(ctx, f"{name}.map[{map_key!r}]", payload, target, defn)
    elif kind == "value" and defn.value_map is not None and template is None:
        raise ctx.fail(
            f"'{name}' writes the UI value (a number) to '{target}', which has a "
            "'map' and accepts only its labels"
        )
    return WriteTarget(entity=target, value=value, value_map=value_map, template=template)


def _unwritable(defn: EntityDef) -> str | None:
    """Why no value at all can be encoded for the entity, or None. Each of
    these would otherwise load and then fail on every write."""
    if defn.sum_scale is not None:
        if defn.type not in UNSIGNED_INT_TYPES:
            return f"a 'sum_scale' write needs an unsigned integer type, not {defn.type}"
        if any(scale <= 0 or int(scale) != scale for scale in defn.sum_scale):
            return "a 'sum_scale' write needs positive whole-number scales"
    if defn.value_map is not None and len(set(defn.value_map.values())) != len(defn.value_map):
        return "its 'map' gives several values the same label, so a label names no one value"
    return None


def _check_ui_values(
    ctx: _Ctx,
    name: str,
    target: WriteTarget | SwitchTarget | None,
    values: Iterable[Any],
    defs: dict[str, EntityDef],
) -> None:
    """A value the UI can send to an action without a ``map`` is written as
    it is, so the target must take it. (With a ``map``, a value the map leaves
    out is refused when it is chosen: a map may cover a part on purpose.)"""
    if target is None:
        return
    for tgt in target.cases.values() if isinstance(target, SwitchTarget) else [target]:
        if tgt.value is not None or tgt.template is not None or tgt.value_map is not None:
            continue
        for value in values:
            _check_payload(ctx, f"{name}: {value!r}", str(value), tgt.entity, defs[tgt.entity])


def _check_target_encodable(ctx: _Ctx, name: str, target: str, defn: EntityDef) -> None:
    """Reject write targets no action payload could ever encode for."""
    if problem := _unwritable(defn):
        raise ctx.fail(f"'{name}.entity' targets '{target}', which cannot be written: {problem}")
    if defn.platform == "button":
        raise ctx.fail(
            f"'{name}.entity' targets the button '{target}'; target its register "
            "with a separate (e.g. internal) entity instead"
        )
    if defn.type == TYPE_TIME:
        raise ctx.fail(
            f"'{name}.entity' targets the time entity '{target}', which only "
            "accepts a time-of-day (no action payload produces one)"
        )
    if defn.flags is not None:
        raise ctx.fail(f"'{name}.entity' targets '{target}', but flags entities are read-only")
    if defn.mask is not None and not defn.read_modify_write:
        raise ctx.fail(
            f"'{name}.entity' targets '{target}', whose masked write needs "
            "'read_modify_write: true'"
        )


def _check_payload(ctx: _Ctx, where: str, payload: Any, target: str, defn: EntityDef) -> None:
    """A concrete action payload must be encodable for the target entity."""
    if payload is None or not isinstance(payload, (int, float, bool, str)):
        raise ctx.fail(
            f"'{where}': {payload!r} cannot be written; give a number, a boolean or a map label"
        )
    if defn.value_map is not None:
        # The codec unmaps a label back to the register value; anything else
        # (including the raw register number) raises on every single write.
        _reject_yaml_bools(ctx, f"'{where}'", (payload,))
        if not isinstance(payload, str) or payload not in set(defn.value_map.values()):
            raise ctx.fail(
                f"'{where}': {payload!r} is not one of the map labels of '{target}' "
                f"({sorted(defn.value_map.values())})"
            )
        return
    if isinstance(payload, str):
        if defn.table in BIT_TABLES:
            raise ctx.fail(f"'{where}': a coil write needs a boolean or number, not {payload!r}")
        if defn.type != TYPE_STRING:
            raise ctx.fail(f"'{where}': {payload!r} is a string, but '{target}' expects a number")


# --- per-platform statics and consistency ------------------------------------------


def _str_list(ctx: _Ctx, name: str, raw: Any) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ctx.fail(f"'{name}' must be a non-empty list")
    _reject_yaml_bools(ctx, f"'{name}'", raw)
    return [str(v) for v in raw]


def _post_climate(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    for name in ("min_temp", "max_temp", "temp_step"):
        if name in raw:
            config[name] = _number(ctx, name, raw[name])
    if "temperature_unit" in raw:
        config["temperature_unit"] = str(
            _coerce_enum(
                ctx, "temperature_unit", str(raw["temperature_unit"]), UnitOfTemperature
            )
        )
    modes = raw.get("hvac_modes")
    if modes is None and (vmap := getattr(config.get("set_hvac_mode"), "value_map", None)):
        modes = list(vmap)
    if modes is not None:
        config["hvac_modes"] = [
            str(_coerce_enum(ctx, "hvac_modes", str(m).lower(), HVACMode))
            for m in _str_list(ctx, "hvac_modes", modes)
        ]
    if "set_hvac_mode" in config and "hvac_modes" not in config:
        raise ctx.fail("'set_hvac_mode' needs 'hvac_modes' (or a 'map' to derive them from)")
    _check_ui_values(
        ctx, "set_hvac_mode", config.get("set_hvac_mode"), config.get("hvac_modes", ()), defs
    )


def _targets(target: WriteTarget | SwitchTarget) -> list[WriteTarget]:
    """What an action may write to: its one target, or each case's."""
    return list(target.cases.values()) if isinstance(target, SwitchTarget) else [target]


def _localized_ui_values(
    ctx: _Ctx, target: WriteTarget | SwitchTarget
) -> WriteTarget | SwitchTarget:
    """``target`` with the UI values its map translates in the file's language."""
    if isinstance(target, SwitchTarget):
        cases = {
            case: replace(tgt, value_map=_localized_keys(ctx, tgt.value_map))
            for case, tgt in target.cases.items()
        }
        return replace(target, cases=cases)
    return replace(target, value_map=_localized_keys(ctx, target.value_map))


def _localized_keys(ctx: _Ctx, value_map: dict[str, object] | None) -> dict[str, object] | None:
    return None if value_map is None else {ctx.localize(k): v for k, v in value_map.items()}


def _post_select(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    target = config["select_option"]
    target_map = getattr(target, "value_map", None)
    target_entity = getattr(target, "entity", None)
    if "options" in raw:
        # Explicit options are the UI values select_option writes (through the
        # target's map when it has one), so they localize and validate exactly
        # like fixed payloads — otherwise a translated file's state (localized
        # label) could never match its options, and an unwritable option would
        # fail on every select.
        options = [ctx.localize(o) for o in _str_list(ctx, "options", raw["options"])]
        # The keys of a map that writes them are the same texts.
        config["select_option"] = target = _localized_ui_values(ctx, target)
        target_map = getattr(target, "value_map", None)
        if target_map is None:
            for tgt in _targets(target):
                if tgt.value_map is not None:
                    continue  # the per-case map translates the option instead
                for option in options:
                    _check_payload(
                        ctx, f"options[{option!r}]", option, tgt.entity, defs[tgt.entity]
                    )
    elif target_map:
        options = list(target_map)
    elif target_entity and (entity_map := defs[target_entity].value_map):
        options = list(entity_map.values())
    else:
        raise ctx.fail(
            "cannot determine the options: provide 'options', a 'map' on "
            "select_option, or target an entity that has a 'map'"
        )
    config["options"] = options
    _check_ui_values(ctx, "select_option", target, options, defs)


def _post_fan(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    presets = raw.get("preset_modes")
    if presets is None and (vmap := getattr(config.get("set_preset_mode"), "value_map", None)):
        presets = list(vmap)
    if presets is not None:
        config["preset_modes"] = _str_list(ctx, "preset_modes", presets)
        target = config.get("set_preset_mode")
        if target is not None and any(
            tgt.value_map is None and defs[tgt.entity].value_map for tgt in _targets(target)
        ):
            # Written as they are, the presets are labels of the target's map,
            # which is translated.
            config["preset_modes"] = [ctx.localize(p) for p in config["preset_modes"]]
            config["set_preset_mode"] = _localized_ui_values(ctx, target)
    if ("preset_mode" in config or "set_preset_mode" in config) and "preset_modes" not in config:
        raise ctx.fail(
            "fan presets need 'preset_modes' (or a 'map' on set_preset_mode)"
        )
    _check_ui_values(
        ctx, "set_preset_mode", config.get("set_preset_mode"), config.get("preset_modes", ()),
        defs,
    )


def _post_cover(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    if "is_closed" not in config and "position" not in config:
        raise ctx.fail("covers need an 'is_closed' or 'position' template")


def _post_number(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    _require_min_max(ctx, ha, "template numbers")


INTEGRATE_METHODS = ("trapezoidal", "left", "right")
# ``per:`` of the mapping form: the time unit the rate is expressed in, in seconds.
INTEGRATE_PER = {"s": 1, "min": 60, "h": 3600, "d": 86400}
# The string shorthand: watts in, kilowatt-hours out (per hour, kilo prefix).
_ENERGY_DIVISOR = 3600 * 1000


def _post_sensor(
    ctx: _Ctx,
    raw: dict[str, Any],
    config: dict[str, Any],
    defs: dict[str, EntityDef],
    ha: dict[str, Any],
) -> None:
    """``integrate``: the sensor accumulates its ``state`` rate over time with the
    given Riemann-sum method. Two forms:

    * ``integrate: <method>`` — the energy shorthand: watts in, kilowatt-hours out;
    * ``integrate: {method: <method>, per: s|min|h|d}`` — any rate: the total is
      ``sum(value * dt) / per`` (L/h with ``per: h`` sums litres), in whatever unit
      the sensor declares; scale in the template if a prefix is needed.

    Stored as ``config["integrate"]`` (the method) and ``config["integrate_divisor"]``
    (seconds per accumulated unit).
    """
    raw_integrate = raw.get("integrate")
    if raw_integrate is None:
        return
    if isinstance(raw_integrate, dict):
        unknown = set(raw_integrate) - {"method", "per"}
        if unknown:
            raise ctx.fail(
                f"'integrate': unknown keys {sorted(unknown, key=str)} (valid: ['method', 'per'])"
            )
        method = raw_integrate.get("method")
        per = raw_integrate.get("per")
        if per not in INTEGRATE_PER:
            raise ctx.fail(
                f"'integrate.per' must be one of {list(INTEGRATE_PER)} "
                "(the time unit the state's rate is per)"
            )
        divisor = INTEGRATE_PER[per]
    else:
        method, divisor = raw_integrate, _ENERGY_DIVISOR
        # The shorthand always accumulates kWh; any other declared unit would
        # mislabel (and, for HA's unit conversion, silently rescale) every reading.
        unit = ha.get("native_unit_of_measurement")
        if unit is not None and unit != UnitOfEnergy.KILO_WATT_HOUR:
            raise ctx.fail(
                f"'integrate: {method}' accumulates watts into kWh; for "
                f"ha.unit_of_measurement {unit!r} use the mapping form "
                "'integrate: {method: ..., per: h}' (or s/min/d)"
            )
    if method not in INTEGRATE_METHODS:
        raise ctx.fail(
            f"'integrate' method must be one of {sorted(INTEGRATE_METHODS)}, got {method!r}"
        )
    config["integrate"] = method
    config["integrate_divisor"] = divisor


_TEMPLATE_POST = {
    "climate": _post_climate,
    "select": _post_select,
    "fan": _post_fan,
    "cover": _post_cover,
    "number": _post_number,
    "sensor": _post_sensor,
}
