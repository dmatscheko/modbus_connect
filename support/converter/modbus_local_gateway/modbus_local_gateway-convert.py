#!/usr/bin/env python3
"""Convert modbus_local_gateway device files to modbus_connect device files, or check them.

The conversion is the integration's own
(custom_components/modbus_connect/importers/modbus_local_gateway.py), the one
the setup dialog uses for its online import; this is its command line. All
importers share it - see support/converter/_common/cli.py.

Convert your own old-format files, or the upstream repository's:

    .venv/bin/python support/converter/modbus_local_gateway/modbus_local_gateway-convert.py \\
        OLD.yaml [MORE.yaml ...] -o OUTPUT_DIR
    .venv/bin/python support/converter/modbus_local_gateway/modbus_local_gateway-convert.py \\
        --online -o OUTPUT_DIR

A file becomes mlg-<name>.yaml, marked ``untested: true`` - or <slug>.yaml, with
the rules of that folder applied, when a sources/<slug>/augment.yaml names the
file as its source. ``--bundled`` regenerates the bundled device files that
come from this source (a device with a device.yaml of its own is never
overwritten by an import). ``--online`` reads the upstream commit the
integration is pinned to; ``--ref main --check`` shows what a newer upstream
would bring.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))

import cli


def main(argv: list[str] | None = None) -> int:
    return cli.run("modbus_local_gateway", __doc__, argv)


if __name__ == "__main__":
    sys.exit(main())
