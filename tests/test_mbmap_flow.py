"""The config flow's import from the online mbmap library (downloads mocked)."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.modbus_connect.config_flow import (
    CONF_MBMAP_GROUPS,
    CONF_MBMAP_MAP,
    CONF_MBMAP_VENDOR,
    MBMAP_CHOICE,
)
from custom_components.modbus_connect.const import (
    CONF_BAUDRATE,
    CONF_FILENAME,
    CONF_PARITY,
    CONF_SLAVE_ID,
    DOMAIN,
)
from custom_components.modbus_connect.loader import async_load_device
from custom_components.modbus_connect.mbmap_library import INDEX_URL

from .test_config_flow import CONNECTION, form_defaults, patch_probe, patch_setup, pick

RAW = "https://raw.githubusercontent.com/nobrega8/mbmap-library/main/"
SMALL_PATH = "maps/acme/x-1.mbmap.json"
BIG_PATH = "maps/acme/big.mbmap.json"

SMALL_MAP = {
    "mbmap": 2, "vendor": "Acme", "model": "X1", "revision": 3, "unit_id": 7, "port": 1502,
    "baudrate": 19200, "parity": "E", "databits": 8, "stopbits": 2,
    "registers": [
        {"name": "Voltage", "area": "input", "address": 0, "type": "float32", "unit": "V"},
        {"name": "Setpoint", "area": "holding", "address": 1, "type": "uint16", "access": "RW"},
        {"name": "Broken", "area": "holding", "address": 70000, "type": "uint16"},
    ],
}
BIG_MAP = {
    "mbmap": 2, "vendor": "Acme", "model": "Big", "baudrate": 12345,
    "registers": [
        {"name": f"R{i}", "group": "First" if i < 60 else "Second", "area": "holding",
         "address": i, "type": "uint16"}
        for i in range(120)
    ],
}


def body(doc) -> bytes:
    return json.dumps(doc).encode()


def index(**sha_overrides) -> dict:
    def item(path, doc, model, registers):
        return {
            "path": path, "vendor": "Acme", "model": model, "status": "official",
            "registers": registers,
            "sha256": sha_overrides.get(path, hashlib.sha256(body(doc)).hexdigest()),
        }

    return {
        "mbmap_index": 1,
        "maps": [
            item(SMALL_PATH, SMALL_MAP, "X1", 3),
            item(BIG_PATH, BIG_MAP, "Big", 120),
            {"path": "maps/zeta/z.mbmap.json", "vendor": "Zeta", "model": "Z", "sha256": "0" * 64},
        ],
    }


@pytest.fixture
def library(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    aioclient_mock.get(INDEX_URL, content=body(index()))
    aioclient_mock.get(RAW + SMALL_PATH, content=body(SMALL_MAP))
    aioclient_mock.get(RAW + BIG_PATH, content=body(BIG_MAP))
    return aioclient_mock


async def start(hass: HomeAssistant, name: str = ""):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: MBMAP_CHOICE, CONF_NAME: name}
    )


async def step(hass: HomeAssistant, result, data):
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


def options(result, field) -> list[tuple[str, str]]:
    selector = next(v for k, v in result["data_schema"].schema.items() if str(k) == field)
    return [(o["value"], o["label"]) for o in selector.config["options"]]


async def test_picker_offers_the_library_last(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    choices = next(iter(result["data_schema"].schema.values())).container
    assert list(choices)[-1] == MBMAP_CHOICE
    assert choices[MBMAP_CHOICE].startswith("More devices: import from the mbmap library")

    hass.config.language = "de-AT"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    choices = next(iter(result["data_schema"].schema.values())).container
    assert choices[MBMAP_CHOICE].startswith("Weitere Geräte")


async def test_import_a_small_map(hass: HomeAssistant, library) -> None:
    result = await start(hass, name="Meter")
    assert result["step_id"] == "mbmap_vendor"
    assert result["description_placeholders"]["maps"] == "3"
    assert result["description_placeholders"]["vendors"] == "2"
    assert options(result, CONF_MBMAP_VENDOR) == [("Acme", "Acme (2)"), ("Zeta", "Zeta (1)")]

    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    assert result["step_id"] == "mbmap_model"
    assert options(result, CONF_MBMAP_MAP) == [
        (BIG_PATH, "Big · 120 registers · official"),
        (SMALL_PATH, "X1 · 3 registers · official"),
    ]

    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    assert result["step_id"] == "mbmap_import"
    path = Path(hass.config.config_dir) / DOMAIN / "mbmap-acme-x-1.yaml"
    placeholders = result["description_placeholders"]
    assert placeholders["path"] == str(path)
    assert placeholders["bundled_dir"] == "custom_components/modbus_connect/device_configs/"
    assert placeholders["backup"] == "—"
    assert (placeholders["entities"], placeholders["registers"], placeholders["skipped"]) == (
        "2", "3", "1")
    assert placeholders["platforms"] == "1 number, 1 sensor"
    assert "\n- 1 x has an address outside 0\\-65535 \\(Broken\\)" in placeholders["notes"]
    assert not result["data_schema"].schema  # a small device has no groups to choose
    assert not path.exists()  # nothing is written before the user confirms

    with patch_probe(True), patch_setup():
        result = await step(hass, result, {})
        text = path.read_text(encoding="utf-8")
        result = await pick(hass, result, "connection")
        # the map's factory settings prefill the connection form
        assert form_defaults(result)[CONF_SLAVE_ID] == 7
        assert form_defaults(result)[CONF_PORT] == 1502
        result = await step(hass, result, CONNECTION)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Meter"
    assert result["data"][CONF_FILENAME] == "mbmap-acme-x-1.yaml"
    # the saved file says what it is, where it belongs and where it must not go
    assert f"#   {SMALL_PATH}, revision 3, status \"official\"." in text
    assert "# UNTESTED." in text
    assert f"# touches it. It belongs here: {path}" in text
    assert "# Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    assert "#   - 1 x has an address outside 0-65535 (Broken)" in text
    device = await async_load_device(hass, "mbmap-acme-x-1.yaml")
    assert device.untested and device.model == "X1"
    assert [e.key for e in device.entities] == ["setpoint", "voltage"]


async def test_serial_defaults_come_from_the_map(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    result = await step(hass, result, {})
    with patch("custom_components.modbus_connect.config_flow._list_serial_ports", return_value=[]):
        result = await pick(hass, result, "serial")
    defaults = form_defaults(result)
    assert (defaults[CONF_BAUDRATE], defaults[CONF_PARITY]) == ("19200", "e")
    assert (defaults["bytesize"], defaults["stopbits"]) == ("8", "2")


async def test_import_a_large_map_with_a_choice_of_groups(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: BIG_PATH})
    assert result["step_id"] == "mbmap_import"
    assert options(result, CONF_MBMAP_GROUPS) == [("first", "First (60)"), ("second", "Second (60)")]
    assert form_defaults(result)[CONF_MBMAP_GROUPS] == ["first"]
    assert result["description_placeholders"]["notes"] == "\n- —"

    result = await step(hass, result, {CONF_MBMAP_GROUPS: ["second"]})
    assert result["type"] is FlowResultType.MENU
    device = await async_load_device(hass, "mbmap-acme-big.yaml")
    assert device.default_groups == ("second",)
    with patch("custom_components.modbus_connect.config_flow._list_serial_ports", return_value=[]):
        result = await pick(hass, result, "serial")
    # a baud rate the form does not offer is not prefilled
    assert form_defaults(result)[CONF_BAUDRATE] == "9600"


async def test_an_existing_file_is_kept_as_a_backup(hass: HomeAssistant, library) -> None:
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mbmap-acme-x-1.yaml").write_text("my own edits\n", encoding="utf-8")

    result = await start(hass)
    # a file that is no device file at all does not break the picker
    assert result["step_id"] == "mbmap_vendor"
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    assert result["description_placeholders"]["backup"] == "mbmap-acme-x-1.yaml.bak"
    result = await step(hass, result, {})
    assert result["type"] is FlowResultType.MENU
    assert (directory / "mbmap-acme-x-1.yaml.bak").read_text(encoding="utf-8") == "my own edits\n"
    assert "manufacturer: Acme" in (directory / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8")


async def test_many_notes_are_cut_short(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    with patch("custom_components.modbus_connect.config_flow._MAX_SUMMARY_NOTES", 1):
        result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    assert result["description_placeholders"]["notes"].endswith("\n- …")


@pytest.mark.parametrize(
    "mock", [{"status": 500}, {"exc": TimeoutError()}, {"content": b"not json"},
             {"content": b'{"maps": []}'}, {"content": b"x" * (8 * 1024 * 1024 + 1)}]
)
async def test_library_unreachable(hass: HomeAssistant, aioclient_mock, mock) -> None:
    aioclient_mock.get(INDEX_URL, **mock)
    result = await start(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "mbmap_unavailable"}

    # the user can try again once the library answers
    aioclient_mock.clear_requests()
    aioclient_mock.get(INDEX_URL, content=body(index()))
    result = await step(hass, result, {CONF_FILENAME: MBMAP_CHOICE})
    assert result["step_id"] == "mbmap_vendor"


@pytest.mark.parametrize(
    ("mock", "sha", "error"),
    [
        ({"status": 404}, None, "mbmap_download_failed"),
        ({"content": body(SMALL_MAP)}, "f" * 64, "mbmap_download_failed"),
        ({"content": b"not json"}, hashlib.sha256(b"not json").hexdigest(), "mbmap_invalid"),
        ({"content": b'{"mbmap": 1}'}, hashlib.sha256(b'{"mbmap": 1}').hexdigest(),
         "mbmap_invalid"),
    ],
)
async def test_map_download_or_conversion_fails(
    hass: HomeAssistant, aioclient_mock, mock, sha, error
) -> None:
    overrides = {SMALL_PATH: sha} if sha else {}
    aioclient_mock.get(INDEX_URL, content=body(index(**overrides)))
    aioclient_mock.get(RAW + SMALL_PATH, **mock)
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    assert result["step_id"] == "mbmap_model"
    assert result["errors"] == {"base": error}


async def test_file_cannot_be_written(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    with patch.object(Path, "write_text", side_effect=OSError("read-only")):
        result = await step(hass, result, {})
    assert result["step_id"] == "mbmap_import"
    assert result["errors"] == {"base": "mbmap_save_failed"}


async def test_reconfigure_does_not_offer_the_library(hass: HomeAssistant) -> None:
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_FILENAME: "test.yaml", **CONNECTION})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    choices = next(iter(result["data_schema"].schema.values())).container
    assert MBMAP_CHOICE not in choices


async def test_text_of_a_map_is_not_rendered_as_markdown(hass: HomeAssistant, aioclient_mock) -> None:
    evil = {
        **SMALL_MAP, "model": "X1 [click](https://evil.example) <img src=x> www.evil.example a@b.example",
        "registers": [{"name": "![x](https://evil.example/p.png)\n\n# Big", "area": "holding",
                       "address": 70000, "type": "uint16"}, *SMALL_MAP["registers"][:1]],
    }
    listing = index()
    listing["maps"][0]["sha256"] = hashlib.sha256(body(evil)).hexdigest()
    listing["maps"][0]["status"] = "**bold**"
    aioclient_mock.get(INDEX_URL, content=body(listing))
    aioclient_mock.get(RAW + SMALL_PATH, content=body(evil))
    result = await start(hass)
    result = await step(hass, result, {CONF_MBMAP_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_MBMAP_MAP: SMALL_PATH})
    placeholders = result["description_placeholders"]
    assert placeholders["device"] == (
        "Acme X1 \\[click\\]\\(https\\:\\/\\/evil\\.example\\) \\<img src\\=x\\> "
        "www\\.evil\\.example a\\@b\\.example")
    assert placeholders["status"] == "\\*\\*bold\\*\\*"
    notes = placeholders["notes"]
    assert notes.count("\n") == 1 and "\\!\\[x\\]\\(https" in notes and "\\# Big" in notes
