"""Config, reconfigure, and options flow tests."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import probatio as vol  # the same schema library the flow uses
import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigFlowResult
from homeassistant.const import CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.modbus_connect.client import DEFAULT_BAUDRATE
from custom_components.modbus_connect.config_flow import _probe_span, _unique_id
from custom_components.modbus_connect.const import (
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_FILENAME,
    CONF_FRAMER,
    CONF_PARITY,
    CONF_PREFIX,
    CONF_SERIAL_PORT,
    CONF_SLAVE_ID,
    CONF_STOPBITS,
    DOMAIN,
    FRAMER_RTU,
    FRAMER_SOCKET,
    OPTION_ENABLED_GROUPS,
    OPTION_MIN_SCAN_INTERVAL,
)

DEVICE_YAML = """
device:
  manufacturer: Acme
  model: X1
holding:
  temperature:
    address: 0
    ha:
      platform: sensor
      name: Temperature
"""

DEVICE_YAML_DEFAULTS = """
device:
  manufacturer: Acme
  model: X2
  modbus_id: 42
  prefix: acme_pre
  scan_interval: 15
holding:
  temperature:
    address: 0
    ha:
      platform: sensor
      name: Temperature
"""

DEVICE_STEP = {CONF_FILENAME: "acme_x1.yaml", CONF_NAME: ""}
CONNECTION = {
    "host": "192.0.2.1",
    "port": 502,
    CONF_FRAMER: FRAMER_SOCKET,
    CONF_SLAVE_ID: 7,
    CONF_PREFIX: "",
}
UNIQUE_ID = "192.0.2.1:502:7"


def write_device_file(
    hass: HomeAssistant, name: str = "acme_x1.yaml", content: str = DEVICE_YAML
) -> None:
    """Drop a minimal device file into the user config dir."""
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(content, encoding="utf-8")


def patch_probe(result: bool):
    """Bypass the wire probe: the device answered, or the gateway is down."""
    return patch(
        "custom_components.modbus_connect.config_flow.async_probe_device",
        return_value=None if result else "cannot_connect",
    )


def patch_setup():
    return patch.multiple(
        "custom_components.modbus_connect",
        async_setup_entry=AsyncMock(return_value=True),
        async_unload_entry=AsyncMock(return_value=True),
    )


def form_defaults(result) -> dict:
    """The prefilled defaults of the shown form, by field name."""
    out = {}
    for key in result["data_schema"].schema:
        default = getattr(key, "default", vol.UNDEFINED)
        out[str(key.schema)] = None if default is vol.UNDEFINED else default()
    return out


async def pick(hass: HomeAssistant, result, step: str):
    """Choose a transport from the connection-type menu."""
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_full_flow(hass: HomeAssistant) -> None:
    write_device_file(hass)
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "connection")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "connection"
        # No device defaults in the file: modbus id 1, prefix from the title
        assert form_defaults(result)[CONF_SLAVE_ID] == 1
        assert form_defaults(result)[CONF_PREFIX] == "Acme X1"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Acme X1"
    assert result["data"] == {**DEVICE_STEP, **CONNECTION}
    assert result["result"].unique_id == UNIQUE_ID


async def test_name_becomes_title_and_prefix_default(hass: HomeAssistant) -> None:
    write_device_file(hass)
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**DEVICE_STEP, CONF_NAME: "Heat pump"}
        )
        result = await pick(hass, result, "connection")
        assert form_defaults(result)[CONF_PREFIX] == "Heat pump"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**CONNECTION, CONF_PREFIX: "hp"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Heat pump"
    assert result["data"][CONF_NAME] == "Heat pump"
    assert result["data"][CONF_PREFIX] == "hp"


async def test_device_file_defaults_prefill(hass: HomeAssistant) -> None:
    write_device_file(hass, "acme_x2.yaml", DEVICE_YAML_DEFAULTS)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "acme_x2.yaml", CONF_NAME: ""}
    )
    result = await pick(hass, result, "connection")
    defaults = form_defaults(result)
    assert defaults[CONF_SLAVE_ID] == 42
    assert defaults[CONF_PREFIX] == "acme_pre"


DEVICE_YAML_CONNECTION = """
device:
  manufacturer: Acme
  model: X3
  connection:
    protocol: rtu
    modbus_id: 17
    port: 1502
    baudrate: 19200
    bytesize: 7
    parity: E
    stopbits: 2
