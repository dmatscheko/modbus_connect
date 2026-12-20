"""Config and options flow."""

from __future__ import annotations

# voluptuous's API-compatible successor, which Home Assistant types its flow
# schemas against since 2026.10.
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

from .client import (
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    async_probe,
    async_probe_device,
    async_probe_serial,
    async_probe_serial_device,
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
from .loader import async_list_devices, async_load_device
from .mbmap import BUNDLED_DIR, LIBRARY_URL, CatalogEntry, Conversion, one_line
from .mbmap_library import (
    LibraryError,
    async_fetch_conversion,
    async_fetch_index,
    async_save,
    user_file_path,
)
from .models import DeviceDef, Span
from .schema import DeviceSchemaError

# The device picker's extra choice that opens the online mbmap library instead of
# naming a file (no device file is called this: their names end in .yaml).
MBMAP_CHOICE = "<mbmap library>"
# Its label, in the languages the integration ships (the picker's choices are
# data, not translation keys).
_MBMAP_CHOICE_LABEL = {
    "en": "More devices: import from the mbmap library (online) …",
    "de": "Weitere Geräte: aus der mbmap-Bibliothek importieren (online) …",
}
# How many converter notes the import summary shows before it points to the file.
_MAX_SUMMARY_NOTES = 8
# Every ASCII punctuation character: Markdown lets each be escaped with a
# backslash, and escaping all of them leaves no markup, HTML or automatic link
# (www.…, a@b) in text that comes from a map.
_MARKDOWN = re.compile(r"[!-/:-@\[-`{-~]")

CONF_MBMAP_VENDOR = "vendor"
CONF_MBMAP_MAP = "map"
CONF_MBMAP_GROUPS = "groups"


def _device_schema(
    devices: dict[str, tuple[str, str]],
    defaults: dict[str, Any] | None = None,
    library_label: str | None = None,
) -> vol.Schema:
    """The device picker. With ``library_label`` it ends in the choice that opens
    the online mbmap library (setup only, not reconfigure)."""
    defaults = defaults or {}
    choices = {
        name: f"{manufacturer} {model}".strip()
        for name, (manufacturer, model) in sorted(
            devices.items(), key=lambda kv: (kv[1][0], kv[1][1])
        )
    }
    if library_label is not None:
        choices[MBMAP_CHOICE] = library_label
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


def _map_connection(connection: dict[str, Any]) -> dict[str, Any]:
    """A map's connection defaults as prefill for the connection forms; only
    values those forms offer."""
    out: dict[str, Any] = {}
    if "port" in connection:
        out[CONF_PORT] = connection["port"]
    if str(connection.get("baudrate")) in BAUDRATE_OPTIONS:
        out[CONF_BAUDRATE] = connection["baudrate"]
    for source, target in (("parity", CONF_PARITY), ("bytesize", CONF_BYTESIZE), ("stopbits", CONF_STOPBITS)):
        if source in connection:
            out[target] = connection[source]
    return out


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
        self._devices: dict[str, tuple[str, str]] | None = None
        self._load_errors: dict[str, str] = {}
        # The mbmap library import (setup only): its index, the chosen vendor and
        # map, and that map's conversion until it is saved.
        self._catalog: list[CatalogEntry] | None = None
        self._mbmap_vendor: str = ""
        self._mbmap_entry: CatalogEntry | None = None
        self._conversion: Conversion | None = None
        self._map_connection: dict[str, Any] = {}

    async def _list_devices(self) -> dict[str, tuple[str, str]]:
        """Manufacturer/model per device file for the picker, read fast (the
        ``device:`` block only, not the entity map — see async_list_devices). The
        chosen file is loaded in full on selection. Cached across this flow's steps.
        """
        if self._devices is None:
            self._devices, self._load_errors = await async_list_devices(self.hass)
        return self._devices

    @property
    def _failed_note(self) -> str:
        """Markdown note listing skipped device files; "" when all loaded."""
        if not self._load_errors:
            return ""
        lines = "\n".join(f"- {error}" for error in self._load_errors.values())
        return f"\n\n**Skipped invalid device files:**\n{lines}"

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
        if entry is None:
            modbus_id = self._device.modbus_id  # 0 is a valid file default
            return {
                # A map imported in this flow names the device's factory settings.
                **self._map_connection,
                CONF_SLAVE_ID: DEFAULT_SLAVE_ID if modbus_id is None else modbus_id,
                CONF_PREFIX: prefix,
            }
        return {**dict(entry.data), **({} if entry.data.get(CONF_PREFIX) else {CONF_PREFIX: prefix})}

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
                if entry is None:
                    return self.async_create_entry(
                        title=self._title, data=self._entry_data(user_input)
                    )
                return self._finish_reconfigure(entry, user_input)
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
        if user_input is not None and user_input[CONF_FILENAME] == MBMAP_CHOICE:
            self._name = (user_input.get(CONF_NAME) or "").strip()
            try:
                self._catalog = await async_fetch_index(self.hass)
            except LibraryError as err:
                errors["base"] = err.key
            else:
                return await self.async_step_mbmap_vendor()
        elif user_input is not None:
            error = await self._store_device_choice(user_input)
            if error is None:
                return await self.async_step_connection_type()
            errors["base"] = error

        language = self.hass.config.language.split("-")[0].lower()
        return self.async_show_form(
            step_id="user",
            data_schema=_device_schema(
                devices,
                user_input,
                _MBMAP_CHOICE_LABEL.get(language, _MBMAP_CHOICE_LABEL["en"]),
            ),
            description_placeholders={"failed": self._failed_note},
            errors=errors,
        )

    # --- import from the online mbmap library ---------------------------------

    @staticmethod
    def _plain(text: str) -> str:
        """Text of a map or of the library's index for a dialog description,
        which the frontend renders as Markdown: on one line, nothing in it
        taken as markup (no link, image, emphasis or HTML)."""
        return _MARKDOWN.sub(r"\\\g<0>", one_line(text))

    async def async_step_mbmap_vendor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the manufacturer: the library holds too many maps for one list."""
        assert self._catalog is not None
        counts: dict[str, int] = {}
        for entry in self._catalog:
            counts[entry.vendor] = counts.get(entry.vendor, 0) + 1
        if user_input is not None and user_input[CONF_MBMAP_VENDOR] in counts:
            self._mbmap_vendor = user_input[CONF_MBMAP_VENDOR]
            return await self.async_step_mbmap_model()
        options = [
            SelectOptionDict(value=vendor, label=f"{vendor} ({count})")
            for vendor, count in counts.items()
        ]
        return self.async_show_form(
            step_id="mbmap_vendor",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MBMAP_VENDOR): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN, sort=False
                        )
                    )
                }
            ),
            description_placeholders={
                "maps": str(len(self._catalog)),
                "vendors": str(len(counts)),
                "url": LIBRARY_URL,
            },
        )

    async def async_step_mbmap_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the model, then download and convert its map."""
        assert self._catalog is not None
        entries = {e.path: e for e in self._catalog if e.vendor == self._mbmap_vendor}
        errors: dict[str, str] = {}
        if user_input is not None and user_input[CONF_MBMAP_MAP] in entries:
            entry = entries[user_input[CONF_MBMAP_MAP]]
            try:
                self._conversion = await async_fetch_conversion(self.hass, entry)
            except LibraryError as err:
                errors["base"] = err.key
            else:
                self._mbmap_entry = entry
                return await self.async_step_mbmap_import()
        options = [
            SelectOptionDict(
                value=entry.path,
                label=f"{entry.model} · {entry.registers} registers · {entry.status}",
            )
            for entry in entries.values()
        ]
        return self.async_show_form(
            step_id="mbmap_model",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MBMAP_MAP): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN, sort=False
                        )
                    )
                }
            ),
            description_placeholders={"vendor": self._plain(self._mbmap_vendor or "")},
            errors=errors,
        )

    async def async_step_mbmap_import(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what the map became and where it is saved; then save it as a
        device file of the user and go on with it like with any other file."""
        assert self._conversion is not None and self._mbmap_entry is not None
        conversion, entry = self._conversion, self._mbmap_entry
        path = user_file_path(self.hass, conversion.filename)
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await async_save(
                    self.hass, conversion, entry, user_input.get(CONF_MBMAP_GROUPS, [])
                )
            except LibraryError as err:
                errors["base"] = err.key
            else:
                self._map_connection = _map_connection(conversion.connection)
                error = await self._store_device_choice(
                    {CONF_FILENAME: conversion.filename, CONF_NAME: self._name}
                )
                if error is None:
                    return await self.async_step_connection_type()
                errors["base"] = error  # pragma: no cover - the file was validated

        fields: dict[Any, Any] = {}
        if conversion.groups:
            fields[
                vol.Optional(CONF_MBMAP_GROUPS, default=list(conversion.default_groups))
            ] = SelectSelector(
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
        notes = conversion.notes[:_MAX_SUMMARY_NOTES]
        if len(conversion.notes) > len(notes):
            notes.append("…")
        exists = await self.hass.async_add_executor_job(path.exists)
        return self.async_show_form(
            step_id="mbmap_import",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "device": self._plain(f"{conversion.manufacturer} {conversion.model}"),
                "status": self._plain(entry.status),
                "registers": str(conversion.registers),
                "entities": str(conversion.entities),
                "skipped": str(conversion.skipped),
                "platforms": ", ".join(f"{n} {p}" for p, n in conversion.platforms.items()),
                "notes": "".join(f"\n- {self._plain(note)}" for note in notes) or "\n- —",
                "path": str(path),
                "backup": f"{path.name}.bak" if exists else "—",
                "bundled_dir": BUNDLED_DIR,
            },
            errors=errors,
        )

    async def async_step_connection_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """How the device is reached: network gateway or local serial port."""
        return self.async_show_menu(
            step_id="connection_type",
            menu_options=["connection", "serial"],
            description_placeholders={"device": self._title},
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
            description_placeholders={"device": self._title},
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
