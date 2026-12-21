"""Diagnostics support: config, device definition, planning state, and values."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from .coordinator import ModbusConnectConfigEntry
from .models import TYPE_STRING, DeviceDef, EntityDef

TO_REDACT = {CONF_HOST}

# A diagnostics file is made to be attached to an issue. Values that tell a
# device or its owner apart, or open it, are left out of it: every text, what
# the file's serial number is made from, and registers named like a secret.
_PRIVATE_NAME = re.compile(
    r"serial|seriennummer|passw|kennwort|geheim|passphrase|secret|token|ssid|imei|iccid|(?<![a-z])(?:pin|mac|sn|key|apn|ip)(?![a-z])",
    re.IGNORECASE,
)


def _private_keys(device: DeviceDef) -> set[str]:
    """The entities whose value is not put in the diagnostics."""
    serial = device.serial_number or ""
    return {
        defn.key
        for defn in device.entities
        if defn.type == TYPE_STRING
        or _PRIVATE_NAME.search(defn.key.replace("_", " "))
        or _PRIVATE_NAME.search(str(defn.ha.get("name") or ""))
        or re.search(rf"\b{re.escape(defn.key)}\b", serial)
    }


def _shown(defn: EntityDef, value: Any, private: set[str]) -> Any:
    return REDACTED if defn.key in private and value is not None else value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ModbusConnectConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    device = coordinator.device_def
    data = coordinator.data or {}
    private = _private_keys(device)

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "device": {
            "manufacturer": device.manufacturer,
            "model": device.model,
            "filename": device.filename,
            "max_register_read": device.max_read,
            "max_read_gap": device.max_gap,
            "bad_addresses": sorted(device.bad_addresses),
            "split_before": sorted(device.boundaries),
            "scan_interval": device.scan_interval,
            "min_scan_interval": device.min_scan_interval,
            "timeout": device.timeout,
            "retries": device.retries,
            "request_delay": device.request_delay,
            "entity_count": len(device.entities),
            "template_count": len(device.templates),
            "groups": list(device.group_names),
            "default_groups": list(device.default_groups),
        },
        "polling": {
            "last_update_success": coordinator.last_update_success,
            "enabled_groups": sorted(coordinator.enabled_groups),
            "show_all": coordinator.show_all,
            "visible_entity_count": len(coordinator.visible_entities),
            "update_interval": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "rounded_intervals": {
                key: {"configured": configured, "effective": effective}
                for key, (configured, effective) in sorted(coordinator.rounded_intervals.items())
            },
            "consecutive_failures": coordinator.consecutive_failures,
            # without the file's own bad_addresses, which are listed above
            "learned_holes": sorted(coordinator.holes - device.bad_addresses),
            "last_read_count": coordinator.last_read_count,
            "last_polled_count": coordinator.last_polled_count,
            "read_entity_count": coordinator.read_entity_count,
            "failed_read_total": coordinator.failed_read_total,
            "read_failures_in_window": coordinator.read_failures_in_window,
            "failed_reads_by_key": dict(
                sorted(coordinator.failed_reads_by_key.items(), key=lambda kv: -kv[1])
            ),
            "quarantined": coordinator.quarantine_status,
            "alive_entity_count": len(coordinator.alive),
            "not_yet_alive": coordinator.not_yet_alive,
        },
        "entities": [
            {
                "key": defn.key,
                "platform": defn.platform,
                "table": defn.table,
                "address": defn.address,
                "count": defn.count,
                "type": defn.type,
                "scan_interval": defn.scan_interval,
                "value": _shown(defn, data.get(defn.key), private),
            }
            for defn in device.entities
        ],
        "templates": [
            {"key": tdef.key, "platform": tdef.platform} for tdef in device.templates
        ],
    }