holding:
  temperature:
    address: 0
    ha:
      platform: sensor
      name: Temperature
"""


async def _to_connection_type(hass: HomeAssistant, text: str) -> ConfigFlowResult:
    write_device_file(hass, "acme_x3.yaml", text)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "acme_x3.yaml", CONF_NAME: ""}
    )


async def test_device_file_connection_prefills_the_network_form(hass: HomeAssistant) -> None:
    result = await _to_connection_type(hass, DEVICE_YAML_CONNECTION)
    result = await pick(hass, result, "connection")
    defaults = form_defaults(result)
    assert defaults[CONF_SLAVE_ID] == 17
    assert defaults[CONF_PORT] == 1502


async def test_device_file_connection_prefills_the_serial_form(hass: HomeAssistant) -> None:
    result = await _to_connection_type(hass, DEVICE_YAML_CONNECTION)
    with patch_ports():
        result = await pick(hass, result, "serial")
    defaults = form_defaults(result)
    assert defaults[CONF_SLAVE_ID] == 17
    assert defaults[CONF_BAUDRATE] == "19200"
    assert defaults[CONF_BYTESIZE] == "7"
    assert defaults[CONF_PARITY] == "e"
    assert defaults[CONF_STOPBITS] == "2"


async def test_baudrate_the_form_does_not_offer_is_not_prefilled(hass: HomeAssistant) -> None:
    result = await _to_connection_type(
        hass, DEVICE_YAML_CONNECTION.replace("baudrate: 19200", "baudrate: 14400")
    )
    with patch_ports():
        result = await pick(hass, result, "serial")
    assert form_defaults(result)[CONF_BAUDRATE] == str(DEFAULT_BAUDRATE)


@pytest.mark.parametrize(
    ("protocol", "language", "expected"),
    [
        ("rtu", "en", "serial port (RS-485/RS-232) only"),
        ("rtu", "de-AT", "nur einen seriellen Anschluss"),
        ("tcp", "en", "network port only"),
        ("tcp", "fr", "network port only"),  # a language without a text of its own
        ("tcp+rtu", "en", None),
    ],
)
async def test_connection_type_says_which_ports_the_device_has(
    hass: HomeAssistant, protocol: str, language: str, expected: str | None
) -> None:
    hass.config.language = language
    result = await _to_connection_type(
        hass, DEVICE_YAML_CONNECTION.replace("protocol: rtu", f"protocol: {protocol}")
    )
    hint = result["description_placeholders"]["hint"]
    if expected is None:
        assert hint == ""
    else:
        assert hint.startswith("\n\n")
        assert expected in hint


async def test_device_file_modbus_id_zero_prefills(hass: HomeAssistant) -> None:
    """0 is a valid Modbus ID in a device file; it must not fall back to 1."""
    write_device_file(
        hass, "acme_zero.yaml", DEVICE_YAML_DEFAULTS.replace("modbus_id: 42", "modbus_id: 0")
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "acme_zero.yaml", CONF_NAME: ""}
    )
    result = await pick(hass, result, "connection")
    assert form_defaults(result)[CONF_SLAVE_ID] == 0


async def test_cannot_connect_then_recover(hass: HomeAssistant) -> None:
    write_device_file(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "connection")
    with patch_probe(False):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "connection"
    assert result["errors"] == {"base": "cannot_connect"}
    # Entered values survive the retry form
    assert form_defaults(result)["host"] == "192.0.2.1"

    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_duplicate_aborts(hass: HomeAssistant) -> None:
    write_device_file(hass)
    MockConfigEntry(domain=DOMAIN, unique_id=UNIQUE_ID).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CONNECTION
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_no_device_files_aborts(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.modbus_connect.config_flow.async_list_devices",
        AsyncMock(return_value=({}, {})),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_device_files"


async def test_invalid_device_file_reported_in_flow(hass: HomeAssistant) -> None:
    # an invalid user file must not vanish silently from the picker
    write_device_file(hass)
    write_device_file(hass, "broken.yaml", "device: {manufacturer: X}\n")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    note = result["description_placeholders"]["failed"]
    assert "broken.yaml" in note
    assert "device.model" in note  # the actual reason, not just the name
    assert "**Invalid device files:**" in note
    hass.config.language = "de"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert "**Ungültige Gerätedateien:**" in result["description_placeholders"]["failed"]


async def test_selecting_invalid_device_file_shows_error(hass: HomeAssistant, caplog) -> None:
    # A file with a valid device: block but a broken entity lists in the picker
    # (the fast list reads only the head) — selecting it fails loudly, not silently.
    write_device_file(hass)
    write_device_file(
        hass,
        "bad_entity.yaml",
        "device:\n  manufacturer: Bad\n  model: Y\n"
        "holding:\n  t:\n    address: 0\n    ha: {platform: number}\n",  # number needs min/max
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "bad_entity.yaml", CONF_NAME: ""}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"]["base"] == "invalid_device_file"
    assert "bad_entity.yaml" in result["description_placeholders"]["failed"]
    assert "Device file bad_entity.yaml could not be loaded" in caplog.text  # as the error says


async def test_all_files_valid_shows_no_note(hass: HomeAssistant) -> None:
    write_device_file(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["description_placeholders"] == {"failed": ""}


def make_entry(**overrides) -> MockConfigEntry:
    data = {**CONNECTION, CONF_FILENAME: "acme_x1.yaml", **overrides}
    return MockConfigEntry(
        domain=DOMAIN,
        data=data,
        unique_id=f"{data['host']}:{data['port']}:{data[CONF_SLAVE_ID]}",
        title="Acme X1",
    )


async def start_reconfigure(hass: HomeAssistant, entry: MockConfigEntry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )


async def test_reconfigure_flow(hass: HomeAssistant) -> None:
    write_device_file(hass)
    write_device_file(hass, "other.yaml")
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert form_defaults(result)[CONF_FILENAME] == "acme_x1.yaml"

    new_connection = {**CONNECTION, "host": "192.0.2.2"}
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_FILENAME: "other.yaml", CONF_NAME: "Renamed"}
        )
        result = await pick(hass, result, "reconfigure_connection")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure_connection"
        assert form_defaults(result)["host"] == "192.0.2.1"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], new_connection
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {
        **new_connection,
        CONF_FILENAME: "other.yaml",
        CONF_NAME: "Renamed",
    }
    assert entry.unique_id == "192.0.2.2:502:7"
    assert entry.title == "Renamed"


async def test_reconfigure_prefills_name_from_old_prefix(hass: HomeAssistant) -> None:
    """Entries created before CONF_NAME stored the device name in the prefix."""
    write_device_file(hass)
    entry = make_entry(**{CONF_PREFIX: "Old name"})
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    assert form_defaults(result)[CONF_NAME] == "Old name"


async def test_reconfigure_keeps_a_blank_name_blank(hass: HomeAssistant) -> None:
    """A name the user left empty is not the pre-CONF_NAME case: the prefix
    must not be offered (and then saved) as the entry's name."""
    write_device_file(hass)
    entry = make_entry(**{CONF_NAME: "", CONF_PREFIX: "acme_pre"})
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    assert form_defaults(result)[CONF_NAME] == ""


