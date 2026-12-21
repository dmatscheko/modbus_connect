"""The config flow's imports: the online mbmap library, modbus_local_gateway and
the user's own sources folders (downloads mocked)."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.modbus_connect.config_flow import (
    CONF_IMPORT_FILE,
    CONF_IMPORT_GROUPS,
    CONF_IMPORT_SLUG,
    CONF_IMPORT_VENDOR,
    LOCAL_CHOICE,
    MBMAP_CHOICE,
    MLG_CHOICE,
)
from custom_components.modbus_connect.const import (
    CONF_BAUDRATE,
    CONF_FILENAME,
    CONF_PARITY,
    CONF_SLAVE_ID,
    DOMAIN,
)
from custom_components.modbus_connect.importers import modbus_local_gateway as mlg
from custom_components.modbus_connect.importers.library import INDEX_URL, MLG_TREE_URL
from custom_components.modbus_connect.loader import async_load_device, device_source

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


async def start(hass: HomeAssistant, name: str = "", choice: str = MBMAP_CHOICE):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_FILENAME: choice, CONF_NAME: name}
    )


async def step(hass: HomeAssistant, result, data):
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


def options(result, field) -> list[tuple[str, str]]:
    selector = next(v for k, v in result["data_schema"].schema.items() if str(k) == field)
    return [(o["value"], o["label"]) for o in selector.config["options"]]


async def test_picker_offers_the_imports_first(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    choices = next(iter(result["data_schema"].schema.values())).container
    # no sources folder of the user's own: nothing to build locally
    assert list(choices)[:2] == [MBMAP_CHOICE, MLG_CHOICE]
    # then the tested device files, then the untested ones, each in order
    labels = list(choices.values())[2:]
    untested = ["(untested)" in label for label in labels]
    assert untested == sorted(untested)
    assert True in untested
    assert False in untested
    first = untested.index(True)
    assert labels[:first] == sorted(labels[:first])
    assert labels[first:] == sorted(labels[first:])
    assert choices[MBMAP_CHOICE].startswith("More devices: import from the mbmap library")
    assert choices[MLG_CHOICE].startswith("More devices: import from modbus_local_gateway")
    # the sources folders are never offered as device files
    assert not any("sources" in name or "augment" in name for name in choices)

    hass.config.language = "de-AT"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    choices = next(iter(result["data_schema"].schema.values())).container
    assert choices[MBMAP_CHOICE].startswith("Weitere Geräte")


async def test_import_a_small_map(hass: HomeAssistant, library) -> None:
    result = await start(hass, name="Meter")
    assert result["step_id"] == "import_vendor"
    assert result["description_placeholders"]["files"] == "3"
    assert result["description_placeholders"]["source"] == "the mbmap library"
    assert result["description_placeholders"]["vendors"] == "2"
    assert options(result, CONF_IMPORT_VENDOR) == [("Acme", "Acme (2)"), ("Zeta", "Zeta (1)")]

    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    assert result["step_id"] == "import_file"
    assert options(result, CONF_IMPORT_FILE) == [
        (BIG_PATH, "Big · 120 registers · official"),
        (SMALL_PATH, "X1 · 3 registers · official"),
    ]

    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["step_id"] == "import_save"
    path = Path(hass.config.config_dir) / DOMAIN / "mbmap-acme-x-1.yaml"
    placeholders = result["description_placeholders"]
    assert placeholders["path"] == str(path)
    assert placeholders["bundled_dir"] == "custom_components/modbus_connect/device_configs/"
    assert (placeholders["entities"], placeholders["registers"], placeholders["skipped"]) == (
        "2", "3", "1")
    assert placeholders["platforms"] == "1 number, 1 sensor"
    assert "\n- 1 x has an address outside 0\\-65535 \\(Broken\\)" in placeholders["notes"]
    assert placeholders["origin"] == "the mbmap library\\: maps\\/acme\\/x\\-1\\.mbmap\\.json"
    assert (placeholders["status"], placeholders["rules"]) == ("official", "—")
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
    assert "# Imported from the mbmap library (https://github.com/nobrega8/mbmap-library):" in text
    assert f"#   {SMALL_PATH}, revision 3, status \"official\"." in text
    assert "# UNTESTED." in text
    assert f"# touches it. It belongs here: {path}" in text
    assert "# Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    assert "#   - 1 x has an address outside 0-65535 (Broken)" in text
    device = await async_load_device(hass, "mbmap-acme-x-1.yaml")
    assert device.untested
    assert device.model == "X1"
    assert [e.key for e in device.entities] == ["setpoint", "voltage"]


async def test_serial_defaults_come_from_the_map(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    result = await step(hass, result, {})
    with patch("custom_components.modbus_connect.config_flow._list_serial_ports", return_value=[]):
        result = await pick(hass, result, "serial")
    defaults = form_defaults(result)
    assert (defaults[CONF_BAUDRATE], defaults[CONF_PARITY]) == ("19200", "e")
    assert (defaults["bytesize"], defaults["stopbits"]) == ("8", "2")


async def test_import_a_large_map_with_a_choice_of_groups(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: BIG_PATH})
    assert result["step_id"] == "import_save"
    assert options(result, CONF_IMPORT_GROUPS) == [("first", "First (60)"), ("second", "Second (60)")]
    assert form_defaults(result)[CONF_IMPORT_GROUPS] == ["first"]
    assert result["description_placeholders"]["notes"] == "\n- —"

    result = await step(hass, result, {CONF_IMPORT_GROUPS: ["second"]})
    assert result["type"] is FlowResultType.MENU
    device = await async_load_device(hass, "mbmap-acme-big.yaml")
    assert device.default_groups == ("second",)
    with patch("custom_components.modbus_connect.config_flow._list_serial_ports", return_value=[]):
        result = await pick(hass, result, "serial")
    # a baud rate the form does not offer is not prefilled
    assert form_defaults(result)[CONF_BAUDRATE] == "9600"


async def test_a_second_device_of_the_saved_file_gets_the_same_defaults(
    hass: HomeAssistant, library
) -> None:
    """The defaults are in the saved device file, not only in the flow that imported it."""
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    await step(hass, result, {})  # saved; this flow is left at the connection type

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await step(hass, result, {CONF_FILENAME: "mbmap-acme-x-1.yaml", CONF_NAME: ""})
    with patch("custom_components.modbus_connect.config_flow._list_serial_ports", return_value=[]):
        result = await pick(hass, result, "serial")
    defaults = form_defaults(result)
    assert (defaults[CONF_SLAVE_ID], defaults[CONF_BAUDRATE]) == (7, "19200")
    assert (defaults[CONF_PARITY], defaults["stopbits"]) == ("e", "2")


OWN_FILE = (
    "device: {manufacturer: Mine, model: Edited}\n"
    "holding:\n  t: {address: 0, ha: {platform: sensor, name: T}}\n"
)


async def test_an_existing_file_is_used_and_never_replaced(hass: HomeAssistant, library) -> None:
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mbmap-acme-x-1.yaml").write_text(OWN_FILE, encoding="utf-8")

    result = await start(hass, name="Mine")
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    # no summary of an import that is not saved: the user is told what happens
    assert result["step_id"] == "import_exists"
    assert result["description_placeholders"]["path"] == str(directory / "mbmap-acme-x-1.yaml")
    result = await step(hass, result, {})
    assert result["type"] is FlowResultType.MENU  # on with the file that is there
    assert (directory / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8") == OWN_FILE
    assert [p.name for p in directory.iterdir()] == ["mbmap-acme-x-1.yaml"]  # no backup either
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert flow._device.manufacturer == "Mine"


async def test_an_existing_file_that_is_invalid_is_reported_not_replaced(
    hass: HomeAssistant, library
) -> None:
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mbmap-acme-x-1.yaml").write_text("my own notes\n", encoding="utf-8")
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    result = await step(hass, result, {})
    assert result["step_id"] == "import_exists"
    assert result["errors"] == {"base": "invalid_device_file"}
    assert "mbmap-acme-x-1.yaml" in result["description_placeholders"]["failed"]
    assert (directory / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8") == "my own notes\n"


async def test_a_file_that_appears_while_the_summary_is_open_is_kept(
    hass: HomeAssistant, library
) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["step_id"] == "import_save"
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mbmap-acme-x-1.yaml").write_text(OWN_FILE, encoding="utf-8")
    result = await step(hass, result, {})
    assert result["step_id"] == "import_exists"
    assert (directory / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8") == OWN_FILE


async def test_many_notes_are_cut_short(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    with patch("custom_components.modbus_connect.config_flow._MAX_SUMMARY_NOTES", 1):
        result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["description_placeholders"]["notes"].endswith("\n- …")


@pytest.mark.parametrize(
    "mock", [{"status": 500}, {"exc": TimeoutError()}, {"content": b"not json"},
             {"content": b'{"maps": []}'}, {"content": b"x" * (8 * 1024 * 1024 + 1)}]
)
async def test_library_unreachable(hass: HomeAssistant, aioclient_mock, mock) -> None:
    aioclient_mock.get(INDEX_URL, **mock)
    result = await start(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "import_unavailable"}

    # the user can try again once the library answers
    aioclient_mock.clear_requests()
    aioclient_mock.get(INDEX_URL, content=body(index()))
    result = await step(hass, result, {CONF_FILENAME: MBMAP_CHOICE})
    assert result["step_id"] == "import_vendor"


@pytest.mark.parametrize(
    ("mock", "sha", "error"),
    [
        ({"status": 404}, None, "import_download_failed"),
        ({"content": body(SMALL_MAP)}, "f" * 64, "import_download_failed"),
        ({"content": b"not json"}, hashlib.sha256(b"not json").hexdigest(), "import_invalid"),
        ({"content": b'{"mbmap": 1}'}, hashlib.sha256(b'{"mbmap": 1}').hexdigest(),
         "import_invalid"),
    ],
)
async def test_map_download_or_conversion_fails(
    hass: HomeAssistant, aioclient_mock, mock, sha, error
) -> None:
    overrides = {SMALL_PATH: sha} if sha else {}
    aioclient_mock.get(INDEX_URL, content=body(index(**overrides)))
    aioclient_mock.get(RAW + SMALL_PATH, **mock)
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["step_id"] == "import_file"
    assert result["errors"] == {"base": error}


async def test_file_cannot_be_written(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    real_open = Path.open

    def opening(self, mode="r", **kwargs):
        if mode == "x":
            real_open(self, mode, **kwargs).close()
            raise OSError("full")
        return real_open(self, mode, **kwargs)

    with patch.object(Path, "open", opening):
        result = await step(hass, result, {})
    assert result["step_id"] == "import_save"
    assert result["errors"] == {"base": "import_save_failed"}
    # no incomplete file is left behind
    assert not list((Path(hass.config.config_dir) / DOMAIN).glob("*.yaml"))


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
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    placeholders = result["description_placeholders"]
    assert placeholders["device"] == (
        "Acme X1 \\[click\\]\\(https\\:\\/\\/evil\\.example\\) \\<img src\\=x\\> "
        "www\\.evil\\.example a\\@b\\.example")
    assert placeholders["status"] == "\\*\\*bold\\*\\*"
    notes = placeholders["notes"]
    assert notes.count("\n") == 1
    assert "\\!\\[x\\]\\(https" in notes
    assert "\\# Big" in notes


# --- modbus_local_gateway ---------------------------------------------------------

MLG_FILE = {
    "device": {"manufacturer": "Eastron", "model": "SDM630", "max_register_read": 40},
    "read_only_word": {
        "voltage": {"name": "Phase 1 line to neutral volts", "address": 0, "float": True,
                    "size": 2, "unit_of_measurement": "Volts"},
        "energy": {"name": "Import", "address": 72, "float": True, "size": 2,
                   "unit_of_measurement": "kWh"},
    },
    "read_write_word": {"odd": {"address": 5, "control": "number"}},
}
MLG_RAW = (
    f"https://raw.githubusercontent.com/timlaing/modbus_local_gateway/{mlg.REF}/{mlg.CONFIG_DIR}/"
)


def git_blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def mlg_tree(files: dict[str, bytes]) -> bytes:
    tree = [{"path": f"{mlg.CONFIG_DIR}/{name}", "type": "blob", "sha": git_blob(data)}
            for name, data in files.items()]
    tree += [
        {"path": mlg.CONFIG_DIR, "type": "tree", "sha": "0" * 40},
        {"path": f"{mlg.CONFIG_DIR}/sub/Nested.yaml", "type": "blob", "sha": "0" * 40},
        {"path": f"{mlg.CONFIG_DIR}/notes.txt", "type": "blob", "sha": "0" * 40},
        {"path": "README.md", "type": "blob", "sha": "0" * 40},
        "junk",
    ]
    return json.dumps({"tree": tree}).encode()


def mock_mlg(aioclient_mock, files: dict[str, bytes]) -> None:
    aioclient_mock.get(MLG_TREE_URL, content=mlg_tree(files))
    for name, data in files.items():
        aioclient_mock.get(MLG_RAW + name.replace(" ", "%20"), content=data)


async def test_import_from_modbus_local_gateway_without_rules(
    hass: HomeAssistant, aioclient_mock
) -> None:
    mock_mlg(aioclient_mock, {"My Meter.yaml": yaml.safe_dump(MLG_FILE).encode()})
    result = await start(hass, choice=MLG_CHOICE)
    # this source has no manufacturers to pick from: straight to the files
    assert result["step_id"] == "import_file"
    assert options(result, CONF_IMPORT_FILE) == [("My Meter.yaml", "My Meter")]
    assert result["description_placeholders"]["source"] == "modbus_local_gateway"
    result = await step(hass, result, {CONF_IMPORT_FILE: "My Meter.yaml"})
    assert result["step_id"] == "import_save"
    placeholders = result["description_placeholders"]
    path = Path(hass.config.config_dir) / DOMAIN / "mlg-my-meter.yaml"
    assert placeholders["path"] == str(path)
    assert (placeholders["entities"], placeholders["registers"], placeholders["skipped"]) == (
        "2", "3", "1")
    assert (placeholders["status"], placeholders["rules"]) == ("—", "—")
    assert "odd\\: number without" in placeholders["notes"]
    result = await step(hass, result, {})
    assert result["type"] is FlowResultType.MENU
    text = path.read_text(encoding="utf-8")
    assert "# Imported from modbus_local_gateway (https://github.com/timlaing/modbus_local_gateway):" in text
    assert "#   My Meter.yaml." in text
    assert "# Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    device = await async_load_device(hass, "mlg-my-meter.yaml")
    assert device.untested
    assert device.manufacturer == "Eastron"


async def test_import_with_the_bundled_rules(hass: HomeAssistant, aioclient_mock) -> None:
    """The bundled sources folder that names the upstream file gives the import
    its rules, its translations and its name."""
    mock_mlg(aioclient_mock, {"SDM630.yaml": yaml.safe_dump(MLG_FILE).encode()})
    result = await start(hass, choice=MLG_CHOICE)
    result = await step(hass, result, {CONF_IMPORT_FILE: "SDM630.yaml"})
    placeholders = result["description_placeholders"]
    path = Path(hass.config.config_dir) / DOMAIN / "eastron-sdm630.yaml"
    assert placeholders["path"] == str(path)
    assert placeholders["rules"] == "sources\\/eastron\\-sdm630\\/augment\\.yaml"
    result = await step(hass, result, {})
    assert result["type"] is FlowResultType.MENU
    text = path.read_text(encoding="utf-8")
    assert "# Changed by the bundled rules in sources/eastron-sdm630/augment.yaml." in text
    hass.config.language = "de"
    german = await async_load_device(hass, "eastron-sdm630.yaml")
    # the user's file now stands in for the bundled one of that name, still untested
    assert german.untested
    assert len(german.entities) == 2


async def test_the_users_sources_folder_replaces_the_bundled_one(
    hass: HomeAssistant, aioclient_mock
) -> None:
    mock_mlg(aioclient_mock, {"SDM630.yaml": yaml.safe_dump(MLG_FILE).encode()})
    sources = Path(hass.config.config_dir) / DOMAIN / "sources"
    (sources / "eastron-sdm630").mkdir(parents=True)  # empty: no rules at all
    (sources / "my-meter").mkdir()
    (sources / "my-meter" / "augment.yaml").write_text(
        "source: {importer: modbus_local_gateway, file: SDM630.yaml}\n"
        "ops:\n  - remove: {where: {key: energy}}\n  - set: {ha: {icon: 'mdi:x'}}\n"
        "    where: {key: nothing}\n",
        encoding="utf-8",
    )
    result = await start(hass, choice=MLG_CHOICE)
    result = await step(hass, result, {CONF_IMPORT_FILE: "SDM630.yaml"})
    placeholders = result["description_placeholders"]
    assert placeholders["path"].endswith("/my-meter.yaml")
    assert placeholders["entities"] == "1"
    assert "rule matched nothing\\: set where" in placeholders["notes"]
    result = await step(hass, result, {})
    text = (Path(hass.config.config_dir) / DOMAIN / "my-meter.yaml").read_text(encoding="utf-8")
    assert "# Changed by your rules in sources/my-meter/augment.yaml." in text
    assert "# Rules that matched nothing" in text


@pytest.mark.parametrize(
    ("tree", "file", "error", "step_id"),
    [
        (b"not json", None, "import_unavailable", "user"),
        (b'{"tree": []}', None, "import_unavailable", "user"),
        (b'{"no": "tree"}', None, "import_unavailable", "user"),
        (None, b"device: {}\n", "import_invalid", "import_file"),
        (None, b"a: [", "import_invalid", "import_file"),
    ],
)
async def test_modbus_local_gateway_errors(
    hass: HomeAssistant, aioclient_mock, tree, file, error, step_id
) -> None:
    if tree is not None:
        aioclient_mock.get(MLG_TREE_URL, content=tree)
    else:
        mock_mlg(aioclient_mock, {"X.yaml": file})
    result = await start(hass, choice=MLG_CHOICE)
    if tree is None:
        result = await step(hass, result, {CONF_IMPORT_FILE: "X.yaml"})
    assert result["step_id"] == step_id
    assert result["errors"] == {"base": error}


async def test_checksum_of_a_gateway_file(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(MLG_TREE_URL, content=mlg_tree({"X.yaml": b"one"}))
    aioclient_mock.get(MLG_RAW + "X.yaml", content=yaml.safe_dump(MLG_FILE).encode())
    result = await start(hass, choice=MLG_CHOICE)
    result = await step(hass, result, {CONF_IMPORT_FILE: "X.yaml"})
    assert result["errors"] == {"base": "import_download_failed"}


# --- the user's own sources folders -------------------------------------------------

LOCAL_DEVICE = """\
device:
  manufacturer: Acme
  model: Sommer
