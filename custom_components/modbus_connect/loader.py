"""Discover and load device YAML files.

Built-in files live in ``device_configs/`` next to this module; users can add
their own (or override built-ins by using the same filename) in
``<ha_config>/modbus_connect/`` — that directory survives integration updates.
"""

from __future__ import annotations

import logging
from collections.abc import Hashable
from pathlib import Path
from typing import IO, Any

import yaml
from homeassistant.core import HomeAssistant

from .const import USER_CONFIG_DIR
from .models import DeviceDef, display_model
from .schema import DeviceSchemaError, make_localizer, parse_device

# The libyaml-backed loader is ~7x faster than the pure-Python one; parsing all
# built-in device files drops from ~200 ms to ~30 ms. Fall back when the C
# extension isn't built.
try:
    from yaml import CSafeLoader as _YamlLoader
except ImportError:  # pragma: no cover - depends on the libyaml build
    from yaml import SafeLoader as _YamlLoader  # type: ignore[assignment]

_LOGGER = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).parent / "device_configs"


class _UniqueKeyLoader(_YamlLoader):
    """Reject duplicate mapping keys.

    YAML silently keeps only the last duplicate, so an entity defined twice in
    the same section would validate cleanly while one definition is dropped —
    invisible to the author. Refuse with the key and line named instead.
    """

    def __init__(self, stream: str | IO[str]) -> None:
        super().__init__(stream)
        self._checked: set[yaml.Node] = set()

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        # Runs before a mapping is built and puts the entries of its merge keys
        # (``<<: *anchor``) in front of its own, for good, where an overridden
        # key is no mistake. So the check comes first, and once per mapping.
        if node not in self._checked:
            self._checked.add(node)
            self._refuse_duplicates(node)
        super().flatten_mapping(node)

    def _refuse_duplicates(self, node: yaml.MappingNode) -> None:
        seen: set[Any] = set()
        for key_node, _value in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {key!r}", key_node.start_mark
                    )
                seen.add(key)


