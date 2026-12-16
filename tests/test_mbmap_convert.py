"""mbmap register maps through the converter and the device schema."""

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from custom_components.modbus_connect.schema import parse_device

# The converter is a standalone script with a hyphenated filename (named after the source
# format it converts), so it is loaded by path rather than imported as a module.
_convert_path = (
    Path(__file__).resolve().parent.parent / "support" / "converter" / "mbmap" / "mbmap-convert.py"
)
_spec = importlib.util.spec_from_file_location("mbmap_convert", _convert_path)
_mbmap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mbmap)
augment = _mbmap.augment

MBMAP = {
    "mbmap": 2,
    "vendor": "Example Corp",
    "model": "EM-100",
    "unit_id": 3,
    "byte_order": "big",
    "word_order": "big",
    "enums": {"mode": {"0": "Off", "1": "On"}},
    "registers": [
        {"name": "Voltage", "group": "Measurements", "area": "input", "address": 0,
         "type": "float32", "unit": "V"},
        {"name": "Frequency", "area": "input", "address": 70, "type": "uint16",
         "scale": 0.01, "offset": 1.5, "unit": "Hz"},
        {"name": "Energy", "area": "holding", "address": 256, "type": "uint32",
         "word_order": "little", "unit": "kWh"},
        {"name": "Swapped", "area": "holding", "address": 260, "type": "int64",
         "byte_order": "little", "word_order": "little"},
        {"name": "Relay", "area": "holding", "address": 512, "type": "bool", "bit": 3},
        {"name": "Relay command", "area": "holding", "address": 513, "type": "bool", "bit": 0,
         "access": "RW"},
        {"name": "Mode", "area": "holding", "address": 600, "type": "uint16", "enum": "mode",
         "access": "RW"},
        {"name": "Setpoint", "area": "holding", "address": 601, "type": "uint16", "scale": 0.1,
         "access": "RW", "write_min": 5, "write_max": 30},
        {"name": "No range", "area": "holding", "address": 602, "type": "uint16", "access": "RW"},
        {"name": "Serial", "area": "holding", "address": 1024, "type": "string", "length": 8},
        {"name": "Reset", "area": "coil", "address": 0, "type": "bool", "access": "W"},
        {"name": "Pump", "area": "coil", "address": 1, "type": "bool", "access": "RW"},
        {"name": "Door", "area": "discrete", "address": 2, "type": "bool"},
    ],
}


def convert(doc: dict) -> dict:
    ir = _mbmap.convert_device(doc, "x.mbmap.json")
    text = augment.emit(ir, "test")
    augment.validate(text, "x.yaml")
    return yaml.safe_load(text)


def entities(out: dict, table: str) -> dict:
    return out[table]


def test_the_device_block_and_the_schema() -> None:
    out = convert(MBMAP)

    assert out["device"]["manufacturer"] == "Example Corp"
    assert out["device"]["untested"] is True
    assert out["device"]["modbus_id"] == 3
    parse_device(out, filename="x.yaml")


def test_values_scale_swap_and_types() -> None:
    out = convert(MBMAP)

    voltage = entities(out, "input")["voltage"]
    assert voltage["type"] == "float32"
    assert voltage["ha"]["device_class"] == "voltage"
    frequency = entities(out, "input")["frequency"]
    assert frequency["multiplier"] == 0.01
    assert frequency["offset"] == 1.5
    assert frequency["ha"]["precision"] == 2
    assert entities(out, "holding")["energy"]["swap"] == "word"
    assert entities(out, "holding")["swapped"]["swap"] == "word_byte"
    serial = entities(out, "holding")["serial"]
    assert (serial["type"], serial["count"]) == ("string", 8)


