"""Convert modbus_local_gateway device files into device files.

modbus_local_gateway (https://github.com/timlaing/modbus_local_gateway) is the
integration this one was rewritten from; its ``device_configs/*.yaml`` describe
a device in an older format (``read_write_word``, ``read_only_word``, ...).
This module turns one such file into the integration's own format, mirroring
what the old integration did with it: an entity the old integration never
created is left out, with a note.

Pure Python without Home Assistant imports: the setup dialog uses it for the
online import, ``support/converter/modbus_local_gateway`` for the command line
and the bundled files.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any

import yaml

from ..models import RESERVED_ENTITY_KEYS
from .base import Conversion, ConvertError, Importer, Problem, one_line, slug

_LOGGER = logging.getLogger(__name__)

URL = "https://github.com/timlaing/modbus_local_gateway"
# The upstream commit the bundled files are generated from, and the one the
# setup dialog imports from: every file of it is known to convert. Raise it
# after checking a newer upstream with the command line's --check.
REF = "a37b7358fabdcf35a991c9c1311579fad71002d5"
# The folder of the device files inside the upstream repository.
CONFIG_DIR = "custom_components/modbus_local_gateway/device_configs"
FILE_PREFIX = "mlg-"

# The notes of the conversion that is running (see warn()).
_NOTES: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "mlg_notes", default=None
)

SECTION_TO_TABLE = {
    "read_write_word": "holding",
    "read_only_word": "input",
    "read_write_boolean": "coil",
    "read_only_boolean": "discrete",
}
SECTION_DEFAULT_PLATFORM = {
    "read_write_word": "sensor",
    "read_only_word": "sensor",
    "read_write_boolean": "binary_sensor",
    "read_only_boolean": "binary_sensor",
}
# The controls that write their register.
WRITABLE_PLATFORMS = {"number", "select", "text", "switch"}
# Control types the old integration accepts per section (anything else is
# warned about and never created there — mirrored here so an invalid control
# is skipped instead of converted into an entity that never existed).
SECTION_ALLOWED_CONTROLS = {
    "read_write_word": {"sensor", "number", "select", "text", "switch", "binary_sensor"},
    "read_only_word": {"sensor", "binary_sensor"},
    "read_write_boolean": {"binary_sensor", "switch"},
    "read_only_boolean": {"binary_sensor"},
}

# Old unit presets -> (real unit, device_class, state_class)
UOM_PRESETS: dict[str, tuple[str, str | None, str | None]] = {
    "Celsius": ("°C", "temperature", "measurement"),
    "Volts": ("V", "voltage", "measurement"),
    "Amps": ("A", "current", "measurement"),
    "kWh": ("kWh", "energy", "total_increasing"),
    "Hz": ("Hz", "frequency", "measurement"),
    "Watts": ("W", "power", "measurement"),
    "Degrees": ("°", None, "measurement"),
    "kVArh": ("kVArh", None, "total_increasing"),
    "VAr": ("var", "reactive_power", "measurement"),
    "VoltAmps": ("VA", "apparent_power", "measurement"),
    "Seconds": ("s", "duration", "total_increasing"),
    "%": ("%", None, "measurement"),
}

# Invalid device_class values found in old configs, silently ignored by HA
DEVICE_CLASS_FIXUPS = {"co2": "carbon_dioxide"}

KNOWN_OLD_KEYS = {
    "name", "address", "size", "float", "signed", "string", "swap", "sum_scale",
    "shift_bits", "bits", "multiplier", "offset", "map", "flags", "precision",
    "unit_of_measurement", "device_class", "state_class", "icon", "entity_category",
    "entity_registry_enabled_default", "never_resets", "max_change", "scan_interval",
    "control", "number", "switch", "options", "on", "off",
}


_YAML = ".yaml"

def warn(filename: str, message: str) -> None:
    """Note something the conversion changed or left out. ``message`` starts
    with the entity key and a colon where it is about one entity."""
    _LOGGER.debug("%s: %s", filename, message)
    notes = _NOTES.get()
    if notes is not None:
        notes.append(message)


class SkipEntity(Exception):
    """This entity cannot be represented in the new format; skip it with a warning."""


def _convert_type(old: dict[str, Any], filename: str, key: str) -> dict[str, Any]:
    """Old float/signed/string/size flags -> new type/count."""
    out: dict[str, Any] = {}
    size = old.get("size", 1)
    if old.get("string"):
        out["type"] = "string"
        out["count"] = size
    elif old.get("sum_scale") is not None:
        pass  # implied uint16, count = len(sum_scale)
    elif old.get("float"):
        out["type"] = {2: "float32", 4: "float64"}.get(size)
        if out["type"] is None:
            warn(filename, f"{key}: float with size {size} is invalid; keeping float32")
            out["type"] = "float32"
    else:
        signed = bool(old.get("signed"))
        out["type"] = {
            (1, False): "uint16", (1, True): "int16",
            (2, False): "uint32", (2, True): "int32",
            (4, False): "uint64", (4, True): "int64",
        }.get((size, signed))
        if out["type"] is None:
            warn(filename, f"{key}: size {size} is invalid for integers; keeping uint16")
            out["type"] = "uint16"
        if out["type"] == "uint16":
            del out["type"]  # the default
    return out


def _convert_mask(old: dict[str, Any], size: int) -> int | None:
    """Old bits + shift_bits -> a single mask."""
    bits = old.get("bits")
    shift = old.get("shift_bits") or 0
    if bits is None and not shift:
        return None
    width = 16 * size
    if bits is None:
        return (((1 << width) - 1) >> shift) << shift
    return int(((1 << bits) - 1) << shift)


def _convert_uom(old: dict[str, Any], platform: str, filename: str, key: str) -> dict[str, Any]:
    """Replicate old get_uom(): presets, defaults, and state_class rules."""
    ha: dict[str, Any] = {}
    unit = old.get("unit_of_measurement")
    preset = UOM_PRESETS.get(unit) if isinstance(unit, str) else None
    device_class = old.get("device_class") or (preset[1] if preset else None)
    if device_class in DEVICE_CLASS_FIXUPS:
        warn(filename, f"{key}: device_class '{device_class}' is not a valid HA class "
                       f"(was silently ignored before); using "
                       f"'{DEVICE_CLASS_FIXUPS[device_class]}'")
        device_class = DEVICE_CLASS_FIXUPS[device_class]
    state_class = old.get("state_class") or (preset[2] if preset else None) or "measurement"
    if preset:
        unit = preset[0]
    if platform != "sensor" or old.get("string") or device_class is None:
        state_class = None
    if unit is not None:
        # Only sensor and number entities carry a unit in HA; the old format
        # allowed it anywhere, but emitting it elsewhere makes an invalid file.
        if platform in ("sensor", "number"):
            ha["unit_of_measurement"] = unit
        else:
            warn(filename, f"{key}: {platform} entities have no unit in HA, dropped")
    if device_class is not None:
        ha["device_class"] = device_class
    if state_class is not None:
        ha["state_class"] = state_class
    return ha


def _checked_platform(key: str, old: dict[str, Any], section: str, filename: str) -> str:
    """The entity's platform; SkipEntity when the old integration had none for it."""
    unknown = set(old) - KNOWN_OLD_KEYS
    if unknown:
        warn(filename, f"{key}: dropping unknown keys {sorted(unknown)}")

    platform: str = old.get("control", SECTION_DEFAULT_PLATFORM[section])
    if platform not in SECTION_ALLOWED_CONTROLS[section]:
        raise SkipEntity(
            f"control '{platform}' is not valid for {section} "
            f"(the old integration skipped it too)"
        )
    if platform == "text" and not old.get("string"):
        # the old integration created these, but its write path raised on every
        # set attempt (a number rendered as text); nothing faithful to emit
        raise SkipEntity("text without 'string: true' was never writable")
    return platform