def load_yaml(stream: str | IO[str]) -> Any:
    """Parse a device file, or a part of one. Raises yaml.YAMLError, also for
    what PyYAML itself lets through as a bare ValueError: an unquoted text that
    looks like a date or a number and is none (``2024-02-30``)."""
    try:
        return yaml.load(stream, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
    except UnicodeDecodeError:
        raise  # not a mistake in the YAML: the file cannot be read
    except ValueError as err:
        raise yaml.YAMLError(f"{err} (a text that looks like a date or number needs quotes)") from err


def _discover(hass: HomeAssistant) -> dict[str, Path]:
    """Map lowercase filename -> path; user files override built-ins."""
    files: dict[str, Path] = {}
    user_dir = Path(hass.config.config_dir) / USER_CONFIG_DIR
    for directory in (BUILTIN_DIR, user_dir):
        if directory.is_dir():
            for path in sorted(directory.glob("*.yaml")):
                files[path.name.lower()] = path
    return files


def _load_file(path: Path, filename: str, language: str = "en") -> DeviceDef:
    with path.open(encoding="utf-8") as fh:
        data = load_yaml(fh)
    return parse_device(data, filename=filename, language=language)


def _load_one(hass: HomeAssistant, filename: str) -> DeviceDef:
    """Discover and load a single device file. Runs entirely in one executor job."""
    path = _discover(hass).get(filename.lower())
    if path is None:
        raise DeviceSchemaError(f"device file '{filename}' not found")
    try:
        return _load_file(path, filename.lower(), hass.config.language)
    except yaml.YAMLError as err:
        raise DeviceSchemaError(f"{filename}: invalid YAML: {err}") from err
    except (OSError, UnicodeDecodeError) as err:
        # An unreadable file (or one not saved as UTF-8) must surface as a
        # config-entry error message, the same way _list_all reports it, not as
        # a raw traceback.
        raise DeviceSchemaError(f"{filename}: cannot read: {err}") from err


def _read_device_head(path: Path) -> str:
    """The YAML text from the top of a device file down to (excluding) the first
    section key after ``device:`` — the header comments plus the ``device:`` block,
    which is valid YAML on its own.

    Read lazily and stopped early: the picker needs only manufacturer/model, so a
    6000-line device file yields ~15 lines and its (large) entity map is never
    touched. Listing every device stays roughly O(number of files), not O(bytes).
    """
    lines: list[str] = []
    seen_device = False
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            # A section key sits in column 0 (entities/translations are indented,
            # comments start with '#'); the first one after device: ends the block.
            top_level_key = line[:1].isalpha() or line[:1] == "_"
            if seen_device and top_level_key and not line.startswith("device:"):
                break
            if line.startswith("device:"):
                seen_device = True
            lines.append(line)
    return "".join(lines)


def _model_translations(path: Path, model: str) -> dict[str, dict[str, str]]:
    """The entry of the file's ``translations:`` for its model, if it has one.

    Read like the head: the lines are only looked through, and nothing but the
    one entry is parsed as YAML (a catalog can have hundreds)."""
    entry: list[str] = []
    indent: int | None = None
    inside = False
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not inside:
                inside = line.startswith("translations:")
                continue
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            depth = len(line) - len(line.lstrip())
            if depth == 0:
                break
            indent = depth if indent is None else indent
            if depth <= indent:
                if entry:
                    break
                if model not in line:
                    continue
                found = _parsed_entry([line])
                # The key alone ("Model:") or with its texts ("Model: {en: ...}").
                if found is None or model in found:
                    entry.append(line)
            elif entry:
                entry.append(line)
    texts = (_parsed_entry(entry) or {}).get(model)
    if not isinstance(texts, dict):
        return {}
    return {model: {k: v for k, v in texts.items() if isinstance(k, str) and isinstance(v, str)}}


def _parsed_entry(lines: list[str]) -> dict[Any, Any] | None:
    """The lines as a YAML mapping, or None if they are not one on their own."""
    try:
        data = load_yaml("".join(lines))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def device_source(path: Path) -> dict[str, Any]:
    """``device.source`` of a device file: what an import says it was made from.
    Empty for a file without it, and for one that cannot be read."""
    try:
        data = load_yaml(_read_device_head(path))
    except (yaml.YAMLError, OSError, UnicodeDecodeError):
        return {}
    device = data.get("device") if isinstance(data, dict) else None
    source = device.get("source") if isinstance(device, dict) else None
    return source if isinstance(source, dict) else {}


def _device_label(path: Path, filename: str, language: str = "en") -> tuple[str, str, bool]:
    """``(manufacturer, model, untested)`` read from just the ``device:`` block — no entity
    parse, no schema validation (that happens on selection via async_load_device).
    The model is in ``language`` if the file translates it, and says so if the
    file declares itself ``untested`` (display_model).
    Raises DeviceSchemaError if the block is unreadable, or lacks either field or
    has something other than a text there (the file would fail when selected).
    """
    try:
        data = load_yaml(_read_device_head(path)) or {}
        # A file that is not a mapping at all (plain text, a list) has no device block.
        device = data.get("device") if isinstance(data, dict) else None
        if not isinstance(device, dict) or not all(
            isinstance(device.get(field), str) and device[field]
            for field in ("manufacturer", "model")
        ):
            raise DeviceSchemaError(
                f"{filename}: device.manufacturer and device.model are required, "
                "each a text (in quotes if it is a number)"
            )
        model = make_localizer(_model_translations(path, device["model"]), language)(
            device["model"]
        )
    except yaml.YAMLError as err:
        raise DeviceSchemaError(f"{filename}: invalid YAML: {' '.join(str(err).split())}") from err
    except (OSError, UnicodeDecodeError) as err:
        # One unreadable user file must not take the whole picker down.
        raise DeviceSchemaError(f"{filename}: cannot read: {err}") from err
    untested = device.get("untested") is True
    return device["manufacturer"], display_model(model, untested, language), untested


def _list_all(hass: HomeAssistant) -> tuple[dict[str, tuple[str, str, bool]], dict[str, str]]:
    """Discover every device file and read just its manufacturer/model, in one
    executor job. Returns filename -> (manufacturer, model, untested), plus filename -> reason
    for files whose ``device:`` block is missing/unreadable (kept out of the picker).
    """
    devices: dict[str, tuple[str, str, bool]] = {}
    errors: dict[str, str] = {}
    for name, path in _discover(hass).items():
        try:
            devices[name] = _device_label(path, name, hass.config.language)
        except DeviceSchemaError as err:
            _LOGGER.warning("Skipping device file %s: %s", path, err)
            errors[name] = str(err)
    return devices, errors


# First lines of the copy keep_untested makes.
_KEPT_NOTE = (
    "# Copied to this folder by Modbus Connect, because a device uses this untested\n"
    "# file: untested files are leaving the integration, and a file in this folder\n"
    "# stays. The copy is yours - edit it freely, an update never touches it. The\n"
    "# lines below say how the bundled file was made; they no longer apply here.\n"
)


def _keep_untested(hass: HomeAssistant, filename: str) -> Path | None:
    """Copy the bundled file ``filename`` to the user's folder if it declares
    itself untested; return the copy's path, or None when nothing was copied (a
    tested file, a file of the user's, no such file). Runs in the executor."""
    path = _discover(hass).get(filename.lower())
    if path is None or path.parent != BUILTIN_DIR:
        return None
    try:
        data = load_yaml(_read_device_head(path))
        device = data.get("device") if isinstance(data, dict) else None
        if not isinstance(device, dict) or device.get("untested") is not True:
            return None
        target = Path(hass.config.config_dir) / USER_CONFIG_DIR / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        text = _KEPT_NOTE + path.read_text(encoding="utf-8")
        # A file of the user's is never overwritten: "x" creates the file or
        # fails, whatever its name's case and whenever it appeared.
        try:
            with target.open("x", encoding="utf-8") as fh:
                fh.write(text)
        except FileExistsError:
            return None
        except OSError:
            # Created here a moment ago, and incomplete: it must not stay and
            # override the bundled file.
            target.unlink(missing_ok=True)
            raise
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        # The bundled file still loads; the next setup tries again.
        _LOGGER.warning("Could not copy the untested device file %s to the user's folder: %s", path, err)
        return None
    _LOGGER.info("Copied the untested device file %s to %s", path.name, target)
    return target


async def async_keep_untested(hass: HomeAssistant, filename: str) -> Path | None:
    """Make a bundled untested device file that an entry uses a file of the
    user's (same name, so it is the one loaded from now on): untested files do
    not stay bundled, and the entry must go on working without them."""
    return await hass.async_add_executor_job(_keep_untested, hass, filename)


async def async_load_device(hass: HomeAssistant, filename: str) -> DeviceDef:
    """Load one device definition by filename; raises DeviceSchemaError."""
    return await hass.async_add_executor_job(_load_one, hass, filename)


async def async_list_devices(
    hass: HomeAssistant,
) -> tuple[dict[str, tuple[str, str, bool]], dict[str, str]]:
    """Fast picker data: filename -> (manufacturer, model, untested), read from each file's
    ``device:`` block only — never its entity map. The full parse + validation of
    the chosen file happens on selection via :func:`async_load_device`.

    Also returns filename -> reason for files whose ``device:`` block could not be
    read, so the config flow can list them instead of dropping them silently. An
    entity-level error in an otherwise-listable file surfaces on selection instead.
    """
    return await hass.async_add_executor_job(_list_all, hass)
