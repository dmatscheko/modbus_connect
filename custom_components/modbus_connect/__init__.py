"""Modbus Connect: YAML-defined Modbus devices with block-optimized polling."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr

from .client import ModbusBlockClient
from .const import (
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_FILENAME,
    CONF_FRAMER,
    CONF_PARITY,
    CONF_SERIAL_PORT,
    CONF_STOPBITS,
    DOMAIN,
    FRAMER_SOCKET,
    PLATFORMS,
)
from .coordinator import ModbusConnectConfigEntry, ModbusConnectCoordinator, written_store
from .issues import (
    async_clear_entry_issues,
    async_report_invalid_device_file,
    async_report_untested_file_kept,
)
from .loader import async_keep_untested, async_load_device
from .schema import DeviceSchemaError


async def async_setup_entry(hass: HomeAssistant, entry: ModbusConnectConfigEntry) -> bool:
    """Set up one device (gateway + Modbus device id + device YAML)."""
    # Issues describe this setup's state (a quarantine starts over on reload).
    async_clear_entry_issues(hass, entry.entry_id)
    if kept := await async_keep_untested(hass, entry.data[CONF_FILENAME]):
        async_report_untested_file_kept(hass, entry.title, kept)
    try:
        device = await async_load_device(hass, entry.data[CONF_FILENAME])
    except DeviceSchemaError as err:
        async_report_invalid_device_file(
            hass, entry.entry_id, entry.title, entry.data[CONF_FILENAME], str(err)
        )
        raise ConfigEntryError(
            str(err),
            translation_domain=DOMAIN,
            translation_key="invalid_device_file",
            translation_placeholders={"error": str(err)},
        ) from err

    if CONF_SERIAL_PORT in entry.data:
        client = ModbusBlockClient.acquire_serial(
            entry.data[CONF_SERIAL_PORT],
            entry.entry_id,
            baudrate=entry.data[CONF_BAUDRATE],
            bytesize=entry.data[CONF_BYTESIZE],
            parity=entry.data[CONF_PARITY],
            stopbits=entry.data[CONF_STOPBITS],
            timeout=device.timeout,
            retries=device.retries,
            request_delay=device.request_delay,
        )
    else:
        client = ModbusBlockClient.acquire(
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.entry_id,
            framer=entry.data.get(CONF_FRAMER, FRAMER_SOCKET),
            timeout=device.timeout,
            retries=device.retries,
            request_delay=device.request_delay,
        )
    # Drop the gateway reference on unload — and on any setup failure below
    # (HA runs on-unload callbacks for failed setups too), so an exception
    # after this point can never leak the shared client's refcount.
    entry.async_on_unload(lambda: client.release(entry.entry_id))
    coordinator = ModbusConnectCoordinator(hass, entry, client, device)
    await coordinator.async_restore_written()
    await coordinator.async_config_entry_first_refresh()

    # Fill firmware/hardware/serial from the first read before entities (and the
    # device registry entry) are created.
    coordinator.apply_device_info()
    # Register both devices up front: the meta device (group toggles,
    # diagnostics) must exist even when every entity of the device happens to
    # be group-hidden. Cross-linking the pair by registry id puts a
    # "Connected via" jump on both info cards (DeviceInfo's ``via_device`` is
    # deprecated since HA 2026.9, so neither device declares one).
    registry = dr.async_get(hass)
    main_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.device_info.as_dict()
    )
    meta_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.meta_device_info.as_dict()
    )
    registry.async_update_device(main_device.id, via_device_id=meta_device.id)
    registry.async_update_device(meta_device.id, via_device_id=main_device.id)
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ModbusConnectConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ModbusConnectConfigEntry) -> bool:
    """Unload a device; the on-unload callback drops the gateway reference."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # A reload reads the record again right away.
        await entry.runtime_data.async_save_written()
        async_clear_entry_issues(hass, entry.entry_id)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ModbusConnectConfigEntry) -> None:
    """A removed entry (even one that never loaded) leaves no issues behind,
    and no record of what was written to its device."""
    async_clear_entry_issues(hass, entry.entry_id)
    await written_store(hass, entry.entry_id).async_remove()