def _convert_flags(old: dict[str, Any], filename: str, key: str) -> dict[int, Any]:
    """Old flags were 1-indexed bit numbers; new are standard 0-indexed."""
    width = 16 * old.get("size", 1)
    flags: dict[int, Any] = {}
    for k, v in old["flags"].items():
        if not isinstance(k, int) or isinstance(k, bool):
            warn(filename, f"{key}: flag bit {k!r} is not an integer, dropped")
        elif 1 <= k <= width:
            flags[k - 1] = v
        else:
            warn(filename, f"{key}: flag bit {k} exceeds the {width}-bit value "
                           f"(could never trigger in the old format), dropped")
    return flags


def _word_fields(new: dict[str, Any], old: dict[str, Any], filename: str, key: str) -> None:
    """Type and conversions of an entity on a word register (not a bit table)."""
    new.update(_convert_type(old, filename, key))
    if old.get("sum_scale") is not None:
        new["sum_scale"] = old["sum_scale"]
    if old.get("swap"):
        new["swap"] = old["swap"]
    mask = _convert_mask(old, old.get("size", 1))
    if mask is not None:
        new["mask"] = mask  # emitted as hex by the augment library
    for name in ("multiplier", "offset", "map"):
        if old.get(name) is not None:
            new[name] = old[name]
    if old.get("flags") is not None:
        flags = _convert_flags(old, filename, key)
        if flags:
            new["flags"] = flags


