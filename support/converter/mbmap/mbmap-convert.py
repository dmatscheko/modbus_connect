#!/usr/bin/env python3
"""Convert mbmap register maps to modbus_connect device files, or check them.

mbmap is an open JSON format for the register map of one device model, with a
library of maps (https://github.com/nobrega8/mbmap-library). The conversion is
the integration's own (custom_components/modbus_connect/importers/mbmap.py),
the one the setup dialog uses for its online import; this is its command line.
All importers share it - see support/converter/_common/cli.py.

Convert files, or every map below a directory, into OUTPUT_DIR:

    .venv/bin/python support/converter/mbmap/mbmap-convert.py MAP.mbmap.json -o converted
    .venv/bin/python support/converter/mbmap/mbmap-convert.py --online -o converted

A map becomes mbmap-<vendor folder>-<file name>.yaml, marked ``untested: true`` -
or <slug>.yaml, with the rules of that folder applied, when a sources/<slug>/
augment.yaml names the map as its source. Put the file into the
``modbus_connect`` folder of the Home Assistant configuration directory - never
into the bundled device_configs/ folder, which is replaced on every update.

Check maps without writing anything (add -o to write the files as well):

    .venv/bin/python support/converter/mbmap/mbmap-convert.py --check --online

The report lists every map that cannot be converted at all, and every register
that had to be left out, with the reason. Such a register is often a mistake in
the map, so the report is meant to be useful to the library too.

Exit status: 0, or 1 when an input is missing or a map could not be converted.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))

import cli


def main(argv: list[str] | None = None) -> int:
    return cli.run("mbmap", __doc__, argv)


if __name__ == "__main__":
    sys.exit(main())