async def _reconfigure_reloads(
    hass: HomeAssistant, entry: MockConfigEntry, connection: dict
) -> int:
    """Run a reconfigure to the end; how many reloads the flow itself scheduled."""
    result = await start_reconfigure(hass, entry)
    with (
        patch_probe(True),
        patch_setup(),
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "reconfigure_connection")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], connection
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    return schedule_reload.call_count


async def test_reconfigure_reloads_exactly_once(hass: HomeAssistant) -> None:
    """A loaded entry's update listener reloads on a change, so the flow must
    not schedule a second reload; it reloads itself only when the listener
    won't (nothing changed, or the entry never set up)."""
    write_device_file(hass)
    changed = {**CONNECTION, "host": "192.0.2.2"}

    # Loaded (has the update listener) and changed: the listener's reload only.
    entry = make_entry(**{CONF_NAME: ""})
    entry.add_to_hass(hass)
    listener = AsyncMock()
    entry.add_update_listener(listener)
    assert await _reconfigure_reloads(hass, entry, changed) == 0
    listener.assert_awaited_once()

    # Loaded and unchanged: no listener call, so the flow reloads.
    listener.reset_mock()
    assert await _reconfigure_reloads(hass, entry, changed) == 1
    listener.assert_not_awaited()

    # Never set up (no listener): the flow reloads.
    failed = make_entry(host="192.0.2.8")
    failed.add_to_hass(hass)
    assert await _reconfigure_reloads(hass, failed, {**CONNECTION, "host": "192.0.2.9"}) == 1


