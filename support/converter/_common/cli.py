"""The command line every importer shares.

``support/converter/<source>/<source>-convert.py`` is a few lines that hand an
importer of ``custom_components/modbus_connect/importers`` to :func:`main`. So
all of them take the same arguments and do the same four things:

* convert source files, or every one below a directory, into device files (``-o``),
* fetch the source repository themselves instead of reading local files (``--online``),
* regenerate the bundled device files that come from this source (``--bundled``),
* check which files, registers or entities do not convert (``--check``).

Run with the project's Python: the result is validated by the integration's
schema, which imports Home Assistant.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from custom_components.modbus_connect.importers import (  # noqa: E402
    augment,
    mbmap,
    modbus_local_gateway,
)
from custom_components.modbus_connect.importers.base import (  # noqa: E402
    Conversion,
    Importer,
    Problem,
    to_device_file,
)


@dataclass(frozen=True)
class Online:
    """Where ``--online`` gets an importer's source files from."""

    url: str  # the git repository
    ref: str  # branch or commit
    folder: str  # the folder of the source files inside it


# Every importer with a command line of this kind, by the name an augment.yaml
# uses for it, with where --online fetches its files from.
IMPORTERS: dict[str, tuple[Importer, Online]] = {
    modbus_local_gateway.IMPORTER.key: (
        modbus_local_gateway.IMPORTER,
        Online(modbus_local_gateway.URL, modbus_local_gateway.REF, modbus_local_gateway.CONFIG_DIR),
    ),
    mbmap.IMPORTER.key: (mbmap.IMPORTER, Online(mbmap.URL, "main", "maps")),
}


@dataclass
class Result:
    """What became of one source file."""

    source: str  # the file as the importer's source names it (augment.yaml: source.file)
    conversion: Conversion | None = None
    built: augment.Built | None = None
    error: str = ""


@dataclass
class Totals:
    files: int = 0
    failed: int = 0
    registers: int = 0
    entities: int = 0
    skipped: int = 0
    reasons: Counter[str] = field(default_factory=Counter)


def fetch(online: Online, ref: str | None, into: Path) -> Path:
    """A shallow checkout of the source repository; returns the folder of its files."""
    ref = ref or online.ref
    git = ["git", "-C", str(into), "-c", "advice.detachedHead=false"]
    subprocess.run(["git", "init", "-q", str(into)], check=True)
    subprocess.run([*git, "fetch", "-q", "--depth", "1", online.url, ref], check=True)
    subprocess.run([*git, "checkout", "-q", "FETCH_HEAD"], check=True)
    print(f"fetched {online.url} at {ref}", file=sys.stderr)
    return into / online.folder


def collect(importer: Importer, inputs: list[Path]) -> list[tuple[Path, str]]:
    """Every source file of the inputs, with the name the importer's source
    gives it (what an augment.yaml names as ``source.file``)."""
    found: list[tuple[Path, str]] = []
    for item in inputs:
        if item.is_dir():
            paths = sorted(
                p for p in item.rglob("*") if p.is_file() and p.name.lower().endswith(importer.suffixes)
            )
        elif item.is_file():
            paths = [item]
        else:
            raise FileNotFoundError(item)
        found += [(p, importer.file_id(p.resolve().parent.name, p.name)) for p in paths]
    return found


def convert_file(importer: Importer, path: Path, source: str, sources: augment.Sources) -> Result:
    """Convert one source file and build its device file, which proves that
    the integration loads the result."""
    try:
        conversion = importer.convert(importer.parse(path.read_bytes()), source)
        built = to_device_file(conversion, importer, source, sources=sources)
    except Exception as err:  # a faulty source file must not end the run
        return Result(source, error=" ".join(f"{type(err).__name__}: {err}".split()))
    return Result(source, conversion, built)


def write_bundled(importer: Importer, result: Result, origin: str) -> str | None:
    """Regenerate the bundled device file this source file belongs to; the slug,
    or None when no bundled sources folder names it (or the device is owned)."""
    sources = augment.Sources()
    slug = sources.find(importer.key, result.source)
    if slug is None or result.conversion is None:
        return None
    ir = augment.intermediate_from_device_file(result.conversion.data, source=importer.tag)
    summary = augment.write_augmented(
        ir, slug, source=f"'{result.source}' ({origin})", importer=importer.key, sources=sources
    )
    return slug if summary is not None else None


def address_text(problem: Problem) -> str:
    where = " ".join(str(part) for part in (problem.area, problem.address) if part is not None)
    return where or "-"


def report(results: list[Result], changed: bool, markdown: bool, title: str) -> tuple[str, Totals]:
    totals = Totals(files=len(results))
    failed = [r for r in results if r.conversion is None]
    totals.failed = len(failed)
    sections: list[tuple[str, list[Problem]]] = []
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
        f"{'# ' if markdown else ''}{title} check",
        "",
        f"{totals.files} files, {totals.failed} could not be converted. "
        f"{totals.registers} registers in the others: {totals.entities} entities, "
        f"{totals.skipped} registers left out.",
    ]
    if totals.reasons:
        lines += ["", f"{head}By reason", ""]
        lines += [f"- {count} x {reason}" for reason, count in totals.reasons.most_common()]
    if failed:
        lines += ["", f"{head}Files that could not be converted", ""]
        lines += [f"- {r.source}: {r.error}" for r in failed]
    if sections:
        heading = "Registers left out or changed" if changed else "Registers left out"
        lines += ["", f"{head}{heading}"]
        for source, problems in sections:
            lines += ["", f"### {source}" if markdown else f"{source}:"]
            if markdown:
                lines += ["", "| Register | Area and address | What | Reason |", "|---|---|---|---|"]
            for problem in problems:
                what = "left out" if problem.skipped else "changed"
                if markdown:
                    name = problem.register.replace("|", "\\|")
                    reason = problem.reason.replace("|", "\\|")
                    lines.append(f"| {name} | {address_text(problem)} | {what} | {reason} |")
                else:
                    lines.append(
                        f"  {what:8}  {address_text(problem):16}  {problem.register}: {problem.reason}"
                    )
    return "\n".join(lines) + "\n", totals