holding:
  setpoint:
    address: 1
    ha: {platform: number, name: Setpoint, min: 0, max: 10}
  mode:
    address: 2
    map: {0: "Off", 1: Auto}
    ha: {platform: select, name: Mode}
"""


async def test_build_from_the_users_own_sources(hass: HomeAssistant) -> None:
    sources = Path(hass.config.config_dir) / DOMAIN / "sources"
    (sources / "my-device").mkdir(parents=True)
    (sources / "my-device" / "device.yaml").write_text(LOCAL_DEVICE, encoding="utf-8")
    (sources / "my-device" / "augment.yaml").write_text(
        "ops:\n  - set: {ha: {max: 20}}\n    where: {key: setpoint}\n", encoding="utf-8"
    )
    (sources / "only-rules").mkdir()  # no device.yaml: nothing to build from
    (sources / "broken").mkdir()
    (sources / "broken" / "device.yaml").write_text("device: {manufacturer: A}\n", encoding="utf-8")
    for slug, device_text, rules in (
        ("empty-entity", "device: {manufacturer: A, model: B}\nholding:\n  x:\n", ""),
        ("bad-pattern", LOCAL_DEVICE, "ops: [{remove: true, where: {key_matches: '['}}]\n"),
        ("bad-ops", LOCAL_DEVICE, "ops: [remove]\n"),
        ("bad-rules", LOCAL_DEVICE, "- a list\n"),
    ):
        (sources / slug).mkdir()
        (sources / slug / "device.yaml").write_text(device_text, encoding="utf-8")
        if rules:
            (sources / slug / "augment.yaml").write_text(rules, encoding="utf-8")

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    choices = next(iter(result["data_schema"].schema.values())).container
    assert list(choices)[:3] == [MBMAP_CHOICE, MLG_CHOICE, LOCAL_CHOICE]
    result = await step(hass, result, {CONF_FILENAME: LOCAL_CHOICE, CONF_NAME: "Mine"})
    assert result["step_id"] == "import_local"
    assert result["description_placeholders"]["folder"] == str(sources)
    assert list(next(iter(result["data_schema"].schema.values())).config["options"]) == [
        "bad-ops", "bad-pattern", "bad-rules", "broken", "empty-entity", "my-device"]

    for slug in ("broken", "empty-entity", "bad-pattern", "bad-ops", "bad-rules"):
        result = await step(hass, result, {CONF_IMPORT_SLUG: slug})
        assert result["errors"] == {"base": "import_invalid"}, slug

    result = await step(hass, result, {CONF_IMPORT_SLUG: "my-device"})
    assert result["step_id"] == "import_save"
    placeholders = result["description_placeholders"]
    path = Path(hass.config.config_dir) / DOMAIN / "my-device.yaml"
    assert placeholders["path"] == str(path)
    assert placeholders["origin"] == "sources\\/my\\-device\\/"
    assert placeholders["rules"] == "sources\\/my\\-device\\/augment\\.yaml"
    assert (placeholders["entities"], placeholders["skipped"]) == ("2", "0")
    result = await step(hass, result, {})
    assert result["type"] is FlowResultType.MENU
    text = path.read_text(encoding="utf-8")
    assert f"# Generated from {sources / 'my-device'}" in text
    assert "Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    device = await async_load_device(hass, "my-device.yaml")
    assert not device.untested  # the user's own device: their call
    assert next(e for e in device.entities if e.key == "setpoint").ha["native_max_value"] == 20
    # the shared translations were applied to the user's own strings as well
    hass.config.language = "de"
    assert (await async_load_device(hass, "my-device.yaml")).model == "Sommer"
    # built again, the file is there: a sources folder of one's own has no versions
    result = await start(hass, choice=LOCAL_CHOICE)
    result = await step(hass, result, {CONF_IMPORT_SLUG: "my-device"})
    assert result["step_id"] == "import_exists"
    assert result["description_placeholders"]["version"] == ""


# --- the version an existing file was made from -----------------------------


async def _exists_note(hass: HomeAssistant, source: str | None) -> str:
    directory = Path(hass.config.config_dir) / DOMAIN
    directory.mkdir(parents=True, exist_ok=True)
    block = f"  source: {source}\n" if source else ""
    (directory / "mbmap-acme-x-1.yaml").write_text(
        f"device:\n  manufacturer: Mine\n  model: Edited\n{block}"
        "holding:\n  t: {address: 0, ha: {platform: sensor, name: T}}\n",
        encoding="utf-8",
    )
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["step_id"] == "import_exists"
    return result["description_placeholders"]["version"]


SMALL_SUM = hashlib.sha256(body(SMALL_MAP)).hexdigest()


async def test_an_imported_file_says_what_it_was_made_from(hass: HomeAssistant, library) -> None:
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    await step(hass, result, {})
    path = Path(hass.config.config_dir) / DOMAIN / "mbmap-acme-x-1.yaml"
    assert device_source(path) == {
        "importer": "mbmap", "file": SMALL_PATH, "revision": 3, "checksum": SMALL_SUM}
    # and importing it again finds the same version
    result = await start(hass)
    result = await step(hass, result, {CONF_IMPORT_VENDOR: "Acme"})
    result = await step(hass, result, {CONF_IMPORT_FILE: SMALL_PATH})
    assert result["description_placeholders"]["version"] == (
        "\n\nYour file was made from the version the source offers now (revision 3).")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{{checksum: {SMALL_SUM}}}", "made from the version the source offers now (revision 3)."),
        ("{revision: 3}", "made from the version the source offers now (revision 3)."),
        (f"{{revision: 2, checksum: '{'0' * 64}'}}",
         "your file is from revision 2, the source now offers revision 3."),
        ("{revision: 2}", "your file is from revision 2, the source now offers revision 3."),
        # the same revision number, and still another file
        (f"{{revision: 3, checksum: '{'0' * 64}'}}",
         "your file is from revision 3, the source now offers revision 3."),
        (f"{{checksum: '{'0' * 64}'}}",
         "your file is from another version, the source now offers revision 3."),
        (None, "does not say which version of the source it was made from"),
        ("{importer: mbmap, revision: true, checksum: 5}", "does not say which version"),
        ("nonsense", "does not say which version"),
    ],
)
async def test_an_existing_file_is_compared_with_the_source(
    hass: HomeAssistant, library, source, expected
) -> None:
    note = await _exists_note(hass, source)
    assert note.startswith("\n\n")
    assert expected in note
    assert ("rename or delete your file" in note) == ("the source now offers" in note)


async def test_the_version_note_in_german(hass: HomeAssistant, library) -> None:
    hass.config.language = "de"
    note = await _exists_note(hass, "{revision: 2}")
    assert "Deine Datei stammt aus Revision 2, die Quelle bietet jetzt Revision 3 an." in note