async def test_reconfigure_same_connection_ok(hass: HomeAssistant) -> None:
    write_device_file(hass)
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "reconfigure_connection")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure_connection"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == UNIQUE_ID


async def test_reconfigure_collision_aborts(hass: HomeAssistant) -> None:
    write_device_file(hass)
    other = make_entry(host="192.0.2.9")
    other.add_to_hass(hass)
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "reconfigure_connection")
    with patch_probe(True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**CONNECTION, "host": "192.0.2.9"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_cannot_connect(hass: HomeAssistant) -> None:
    write_device_file(hass)
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "reconfigure_connection")
    with patch_probe(False):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_connection"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_MIN_SCAN_INTERVAL: 10}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {OPTION_MIN_SCAN_INTERVAL: 10}


async def test_options_flow_defaults_to_device_scan_interval(
    hass: HomeAssistant,
) -> None:
    write_device_file(hass, "acme_x2.yaml", DEVICE_YAML_DEFAULTS)
    entry = make_entry(**{CONF_FILENAME: "acme_x2.yaml"})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    # the device file's 'scan_interval: 15' seeds the floor default
    assert form_defaults(result)[OPTION_MIN_SCAN_INTERVAL] == 15


async def test_reconfigure_no_device_files_aborts(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)

    with patch(
        "custom_components.modbus_connect.config_flow.async_list_devices",
        AsyncMock(return_value=({}, {})),
    ):
        result = await start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_device_files"


# --- regressions: option preservation, stale groups, host normalization ------


async def test_options_flow_preserves_other_options(hass: HomeAssistant) -> None:
    # Saving the polling form must not wipe the group selection: an options
    # flow's create_entry replaces the whole dict, so it has to merge.
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={OPTION_ENABLED_GROUPS: ["extra"]}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {OPTION_MIN_SCAN_INTERVAL: 10}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        OPTION_ENABLED_GROUPS: ["extra"],
        OPTION_MIN_SCAN_INTERVAL: 10,
    }


async def test_reconfigure_to_new_device_file_clears_group_selection(
    hass: HomeAssistant,
) -> None:
    write_device_file(hass)
    write_device_file(hass, "acme_x2.yaml", DEVICE_YAML_DEFAULTS)
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={OPTION_ENABLED_GROUPS: ["stale"], OPTION_MIN_SCAN_INTERVAL: 10},
    )

    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "acme_x2.yaml", CONF_NAME: ""}
    )
    result = await pick(hass, result, "reconfigure_connection")
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        # run the scheduled entry reload while setup is still mocked; without
        # this it fires at teardown and opens a real socket
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    # a different file has different groups: the stale selection is dropped,
    # everything else survives
    assert OPTION_ENABLED_GROUPS not in entry.options
    assert entry.options[OPTION_MIN_SCAN_INTERVAL] == 10