def _on_value(new: dict[str, Any], given: dict[str, Any], is_bits: bool) -> None:
    """Old semantics: is_on = (value == on), everything else is off. Word
    registers default to on == 1 (True compares equal to 1) - made explicit so
    any other value reads as off, exactly as before, instead of "any non-zero
    is on"."""
    if "on" in given:
        new["on_value"] = given["on"]
    elif not is_bits:
        new["on_value"] = 1


def _number_fields(ha: dict[str, Any], old: dict[str, Any]) -> None:
    number = old.get("number") or {}
    if "min" not in number or "max" not in number:
        # the old integration refuses to create numbers without both
        raise SkipEntity("number without 'min' and 'max' was never created")
    ha["min"] = number["min"]
    ha["max"] = number["max"]
    if "step" in number:
        ha["step"] = number["step"]
    else:
        # the old integration defaults the step to the multiplier, so a 0.1
        # scale accepts 0.1 increments (and a 10 scale only multiples of 10,
        # which is also all the register can represent)
        mult = old.get("multiplier")
        if isinstance(mult, (int, float)) and mult > 0 and mult != 1:
            ha["step"] = mult
    if isinstance(number.get("mode"), str):
        ha["mode"] = number["mode"].lower()


def _platform_fields(
    new: dict[str, Any], ha: dict[str, Any], old: dict[str, Any], is_bits: bool,
    filename: str, key: str,
) -> None:
    """What only one platform has: on/off values, options, limits."""
    platform = ha["platform"]
    if platform == "binary_sensor":
        # 'off' is never looked at for binary sensors.
        _on_value(new, old, is_bits)
        if "off" in old:
            warn(filename, f"{key}: 'off' is ignored for binary sensors in the old "
                           f"format (anything != on reads as off), dropped")
    elif platform == "switch":
        switch = old.get("switch") or {}
        # Same reading rule as binary sensors. off_value is the turn-off write
        # payload (default 0).
        _on_value(new, switch, is_bits)
        if "off" in switch:
            new["off_value"] = switch["off"]
    elif platform == "select":
        options = old.get("options") or {}
        if not options:
            raise SkipEntity("select without 'options' cannot be converted")
        new["map"] = options
    elif platform == "number":
        _number_fields(ha, old)


