"""Device file discovery and loading."""

from pathlib import Path

import pytest
import yaml
from homeassistant.core import HomeAssistant

from custom_components.modbus_connect.loader import (
    BUILTIN_DIR,
    _device_label,
    _load_file,
    async_list_devices,
    async_load_device,
    device_source,
    load_yaml,
)
from custom_components.modbus_connect.models import display_model
from custom_components.modbus_connect.schema import DeviceSchemaError

BUNDLED = sorted(BUILTIN_DIR.glob("*.yaml"))


@pytest.mark.parametrize("language", ["en", "de"])
@pytest.mark.parametrize("path", BUNDLED, ids=[p.name for p in BUNDLED])
def test_bundled_device_file_parses(path: Path, language: str) -> None:
    """Every shipped device file must parse and define at least one entity.

    Parsed in both catalog languages: parse_device also enforces that every
    entity keeps a distinct display name, so this proves no translation
    collapses two names either.
    """
    device = _load_file(path, path.name.lower(), language)
    assert device.entities

GOOD = """
device: {manufacturer: Acme, model: X1}
holding:
  t: {address: 0, ha: {platform: sensor}}
"""


def user_dir(hass: HomeAssistant) -> Path:
    directory = Path(hass.config.config_dir) / "modbus_connect"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@pytest.mark.parametrize("path", BUNDLED, ids=[p.name for p in BUNDLED])
def test_picker_shows_the_model_the_loaded_file_has(path: Path) -> None:
    """Read from the device block and one line of the catalog, but the same text."""
    for language in ("en", "de", "de-CH"):
        device = _load_file(path, path.name, language)
        assert _device_label(path, path.name, language) == (
            device.manufacturer, display_model(device.model, device.untested, language),
            device.untested,
        )


@pytest.mark.parametrize(
    "catalog",
    [
        "translations:\n  Pumpe 1: {en: Pump 1}\n",
        "translations:\n    # note\n\n    Pumpe 12: {en: no}\n    'Pumpe 1':\n        en: Pump 1\n"
        "    Other: {en: Pumpe 1}\n",
        "translations:\n  Not Pumpe 1:\n    en: X\n  Pumpe 1:\n    de: Pumpe 1\n    en: Pump 1\n",
    ],
)
def test_picker_finds_the_model_in_a_hand_written_catalog(tmp_path: Path, catalog: str) -> None:
    path = tmp_path / "x.yaml"
    head = "device: {manufacturer: Acme, model: Pumpe 1}\nholding:\n  t: {address: 0}\n"
    path.write_text(head + catalog, encoding="utf-8")
    assert _device_label(path, "x.yaml", "en") == ("Acme", "Pump 1", False)
    path.write_text(catalog + head, encoding="utf-8")
    assert _device_label(path, "x.yaml", "en") == ("Acme", "Pump 1", False)
    # no translation for it, or a broken one: the model as written
    path.write_text(head + "translations:\n  Pumpe 1: [\n", encoding="utf-8")
    assert _device_label(path, "x.yaml", "en") == ("Acme", "Pumpe 1", False)


@pytest.mark.parametrize("field", ["model: 3000", "model: [a]", "model: ''"])
async def test_picker_does_not_list_a_model_that_is_no_text(
    hass: HomeAssistant, field: str
) -> None:
    (user_dir(hass) / "number.yaml").write_text(
        f"device:\n  manufacturer: Acme\n  {field}\nholding:\n  t: {{address: 0}}\n",
        encoding="utf-8",
    )
    devices, errors = await async_list_devices(hass)
    assert "number.yaml" not in devices
    assert "in quotes" in errors["number.yaml"]


async def test_missing_file(hass: HomeAssistant) -> None:
    with pytest.raises(DeviceSchemaError, match="not found"):
        await async_load_device(hass, "ghost.yaml")


async def test_invalid_yaml_reported(hass: HomeAssistant) -> None:
    (user_dir(hass) / "broken.yaml").write_text("{:", encoding="utf-8")
    with pytest.raises(DeviceSchemaError, match="invalid YAML"):
        await async_load_device(hass, "broken.yaml")