async def test_reconfigure_same_device_file_keeps_group_selection(
    hass: HomeAssistant,
) -> None:
    write_device_file(hass)
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={OPTION_ENABLED_GROUPS: ["extra"]}
    )

    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "reconfigure_connection")
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        # run the scheduled entry reload while setup is still mocked; without
        # this it fires at teardown and opens a real socket
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert entry.options[OPTION_ENABLED_GROUPS] == ["extra"]


def test_unique_id_normalizes_host() -> None:
    connection = {"host": " GW.Local ", "port": 502, CONF_SLAVE_ID: 7}
    assert _unique_id(connection) == "gw.local:502:7"


# --- serial transport ---------------------------------------------------------

SERIAL_CONNECTION = {
    CONF_SERIAL_PORT: "/dev/ttyUSB0",
    CONF_BAUDRATE: "19200",
    CONF_BYTESIZE: "8",
    CONF_PARITY: "e",  # the form's option values are lowercase translation keys
    CONF_STOPBITS: "1",
    CONF_SLAVE_ID: 7,
    CONF_PREFIX: "",
}


def patch_serial_probe(result: bool):
    return patch(
        "custom_components.modbus_connect.config_flow.async_probe_serial_device",
        return_value=None if result else "cannot_connect",
    )


def patch_ports():
    return patch(
        "custom_components.modbus_connect.config_flow._list_serial_ports",
        return_value=["/dev/ttyUSB0"],
    )


async def test_connection_type_menu_shown(hass: HomeAssistant) -> None:
    write_device_file(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "connection_type"
    assert result["menu_options"] == ["connection", "serial"]
    # strings.json says "How is {device} reached?" — the placeholder must be filled
    assert result["description_placeholders"] == {"device": "Acme X1", "hint": ""}


async def test_full_serial_flow(hass: HomeAssistant) -> None:
    write_device_file(hass)
    with patch_serial_probe(True), patch_ports(), patch_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "serial")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "serial"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_CONNECTION
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_SERIAL_PORT] == "/dev/ttyUSB0"
    assert data[CONF_BAUDRATE] == 19200  # select strings coerced back to numbers
    assert data[CONF_BYTESIZE] == 8
    assert data[CONF_PARITY] == "E"  # "e" from the form, upper-cased for pymodbus
    assert data[CONF_STOPBITS] == 1
    assert "host" not in data
    assert result["result"].unique_id == "/dev/ttyUSB0:7"


async def test_serial_cannot_connect_shows_error(hass: HomeAssistant) -> None:
    write_device_file(hass)
    with patch_ports():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "serial")
        with patch_serial_probe(False):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], SERIAL_CONNECTION
            )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reconfigure_to_serial_replaces_connection_data(
    hass: HomeAssistant,
) -> None:
    # switching transport must not leave stale host/port keys in entry.data
    write_device_file(hass)
    entry = make_entry()
    entry.add_to_hass(hass)

    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "reconfigure_serial")
    assert result["step_id"] == "reconfigure_serial"
    with patch_serial_probe(True), patch_ports(), patch_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_CONNECTION
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_SERIAL_PORT] == "/dev/ttyUSB0"
    assert "host" not in entry.data
    assert entry.unique_id == "/dev/ttyUSB0:7"


async def test_wrong_modbus_id_gets_pointed_error(hass: HomeAssistant) -> None:
    # gateway reachable but the device silent: not "cannot_connect" but a
    # message pointing straight at the Modbus ID
    write_device_file(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], DEVICE_STEP
    )
    result = await pick(hass, result, "connection")
    with patch(
        "custom_components.modbus_connect.config_flow.async_probe_device",
        return_value="device_no_answer",
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "device_no_answer"}