def test_bits_and_access_choose_the_platform() -> None:
    out = convert(MBMAP)
    holding = entities(out, "holding")

    assert holding["relay"]["mask"] == 0x8
    assert holding["relay"]["ha"]["platform"] == "binary_sensor"
    assert holding["relay_command"]["ha"]["platform"] == "switch"
    assert holding["relay_command"]["read_modify_write"] is True
    assert holding["mode"]["ha"]["platform"] == "select"
    assert holding["mode"]["map"] == {0: "Off", 1: "On"}
    assert holding["setpoint"]["ha"]["platform"] == "number"
    assert (holding["setpoint"]["ha"]["min"], holding["setpoint"]["ha"]["max"]) == (5, 30)
    assert holding["no_range"]["ha"]["platform"] == "sensor"
    assert entities(out, "coil")["reset"]["ha"]["platform"] == "button"
    assert entities(out, "coil")["pump"]["ha"]["platform"] == "switch"
    assert entities(out, "discrete")["door"]["ha"]["platform"] == "binary_sensor"


def test_groups_tag_every_entity_when_any_has_one() -> None:
    out = convert(MBMAP)

    assert entities(out, "input")["voltage"]["groups"] == ["measurements"]
    assert entities(out, "input")["frequency"]["groups"] == ["basic"]


def test_address_base_one_is_the_wire_address() -> None:
    doc = {"mbmap": 2, "address_base": 1, "registers": [
        {"name": "First", "area": "holding", "address": 1, "type": "uint16"}]}

    assert entities(convert(doc), "holding")["first"]["address"] == 0


def test_duplicate_names_and_keys_stay_unique() -> None:
    doc = {"mbmap": 2, "registers": [
        {"name": "Value", "area": "input", "address": 0, "type": "uint16"},
        {"name": "Value", "area": "input", "address": 1, "type": "uint16"}]}

    out = convert(doc)

    assert {e["ha"]["name"] for e in entities(out, "input").values()} == {"Value", "Value (1)"}


def test_what_cannot_convert_is_skipped_with_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    doc = {"mbmap": 2, "registers": [
        {"name": "Power", "area": "holding", "address": 0, "type": "int16", "scale_factor": "SF"},
        {"name": "Command", "area": "holding", "address": 1, "type": "uint16", "access": "W"},
        {"name": "Field", "area": "holding", "address": 2, "type": "uint16", "bit": 4, "bits": 4,
         "access": "RW"},
        {"name": "Good", "area": "input", "address": 3, "type": "uint16"},
        {"area": "input", "address": 4, "type": "uint16"},
        "not an object"]}

    out = convert(doc)

    assert list(entities(out, "input")) == ["good"]
    assert entities(out, "holding")["field"]["ha"]["platform"] == "sensor"
    err = capsys.readouterr().err
    assert "scale_factor" in err
    assert "write-only" in err
    assert "wider than one bit" in err
    assert "missing required key" in err
    assert "not an object" in err


def test_other_versions_are_refused() -> None:
    with pytest.raises(ValueError, match="only mbmap version 2"):
        _mbmap.convert_device({"mbmap": 1, "registers": []}, "x")
    with pytest.raises(ValueError, match="registers"):
        _mbmap.convert_device({"mbmap": 2}, "x")


def test_convert_file_writes_a_valid_file_and_main_walks_a_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "in"
    source.mkdir()
    (source / "em-100.mbmap.json").write_text(json.dumps(MBMAP), encoding="utf-8")
    (source / "broken.mbmap.json").write_text("{ not json", encoding="utf-8")
    (source / "old.mbmap.json").write_text('{"mbmap": 1, "registers": []}', encoding="utf-8")
    out_dir = tmp_path / "out"

    assert _mbmap.main([str(source), "-o", str(out_dir)]) == 0

    written = out_dir / "example-corp-em-100.yaml"
    assert written.exists()
    parse_device(yaml.safe_load(written.read_text(encoding="utf-8")), filename=written.name)
    assert "Converted 3 file(s)" in capsys.readouterr().out
    assert _mbmap.main([str(tmp_path / "missing")]) == 1