async def test_list_devices_skips_invalid_files_and_reports_them(
    hass: HomeAssistant,
) -> None:
    directory = user_dir(hass)
    (directory / "good.yaml").write_text(GOOD, encoding="utf-8")
    (directory / "broken.yaml").write_text("{:", encoding="utf-8")
    (directory / "bad_schema.yaml").write_text("device: {}", encoding="utf-8")

    devices, errors = await async_list_devices(hass)
    assert devices["good.yaml"] == ("Acme", "X1", False)  # read from the device: block only
    assert "broken.yaml" not in devices
    assert "bad_schema.yaml" not in devices  # device: block lacks manufacturer/model
    # every skipped file gets a one-line reason, always led by its name
    assert set(errors) == {"broken.yaml", "bad_schema.yaml"}
    assert errors["bad_schema.yaml"].startswith("bad_schema.yaml: ")
    assert errors["broken.yaml"].startswith("broken.yaml: ")
    assert "\n" not in errors["broken.yaml"]  # YAML errors are multi-line


async def test_non_utf8_file_is_skipped_not_fatal(hass: HomeAssistant) -> None:
    """A user file saved in another encoding is reported like any broken file —
    it must not take the picker (or the entry setup) down with a traceback."""
    path = user_dir(hass) / "latin1.yaml"
    path.write_bytes("device: {manufacturer: Acme, model: Wärme}\n".encode("latin-1"))
    devices, errors = await async_list_devices(hass)
    assert "latin1.yaml" not in devices
    assert errors["latin1.yaml"].startswith("latin1.yaml: cannot read")
    with pytest.raises(DeviceSchemaError, match="cannot read"):
        await async_load_device(hass, "latin1.yaml")


async def test_list_devices_reads_only_the_head(hass: HomeAssistant) -> None:
    """The picker must not need a valid entity map — a file whose device: block is
    fine but whose entities are broken still lists (it fails later, on selection)."""
    bad_entities = (
        "device: {manufacturer: Acme, model: X9}\n"
        "holding:\n  t: {address: 0, ha: {platform: not_a_real_platform}}\n"
    )
    (user_dir(hass) / "listable.yaml").write_text(bad_entities, encoding="utf-8")
    devices, errors = await async_list_devices(hass)
    assert devices["listable.yaml"] == ("Acme", "X9", False)
    assert "listable.yaml" not in errors
    # ...but a full load rejects it
    with pytest.raises(DeviceSchemaError):
        await async_load_device(hass, "listable.yaml")


async def test_picker_marks_untested_device_files(hass: HomeAssistant) -> None:
    """The device picker says so when a file declares itself untested — in the
    server's language — and leaves every other file's model alone."""
    devices, _ = await async_list_devices(hass)
    assert devices["eastron-sdm630.yaml"] == ("Eastron", "SDM-630 (untested)", True)
    assert devices["solax-x3-hac.yaml"] == ("SolaX Power", "X3-HAC (11 kW)", False)

    hass.config.language = "de"
    devices, _ = await async_list_devices(hass)
    assert devices["eastron-sdm630.yaml"] == ("Eastron", "SDM-630 (ungetestet)", True)


async def test_user_file_overrides_builtin(hass: HomeAssistant) -> None:
    (user_dir(hass) / "test.yaml").write_text(GOOD, encoding="utf-8")
    device = await async_load_device(hass, "Test.yaml")  # lookup is case-insensitive
    assert device.manufacturer == "Acme"


async def test_a_used_untested_bundled_file_becomes_a_user_file(hass: HomeAssistant) -> None:
    """Untested files do not stay bundled: the one an entry uses is copied to
    the user's folder, where the same name overrides the bundled file."""
    from custom_components.modbus_connect.loader import BUILTIN_DIR, async_keep_untested

    target = user_dir(hass) / "eastron-sdm630.yaml"
    assert await async_keep_untested(hass, "Eastron-SDM630.yaml") == target
    text = target.read_text(encoding="utf-8")
    bundled = (BUILTIN_DIR / "eastron-sdm630.yaml").read_text(encoding="utf-8")
    assert text.startswith("# Copied to this folder by Modbus Connect")
    assert text.endswith(bundled)
    # the copy is the file that loads now, and it is still marked untested
    device = await async_load_device(hass, "eastron-sdm630.yaml")
    assert device.untested
    # it is a user file from here on: never copied over again
    target.write_text(text + "# my edit\n", encoding="utf-8")
    assert await async_keep_untested(hass, "eastron-sdm630.yaml") is None
    assert target.read_text(encoding="utf-8").endswith("# my edit\n")


async def test_tested_user_and_missing_files_are_not_copied(hass: HomeAssistant) -> None:
    from custom_components.modbus_connect.loader import async_keep_untested

    (user_dir(hass) / "good.yaml").write_text(GOOD, encoding="utf-8")
    for name in ("solax-x3-hac.yaml", "good.yaml", "does_not_exist.yaml"):
        assert await async_keep_untested(hass, name) is None
    assert not (user_dir(hass) / "solax-x3-hac.yaml").exists()


