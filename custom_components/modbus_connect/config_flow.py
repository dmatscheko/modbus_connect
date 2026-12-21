"""Config and options flow."""

from __future__ import annotations

# voluptuous's API-compatible successor, which Home Assistant types its flow
# schemas against since 2026.10.
import logging
import re
from typing import Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import codec
from .client import (
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    async_probe,
    async_probe_device,
    async_probe_serial,
    async_probe_serial_device,
    async_read_device,
    async_read_serial_device,
)
from .const import (
    BAUDRATE_OPTIONS,
    BYTESIZE_OPTIONS,
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_FILENAME,
    CONF_FRAMER,
    CONF_PARITY,
    CONF_PREFIX,
    CONF_SERIAL_PORT,
    CONF_SLAVE_ID,
    CONF_STOPBITS,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SLAVE_ID,
    DOMAIN,
    FRAMER_OPTIONS,
    FRAMER_SOCKET,
    MODBUS_ID_MAX,
    MODBUS_ID_MIN,
    OPTION_ENABLED_GROUPS,
    OPTION_MIN_SCAN_INTERVAL,
    OPTION_SHOW_ALL,
    PARITY_OPTIONS,
    STOPBITS_OPTIONS,
)
from .coordinator import resolve_scan_intervals
from .importers.base import BUNDLED_DIR, CatalogEntry, one_line
from .importers.library import (
    LIBRARIES,
    Import,
    LibraryError,
    async_build_local,
    async_fetch_catalog,
    async_fetch_import,
    async_save,
    local_slugs,
    summary,
    user_dir,
)
from .loader import async_list_devices, async_load_device, device_source
from .models import DeviceDef, Span, base_language, derive_name, is_whole
from .schema import DeviceSchemaError

_LOGGER = logging.getLogger(__name__)

# The device picker's extra choices that import a device instead of naming a
# file (no device file is called like these: their names end in .yaml): one per
# online source, and one for the user's own sources folders.
LOCAL_CHOICE = "<own sources>"
MBMAP_CHOICE = "<mbmap library>"
MLG_CHOICE = "<modbus_local_gateway>"
IMPORT_CHOICES = {MBMAP_CHOICE: "mbmap", MLG_CHOICE: "modbus_local_gateway"}
# Their labels, in the languages the integration ships (the picker's choices
# are data, not translation keys).
_CHOICE_LABELS = {
    MBMAP_CHOICE: {
        "en": "More devices: import from the mbmap library (online) …",
        "de": "Weitere Geräte: aus der mbmap-Bibliothek importieren (online) …",
    },
    MLG_CHOICE: {
        "en": "More devices: import from modbus_local_gateway (online) …",
        "de": "Weitere Geräte: aus modbus_local_gateway importieren (online) …",
    },
    LOCAL_CHOICE: {
        "en": "Build a device file from your own sources folder …",
        "de": "Gerätedatei aus eigenem sources-Ordner erzeugen …",
    },
}
# How many converter notes the import summary shows before it points to the file.
_MAX_SUMMARY_NOTES = 8
# Every ASCII punctuation character: Markdown lets each be escaped with a
# backslash, and escaping all of them leaves no markup, HTML or automatic link
# (www.…, a@b) in text that comes from an import.
_MARKDOWN = re.compile(r"[!-/:-@\[-`{-~]")

CONF_IMPORT_VENDOR = "vendor"
CONF_IMPORT_FILE = "file"
CONF_IMPORT_SLUG = "slug"
CONF_IMPORT_GROUPS = "groups"


def _device_schema(
    devices: dict[str, tuple[str, str, bool]],
    defaults: dict[str, Any] | None = None,
    extra: dict[str, str] | None = None,
) -> vol.Schema:
    """The device picker: first the ``extra`` choices (value -> label; the
    imports, setup only, not reconfigure), then the tested device files, then
    the untested ones, each by manufacturer and model."""
    defaults = defaults or {}
    choices = dict(extra or {})
    choices.update(
        (name, f"{manufacturer} {model}".strip())
        for name, (manufacturer, model, _untested) in sorted(
            devices.items(), key=lambda kv: (kv[1][2], kv[1][0], kv[1][1])
        )
    )
    default_file = defaults.get(CONF_FILENAME)
    return vol.Schema(
        {
            vol.Required(
                CONF_FILENAME,
                default=default_file if default_file in choices else vol.UNDEFINED,
            ): vol.In(choices),
            vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
        }
    )


