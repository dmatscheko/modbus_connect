"""The online mbmap library: fetch its index, fetch and convert one map, and save
the result as a device file in the user's own folder.

Only the config flow uses this, and only when the user asks for it; the
integration itself never needs the network. The conversion lives in
:mod:`.mbmap`.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import USER_CONFIG_DIR
from .loader import _UniqueKeyLoader
from .mbmap import (
    CatalogEntry,
    Conversion,
    MbmapError,
    convert,
    file_header,
    parse_index,
    render_yaml,
    with_default_groups,
)
from .schema import DeviceSchemaError, parse_device

_LOGGER = logging.getLogger(__name__)

_RAW_BASE = "https://raw.githubusercontent.com/nobrega8/mbmap-library/main/"
INDEX_URL = f"{_RAW_BASE}index.json"

_TIMEOUT = aiohttp.ClientTimeout(total=30)
_MAX_INDEX_BYTES = 8 * 1024 * 1024
_MAX_MAP_BYTES = 32 * 1024 * 1024



class LibraryError(Exception):
    """A step of the import failed; ``key`` is the config-flow error to show."""

    def __init__(self, key: str, detail: str) -> None:
        super().__init__(detail)
        self.key = key


async def _download(hass: HomeAssistant, url: str, limit: int, error_key: str) -> bytes:
    session = async_get_clientsession(hass)
    try:
        async with session.get(url, timeout=_TIMEOUT) as response:
            response.raise_for_status()
            data = await response.read()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise LibraryError(error_key, f"{url}: {err}") from err
    if len(data) > limit:
        raise LibraryError(error_key, f"{url}: larger than {limit} bytes")
    return bytes(data)


def _parse_index(data: bytes) -> list[CatalogEntry]:
    return parse_index(json.loads(data.decode("utf-8-sig")))


async def async_fetch_index(hass: HomeAssistant) -> list[CatalogEntry]:
    """The library's list of maps. Raises LibraryError('mbmap_unavailable')."""
    data = await _download(hass, INDEX_URL, _MAX_INDEX_BYTES, "mbmap_unavailable")
    try:
        return await hass.async_add_executor_job(_parse_index, data)
    except (ValueError, MbmapError) as err:
        raise LibraryError("mbmap_unavailable", f"{INDEX_URL}: {err}") from err


def _convert(data: bytes, entry: CatalogEntry) -> Conversion:
    """Parse, convert and validate one downloaded map. Runs in the executor."""
    if hashlib.sha256(data).hexdigest() != entry.sha256:
        # The index and the map are two downloads; the library may have changed
        # between them. Either way this is not the file the index describes.
        raise LibraryError("mbmap_download_failed", f"{entry.path}: checksum mismatch")
    try:
        conversion = convert(json.loads(data.decode("utf-8-sig")))
        conversion.filename = entry.filename
        conversion.status = entry.status  # the index is what the user was shown
        _validate(render_yaml(conversion.data, []), conversion.filename)
    except (ValueError, MbmapError, DeviceSchemaError) as err:
        raise LibraryError("mbmap_invalid", f"{entry.path}: {err}") from err
    return conversion


def _validate(text: str, filename: str) -> None:
    """Load the text the way the integration will, so what is saved is loadable."""
    parse_device(yaml.load(text, Loader=_UniqueKeyLoader), filename)


async def async_fetch_conversion(hass: HomeAssistant, entry: CatalogEntry) -> Conversion:
    """Download one map, check it against the index and convert it. Raises
    LibraryError('mbmap_download_failed' or 'mbmap_invalid')."""
    data = await _download(
        hass, f"{_RAW_BASE}{entry.path}", _MAX_MAP_BYTES, "mbmap_download_failed"
    )
    try:
        return await hass.async_add_executor_job(_convert, data, entry)
    except LibraryError as err:
        _LOGGER.warning("mbmap import failed: %s", err)
        raise


def user_file_path(hass: HomeAssistant, filename: str) -> Path:
    """Where a device file of the user lives: <config>/modbus_connect/<filename>."""
    return Path(hass.config.config_dir) / USER_CONFIG_DIR / filename


def _save(path: Path, conversion: Conversion, entry: CatalogEntry, groups: list[str]) -> bool:
    """Write the device file; True when an older file of that name was kept as
    ``<name>.bak`` (it may hold the user's edits). Runs in the executor."""
    data: dict[str, Any] = with_default_groups(conversion, groups)
    text = render_yaml(data, file_header(conversion, entry.path, str(path)))
    _validate(text, path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    replaced = path.exists()
    if replaced:
        path.replace(path.with_name(f"{path.name}.bak"))
    path.write_text(text, encoding="utf-8")
    return replaced


async def async_save(
    hass: HomeAssistant, conversion: Conversion, entry: CatalogEntry, groups: list[str]
) -> Path:
    """Save the converted map as a device file of the user and return its path.
    Raises LibraryError('mbmap_save_failed')."""
    path = user_file_path(hass, conversion.filename)
    try:
        await hass.async_add_executor_job(_save, path, conversion, entry, groups)
    except (OSError, DeviceSchemaError) as err:
        raise LibraryError("mbmap_save_failed", f"{path}: {err}") from err
    return path