def test_probe_span_picks_smallest_reader() -> None:
    from custom_components.modbus_connect.models import Span
    from custom_components.modbus_connect.schema import parse_device

    dev = parse_device(
        {
            "device": {"manufacturer": "A", "model": "X"},
            "holding": {
                "big": {"address": 0, "type": "uint32", "ha": {"platform": "sensor"}},
                "small": {"address": 9, "ha": {"platform": "sensor"}},
                "push": {"address": 4, "write_value": 1, "ha": {"platform": "button"}},
            },
        },
        "t.yaml",
    )
    assert _probe_span(dev) == Span("holding", 9, 1)

    # a file that never polls (button only) has no span to probe
    buttons_only = parse_device(
        {
            "device": {"manufacturer": "A", "model": "X"},
            "holding": {
                "push": {"address": 4, "write_value": 1, "ha": {"platform": "button"}}
            },
        },
        "t.yaml",
    )
    assert _probe_span(buttons_only) is None


async def test_write_only_file_falls_back_to_tcp_probe(hass: HomeAssistant) -> None:
    # nothing polls in this file, so there is nothing safe to read: the flow
    # only checks that the gateway accepts a TCP connection
    write_device_file(
        hass,
        "buttons.yaml",
        """
device:
  manufacturer: Acme
  model: Push
holding:
  push:
    address: 4
    write_value: 1
    ha:
      platform: button
      name: Push
""",
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "buttons.yaml", CONF_NAME: ""}
    )
    result = await pick(hass, result, "connection")
    with (
        patch(
            "custom_components.modbus_connect.config_flow.async_probe",
            return_value=True,
        ),
        patch_setup(),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], CONNECTION
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_framer_defaults_to_modbus_tcp(hass: HomeAssistant) -> None:
    # entries created without touching the protocol field store plain Modbus TCP
    write_device_file(hass)
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "connection")
        submission = {k: v for k, v in CONNECTION.items() if k != CONF_FRAMER}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], submission
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_FRAMER] == FRAMER_SOCKET


async def test_rtu_over_tcp_framer_stored(hass: HomeAssistant) -> None:
    write_device_file(hass)
    with patch_probe(True), patch_setup():
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], DEVICE_STEP
        )
        result = await pick(hass, result, "connection")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**CONNECTION, CONF_FRAMER: FRAMER_RTU}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_FRAMER] == FRAMER_RTU
    # framing does not identify a different device
    assert result["result"].unique_id == UNIQUE_ID


# --- the device check: registers with a reference ---------------------------

DEVICE_YAML_REFERENCE = """
device:
  manufacturer: Acme
  model: X4
holding:
  type_code:
    address: 10
    reference: [362, 363]
    ha:
      platform: sensor
      name: "Type *code*"
  model_name:
    address: 20
    type: string
    count: 2
    reference: ACME
    ha:
      platform: sensor
      name: Model name
  temperature:
    address: 0
    ha:
      platform: sensor
      name: Temperature
"""

_READ = "custom_components.modbus_connect.config_flow.async_read_device"
_READ_SERIAL = "custom_components.modbus_connect.config_flow.async_read_serial_device"
ACME = [0x4143, 0x4D45]  # "ACME"


async def _to_connection_form(hass: HomeAssistant, step: str = "connection") -> ConfigFlowResult:
    write_device_file(hass, "acme_x4.yaml", DEVICE_YAML_REFERENCE)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "acme_x4.yaml", CONF_NAME: "Meter"}
    )
    with patch_ports():
        return await pick(hass, result, step)


