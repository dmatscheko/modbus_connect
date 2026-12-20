"""The online sources of the importers, for the setup dialog: fetch the list of
a source, fetch and convert one file of it, and save the result as a device
file in the user's own folder.

Only the config flow uses this, and only when the user asks for it; the
integration itself never needs the network. The conversions live in the
importer modules, the way to a device file in :mod:`.base`.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import USER_CONFIG_DIR
from ..schema import DeviceSchemaError
from . import augment, mbmap, modbus_local_gateway
from .base import CatalogEntry, Conversion, ConvertError, Importer, one_line, to_device_file

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=30)
_MAX_INDEX_BYTES = 8 * 1024 * 1024
_MAX_FILE_BYTES = 32 * 1024 * 1024

_MBMAP_RAW = "https://raw.githubusercontent.com/nobrega8/mbmap-library/main/"
INDEX_URL = f"{_MBMAP_RAW}index.json"
_MLG_REPO = "timlaing/modbus_local_gateway"
MLG_TREE_URL = (
    f"https://api.github.com/repos/{_MLG_REPO}/git/trees/{modbus_local_gateway.REF}?recursive=1"
)
_MLG_RAW = (
    f"https://raw.githubusercontent.com/{_MLG_REPO}/{modbus_local_gateway.REF}/"
    f"{modbus_local_gateway.CONFIG_DIR}/"
)


class LibraryError(Exception):
    """A step of the import failed; ``key`` is the config-flow error to show."""

    def __init__(self, key: str, detail: str) -> None:
        super().__init__(detail)
        self.key = key


def _mbmap_catalog(data: bytes) -> list[CatalogEntry]:
    return mbmap.parse_index(json.loads(data.decode("utf-8-sig")))


def _mlg_catalog(data: bytes) -> list[CatalogEntry]:
    """The device files in the upstream repository's tree (GitHub's tree API)."""
    doc = json.loads(data.decode("utf-8-sig"))
    tree = doc.get("tree") if isinstance(doc, dict) else None
    if not isinstance(tree, list):
        raise ConvertError("the repository listing has no 'tree'")
    prefix = f"{modbus_local_gateway.CONFIG_DIR}/"
    entries = []
    for item in tree:
        path = item.get("path") if isinstance(item, dict) else None
        sha = item.get("sha") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path.startswith(prefix) or item.get("type") != "blob":
            continue
        name = path[len(prefix):]
        if "/" in name or not name.lower().endswith((".yaml", ".yml")) or name != one_line(name):
            continue
        entries.append(
            CatalogEntry(
                path=name,
                vendor="",
                model=name.rsplit(".", 1)[0],
                filename=modbus_local_gateway.filename_for(name),
                sha256=sha if isinstance(sha, str) else None,
            )
        )
    if not entries:
        raise ConvertError("the repository lists no device file")
    return sorted(entries, key=lambda e: e.model.lower())


def _sha256_ok(data: bytes, expected: str) -> bool:
    return hashlib.sha256(data).hexdigest() == expected


def _git_blob_ok(data: bytes, expected: str) -> bool:
    """GitHub's tree lists a file by its git blob id."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == expected


@dataclass(frozen=True)
class Library:
    """One online source: where its list and its files are, and how to read them."""

    importer: Importer
    catalog_url: str
    file_url: Callable[[str], str]
    parse_catalog: Callable[[bytes], list[CatalogEntry]]
    checksum_ok: Callable[[bytes, str], bool]


LIBRARIES: dict[str, Library] = {
    mbmap.IMPORTER.key: Library(
        mbmap.IMPORTER, INDEX_URL, lambda path: f"{_MBMAP_RAW}{path}", _mbmap_catalog, _sha256_ok
    ),
    modbus_local_gateway.IMPORTER.key: Library(
        modbus_local_gateway.IMPORTER,
        MLG_TREE_URL,
        lambda path: f"{_MLG_RAW}{quote(path)}",
        _mlg_catalog,
        _git_blob_ok,
    ),
}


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