def _file_connection(device: DeviceDef) -> dict[str, Any]:
    """The factory connection settings of a device file (device.connection) as
    prefill for the connection forms; only values those forms offer."""
    out: dict[str, Any] = {}
    if device.modbus_id is not None:  # 0 is a valid file default
        out[CONF_SLAVE_ID] = device.modbus_id
    if device.port is not None:
        out[CONF_PORT] = device.port
    if str(device.baudrate) in BAUDRATE_OPTIONS:
        out[CONF_BAUDRATE] = device.baudrate
    for value, target in (
        (device.parity, CONF_PARITY),
        (device.bytesize, CONF_BYTESIZE),
        (device.stopbits, CONF_STOPBITS),
    ):
        if value is not None:
            out[target] = value
    return out


# The most registers with a reference that are read when a device is set up.
_MAX_REFERENCE_READS = 4
# One register that holds something else than its reference, as a line of the
# dialog, in the languages the integration ships.
_MISMATCH_LINE = {
    "en": "- {name} ({table} {address}): expected {expected}, found {found}",
    "de": "- {name} ({table} {address}): erwartet {expected}, gefunden {found}",
}


# What a device file's device.connection.protocol says about the device's own
# ports, as a line under the question for the connection type. In the languages
# the integration ships; "tcp+rtu" leaves both ways open and needs no line.
_PROTOCOL_HINTS = {
    "rtu": {
        "en": "According to its device file it has a serial port (RS-485/RS-232) only: "
        "connect it to a serial adapter here, or to a gateway in the network.",
        "de": "Laut Gerätedatei hat es nur einen seriellen Anschluss (RS-485/RS-232): "
        "Schließe es hier an einen seriellen Adapter an oder an ein Gateway im Netzwerk.",
    },
    "tcp": {
        "en": "According to its device file it has a network port only (Modbus TCP).",
        "de": "Laut Gerätedatei hat es nur einen Netzwerkanschluss (Modbus TCP).",
    },
}


# What the step for an existing device file says about its version, compared
# with the one the source offers now.
_SOURCE_VERSION = {
    "same": {
        "en": "Your file was made from the version the source offers now{now}.",
        "de": "Deine Datei wurde aus der Version erstellt, die die Quelle jetzt anbietet{now}.",
    },
    "changed": {
        "en": "**The source has changed since your file was made:** your file is from "
        "{saved}, the source now offers {offered}. To get the new version, rename or delete "
        "your file and import the device again. Changes you made in your file are not "
        "taken over.",
        "de": "**Die Quelle hat sich geändert, seit deine Datei erstellt wurde:** Deine Datei "
        "stammt aus {saved}, die Quelle bietet jetzt {offered} an. Für die neue Version "
        "benenne deine Datei um oder lösche sie und importiere das Gerät noch einmal. "
        "Änderungen, die du in deiner Datei gemacht hast, werden nicht übernommen.",
    },
    "unknown": {
        "en": "Your file does not say which version of the source it was made from, so it "
        "cannot be compared with the one offered now{now}.",
        "de": "Deine Datei nennt nicht, aus welcher Version der Quelle sie erstellt wurde. "
        "Sie lässt sich deshalb nicht mit der jetzt angebotenen{now} vergleichen.",
    },
}
_INVALID_FILES = {
    "en": "Invalid device files:",
    "de": "Ungültige Gerätedateien:",
}

_REVISION = {
    "en": ("revision {n}", "another version"),
    "de": ("Revision {n}", "einer anderen Version"),
}


def _modbus_id_selector() -> vol.All[int]:
    """The Modbus unit-address (slave id) field, 0-255 — shared by the TCP and
    serial schemas so the range lives in one place (see const.MODBUS_ID_*)."""
    return vol.All(
        NumberSelector(
            NumberSelectorConfig(
                min=MODBUS_ID_MIN, max=MODBUS_ID_MAX, step=1, mode=NumberSelectorMode.BOX
            )
        ),
        vol.Coerce(int),
    )


def _connection_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Required(
                CONF_FRAMER, default=defaults.get(CONF_FRAMER, FRAMER_SOCKET)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=FRAMER_OPTIONS,
                    translation_key="framer",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_SLAVE_ID, default=defaults.get(CONF_SLAVE_ID, DEFAULT_SLAVE_ID)
            ): _modbus_id_selector(),
            vol.Optional(CONF_PREFIX, default=defaults.get(CONF_PREFIX, "")): str,
        }
    )


