"""What every importer shares: the result of a conversion, the description of
an importer, and the one way a conversion becomes a device file.

An *importer* turns a device description of another project (an mbmap register
map, a modbus_local_gateway device file) into this integration's device-file
format. Each one is a pure converter module in this package; this module wires
it to the augment library, so that every import - in the setup dialog, on the
command line, and for the bundled files - goes the same way:

    source document --convert--> Conversion --augment.build--> device file

Nothing here imports Home Assistant directly (the schema, which validates the
result, does); downloading lives in :mod:`.library`.
"""

from __future__ import annotations

import copy
import re
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import augment

# Where bundled device files live - and where a user's file must never go.
BUNDLED_DIR = "custom_components/modbus_connect/device_configs/"


class ConvertError(ValueError):
    """The source document is not something the importer can convert."""


@dataclass(frozen=True)
class GroupInfo:
    """One entity group of a converted device."""

    key: str
    label: str
    entities: int


@dataclass(frozen=True)
class Problem:
    """One register (or entity) the converter left out (``skipped``) or
    converted differently from what the source says, and why."""

    register: str
    reason: str
    skipped: bool
    area: str | None = None
    address: Any = None  # as the source writes it


@dataclass
class Conversion:
    """A converted source: the device file as plain data, and what to tell the user."""

    filename: str
    manufacturer: str
    model: str
    data: dict[str, Any]
    entities: int = 0
    registers: int = 0
    skipped: int = 0
    platforms: dict[str, int] = field(default_factory=dict)
    groups: list[GroupInfo] = field(default_factory=list)
    default_groups: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Every register behind ``notes``, one by one.
    problems: list[Problem] = field(default_factory=list)
    status: str | None = None
    revision: int | None = None
    # The checksum the source's list gives for the file, when it has one.
    checksum: str | None = None
    description: str | None = None
    # What the source says about itself, for the header of the saved file: the
    # documents it was made from, one line each, and its author's notes.
    documents: list[str] = field(default_factory=list)
    source_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CatalogEntry:
    """One importable file of an online source, as its list shows it."""

    path: str  # the file inside the source; what an augment.yaml names as source.file
    vendor: str
    model: str
    filename: str  # the device file it is saved as when no sources folder claims it
    sha256: str | None = None
    status: str = ""
    registers: int = 0
    description: str = ""


@dataclass(frozen=True)
class Importer:
    """One source of device descriptions."""

    key: str  # the name an augment.yaml uses in source.importer
    tag: str  # the source:<tag> fact its entities carry for augment rules
    title: str  # as shown to the user
    url: str
    suffixes: tuple[str, ...]  # of its source files
    parse: Callable[[bytes], Any]  # file content -> document
    convert: Callable[[Any, str], Conversion]  # (document, file name) -> Conversion
    file_id: Callable[[str, str], str]  # (parent folder name, file name) -> source.file
    filename: Callable[[str], str]  # source.file -> device file name without a slug
    caution: tuple[str, ...]  # header lines after "UNTESTED."


def slug(text: str, sep: str = "_") -> str:
    """``text`` as a lower-case identifier of letters and digits joined by ``sep``."""
    return re.sub(r"[^a-z0-9]+", sep, text.lower()).strip(sep)


def one_line(value: str) -> str:
    """``value`` on one line: line breaks, tabs and other control characters
    become single spaces. Text of a source is untrusted; a line break in a name
    must not start a new line in a comment header or in a dialog."""
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def with_default_groups(conversion: Conversion, selected: list[str]) -> dict[str, Any]:
    """The device file data with the user's choice of groups that start enabled.
    Unknown names are ignored; an empty choice keeps the converter's own."""
    known = [g.key for g in conversion.groups]
    chosen = [key for key in known if key in selected]
    data = dict(conversion.data)
    if not known or not chosen:
        return data
    device = dict(data["device"])
    if len(chosen) == len(known):
        device.pop("default_groups", None)  # all of them: the file format's default
    else:
        device["default_groups"] = chosen
    data["device"] = device
    return data