async def async_fetch_catalog(hass: HomeAssistant, key: str) -> list[CatalogEntry]:
    """The list of a source's files. Raises LibraryError('import_unavailable')."""
    library = LIBRARIES[key]
    data = await _download(hass, library.catalog_url, _MAX_INDEX_BYTES, "import_unavailable")
    try:
        return await hass.async_add_executor_job(library.parse_catalog, data)
    except ValueError as err:  # ConvertError and JSON errors are ValueErrors
        raise LibraryError("import_unavailable", f"{library.catalog_url}: {err}") from err


def user_dir(hass: HomeAssistant) -> Path:
    """The user's folder of device files: <config>/modbus_connect/."""
    return Path(hass.config.config_dir) / USER_CONFIG_DIR


def user_sources(hass: HomeAssistant) -> augment.Sources:
    """The bundled sources, overridden folder by folder by the user's own in
    <config>/modbus_connect/sources/."""
    return augment.Sources(user=user_dir(hass) / augment.SOURCES_DIRNAME)


@dataclass
class Import:
    """One import, ready to be saved: the conversion and the device file built from it."""

    key: str
    source: str
    conversion: Conversion | None
    built: augment.Built
    path: Path

    @property
    def filename(self) -> str:
        return self.built.filename


def _build(
    hass_dir: Path, key: str, conversion: Conversion, source: str, groups: list[str] | None
) -> Import:
    sources = augment.Sources(user=hass_dir / augment.SOURCES_DIRNAME)
    built = to_device_file(
        conversion,
        LIBRARIES[key].importer,
        source,
        sources=sources,
        location=lambda filename: str(hass_dir / filename),
        groups=groups,
    )
    return Import(key, source, conversion, built, hass_dir / built.filename)


def _convert(hass_dir: Path, key: str, data: bytes, entry: CatalogEntry) -> Import:
    """Check, convert and build one downloaded file. Runs in the executor."""
    library = LIBRARIES[key]
    if entry.sha256 and not library.checksum_ok(data, entry.sha256):
        # The list and the file are two downloads; the source may have changed
        # between them. Either way this is not the file the list describes.
        raise LibraryError("import_download_failed", f"{entry.path}: checksum mismatch")
    try:
        conversion = library.importer.convert(library.importer.parse(data), entry.path)
        conversion.filename = entry.filename
        if entry.status:
            conversion.status = entry.status  # the list is what the user was shown
        return _build(hass_dir, key, conversion, entry.path, None)
    except (ValueError, KeyError, TypeError, DeviceSchemaError, yaml.YAMLError) as err:
        raise LibraryError("import_invalid", f"{entry.path}: {err}") from err


async def async_fetch_import(hass: HomeAssistant, key: str, entry: CatalogEntry) -> Import:
    """Download one file, check it against the list, convert it and build the
    device file. Raises LibraryError('import_download_failed' or 'import_invalid')."""
    library = LIBRARIES[key]
    data = await _download(
        hass, library.file_url(entry.path), _MAX_FILE_BYTES, "import_download_failed"
    )
    try:
        return await hass.async_add_executor_job(_convert, user_dir(hass), key, data, entry)
    except LibraryError as err:
        _LOGGER.warning("import from %s failed: %s", library.importer.title, err)
        raise


def local_slugs(hass: HomeAssistant) -> list[str]:
    """The user's own sources folders that hold a device.yaml."""
    sources = user_sources(hass)
    return [slug for slug in sources.owned_slugs() if sources.is_user(slug)]