def _serial_schema(defaults: dict[str, Any], ports: list[str]) -> vol.Schema:
    current = defaults.get(CONF_SERIAL_PORT)
    if current and current not in ports:
        ports = [current, *ports]  # keep a configured-but-unplugged port pickable
    return vol.Schema(
        {
            vol.Required(
                CONF_SERIAL_PORT, default=current if current else vol.UNDEFINED
            ): SelectSelector(
                SelectSelectorConfig(
                    options=ports, custom_value=True, mode=SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Required(
                CONF_BAUDRATE,
                default=str(defaults.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)),
            ): vol.All(
                SelectSelector(
                    SelectSelectorConfig(
                        options=BAUDRATE_OPTIONS,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Coerce(int),
                vol.Range(min=50, max=4_000_000),
            ),
            vol.Required(
                CONF_BYTESIZE, default=str(defaults.get(CONF_BYTESIZE, DEFAULT_BYTESIZE))
            ): vol.All(
                SelectSelector(
                    SelectSelectorConfig(
                        options=BYTESIZE_OPTIONS, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Coerce(int),
            ),
            vol.Required(
                # Stored data keeps pymodbus's uppercase form; the option values
                # are lowercase (valid translation keys), so map both ways.
                CONF_PARITY,
                default=str(defaults.get(CONF_PARITY, DEFAULT_PARITY)).lower(),
            ): vol.All(
                SelectSelector(
                    SelectSelectorConfig(
                        options=PARITY_OPTIONS,
                        translation_key="parity",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Upper,
            ),
            vol.Required(
                CONF_STOPBITS, default=str(defaults.get(CONF_STOPBITS, DEFAULT_STOPBITS))
            ): vol.All(
                SelectSelector(
                    SelectSelectorConfig(
                        options=STOPBITS_OPTIONS, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Coerce(int),
            ),
            vol.Required(
                CONF_SLAVE_ID, default=defaults.get(CONF_SLAVE_ID, DEFAULT_SLAVE_ID)
            ): _modbus_id_selector(),
            vol.Optional(CONF_PREFIX, default=defaults.get(CONF_PREFIX, "")): str,
        }
    )


def _list_serial_ports() -> list[str]:
    """Detected serial devices for the port dropdown (custom paths stay typable).

    Runs in the executor: pyserial (a Home Assistant core dependency since
    2026.11, hence not in the manifest) enumerates the ports synchronously.
    """
    from serial.tools import list_ports

    return sorted(port.device for port in list_ports.comports())


def _unique_id(connection: dict[str, Any]) -> str:
    # Hostnames are case-insensitive; normalize so "GW" and "gw" don't create
    # two entries for the same device.
    host = str(connection[CONF_HOST]).strip().lower()
    return f"{host}:{connection[CONF_PORT]}:{connection[CONF_SLAVE_ID]}"


def _serial_unique_id(connection: dict[str, Any]) -> str:
    # Device paths are case-sensitive on Linux; only whitespace is normalized
    # (which async_step_serial already stripped).
    return f"{connection[CONF_SERIAL_PORT]}:{connection[CONF_SLAVE_ID]}"


def _probe_span(device: DeviceDef) -> Span | None:
    """The smallest register span the device file polls — the cheapest real
    read that proves a device with the entered Modbus ID answers."""
    readers = [e for e in device.entities if e.polls]
    if not readers:
        return None
    return min(readers, key=lambda e: (e.count, e.address)).span


class ModbusConnectConfigFlow(ConfigFlow, domain=DOMAIN):
    """Device file + name, then the connection type (network gateway or serial
    port), then that connection's form; reconfigure walks the same steps."""

    VERSION = 1

    def __init__(self) -> None:
        self._filename: str = ""
        self._name: str = ""
        self._device: DeviceDef | None = None
        # A connection that was validated, and what the device check found on it.
        self._checked: tuple[dict[str, Any], ConfigEntry | None] = ({}, None)
        self._mismatches: list[str] = []
        self._devices: dict[str, tuple[str, str, bool]] | None = None
        self._load_errors: dict[str, str] = {}
        # An import (setup only): the source, its list, the chosen vendor, and
        # the import itself until it is saved.
        self._import_key: str = ""
        self._catalog: list[CatalogEntry] | None = None
        self._import_vendor: str = ""
        self._import_entry: CatalogEntry | None = None
        self._import: Import | None = None

    async def _list_devices(self) -> dict[str, tuple[str, str, bool]]:
        """Manufacturer/model per device file for the picker, read fast (the
        ``device:`` block only, not the entity map — see async_list_devices). The
        chosen file is loaded in full on selection. Cached across this flow's steps.
        """
        if self._devices is None:
            self._devices, self._load_errors = await async_list_devices(self.hass)
        return self._devices

    @property
    def _failed_note(self) -> str:
        """Markdown note listing the invalid device files, those left out of the
        list and a picked one; "" when there are none."""
        if not self._load_errors:
            return ""
        lines = "\n".join(f"- {error}" for error in self._load_errors.values())
        language = base_language(self.hass.config.language)
        heading = _INVALID_FILES.get(language, _INVALID_FILES["en"])
        return f"\n\n**{heading}**\n{lines}"

    @property
    def _title(self) -> str:
        assert self._device is not None
        return self._name or f"{self._device.manufacturer} {self._device.model}"

    async def _store_device_choice(self, user_input: dict[str, Any]) -> str | None:
        """Record the picked file and load it **in full** (the picker read only its
        manufacturer/model). Returns None on success, or an error key to re-show the
        picker with — a file can be valid down to its ``device:`` block yet invalid
        below it (only built-in files are guaranteed valid; user files may not be).
        """
        self._filename = user_input[CONF_FILENAME]
        self._name = (user_input.get(CONF_NAME) or "").strip()
        try:
            self._device = await async_load_device(self.hass, self._filename)
        except DeviceSchemaError as err:
            message = " ".join(str(err).split())
            _LOGGER.warning("Device file %s could not be loaded: %s", self._filename, message)
            self._load_errors[self._filename] = (
                message if message.startswith(self._filename) else f"{self._filename}: {message}"
            )
            return "invalid_device_file"
        return None

    def _connection_defaults(self, entry: ConfigEntry | None = None) -> dict[str, Any]:
        """Prefill for a connection form: the chosen device file's defaults, or on
        reconfigure the entry's current data (with a missing prefix filled in)."""
        assert self._device is not None
        prefix = self._device.prefix or self._title
        # The device file names the device's factory settings.
        from_file = _file_connection(self._device)
        if entry is None:
            return {CONF_SLAVE_ID: DEFAULT_SLAVE_ID, **from_file, CONF_PREFIX: prefix}
        # On reconfigure the entry's own values come first; the file fills in
        # what the entry does not have (a change from network to serial).
        return {
            **from_file,
            **dict(entry.data),
            **({} if entry.data.get(CONF_PREFIX) else {CONF_PREFIX: prefix}),
        }

    def _connection_type_placeholders(self) -> dict[str, str]:
        """The device's name, and what its file says about its ports."""
        hints = _PROTOCOL_HINTS.get((self._device.protocol if self._device else None) or "")
        hint = ""
        if hints:
            language = base_language(self.hass.config.language)
            hint = "\n\n" + hints.get(language, hints["en"])
        return {"device": self._title, "hint": hint}

    async def _connection_step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
        *,
        serial: bool,
        entry: ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        """One connection form — TCP gateway or serial port, fresh or reconfigure
        (``entry``): validate the input against the chosen device, then create or
        update the entry; otherwise (re-)show the form."""
        errors: dict[str, str] = {}
        if user_input is not None:
            target = CONF_SERIAL_PORT if serial else CONF_HOST
            user_input[target] = user_input[target].strip()
            await self.async_set_unique_id(
                (_serial_unique_id if serial else _unique_id)(user_input)
            )
            if entry is None or self.unique_id != entry.unique_id:
                self._abort_if_unique_id_configured()
            validate = self._validate_serial if serial else self._validate_connection
            error = await validate(user_input)
            if error is None:
                self._checked = (user_input, entry)
                self._mismatches = await self._check_device(user_input, serial)
                if self._mismatches:
                    return await self.async_step_device_check()
                return self._finish(user_input, entry)
            errors["base"] = error
        defaults = user_input or self._connection_defaults(entry)
        if serial:
            ports = await self.hass.async_add_executor_job(_list_serial_ports)
            schema = _serial_schema(defaults, ports)
        else:
            schema = _connection_schema(defaults)
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            description_placeholders={"device": self._title},
            errors=errors,
        )

    def _finish(self, connection: dict[str, Any], entry: ConfigEntry | None) -> ConfigFlowResult:
        """Create the entry, or on reconfigure update it."""
        if entry is None:
            return self.async_create_entry(title=self._title, data=self._entry_data(connection))
        return self._finish_reconfigure(entry, connection)

    async def _check_device(self, connection: dict[str, Any], serial: bool) -> list[str]:
        """Read the registers the device file gives a ``reference`` for, and
        name each that holds something else: one line per register, ready for
        the dialog. A register that cannot be read says nothing."""
        assert self._device is not None
        known = [e for e in self._device.entities if e.reference][:_MAX_REFERENCE_READS]
        if not known:
            return []
        spans = [e.span for e in known]
        if serial:
            values = await async_read_serial_device(
                connection[CONF_SERIAL_PORT],
                connection[CONF_SLAVE_ID],
                spans,
                baudrate=connection[CONF_BAUDRATE],
                bytesize=connection[CONF_BYTESIZE],
                parity=connection[CONF_PARITY],
                stopbits=connection[CONF_STOPBITS],
            )
        else:
            values = await async_read_device(
                connection[CONF_HOST],
                connection[CONF_PORT],
                connection[CONF_SLAVE_ID],
                spans,
                framer=connection.get(CONF_FRAMER, FRAMER_SOCKET),
            )
        language = base_language(self.hass.config.language)
        line = _MISMATCH_LINE.get(language, _MISMATCH_LINE["en"])
        lines = []
        for entity, raw in zip(known, values, strict=True):
            found = None if raw is None else codec.decode_raw(entity, raw)
            if found is None or codec.matches_reference(entity, found):
                continue
            _LOGGER.warning(
                "%s: %s@%s holds %r, the device file expects %r",
                self._filename, entity.table, entity.address, found, entity.reference,
            )
            lines.append(
                line.format(
                    name=self._plain(str(entity.ha.get("name") or derive_name(entity.key))),
                    table=entity.table,
                    address=entity.address,
                    expected=" / ".join(self._shown(v) for v in entity.reference[:6])
                    + (" / …" if len(entity.reference) > 6 else ""),
                    found=self._shown(found),
                )
            )
        return lines

    def _shown(self, value: object) -> str:
        """A raw register value for the dialog: an integer also in hex, text of
        the device or the file as plain text."""
        if isinstance(value, str):
            return self._plain(value)
        if is_whole(value) and value > 9:
            return f"{value} (0x{value:X})"
        return str(value)

    async def async_step_device_check(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The device answered, but not with what the device file expects of a
        device it fits. The user is told, and decides."""
        if user_input is not None:
            return self._finish(*self._checked)
        return self.async_show_form(
            step_id="device_check",
            data_schema=vol.Schema({}),
            description_placeholders={
                "device": self._title,
                "mismatches": "\n".join(self._mismatches),
            },
        )

    def _entry_data(self, connection: dict[str, Any]) -> dict[str, Any]:
        return {
            CONF_FILENAME: self._filename,
            CONF_NAME: self._name,
            **connection,
        }

    async def _validate_connection(self, connection: dict[str, Any]) -> str | None:
        """Probe the gateway and the device itself; an error key, or None if OK.

        Reads one small span from the chosen device file, so a wrong Modbus ID
        fails here with a pointed message instead of setting up an entry whose
        entities are all unavailable. A file that never polls (only buttons /
        write-only registers) falls back to the plain TCP probe.
        """
        assert self._device is not None
        span = _probe_span(self._device)
        if span is None:
            ok = await async_probe(connection[CONF_HOST], connection[CONF_PORT])
            return None if ok else "cannot_connect"
        return await async_probe_device(
            connection[CONF_HOST],
            connection[CONF_PORT],
            connection[CONF_SLAVE_ID],
            span,
            framer=connection.get(CONF_FRAMER, FRAMER_SOCKET),
        )

    async def _validate_serial(self, connection: dict[str, Any]) -> str | None:
        """Serial twin of :meth:`_validate_connection`."""
        assert self._device is not None
        span = _probe_span(self._device)
        line = {
            "baudrate": connection[CONF_BAUDRATE],
            "bytesize": connection[CONF_BYTESIZE],
            "parity": connection[CONF_PARITY],
            "stopbits": connection[CONF_STOPBITS],
        }
        if span is None:
            ok = await async_probe_serial(connection[CONF_SERIAL_PORT], **line)
            return None if ok else "cannot_connect"
        return await async_probe_serial_device(
            connection[CONF_SERIAL_PORT], connection[CONF_SLAVE_ID], span, **line
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        devices = await self._list_devices()
        if not devices:
            return self.async_abort(reason="no_device_files")

        errors: dict[str, str] = {}
        choice = user_input[CONF_FILENAME] if user_input is not None else None
        if choice in IMPORT_CHOICES or choice == LOCAL_CHOICE:
            assert user_input is not None
            self._name = (user_input.get(CONF_NAME) or "").strip()
            if choice == LOCAL_CHOICE:
                return await self.async_step_import_local()
            self._import_key = IMPORT_CHOICES[choice]
            try:
                self._catalog = await async_fetch_catalog(self.hass, self._import_key)
            except LibraryError as err:
                errors["base"] = err.key
            else:
                if any(entry.vendor for entry in self._catalog):
                    return await self.async_step_import_vendor()
                self._import_vendor = ""
                return await self.async_step_import_file()
        elif user_input is not None:
            error = await self._store_device_choice(user_input)
            if error is None:
                return await self.async_step_connection_type()
            errors["base"] = error

        language = base_language(self.hass.config.language)
        # Building from own sources is offered only to someone who has such a folder.
        own = await self.hass.async_add_executor_job(local_slugs, self.hass)
        extra = {
            value: labels.get(language, labels["en"])
            for value, labels in _CHOICE_LABELS.items()
            if value != LOCAL_CHOICE or own
        }
        return self.async_show_form(
            step_id="user",
            data_schema=_device_schema(devices, user_input, extra),
            description_placeholders={"failed": self._failed_note},
            errors=errors,
        )

    # --- imports: online sources and the user's own sources folders ------------

    @staticmethod
    def _plain(text: str) -> str:
        """Text of an import for a dialog description, which the frontend
        renders as Markdown: on one line, nothing in it taken as markup (no
        link, image, emphasis or HTML)."""
        return _MARKDOWN.sub(r"\\\g<0>", one_line(text))

    def _source_placeholders(self) -> dict[str, str]:
        importer = LIBRARIES[self._import_key].importer
        return {"source": importer.title, "url": importer.url}

    async def async_step_import_vendor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the manufacturer: a source may hold too many files for one list."""
        assert self._catalog is not None
        counts: dict[str, int] = {}
        for entry in self._catalog:
            counts[entry.vendor] = counts.get(entry.vendor, 0) + 1
        if user_input is not None and user_input[CONF_IMPORT_VENDOR] in counts:
            self._import_vendor = user_input[CONF_IMPORT_VENDOR]
            return await self.async_step_import_file()
        options = [
            SelectOptionDict(value=vendor, label=f"{vendor} ({count})")
            for vendor, count in counts.items()
        ]
        return self.async_show_form(
            step_id="import_vendor",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_IMPORT_VENDOR): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN, sort=False
                        )
                    )
                }
            ),
            description_placeholders={
                "files": str(len(self._catalog)),
                "vendors": str(len(counts)),
                **self._source_placeholders(),
            },
        )

    async def async_step_import_file(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the model, then download and convert its file."""
        assert self._catalog is not None
        entries = {e.path: e for e in self._catalog if e.vendor == self._import_vendor}
        errors: dict[str, str] = {}
        if user_input is not None and user_input[CONF_IMPORT_FILE] in entries:
            entry = entries[user_input[CONF_IMPORT_FILE]]
            try:
                self._import = await async_fetch_import(self.hass, self._import_key, entry)
            except LibraryError as err:
                errors["base"] = err.key
            else:
                self._import_entry = entry
                return await self.async_step_import_save()
        options = [
            SelectOptionDict(
                value=entry.path,
                label=" · ".join(
                    part
                    for part in (
                        entry.model,
                        f"{entry.registers} registers" if entry.registers else "",
                        entry.status,
                    )
                    if part
                ),
            )
            for entry in entries.values()
        ]
        return self.async_show_form(
            step_id="import_file",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_IMPORT_FILE): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN, sort=False
                        )
                    )
                }
            ),
            description_placeholders={
                "vendor": self._plain(self._import_vendor) or "—",
                "files": str(len(entries)),
                **self._source_placeholders(),
            },
            errors=errors,
        )

    async def async_step_import_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one of the user's own sources folders and build its device file."""
        slugs = await self.hass.async_add_executor_job(local_slugs, self.hass)
        errors: dict[str, str] = {}
        if user_input is not None and user_input[CONF_IMPORT_SLUG] in slugs:
            try:
                self._import = await async_build_local(self.hass, user_input[CONF_IMPORT_SLUG])
            except LibraryError as err:
                errors["base"] = err.key
            else:
                self._import_key, self._import_entry = "local", None
                return await self.async_step_import_save()
        return self.async_show_form(
            step_id="import_local",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_IMPORT_SLUG): SelectSelector(
                        SelectSelectorConfig(
                            options=slugs, mode=SelectSelectorMode.DROPDOWN, sort=False
                        )
                    )
                }
            ),
            description_placeholders={
                "folder": str(user_dir(self.hass) / "sources"),
            },
            errors=errors,
        )

    async def async_step_import_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what the import became and where it is saved; then save it as a
        device file of the user and go on with it like with any other file. A
        file of that name that the user already has is never replaced: it is
        the one used (import_exists)."""
        assert self._import is not None
        pending = self._import
        errors: dict[str, str] = {}
        if user_input is None and await self.hass.async_add_executor_job(pending.path.exists):
            return await self.async_step_import_exists()
        if user_input is not None:
            try:
                await async_save(self.hass, pending, user_input.get(CONF_IMPORT_GROUPS, []))
            except LibraryError as err:
                if err.key == "import_exists":  # it appeared while the summary was open
                    return await self.async_step_import_exists()
                errors["base"] = err.key
            else:
                error = await self._store_device_choice(
                    {CONF_FILENAME: pending.filename, CONF_NAME: self._name}
                )
                if error is None:
                    return await self.async_step_connection_type()
                errors["base"] = error  # pragma: no cover - the file was validated

        return self.async_show_form(
            step_id="import_save",
            data_schema=vol.Schema(self._import_group_fields(pending)),
            description_placeholders=self._import_placeholders(pending),
            errors=errors,
        )

    @staticmethod
    def _import_group_fields(pending: Import) -> dict[Any, Any]:
        """The choice of the groups that start enabled. A file with rules of
        its own (an augment.yaml) brings its groups along, so it has none."""
        conversion = pending.conversion
        if conversion is None or not conversion.groups or pending.built.augmented:
            return {}
        return {
            vol.Optional(
                CONF_IMPORT_GROUPS, default=list(conversion.default_groups)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=g.key, label=f"{g.label} ({g.entities})")
                        for g in conversion.groups
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                    sort=False,
                )
            )
        }

    def _import_placeholders(self, pending: Import) -> dict[str, str]:
        """What the summary of an import says about it."""
        built = pending.built
        figures = summary(pending)
        notes = figures["notes"][:_MAX_SUMMARY_NOTES]
        if len(figures["notes"]) > len(notes):
            notes.append("…")
        device = built.ir.get("device") or {}
        if pending.key == "local":
            origin = f"sources/{pending.source}/"
        else:
            origin = f"{LIBRARIES[pending.key].importer.title}: {pending.source}"
        rules = "—"
        if built.augmented and built.slug:
            rules = f"sources/{built.slug}/augment.yaml"
        entry = self._import_entry
        return {
            "device": self._plain(f"{device.get('manufacturer', '')} {device.get('model', '')}"),
            "origin": self._plain(origin),
            "status": self._plain(entry.status) if entry and entry.status else "—",
            "rules": self._plain(rules),
            "registers": str(figures["registers"]),
            "entities": str(figures["entities"]),
            "skipped": str(figures["skipped"]),
            "platforms": ", ".join(f"{n} {p}" for p, n in figures["platforms"].items()),
            "notes": "".join(f"\n- {self._plain(note)}" for note in notes) or "\n- —",
            "path": str(pending.path),
            "bundled_dir": BUNDLED_DIR,
        }

    async def async_step_import_exists(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The user already has a device file of the import's name. It is left
        as it is (it may hold their edits) and the device is set up with it."""
        assert self._import is not None
        pending = self._import
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._store_device_choice(
                {CONF_FILENAME: pending.filename, CONF_NAME: self._name}
            )
            if error is None:
                return await self.async_step_connection_type()
            errors["base"] = error
        return self.async_show_form(
            step_id="import_exists",
            data_schema=vol.Schema({}),
            description_placeholders={
                "path": str(pending.path),
                "version": await self._source_version(pending),
                "failed": self._failed_note,
            },
            errors=errors,
        )

    async def _source_version(self, pending: Import) -> str:
        """Whether the user's file is from the version of the source that the
        import offers now: by the checksum where both have one, else by the
        revision."""
        conversion = pending.conversion
        if conversion is None:
            return ""  # the user's own sources folder has no versions
        saved = await self.hass.async_add_executor_job(device_source, pending.path)
        language = base_language(self.hass.config.language)
        revision, other = _REVISION.get(language, _REVISION["en"])

        def named(number: object) -> str:
            if is_whole(number):
                return revision.format(n=number)
            return other

        old_sum, old_rev = saved.get("checksum"), saved.get("revision")
        if isinstance(old_sum, str) and conversion.checksum:
            state = "same" if old_sum == conversion.checksum else "changed"
        elif is_whole(old_rev) and conversion.revision:
            state = "same" if old_rev == conversion.revision else "changed"
        else:
            state = "unknown"
        now = f" ({named(conversion.revision)})" if conversion.revision else ""
        texts = _SOURCE_VERSION[state]
        return "\n\n" + texts.get(language, texts["en"]).format(
            now=now, saved=named(saved.get("revision")), offered=named(conversion.revision)
        )

    async def async_step_connection_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How the device is reached: network gateway or local serial port."""
        return self.async_show_menu(
            step_id="connection_type",
            menu_options=["connection", "serial"],
            description_placeholders=self._connection_type_placeholders(),
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._connection_step("connection", user_input, serial=False)

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._connection_step("serial", user_input, serial=True)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change device file, name, and/or connection of an existing entry."""
        entry = self._get_reconfigure_entry()
        devices = await self._list_devices()
        if not devices:
            return self.async_abort(reason="no_device_files")

        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._store_device_choice(user_input)
            if error is None:
                return await self.async_step_reconfigure_connection_type()
            errors["base"] = error

        defaults = {
            CONF_FILENAME: entry.data.get(CONF_FILENAME),
            # Entries from before CONF_NAME existed kept the device name in
            # CONF_PREFIX. A stored blank name is the user's choice, not that.
            CONF_NAME: (
                entry.data[CONF_NAME]
                if CONF_NAME in entry.data
                else entry.data.get(CONF_PREFIX, "")
            ),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_device_schema(devices, user_input or defaults),
            description_placeholders={"failed": self._failed_note},
            errors=errors,
        )

    async def async_step_reconfigure_connection_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure_connection_type",
            menu_options=["reconfigure_connection", "reconfigure_serial"],
            description_placeholders=self._connection_type_placeholders(),
        )

    def _finish_reconfigure(
        self, entry: ConfigEntry, connection: dict[str, Any]
    ) -> ConfigFlowResult:
        kwargs: dict[str, Any] = {}
        if self._filename != entry.data.get(CONF_FILENAME):
            # A different device file has different groups; a stale
            # selection would hide every tagged entity, and the show-all
            # bypass belonged to the old file's groups just the same.
            kwargs["options"] = {
                k: v
                for k, v in entry.options.items()
                if k not in (OPTION_ENABLED_GROUPS, OPTION_SHOW_ALL)
            }
        changed = self.hass.config_entries.async_update_entry(
            entry,
            unique_id=self.unique_id,
            title=self._title,
            data=self._entry_data(connection),
            **kwargs,
        )
        # Exactly one reload: a loaded entry's update listener already reloads
        # on a change (__init__._async_options_updated). Reload here only when
        # it won't — nothing changed (still re-reads an edited device file), or
        # the entry never set up and so has no listener.
        if not (changed and entry.update_listeners):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    async def async_step_reconfigure_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._connection_step(
            "reconfigure_connection",
            user_input,
            serial=False,
            entry=self._get_reconfigure_entry(),
        )

    async def async_step_reconfigure_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._connection_step(
            "reconfigure_serial",
            user_input,
            serial=True,
            entry=self._get_reconfigure_entry(),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ModbusConnectOptionsFlow:
        return ModbusConnectOptionsFlow()


class ModbusConnectOptionsFlow(OptionsFlow):
    """Set the minimum poll interval (a floor the device file / entities sit above)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            # Merge: async_create_entry replaces the whole options dict, and
            # other keys (the group selection) must survive this form.
            return self.async_create_entry(
                data={**self.config_entry.options, **user_input}
            )
        current = self.config_entry.options.get(OPTION_MIN_SCAN_INTERVAL)
        if current is None:
            current = await self._device_default() or DEFAULT_SCAN_INTERVAL
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(OPTION_MIN_SCAN_INTERVAL, default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=86400)
                    )
                }
            ),
        )

    async def _device_default(self) -> int | None:
        """The device's current poll-interval floor, if the file still loads.

        Prefilling with this makes accepting the form without changes a no-op.
        """
        try:
            device = await async_load_device(
                self.hass, self.config_entry.data[CONF_FILENAME]
            )
        except DeviceSchemaError:
            return None
        return resolve_scan_intervals(device)[1]