def file_header(
    conversion: Conversion,
    importer: Importer,
    source: str,
    location: str | None = None,
    built: augment.Built | None = None,
    sources: augment.Sources | None = None,
) -> str:
    """The comment block an imported device file starts with: where it comes
    from, that it is untested, and where it belongs. ``source`` names the file
    in the importer's source; ``location`` is the saved file's path when known."""
    revision = f", revision {conversion.revision}" if conversion.revision else ""
    status = f', status "{conversion.status}"' if conversion.status else ""
    lines = [
        f"{conversion.manufacturer} {conversion.model}",
        "",
        f"Imported from {importer.title} ({importer.url}):",
        f"  {source}{revision}{status}.",
    ]
    if built is not None and built.augmented and built.slug:
        whose = "your" if sources is not None and sources.is_user(built.slug) else "the bundled"
        lines.append(f"Changed by {whose} rules in sources/{built.slug}/augment.yaml.")
    lines += ["", "UNTESTED. Check every entity against the device before relying on it, and", *importer.caution, ""]
    lines += ["This file is yours. Edit it freely; an update of the integration never"]
    if location:
        lines.append(f"touches it. It belongs here: {location}")
    else:
        lines += [
            "touches it. It belongs in the modbus_connect folder of the Home Assistant",
            "configuration directory.",
        ]
    lines += [
        f"Do NOT move it into {BUNDLED_DIR}",
        "- that folder is replaced on every update, and the file would be deleted.",
    ]
    if conversion.documents:
        lines += ["", "Documents the source was made from:"]
        lines += _bullets(conversion.documents)
    if conversion.source_notes:
        lines += ["", "Notes of the source:"]
        lines += _bullets(conversion.source_notes)
    if conversion.notes:
        lines += ["", "Notes of the converter:"]
        lines += [f"  - {note}" for note in conversion.notes]
    if built is not None and built.unmatched:
        lines += ["", "Rules that matched nothing (the source has changed since they were written):"]
        lines += [f"  - {rule}" for rule in built.unmatched]
    return "\n".join(lines)


def _bullets(items: list[str]) -> list[str]:
    """Text of a source as a list in the header: one item each, on one line or
    wrapped. A long word (a link) stays whole."""
    lines: list[str] = []
    for item in items:
        lines += textwrap.wrap(
            one_line(item), width=86, initial_indent="  - ", subsequent_indent="    ",
            break_long_words=False, break_on_hyphens=False,
        )
    return lines


def find_slug(importer: Importer, source: str, sources: augment.Sources | None = None) -> str | None:
    """The sources folder whose augment.yaml claims this import, if any."""
    return (sources or augment.Sources()).find(importer.key, source)


def to_device_file(
    conversion: Conversion,
    importer: Importer,
    source: str,
    *,
    sources: augment.Sources | None = None,
    location: Callable[[str], str] | None = None,
    groups: list[str] | None = None,
    header: str | None = None,
) -> augment.Built:
    """Turn a conversion into the text of a device file of the user.

    A sources folder whose ``augment.yaml`` names this import (``source.importer``
    and ``source.file``) contributes its rules and its name: the file is then
    ``<slug>.yaml``, else the importer's own name for it. ``location`` maps the
    file name to the path it will be saved at, for the header; ``header``
    replaces the user-file header altogether (the bundled files have their own)."""
    sources = sources or augment.Sources()
    found = find_slug(importer, source, sources)
    filename = f"{found}.yaml" if found else conversion.filename
    data = with_default_groups(conversion, groups) if groups else conversion.data
    ir = augment.intermediate_from_device_file(copy.deepcopy(data), source=importer.tag)
    # What the file was made from, for a later import to compare itself with.
    origin: dict[str, Any] = {"importer": importer.key, "file": source}
    if conversion.revision:
        origin["revision"] = conversion.revision
    if conversion.checksum:
        origin["checksum"] = conversion.checksum
    device: dict[str, Any] = {}
    for key, value in ir["device"].items():
        if key != "source":
            device[key] = value
        if key == "model":
            device["source"] = origin
    ir["device"] = device

    def compose(built: augment.Built) -> str:
        where = location(filename) if location else None
        return file_header(conversion, importer, source, where, built, sources)

    return augment.build(
        ir, found, header=header if header is not None else compose, filename=filename,
        sources=sources,
    )
