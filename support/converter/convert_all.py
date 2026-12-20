#!/usr/bin/env python3
"""Regenerate every bundled device file.

    1. imports        -> every device whose sources/<slug>/augment.yaml names an
                         importer (modbus_local_gateway, mbmap) as its source
    2. owned devices  -> every device with a hand-maintained
                         sources/<slug>/device.yaml, straight from it

``sources/`` is custom_components/modbus_connect/device_configs/sources/. All
of it goes through the augment library
(custom_components/modbus_connect/importers/augment.py, the single writer), so
every file lands in one canonical style.

Step 1 fetches each source repository itself (modbus_local_gateway at the
commit the integration is pinned to). To read a checkout of your own instead,
point MLG_GATEWAY_REPO or MBMAP_LIBRARY_REPO at it. Step 2 needs nothing from
outside; ``--owned <slug>`` runs it for one device only.

    .venv/bin/python support/converter/convert_all.py
    .venv/bin/python support/converter/convert_all.py --owned solax-x3-hac
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "_common"))

import cli

from custom_components.modbus_connect.importers import augment

# Per importer: the environment variable that names a local checkout to read
# instead of fetching the repository.
_CHECKOUT_ENV = {"modbus_local_gateway": "MLG_GATEWAY_REPO", "mbmap": "MBMAP_LIBRARY_REPO"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--owned",
        metavar="SLUG",
        help="regenerate only this owned device file (nothing is fetched)",
    )
    args = parser.parse_args(argv)

    if args.owned:
        owned = augment.owned_slugs()
        if args.owned not in owned:
            parser.error(
                f"{args.owned!r} is not an owned device; choose one of: {', '.join(owned)}"
            )
        print(f"{args.owned}: {augment.write_owned(args.owned)}")
        return 0

    status = 0
    for key, (importer, online) in cli.IMPORTERS.items():
        if not augment.Sources().imports(key):
            continue  # no bundled device comes from this source
        print(f"\n{'=' * 8} {key} {'=' * 8}")
        checkout = os.environ.get(_CHECKOUT_ENV[key])
        source = [str(Path(checkout) / online.folder)] if checkout else ["--online"]
        status |= cli.main(importer, None, online, [*source, "--bundled"])

    print(f"\n{'=' * 8} owned devices (device.yaml) {'=' * 8}")
    for slug in augment.owned_slugs():
        print(f"  {slug}: {augment.write_owned(slug)}")

    if status:
        print("\nSome bundled device files were NOT regenerated - see above.", file=sys.stderr)
        return 1
    print("\nAll bundled device files regenerated (one canonical style via the augment library).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