def _fold_scaling(new: dict[str, Any], filename: str, key: str) -> None:
    """The old pipeline applies multiplier/offset BEFORE looking a value up in
    map/flags (and selects write the mapped key back through the same scaling);
    ours maps the raw register value. Fold the scaling into the keys when that
    lands on whole register values - otherwise the entity has no faithful
    representation."""
    if "map" not in new and "flags" not in new:
        return
    mult = new.get("multiplier") or 1
    off = new.get("offset") or 0
    if mult == 1 and off == 0:
        return
    if "flags" in new:
        raise SkipEntity(
            "flags with multiplier/offset test scaled bit positions; "
            "not representable"
        )
    folded: dict[int, Any] = {}
    for k, v in new["map"].items():
        raw = (k - off) / mult
        if abs(raw - round(raw)) > 1e-9:
            raise SkipEntity(
                f"map key {k} is not a whole register value once the "
                f"multiplier/offset is removed"
            )
        folded[round(raw)] = v
    new["map"] = folded
    new.pop("multiplier", None)
    new.pop("offset", None)
    warn(filename, f"{key}: multiplier/offset folded into the map keys "
                   f"(the old format scales before mapping)")


def _ha_fields(ha: dict[str, Any], old: dict[str, Any], filename: str, key: str) -> None:
    """The entity's Home Assistant block, beyond what its platform set."""
    platform = ha["platform"]
    if old.get("name"):
        ha["name"] = old["name"]
    ha.update(_convert_uom(old, platform, filename, key))
    if old.get("precision") is not None:
        if platform == "sensor":
            ha["precision"] = old["precision"]
        elif platform == "number":
            warn(filename, f"{key}: numbers have no display precision in HA "
                           f"(use ha.step for input granularity), dropped")
        else:
            warn(filename, f"{key}: {platform} entities have no display precision "
                           f"in HA, dropped")
    if old.get("icon"):
        ha["icon"] = old["icon"]
    if old.get("entity_category"):
        category = old["entity_category"]
        if category == "config" and platform in ("sensor", "binary_sensor"):
            # Home Assistant refuses to add a read-only entity categorised as
            # config ("cannot be added as the entity category is set to config").
            category = "diagnostic"
        ha["entity_category"] = category
    if old.get("entity_registry_enabled_default") is not None:
        ha["enabled_by_default"] = old["entity_registry_enabled_default"]


def convert_entity(key: str, old: dict[str, Any], section: str, filename: str) -> dict[str, Any]:
    platform = _checked_platform(key, old, section, filename)
    is_bits = SECTION_TO_TABLE[section] in ("coil", "discrete")

    new: dict[str, Any] = {"address": old["address"]}
    if not is_bits:
        _word_fields(new, old, filename, key)
    ha: dict[str, Any] = {"platform": platform}
    _platform_fields(new, ha, old, is_bits, filename, key)
    if not is_bits:
        _fold_scaling(new, filename, key)
    if "mask" in new and platform in WRITABLE_PLATFORMS:
        # The old integration reads the register, replaces the field and writes
        # it back; it does so for a single register only.
        if old.get("size", 1) != 1:
            raise SkipEntity("a writable bit field over several registers cannot be written")
        new["read_modify_write"] = True

    if old.get("max_change") is not None:
        new["max_change"] = old["max_change"]
    if old.get("never_resets"):
        new["never_resets"] = True
    if old.get("scan_interval") is not None:
        new["scan_interval"] = old["scan_interval"]

    _ha_fields(ha, old, filename, key)
    new["ha"] = ha
    return new


