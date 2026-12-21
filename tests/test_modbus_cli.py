"""The scan of support/modbus_cli.py, against a scripted device."""

import argparse
import importlib.util
import sys
from pathlib import Path

# The tool is a standalone script, so it is loaded by path rather than imported as a module.
_path = Path(__file__).resolve().parent.parent / "support" / "modbus_cli.py"
_spec = importlib.util.spec_from_file_location("modbus_cli", _path)
cli = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cli
_spec.loader.exec_module(cli)


class _Device:
    """Answers reads from a script: addresses that time out once, addresses refused."""

    device_id = 1

    def __init__(self, *, silent: set[int] = frozenset(), refused: set[int] = frozenset()):
        self.silent, self.refused = set(silent), set(refused)
        self.reads: list[tuple[int, int]] = []

    def read(self, table: str, address: int, count: int):
        self.reads.append((address, count))
        addresses = set(range(address, address + count))
        if addresses & self.silent:
            return cli.ReadResult(None, "no response")
        if addresses & self.refused:
            return cli.ReadResult(None, "illegal data address", 2)
        return cli.ReadResult([0] * count)


def _scan(device: _Device, start: int, end: int, block: int) -> int:
    args = argparse.Namespace(table="holding", start=start, end=end, block=block)
    return cli.cmd_scan(device, args)


def test_scan_names_a_block_that_did_not_answer(capsys):
    device = _Device(silent={10}, refused={25})
    assert _scan(device, 0, 39, 10) == 0
    out = capsys.readouterr().out
    assert "readable:   0-9, 20-24, 26-39" in out
    assert "refused:    25  (illegal data address)" in out
    # the block is neither readable nor refused: it says so
    assert "no answer:  10-19  (no response) - not scanned, try again" in out
    # a silent block is not read register by register
    assert (10, 1) not in device.reads
    # and it is no hole between readable registers
    assert "bad_addresses:\n    holding: [25]" in out


def test_scan_gives_up_after_three_silent_blocks(capsys):
    device = _Device(silent=set(range(0, 30)))
    assert _scan(device, 0, 99, 10) == 2
    assert "aborting: no answer for 3 blocks in a row" in capsys.readouterr().out
    assert device.reads == [(0, 10), (10, 10), (20, 10)]


def test_a_single_register_that_does_not_answer_is_no_dead_one(capsys):
    device = _Device(refused={3})
    read = device.read

    def one_timeout(table, address, count):
        if (address, count) == (5, 1):
            return cli.ReadResult(None, "no response")
        return read(table, address, count)

    device.read = one_timeout
    assert _scan(device, 0, 9, 10) == 0
    out = capsys.readouterr().out
    assert "refused:    3  (illegal data address)" in out
    assert "no answer:  5  (no response)" in out
    assert "bad_addresses:\n    holding: [3]" in out
