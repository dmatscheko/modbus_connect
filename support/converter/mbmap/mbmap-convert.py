#!/usr/bin/env python3
"""Convert mbmap register maps to modbus_connect device files, or check them.

mbmap is an open JSON format for the register map of one device model, with a
library of maps (https://github.com/nobrega8/mbmap-library). The conversion
itself is the integration's own (custom_components/modbus_connect/mbmap.py),
the same one the setup dialog uses for its online import; this is its command
line. Run it with the project's Python, since the result is validated by the
integration's schema, which imports Home Assistant.

Convert files, or every map below a directory, into OUTPUT_DIR:

    .venv/bin/python support/converter/mbmap/mbmap-convert.py MAP.mbmap.json -o converted
    .venv/bin/python support/converter/mbmap/mbmap-convert.py mbmap-library/maps -o converted

A map becomes mbmap-<vendor folder>-<file name>.yaml, marked ``untested: true``.
Put it into the ``modbus_connect`` folder of the Home Assistant configuration
directory - never into the bundled device_configs/ folder, which is replaced on
every update of the integration.

Check maps without writing anything (add -o to write the files as well):

    .venv/bin/python support/converter/mbmap/mbmap-convert.py --check mbmap-library/maps

The report lists every map that cannot be converted at all, and every register
that had to be left out, with the reason. Such a register is often a mistake in
the map (an address past 65535, a string without a length, a scale factor that
names no register), so the report is meant to be useful to the library too.
``--changed`` adds the registers that were converted differently from what the
map says (for example read-only instead of writable); ``--markdown`` prints the
report as Markdown, ``--report FILE`` writes it to a file.

Exit status: 0, or 1 when an input is missing or a map could not be converted.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

import yaml  # noqa: E402

from custom_components.modbus_connect import mbmap  # noqa: E402
from custom_components.modbus_connect.loader import _UniqueKeyLoader  # noqa: E402
from custom_components.modbus_connect.schema import DeviceSchemaError, parse_device  # noqa: E402

SUFFIX = ".mbmap.json"


@dataclass
class Result:
    """What became of one map file."""

    source: str  # the path as shown to the user
    conversion: mbmap.Conversion | None = None
    text: str = ""
    error: str = ""


@dataclass
class Totals:
    files: int = 0
    failed: int = 0
    registers: int = 0
    entities: int = 0
    skipped: int = 0
    reasons: Counter[str] = field(default_factory=Counter)


def collect(inputs: list[Path]) -> list[tuple[Path, str]]:
    """Every map file of the inputs, with the name it is reported under: the
    path below the directory that was given (with that directory's own name)."""
    found: list[tuple[Path, str]] = []
    for item in inputs:
        if item.is_dir():
            for path in sorted(item.rglob(f"*{SUFFIX}")):
                found.append((path, (Path(item.name) / path.relative_to(item)).as_posix()))
        elif item.is_file():
            found.append((item, item.name))
        else:
            raise FileNotFoundError(item)
    return found


def output_name(path: Path) -> str:
    """mbmap-<folder>-<file>.yaml: the library keeps one folder per vendor, and
    two maps of one vendor and model must not share a name."""
    stem = path.name[: -len(SUFFIX)] if path.name.endswith(SUFFIX) else path.stem
    folder = mbmap.slug(path.resolve().parent.name, "-")
    name = "-".join(part for part in (folder, mbmap.slug(stem, "-")) if part)
    return f"{mbmap.FILE_PREFIX}{name or 'device'}.yaml"


def convert_file(path: Path, source: str) -> Result:
    """Convert one map and prove that the integration loads the result."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        conversion = mbmap.convert(doc)
        conversion.filename = output_name(path)
        text = mbmap.render_yaml(conversion.data, mbmap.file_header(conversion, source))
        parse_device(yaml.load(text, Loader=_UniqueKeyLoader), conversion.filename)
    except (OSError, ValueError, mbmap.MbmapError, DeviceSchemaError) as err:
        return Result(source, error=" ".join(str(err).split()))
    return Result(source, conversion, text)


def address_text(problem: mbmap.Problem) -> str:
    where = " ".join(str(part) for part in (problem.area, problem.address) if part is not None)
    return where or "-"


def report(results: list[Result], changed: bool, markdown: bool) -> tuple[str, Totals]:
    totals = Totals(files=len(results))
    failed = [r for r in results if r.conversion is None]
    totals.failed = len(failed)
    sections: list[tuple[str, list[mbmap.Problem]]] = []
    for result in results:
        conversion = result.conversion
        if conversion is None:
            continue
        totals.registers += conversion.registers
        totals.entities += conversion.entities
        totals.skipped += conversion.skipped
        problems = [p for p in conversion.problems if p.skipped or changed]
        for problem in problems:
            totals.reasons[("left out: " if problem.skipped else "changed: ") + problem.reason] += 1
        if problems:
            sections.append((result.source, problems))

    head = "## " if markdown else ""
    lines = [
        f"{'# ' if markdown else ''}mbmap check",
        "",
        f"{totals.files} maps, {totals.failed} could not be converted. "
        f"{totals.registers} registers in the others: {totals.entities} entities, "
        f"{totals.skipped} registers left out.",
    ]
    if totals.reasons:
        lines += ["", f"{head}By reason", ""]
        lines += [f"- {count} x {reason}" for reason, count in totals.reasons.most_common()]
    if failed:
        lines += ["", f"{head}Maps that could not be converted", ""]
        lines += [f"- {r.source}: {r.error}" for r in failed]
    if sections:
        title = "Registers left out or changed" if changed else "Registers left out"
        lines += ["", f"{head}{title}"]
        for source, problems in sections:
            lines += ["", f"### {source}" if markdown else f"{source}:"]
            if markdown:
                lines += ["", "| Register | Area and address | What | Reason |", "|---|---|---|---|"]
            for problem in problems:
                what = "left out" if problem.skipped else "changed"
                if markdown:
                    name = problem.register.replace("|", "\\|")
                    lines.append(f"| {name} | {address_text(problem)} | {what} | {problem.reason} |")
                else:
                    lines.append(
                        f"  {what:8}  {address_text(problem):16}  {problem.register}: {problem.reason}"
                    )
    return "\n".join(lines) + "\n", totals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("inputs", nargs="+", type=Path, help=f"{SUFFIX} files or directories")
    parser.add_argument("-o", "--out", type=Path, help="write the device files into this directory")
    parser.add_argument("--check", action="store_true",
                        help="report maps and registers that do not convert")
    parser.add_argument("--changed", action="store_true",
                        help="with --check: also list registers converted differently")
    parser.add_argument("--markdown", action="store_true", help="with --check: a Markdown report")
    parser.add_argument("--report", type=Path, help="with --check: write the report to this file")
    args = parser.parse_args(argv)
    if not args.check and args.out is None:
        parser.error("give -o OUTPUT_DIR to convert, or --check to only check")

    try:
        files = collect(args.inputs)
    except FileNotFoundError as err:
        print(f"not found: {err}", file=sys.stderr)
        return 1
    results = [convert_file(path, source) for path, source in files]

    written = 0
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        for result in results:
            if result.conversion is not None:
                (args.out / result.conversion.filename).write_text(result.text, encoding="utf-8")
                written += 1

    failed = [r for r in results if r.conversion is None]
    if args.check:
        text, _totals = report(results, args.changed, args.markdown)
        if args.report is not None:
            args.report.write_text(text, encoding="utf-8")
            print(f"report written to {args.report}")
        else:
            print(text, end="")
    else:
        for result in results:
            if result.conversion is None:
                print(f"  FAILED {result.source}: {result.error}", file=sys.stderr)
            else:
                c = result.conversion
                print(f"  {result.source}: {c.entities} entities, {c.skipped} registers left "
                      f"out -> {args.out / c.filename}")
    if args.out is not None:
        print(f"{written} device file(s) written to {args.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