def run(key: str, doc: str | None, argv: list[str] | None = None) -> int:
    """The command line of the importer ``key``."""
    importer, online = IMPORTERS[key]
    return main(importer, doc, online, argv)


def main(
    importer: Importer, doc: str | None, online: Online, argv: list[str] | None = None
) -> int:
    parser = argparse.ArgumentParser(
        description=doc, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    suffixes = " / ".join(importer.suffixes)
    parser.add_argument("inputs", nargs="*", type=Path, help=f"{suffixes} files or directories")
    parser.add_argument("--online", action="store_true",
                        help=f"fetch the files from {online.url} instead of reading inputs")
    parser.add_argument("--ref", help=f"with --online: the branch or commit (default: {online.ref})")
    parser.add_argument("-o", "--out", type=Path, help="write the device files into this directory")
    parser.add_argument("--overwrite", action="store_true",
                        help="replace files that exist in the -o directory, and the --report "
                             "file; without it they are left as they are")
    parser.add_argument("--sources", type=Path,
                        help="a sources/ directory of your own; its folders replace bundled ones")
    parser.add_argument("--bundled", action="store_true",
                        help="regenerate the bundled device files that come from this source")
    parser.add_argument("--check", action="store_true",
                        help="report files and registers that do not convert")
    parser.add_argument("--changed", action="store_true",
                        help="with --check: also list registers converted differently")
    parser.add_argument("--markdown", action="store_true", help="with --check: a Markdown report")
    parser.add_argument("--report", type=Path, help="with --check: write the report to this file")
    parser.add_argument("-v", "--verbose", action="store_true", help="show the converter's notes")
    args = parser.parse_args(argv)
    if not (args.check or args.bundled) and args.out is None:
        parser.error("give -o OUTPUT_DIR to convert, --bundled to regenerate, or --check")
    if bool(args.inputs) == args.online:
        parser.error("give input files or directories, or --online (not both)")
    if args.out is not None and args.out.resolve() == augment.BUNDLED_DIR:
        parser.error("-o must not be the bundled device_configs/ directory; use --bundled")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="  %(levelname)s %(message)s", stream=sys.stderr,
    )

    with tempfile.TemporaryDirectory(prefix="modbus-connect-import-") as tmp:
        try:
            inputs = [fetch(online, args.ref, Path(tmp))] if args.online else args.inputs
            files = collect(importer, inputs)
        except FileNotFoundError as err:
            print(f"not found: {err}", file=sys.stderr)
            return 1
        except subprocess.CalledProcessError as err:
            print(f"could not fetch {online.url}: {err}", file=sys.stderr)
            return 1
        sources = augment.Sources(user=args.sources) if args.sources else augment.Sources()
        results = [convert_file(importer, path, source, sources) for path, source in files]

    failed = [r for r in results if r.built is None]
    # Regenerating the bundled files fails only if one of *them* is missing; a
    # faulty file that no bundled device comes from is just reported.
    status = 1 if failed and (args.check or args.out is not None) else 0
    if not args.check:
        for result in failed:
            print(f"  FAILED {result.source}: {result.error}", file=sys.stderr)

    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        written = 0
        kept: list[Path] = []
        for result in results:
            if result.built is not None and result.conversion is not None:
                target = args.out / result.built.filename
                # A file that is there may be one somebody edited: it is only
                # replaced on request ("x" creates the file or fails).
                try:
                    with target.open("w" if args.overwrite else "x", encoding="utf-8") as fh:
                        fh.write(result.built.text)
                except FileExistsError:
                    kept.append(target)
                    continue
                written += 1
                if not args.check:
                    c = result.conversion
                    print(f"  {result.source}: {c.entities} entities, {c.skipped} registers "
                          f"left out -> {target}")
        print(f"{written} device file(s) written to {args.out}")
        if kept:
            print(f"{len(kept)} file(s) exist and were NOT written (--overwrite replaces them):\n  "
                  + "\n  ".join(str(path) for path in kept), file=sys.stderr)
            status = 1

    if args.bundled:
        origin = f"{online.url} at {(args.ref or online.ref)[:12]}" if args.online else "local copy"
        done = {
            slug for result in results if result.built is not None
            and (slug := write_bundled(importer, result, origin))
        }
        wanted = set(augment.Sources().imports(importer.key).values())
        for slug in sorted(done):
            print(f"  {slug}: regenerated")
        if missing := sorted(wanted - done):
            print("NOT regenerated (their source file was not among the inputs, or did not "
                  "convert):\n  " + "\n  ".join(missing), file=sys.stderr)
            status = 1

    if args.check:
        text, _totals = report(results, args.changed, args.markdown, importer.key)
        if args.report is not None:
            try:
                with args.report.open("w" if args.overwrite else "x", encoding="utf-8") as fh:
                    fh.write(text)
            except FileExistsError:
                print(f"{args.report} exists and was NOT written (--overwrite replaces it)",
                      file=sys.stderr)
                return 1
            print(f"report written to {args.report}")
        else:
            print(text, end="")
    return status
