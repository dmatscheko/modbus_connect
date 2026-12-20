"""The command line of the importers (here: mbmap): converting, the check
report, rules from a sources folder, fetching, and the bundled files."""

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
sys.modules[_spec.name] = cli
_spec.loader.exec_module(cli)
common = sys.modules["cli"]  # support/converter/_common/cli.py, shared by all importers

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
    assert device.untested
    assert [e.key for e in device.entities] == ["setpoint", "voltage"]
    text = (out / "mbmap-acme-x-1.yaml").read_text(encoding="utf-8")
    assert '#   maps/acme/x-1.mbmap.json, revision 2, status "official".' in text
    assert "# Do NOT move it into custom_components/modbus_connect/device_configs/" in text
    captured = capsys.readouterr()
    assert "maps/acme/x-1.mbmap.json: 2 entities, 2 registers left out" in captured.out
    assert "2 device file(s) written" in captured.out
    assert "FAILED maps/acme/old.mbmap.json: MbmapError: only mbmap version 2 is read" in captured.err
    assert "FAILED maps/other/broken.mbmap.json" in captured.err


def test_convert_one_file(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert cli.main([str(library / "acme" / "x-1.mbmap.json"), "-o", str(out)]) == 0
    assert [p.name for p in out.iterdir()] == ["mbmap-acme-x-1.yaml"]


def test_an_existing_file_is_only_replaced_on_request(library: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "out"
    out.mkdir()
    target = out / "mbmap-acme-x-1.yaml"
    target.write_text("my own edits\n", encoding="utf-8")
    report = tmp_path / "report.txt"
    report.write_text("kept\n", encoding="utf-8")
    one = str(library / "acme" / "x-1.mbmap.json")

    assert cli.main([one, "-o", str(out)]) == 1
    captured = capsys.readouterr()
    assert "0 device file(s) written" in captured.out
    assert f"1 file(s) exist and were NOT written (--overwrite replaces them):\n  {target}" in captured.err
    assert target.read_text(encoding="utf-8") == "my own edits\n"

    assert cli.main([one, "--check", "--report", str(report)]) == 1
    assert "exists and was NOT written" in capsys.readouterr().err
    assert report.read_text(encoding="utf-8") == "kept\n"

    assert cli.main([one, "-o", str(out), "--check", "--report", str(report), "--overwrite"]) == 0
    assert "manufacturer: Acme" in target.read_text(encoding="utf-8")
    assert report.read_text(encoding="utf-8").startswith("mbmap check")


def test_check_lists_failed_maps_and_left_out_registers(library: Path, capsys) -> None:
    assert cli.main(["--check", str(library)]) == 1
    out = capsys.readouterr().out
    assert "4 files, 2 could not be converted. 8 registers in the others: 4 entities, 4 registers left out." in out
    assert "- 2 x left out: is a string without a length" in out
    assert "- maps/acme/old.mbmap.json: MbmapError: only mbmap version 2 is read, this map says 1" in out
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
    assert "### maps/acme/x-1.mbmap.json" in text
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
    assert "1 files, 0 could not be converted" in out
    assert "By reason" not in out
    assert "Registers left out" not in out


def test_register_without_area_or_address_in_the_report() -> None:
    assert common.address_text(common.Problem("x", "is not an object", True)) == "-"


def test_usage_errors(tmp_path: Path, capsys) -> None:
    assert cli.main(["--check", str(tmp_path / "missing")]) == 1
    assert "not found" in capsys.readouterr().err
    for argv in ([str(tmp_path)], ["--check"], ["--check", "--online", str(tmp_path)]):
        with pytest.raises(SystemExit):
            cli.main(argv)  # neither -o nor --check; no input; input and --online


def test_rules_of_a_sources_folder_apply(library: Path, tmp_path: Path, capsys) -> None:
    """A sources folder whose augment.yaml names the map contributes its rules
    and its name; a rule that matches nothing is reported, not fatal."""
    folder = tmp_path / "sources" / "acme-x1"
    folder.mkdir(parents=True)
    (folder / "augment.yaml").write_text(
        "source: {importer: mbmap, file: maps/acme/x-1.mbmap.json}\n"
        "device: {prefix: acme}\n"
        "translations:\n  - {en: Voltage, de: Spannung}\n"
        "ops:\n"
        "  - set: {ha: {icon: 'mdi:flash'}}\n    where: {key: voltage}\n"
        "  - remove: {where: {key: gone}}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    argv = [str(library / "acme"), "-o", str(out), "--sources", str(tmp_path / "sources")]
    assert cli.main(argv) == 1  # old.mbmap.json in that folder does not convert
    text = (out / "acme-x1.yaml").read_text(encoding="utf-8")
    assert "# Changed by your rules in sources/acme-x1/augment.yaml." in text
    assert "# Rules that matched nothing" in text
    assert "#   - remove where {'key': 'gone'}" in text
    german = _load_file(out / "acme-x1.yaml", "acme-x1.yaml", "de")
    voltage = next(e for e in german.entities if e.key == "voltage")
    assert voltage.ha["name"] == "Spannung"
    assert voltage.ha["icon"] == "mdi:flash"
    assert german.prefix == "acme"
    # an empty folder of that name means: no rules (and it hides a bundled one)
    (folder / "augment.yaml").unlink()
    assert cli.main(argv) == 1
    assert (out / "mbmap-acme-x-1.yaml").exists()


def test_online_fetches_the_repository(library: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    calls = []

    def fake_run(cmd, check):
        calls.append(cmd)
        if cmd[1] == "init":
            target = Path(cmd[-1]) / "maps" / "acme"
            target.mkdir(parents=True)
            (target / "x-1.mbmap.json").write_text(json.dumps(GOOD), encoding="utf-8")

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    assert cli.main(["--check", "--online", "--ref", "v1"]) == 0
    assert calls[1][-2:] == ["https://github.com/nobrega8/mbmap-library", "v1"]
    assert "1 files, 0 could not be converted" in capsys.readouterr().out

    def failing_run(cmd, check):
        raise common.subprocess.CalledProcessError(128, cmd)

    monkeypatch.setattr(common.subprocess, "run", failing_run)
    assert cli.main(["--check", "--online"]) == 1
    assert "could not fetch" in capsys.readouterr().err


def test_bundled_regenerates_only_what_sources_name(library: Path, monkeypatch, capsys) -> None:
    written = []
    monkeypatch.setattr(
        common.augment, "write_augmented",
        lambda ir, slug, **kw: written.append((slug, kw["source"])) or {"holding": 1},
    )
    monkeypatch.setattr(
        common.augment.Sources, "imports",
        lambda self, key: {"maps/acme/x-1.mbmap.json": "acme-x1", "maps/acme/gone.mbmap.json": "acme-gone"},
    )
    assert cli.main([str(library), "--bundled"]) == 1  # acme-gone has no input
    assert written == [("acme-x1", "'maps/acme/x-1.mbmap.json' (local copy)")]
    captured = capsys.readouterr()
    assert "acme-x1: regenerated" in captured.out
    assert "NOT regenerated" in captured.err
    assert "acme-gone" in captured.err