async def test_a_device_that_matches_its_file_is_set_up_without_a_question(
    hass: HomeAssistant,
) -> None:
    result = await _to_connection_form(hass)
    with patch_probe(True), patch_setup(), patch(_READ, return_value=[[363], ACME]) as read:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    host, port, device_id, spans = read.call_args.args
    assert (host, port, device_id) == ("192.0.2.1", 502, 7)
    assert [str(s) for s in spans] == ["holding@10+1", "holding@20+2"]
    assert read.call_args.kwargs == {"framer": FRAMER_SOCKET}


async def test_a_device_that_does_not_match_is_reported_and_set_up_on_request(
    hass: HomeAssistant, caplog
) -> None:
    result = await _to_connection_form(hass)
    with patch_probe(True), patch_setup(), patch(_READ, return_value=[[0], [0x4F54, 0x4852]]):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "device_check"
        assert not result["data_schema"].schema
        placeholders = result["description_placeholders"]
        assert placeholders["device"] == "Meter"
        assert placeholders["mismatches"] == (
            # text of the file and of the device is not taken as markup
            "- Type \\*code\\* (holding 10): expected 362 (0x16A) / 363 (0x16B), found 0\n"
            "- Model name (holding 20): expected ACME, found OTHR"
        )
        assert "acme_x4.yaml: holding@10 holds 0" in caplog.text
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Meter"
    assert result["data"]["host"] == "192.0.2.1"


async def test_a_register_that_cannot_be_read_says_nothing(hass: HomeAssistant) -> None:
    result = await _to_connection_form(hass)
    with patch_probe(True), patch_setup(), patch(_READ, return_value=[None, ACME]):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_file_without_references_reads_nothing_more(hass: HomeAssistant) -> None:
    write_device_file(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], DEVICE_STEP)
    result = await pick(hass, result, "connection")
    with patch_probe(True), patch_setup(), patch(_READ) as read:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    read.assert_not_called()


async def test_the_device_check_on_a_serial_port_and_in_german(hass: HomeAssistant) -> None:
    hass.config.language = "de"
    result = await _to_connection_form(hass, "serial")
    with patch_serial_probe(True), patch_ports(), patch_setup(), patch(
        _READ_SERIAL, return_value=[[363], [0x4F54, 0x4852]]
    ) as read:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_CONNECTION
        )
        assert result["step_id"] == "device_check"
        assert result["description_placeholders"]["mismatches"] == (
            "- Model name (holding 20): erwartet ACME, gefunden OTHR"
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert read.call_args.args[:2] == ("/dev/ttyUSB0", 7)
    assert read.call_args.kwargs == {
        "baudrate": 19200, "bytesize": 8, "parity": "E", "stopbits": 1,
    }


async def test_the_device_check_on_reconfigure(hass: HomeAssistant) -> None:
    write_device_file(hass)
    write_device_file(hass, "acme_x4.yaml", DEVICE_YAML_REFERENCE)
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await start_reconfigure(hass, entry)
    with patch_probe(True), patch_setup(), patch(_READ, return_value=[[5], ACME]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_FILENAME: "acme_x4.yaml", CONF_NAME: "Renamed"}
        )
        result = await pick(hass, result, "reconfigure_connection")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        assert result["step_id"] == "device_check"
        assert entry.data[CONF_FILENAME] == "acme_x1.yaml"  # nothing is changed before the answer
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_FILENAME] == "acme_x4.yaml"


async def test_only_the_first_references_are_read(hass: HomeAssistant) -> None:
    many = "".join(
        f"  r{i}:\n    address: {i}\n    reference: 1\n    ha: {{platform: sensor, name: R{i}}}\n"
        for i in range(7)
    )
    write_device_file(
        hass, "many.yaml", f"device: {{manufacturer: Acme, model: Many}}\nholding:\n{many}"
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: "many.yaml", CONF_NAME: ""}
    )
    result = await pick(hass, result, "connection")
    with patch_probe(True), patch_setup(), patch(_READ, return_value=[[1]] * 4) as read:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONNECTION)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(read.call_args.args[3]) == 4
