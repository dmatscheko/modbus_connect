"""The command line of the mbmap converter: converting, and the check report."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from custom_components.modbus_connect.loader import _load_file

# The tool is a standalone script with a hyphenated filename (named after the source
# format it converts), so it is loaded by path rather than imported as a module.
_path = Path(__file__).resolve().parent.parent / "support" / "converter" / "mbmap" / "mbmap-convert.py"
_spec = importlib.util.spec_from_file_location("mbmap_convert", _path)
cli = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cli  # its dataclasses look the module up by name
_spec.loader.exec_module(cli)

GOOD = {
    "mbmap": 2, "vendor": "Acme", "model": "X1", "x_status": "official", "revision": 2,
    "registers": [
        {"name": "Voltage", "area": "input", "address": 0, "type": "float32", "unit": "V"},
        {"name": "Setpoint", "area": "holding", "address": "0x10", "type": "uint16",
         "access": "RW"},
        {"name": "Name", "area": "holding", "address": 20, "type": "string"},
        {"name": "Store | now", "area": "holding", "address": 30, "type": "bool", "bit": 6,
         "access": "W"},
    ],
}


@pytest.fixture
def library(tmp_path: Path) -> Path:
    maps = tmp_path / "maps"
    (maps / "acme").mkdir(parents=True)
    (maps / "other").mkdir()
    (maps / "acme" / "x-1.mbmap.json").write_text(json.dumps(GOOD), encoding="utf-8")
    (maps / "acme" / "old.mbmap.json").write_text('{"mbmap": 1, "registers": []}', encoding="utf-8")
    (maps / "other" / "x-1.mbmap.json").write_text(json.dumps(GOOD), encoding="utf-8")
    (maps / "other" / "broken.mbmap.json").write_text("{not json", encoding="utf-8")
    (maps / "other" / "readme.json").write_text("{}", encoding="utf-8")  # not a map
    return maps


def test_convert_a_directory(library: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "out"
    assert cli.main([str(library), "-o", str(out)]) == 1  # two maps cannot be converted
    # one file per map; the vendor folder keeps two maps of one model apart
    assert sorted(p.name for p in out.iterdir()) == ["mbmap-acme-x-1.yaml", "mbmap-other-x-1.yaml"]
    device = _load_file(out / "mbmap-acme-x-1.yaml", "mbmap-acme-x-1.yaml")
    assert device.untested and [e.key for e in device.entities] == ["setpoint", "voltage"]
    text = (out / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8")
    assert '#   maps/acme/x-1.mbmap.json, revision 2, status "official".' in text
    assert "# Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    captured = capsys.readouterr()
    assert "maps/acme/x-1.mbmap.json: 2 entities, 2 registers left out" in captured.out
    assert "2 device file(s) written" in captured.out
    assert "FAILED maps/acme/old.mbmap.json: only mbmap version 2 is read" in captured.err
    assert "FAILED maps/other/broken.mbmap.json" in captured.err


def test_convert_one_file(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert cli.main([str(library / "acme" / "x-1.mbmap.json"), "-o", str(out)]) == 0
    assert [p.name for p in out.iterdir()] == ["mbmap-acme-x-1.yaml"]


def test_check_lists_failed_maps_and_left_out_registers(library: Path, capsys) -> None:
    assert cli.main(["--check", str(library)]) == 1
    out = capsys.readouterr().out
    assert "4 maps, 2 could not be converted. 8 registers in the others: 4 entities, 4 registers left out." in out
    assert "- 2 x left out: is a string without a length" in out
    assert "- maps/acme/old.mbmap.json: only mbmap version 2 is read, this map says 1" in out
    assert "maps/acme/x-1.mbmap.json:\n" in out
    assert "  left out  holding 20        Name: is a string without a length" in out
    assert "  left out  holding 30        Store | now: is a write-only bit field" in out
    assert "Setpoint" not in out  # converted, only differently
    assert "Registers left out\n" in out


def test_check_with_changed_registers_as_markdown(library: Path, tmp_path: Path, capsys) -> None:
    report = tmp_path / "report.md"
    out = tmp_path / "out"
    args = ["--check", "--changed", "--markdown", "--report", str(report), "-o", str(out)]
    assert cli.main([*args, str(library / "acme" / "x-1.mbmap.json")]) == 0
    text = report.read_text(encoding="utf-8")
    assert text.startswith("# mbmap check\n")
    assert "## Registers left out or changed" in text
    assert "### x-1.mbmap.json" in text
    assert "| Setpoint | holding 0x10 | changed | is writable without both limits" in text
    assert "| Store \\| now | holding 30 | left out |" in text
    assert "- 1 x changed: is writable without both limits" in text
    assert (out / "mbmap-acme-x-1.yaml").exists()  # -o writes the files as well
    assert f"report written to {report}" in capsys.readouterr().out


def test_check_of_a_clean_map_reports_nothing(tmp_path: Path, capsys) -> None:
    clean = {**GOOD, "registers": GOOD["registers"][:1]}
    path = tmp_path / "clean.mbmap.json"
    path.write_text(json.dumps(clean), encoding="utf-8")
    assert cli.main(["--check", str(path)]) == 0
    out = capsys.readouterr().out
    assert "1 maps, 0 could not be converted" in out
    assert "By reason" not in out and "Registers left out" not in out


def test_register_without_area_or_address_in_the_report() -> None:
    assert cli.address_text(cli.mbmap.Problem("x", "is not an object", True)) == "-"


def test_usage_errors(tmp_path: Path, capsys) -> None:
    assert cli.main(["--check", str(tmp_path / "missing")]) == 1
    assert "not found" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main([str(tmp_path)])  # neither -o nor --check


def test_output_name_of_an_odd_file(tmp_path: Path) -> None:
    assert cli.output_name(tmp_path / "Some Map.json").endswith("-some-map.yaml")