async def test_a_copy_that_fails_leaves_the_bundled_file_in_use(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    from unittest.mock import patch

    from custom_components.modbus_connect.loader import async_keep_untested

    class Full:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, text):
            raise OSError("full")

    real_open = Path.open

    def opening(self, mode="r", **kwargs):
        if mode == "x":
            real_open(self, mode, **kwargs).close()
            return Full()
        return real_open(self, mode, **kwargs)

    with patch.object(Path, "open", opening):
        assert await async_keep_untested(hass, "eastron-sdm630.yaml") is None
    assert "Could not copy the untested device file" in caplog.text
    assert not (user_dir(hass) / "eastron-sdm630.yaml").exists()
    assert (await async_load_device(hass, "eastron-sdm630.yaml")).untested


async def test_the_copy_never_overwrites_a_file_of_the_user(hass: HomeAssistant) -> None:
    """Whatever is in the user's folder under that name stays as it is — also a
    file the device list does not show, and one that appears at the last moment."""
    from unittest.mock import patch

    from custom_components.modbus_connect import loader

    target = user_dir(hass) / "eastron-sdm630.yaml"
    target.write_text("my own heavily edited file\n", encoding="utf-8")
    # even if the lookup does not see the user's file, the write refuses
    with patch.object(loader, "_discover", return_value={"eastron-sdm630.yaml": loader.BUILTIN_DIR / "eastron-sdm630.yaml"}):
        assert await loader.async_keep_untested(hass, "eastron-sdm630.yaml") is None
    assert target.read_text(encoding="utf-8") == "my own heavily edited file\n"


def test_device_source_of_a_file(tmp_path: Path) -> None:
    path = tmp_path / "a.yaml"
    path.write_text(
        "# header\ndevice:\n  manufacturer: A\n  model: X\n  source:\n    importer: mbmap\n"
        "    revision: 4\nholding:\n  x: {address: 1}\n",
        encoding="utf-8",
    )
    assert device_source(path) == {"importer": "mbmap", "revision": 4}
    for text in ("device: {manufacturer: A, model: X}\n", "device: {source: text}\n",
                 "just notes\n", "device: [\n", ""):
        path.write_text(text, encoding="utf-8")
        assert device_source(path) == {}
    assert device_source(tmp_path / "missing.yaml") == {}


@pytest.mark.parametrize("model", ["1000-20-30", "2024-02-30", "0x_"])
async def test_a_value_yaml_cannot_read_is_reported_for_that_file_only(
    hass: HomeAssistant, model: str
) -> None:
    """Unquoted, these look like a date or a number to YAML but are none."""
    (user_dir(hass) / "good.yaml").write_text(GOOD, encoding="utf-8")
    (user_dir(hass) / "odd.yaml").write_text(
        f"device: {{manufacturer: Acme, model: {model}}}\n", encoding="utf-8"
    )
    devices, errors = await async_list_devices(hass)
    assert "good.yaml" in devices
    assert errors["odd.yaml"].startswith("odd.yaml: invalid YAML")
    assert device_source(user_dir(hass) / "odd.yaml") == {}
    with pytest.raises(DeviceSchemaError, match="invalid YAML"):
        await async_load_device(hass, "odd.yaml")


async def test_yaml_merge_keys(hass: HomeAssistant) -> None:
    (user_dir(hass) / "merge.yaml").write_text(
        "device: {manufacturer: Acme, model: X1}\n"
        "holding:\n"
        "  a: &a {address: 1, scan_interval: 10, ha: {platform: sensor}}\n"
        "  b: &b {<<: *a, address: 2, scan_interval: 20}\n"
        "  c: {<<: *b, address: 3}\n",
        encoding="utf-8",
    )
    device = await async_load_device(hass, "merge.yaml")
    assert [(e.key, e.address, e.scan_interval) for e in device.entities] == [
        ("a", 1, 10), ("b", 2, 20), ("c", 3, 20)]


def test_yaml_merge_keys_in_any_order_and_real_duplicates() -> None:
    # "outer" is built before the mapping it merges is, two levels down
    text = "x: {deep: {b: &b {<<: {k: 1}, k: 2}}}\nouter: {<<: *b, k: 3}\n"
    assert load_yaml(text) == {"x": {"deep": {"b": {"k": 2}}}, "outer": {"k": 3}}
    with pytest.raises(yaml.YAMLError, match="duplicate key 'k'"):
        load_yaml("a: &a {k: 1}\nb: {<<: *a, k: 2, k: 3}\n")