def _build_local(hass_dir: Path, slug: str) -> Import:
    sources = augment.Sources(user=hass_dir / augment.SOURCES_DIRNAME)
    path = hass_dir / f"{slug}.yaml"
    header = "\n".join(
        [
            f"Generated from {hass_dir / augment.SOURCES_DIRNAME / slug} (device.yaml, and",
            "augment.yaml if there is one). To change it, edit those files and generate it",
            "again in the setup dialog - a change made here is lost then.",
            "",
            f"It belongs here: {path}",
            f"Do NOT move it into {augment.SOURCES_NOTE.rsplit('/', 1)[0]}/",
            "- that folder is replaced on every update, and the file would be deleted.",
        ]
    )
    try:
        built = augment.build(
            augment.owned_intermediate(slug, sources), slug, header=header, sources=sources
        )
    except (ValueError, KeyError, TypeError, OSError, DeviceSchemaError, yaml.YAMLError) as err:
        raise LibraryError("import_invalid", f"{slug}: {err}") from err
    return Import("local", slug, None, built, path)


async def async_build_local(hass: HomeAssistant, slug: str) -> Import:
    """Build the device file of one of the user's own sources folders. Raises
    LibraryError('import_invalid')."""
    try:
        return await hass.async_add_executor_job(_build_local, user_dir(hass), slug)
    except LibraryError as err:
        _LOGGER.warning("building %s from the user's sources failed: %s", slug, err)
        raise


def _rebuild(hass_dir: Path, pending: Import, groups: list[str]) -> Import:
    assert pending.conversion is not None
    return _build(hass_dir, pending.key, pending.conversion, pending.source, groups)


def backup_path(path: Path) -> Path:
    """Where the file at ``path`` is kept when an import takes its name: the
    first of ``<name>.bak``, ``<name>.bak2``, ``<name>.bak3`` … that does not
    exist, so that an older backup is never lost either. Reads the folder."""
    number = 1
    while True:
        backup = path.with_name(f"{path.name}.bak{number if number > 1 else ''}")
        if not backup.exists():
            return backup
        number += 1


def _save(pending: Import) -> Path | None:
    """Write the device file. Nothing of the user's is ever overwritten: an
    older file of that name (it may hold the user's edits) is first moved to a
    backup name that is free, and that path is returned. Runs in the executor."""
    path = pending.path
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        backup = backup_path(path)
        path.rename(backup)
    try:
        # "x": fails rather than overwrites, should a file have appeared meanwhile.
        with path.open("x", encoding="utf-8") as fh:
            fh.write(pending.built.text)
    except FileExistsError:
        raise
    except OSError:
        # Nothing was saved: drop the incomplete file and give the user's
        # file its name back.
        path.unlink(missing_ok=True)
        if backup is not None:
            backup.rename(path)
        raise
    return backup


async def async_save(hass: HomeAssistant, pending: Import, groups: list[str]) -> Path:
    """Save the import as a device file of the user and return its path. A
    choice of ``groups`` (an import without rules of its own only) sets which
    groups start enabled. Raises LibraryError('import_save_failed')."""
    try:
        if groups and pending.conversion is not None and not pending.built.augmented:
            pending = await hass.async_add_executor_job(_rebuild, user_dir(hass), pending, groups)
        backup = await hass.async_add_executor_job(_save, pending)
    except (OSError, ValueError, DeviceSchemaError) as err:
        raise LibraryError("import_save_failed", f"{pending.path}: {err}") from err
    if backup:
        _LOGGER.info("Replaced %s; the previous file is kept as %s", pending.path, backup.name)
    return pending.path


def summary(pending: Import) -> dict[str, Any]:
    """Figures of an import for the dialog."""
    built, conversion = pending.built, pending.conversion
    platforms = built.platforms()
    return {
        "entities": sum(platforms.values()),
        "platforms": platforms,
        "registers": conversion.registers if conversion else sum(built.counts().values()),
        "skipped": conversion.skipped if conversion else 0,
        "notes": [
            *(conversion.notes if conversion else []),
            *(f"rule matched nothing: {rule}" for rule in built.unmatched),
        ],
    }