def convert_device(doc: dict[str, Any], filename: str) -> dict[str, Any]:
    device_old = doc.get("device") or {}
    device: dict[str, Any] = {
        "manufacturer": device_old.get("manufacturer", "Unknown"),
        "model": device_old.get("model", "Unknown"),
    }
    if device_old.get("max_register_read") is not None:
        device["max_register_read"] = device_old["max_register_read"]

    seen: set[str] = set()
    sections: dict[str, dict[str, Any]] = {}
    for old_section, new_section in SECTION_TO_TABLE.items():
        block = doc.get(old_section)
        if not isinstance(block, dict):
            continue
        for key, old in block.items():
            if not isinstance(old, dict):
                warn(filename, f"{key}: not a mapping, skipped")
                continue
            if key in seen or key in RESERVED_ENTITY_KEYS:
                renamed = f"{key}_{new_section}"
                while renamed in seen:
                    renamed += "_"
                reason = (
                    "duplicate entity key across sections" if key in seen
                    else "a name templates use themselves"
                )
                warn(filename, f"{key}: {reason}, renamed to {renamed}")
                key = renamed
            seen.add(key)
            try:
                sections.setdefault(new_section, {})[key] = convert_entity(
                    key, old, old_section, filename
                )
            except KeyError as err:
                warn(filename, f"{key}: missing required key {err}, skipped")
            except SkipEntity as err:
                warn(filename, f"{key}: {err}, skipped")

    return {"device": device, **sections}


def parse(data: bytes) -> Any:
    """The YAML document of an upstream device file."""
    try:
        return yaml.safe_load(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, yaml.YAMLError) as err:
        raise ConvertError(f"not readable as YAML: {one_line(str(err))}") from err


def convert(doc: Any, filename: str = "device.yaml") -> Conversion:
    """Convert one parsed upstream device file. Raises ConvertError when it is
    not an old-format device file or nothing in it can be converted."""
    if not isinstance(doc, dict):
        raise ConvertError("not a YAML mapping")
    if not (set(doc) & set(SECTION_TO_TABLE)):
        raise ConvertError("no old-format sections found (already converted?)")
    notes: list[str] = []
    token = _NOTES.set(notes)
    try:
        data = convert_device(doc, filename)
    finally:
        _NOTES.reset(token)
    # An import is a conversion nobody here has run against the hardware.
    device: dict[str, Any] = {}
    for key, value in data["device"].items():
        device[key] = value
        if key == "model":
            device["untested"] = True
    data["device"] = device

    entities = [e for table in SECTION_TO_TABLE.values() for e in (data.get(table) or {}).values()]
    if not entities:
        raise ConvertError("nothing in the file can be converted")
    registers = sum(
        len(block) for name in SECTION_TO_TABLE if isinstance(block := doc.get(name), dict)
    )
    platforms: dict[str, int] = {}
    for entity in entities:
        platform = entity["ha"]["platform"]
        platforms[platform] = platforms.get(platform, 0) + 1
    problems = []
    for note in notes:
        register, sep, reason = note.partition(": ")
        if not sep:
            register, reason = "-", note
        problems.append(
            Problem(one_line(str(register)), one_line(reason), reason.rstrip().endswith("skipped"))
        )
    return Conversion(
        filename=filename_for(filename),
        manufacturer=one_line(str(device["manufacturer"])),
        model=one_line(str(device["model"])),
        data=data,
        entities=len(entities),
        registers=registers,
        skipped=sum(1 for p in problems if p.skipped),
        platforms=dict(sorted(platforms.items())),
        notes=[f"{p.register}: {p.reason}" for p in problems],
        problems=problems,
    )


def filename_for(source: str) -> str:
    """The device file an upstream file is saved as when no sources folder
    claims it: mlg-<name>.yaml."""
    stem = source.rsplit("/", 1)[-1]
    for suffix in (_YAML, ".yml"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
    return f"{FILE_PREFIX}{slug(stem, '-') or 'device'}"[:120] + _YAML


IMPORTER = Importer(
    key="modbus_local_gateway",
    tag="mlg",
    title="modbus_local_gateway",
    url=URL,
    suffixes=(_YAML, ".yml"),
    parse=parse,
    convert=convert,
    file_id=lambda _folder, name: name,
    caution=(
        "check the device's manual before writing to it: the file was converted",
        "automatically from a community file of another integration.",
    ),
)
