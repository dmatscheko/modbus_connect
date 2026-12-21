"""The augment library: the single writer of every generated device file.

Every importer (mbmap, modbus_local_gateway, SolaX) and every hand-maintained
``device.yaml`` yields a *tagged intermediate* in memory and hands it to
:func:`build`, which applies the device's ``augment.yaml`` (if it has one),
resolves the translations and emits the file in one canonical style.
:func:`write_augmented` and :func:`write_owned` wrap it for the bundled files;
the setup dialog and the command-line importers use :func:`build` directly.

    intermediate  --apply(augment.yaml)-->  final   # ordered ops
    final         --resolve_translations--> final   # shared + the device's own
    final         --emit(header)-->         text    # canonical YAML, _tags stripped
    text          --validate-->             parse_device round-trip

The sources of a device live in one folder, ``<slug>/``, below a *sources* root:

    device.yaml     a finished device file, maintained by hand (an "owned" device)
    augment.yaml    rules applied to an import (``source:`` names the importer and
                    the file there) - or, without ``source:``, to the device.yaml
                    next to it

Bundled sources are in ``device_configs/sources/``. A folder of the same name in
the user's ``<ha_config>/modbus_connect/sources/`` replaces the bundled one as a
whole - an empty folder there means "no rules".

The intermediate is a plain dict:

    {
      "device":   {...},                              # manufacturer/model/default_groups/...
      "holding"|"input"|"coil"|"discrete": [entity],  # ordered register entities
      "template": [entity],                           # composite HA entities
    }
    entity = {"key": str, "_tags": set[str], "address": int, "ha": {...}, "groups": [...], ...}

``_tags`` and any other ``_``-prefixed key are converter-internal *facts* used for
attribution; they never reach the file (schema.py rejects unknown entity keys).
"""
from __future__ import annotations

import copy
import io
import logging
import re
import textwrap
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..models import TABLES

_LOGGER = logging.getLogger(__name__)

_PACKAGE_DIR = Path(__file__).resolve().parents[1]
# Where the bundled device files live - the default destination of write_augmented.
BUNDLED_DIR = _PACKAGE_DIR / "device_configs"
# The folder name of the sources, below device_configs/ and below the user's folder.
SOURCES_DIRNAME = "sources"
BUNDLED_SOURCES = BUNDLED_DIR / SOURCES_DIRNAME
# The bundled sources as a path in the repository, for file headers and messages.
SOURCES_NOTE = "custom_components/modbus_connect/device_configs/sources"
# The shared translate-once memory: every source string's per-language text, applied
# to any device that uses the string (a device's own translations: block overrides it).
TRANSLATIONS_FILE = "translations.yaml"
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*")


@dataclass(frozen=True)
class Sources:
    """Where the sources of a device are looked up: the bundled root, and the
    user's root, whose folders replace bundled ones of the same name."""

    bundled: Path = BUNDLED_SOURCES
    user: Path | None = None

    def is_user(self, slug: str) -> bool:
        return self.user is not None and (self.user / slug).is_dir()

    def folder(self, slug: str) -> Path | None:
        """The folder that counts for ``slug``: the user's if it exists (even
        empty), else the bundled one, else None."""
        if not _SLUG.fullmatch(slug):
            return None
        if self.is_user(slug):
            assert self.user is not None
            return self.user / slug
        bundled = self.bundled / slug
        return bundled if bundled.is_dir() else None

    def slugs(self) -> tuple[str, ...]:
        names: set[str] = set()
        for root in (self.bundled, self.user):
            if root is not None and root.is_dir():
                names.update(
                    p.name for p in root.iterdir() if p.is_dir() and _SLUG.fullmatch(p.name)
                )
        return tuple(sorted(names))

    def device_file(self, slug: str) -> Path | None:
        folder = self.folder(slug)
        path = folder / "device.yaml" if folder else None
        return path if path is not None and path.is_file() else None

    def is_owned(self, slug: str) -> bool:
        """Whether ``slug`` has a hand-maintained ``device.yaml`` - then no
        import ever overwrites its device file."""
        return self.device_file(slug) is not None

    def owned_slugs(self) -> tuple[str, ...]:
        return tuple(slug for slug in self.slugs() if self.is_owned(slug))

    def spec(self, slug: str) -> dict[str, Any] | None:
        """The parsed ``augment.yaml`` of ``slug``; None if it has none."""
        folder = self.folder(slug)
        return load(folder / "augment.yaml") if folder else None

    def find(self, importer: str, file: str) -> str | None:
        """The slug whose ``augment.yaml`` names this import as its ``source``
        (never an owned folder: its rules belong to its own device.yaml)."""
        return self.imports(importer).get(file)

    def imports(self, importer: str) -> dict[str, str]:
        """``{file: slug}`` of every folder whose rules apply to ``importer``;
        a folder of the user's wins over a bundled one that names the same file."""
        found: dict[str, str] = {}
        for slug in sorted(self.slugs(), key=lambda slug: not self.is_user(slug)):
            if self.is_owned(slug):
                continue  # its augment.yaml, if any, belongs to the device.yaml next to it
            try:
                spec = self.spec(slug)
            except (OSError, ValueError, yaml.YAMLError):  # ValueError: not UTF-8
                continue
            source = spec.get("source") if isinstance(spec, dict) else None
            if isinstance(source, dict) and source.get("importer") == importer:
                file = source.get("file")
                if isinstance(file, str):
                    found.setdefault(file, slug)
        return found

    def shared_translations(self) -> list[Any]:
        """The shared translation units: the user's file if there is one, else
        the bundled one."""
        for root in (self.user, self.bundled):
            if root is not None and (root / TRANSLATIONS_FILE).is_file():
                return load_shared_translations(root / TRANSLATIONS_FILE)
        return []


def _sources(sources: Sources | None, augment_dir: str | Path | None) -> Sources:
    if sources is not None:
        return sources
    return Sources(bundled=Path(augment_dir)) if augment_dir else Sources()


def owned_slugs(augment_dir: str | Path | None = None) -> tuple[str, ...]:
    """Every owned device slug, sorted."""
    return _sources(None, augment_dir).owned_slugs()


# Editor autocomplete + validation: the yaml-language-server modeline must be the file's
# very first line (see CONTRIBUTING.md). ``emit`` writes it verbatim above the header.
SCHEMA_DIRECTIVE = (
    "# yaml-language-server: $schema=https://raw.githubusercontent.com/"
    "dmatscheko/modbus_connect/main/docs/device_files.schema.json"
)

# The command that regenerates every bundled device file, shown in each file's header.
_REGEN_CMD = "  .venv/bin/python support/converter/convert_all.py"


def _compose_header(
    source: str, importer: str | None, folder: str, note: str | None, *, owned: bool = False
) -> str:
    """The header of a bundled device file: what it was generated from, that it
    must not be edited by hand, where to edit instead, and how to regenerate."""
    if owned:
        lines = [
            f"Generated from {source} -",
            f"do not edit here; edit {SOURCES_NOTE}/{folder}/device.yaml and re-run:",
            f"{_REGEN_CMD} --owned {folder}",
        ]
    else:
        lines = [
            f"Generated by the {importer or 'unknown'} importer from {source} -",
            f"do not edit here; edit {SOURCES_NOTE}/{folder}/augment.yaml and re-run:",
            _REGEN_CMD,
        ]
    if note:
        lines.append(note)
    return "\n".join(lines)

SECTIONS = (*TABLES, "template")

# Canonical per-entity field order: every scalar/list key in schema._MODBUS_KEYS
# except the blocks handled separately (map/flags/read_register/internal/ha).
ENTITY_FIELD_ORDER = (
    "address", "type", "count", "swap", "mask", "sum_scale", "multiplier", "offset",
    "invalid_values", "reference",
    "on_value", "off_value", "write_value", "static_value", "optimistic_default",
    "write_multiple", "read_modify_write", "confirm_delay", "write_always", "rectify_time",
    "max_change", "never_resets", "scan_interval", "duplicate_as_sensor", "groups",
)
_KNOWN_ENTITY_KEYS = {*ENTITY_FIELD_ORDER, "map", "flags", "read_register", "internal", "ha", "key"}

# Canonical order for the keys inside an ``ha:`` block, so the emitted file does not
# depend on the (converter-specific) order the dict happened to be built in. Unknown
# keys keep their original relative order after these.
HA_FIELD_ORDER = (
    "platform", "name", "min", "max", "step", "mode", "unit_of_measurement",
    "device_class", "state_class", "precision", "suggested_display_precision",
    "icon", "entity_category", "enabled_by_default",
)
_HA_INDEX = {name: i for i, name in enumerate(HA_FIELD_ORDER)}


def _ordered_ha_items(ha: dict[str, Any]) -> list[tuple[Any, Any]]:
    """``ha`` items in canonical field order (stable for unknown keys)."""
    return sorted(ha.items(), key=lambda kv: _HA_INDEX.get(kv[0], len(HA_FIELD_ORDER)))

# Self-documenting divider written above each section (ported from the MLG converter).
SECTION_COMMENTS = {
    "translations": "Translations: per-language text for this device's human-facing strings "
    "(device model, group labels, entity names, map/flag values), keyed by the source string.",
    "device": "Device metadata: manufacturer and model, plus optional read/poll tuning.",
    "holding": "Holding registers: 16-bit words, read/write (Modbus FC03 read, FC06/FC16 write).",
    "input": "Input registers: 16-bit words, read-only (Modbus FC04 read).",
    "discrete": "Discrete inputs: single-bit booleans, read-only (Modbus FC02 read).",
    "coil": "Coils: single-bit booleans, read/write (Modbus FC01 read, FC05 write).",
    "template": "Templates: composite Home Assistant entities derived from the registers above.",
}


# --------------------------------------------------------------------------- #
# model helpers (used by converters and tests)
# --------------------------------------------------------------------------- #
# Entities that are written into the file as comments, each under a warning:
# ``{table: [entity, ...]}`` in an intermediate, ``{table: {key: fields}}`` in a
# device file's data. ``_warning`` of an entity is the text above it. No rule
# of an augment.yaml sees them.
DISABLED = "_disabled"
# Text for the line above a field of an entity: ``{field: text}``.
COMMENTS = "_comments"


def intermediate(device: dict[str, Any] | None = None) -> dict[str, Any]:
    """A fresh, empty tagged intermediate."""
    ir: dict[str, Any] = {"device": dict(device or {})}
    for section in SECTIONS:
        ir[section] = []
    return ir


def add_entity(
    ir: dict[str, Any], table: str, key: str, *, tags: Iterable[str] = (), **fields: Any
) -> dict[str, Any]:
    """Append one tagged entity to ``table`` and return it."""
    entity = {"key": key, "_tags": set(tags), **fields}
    ir.setdefault(table, []).append(entity)
    return entity


_TABLE_RW = {"holding": "rw", "coil": "rw", "input": "ro", "discrete": "ro"}


def intermediate_from_device_file(doc: dict[str, Any], source: str | None = None) -> dict[str, Any]:
    """A finished device file (the output format) -> a tagged intermediate.

    The inverse of :func:`emit`: each table's ``{key: fields}`` mapping becomes an
    ordered list of entities (the key folded back in), the ``template`` section
    likewise, and the keyed ``translations`` catalog becomes the list-of-units form
    :func:`resolve_translations` re-keys.

    With ``source`` (an importer's short name) each register entity is stamped with
    the facts an ``augment.yaml`` rule matches on: ``source:<source>``, its table,
    read/write-ness, platform and raw name. This is how every import, and every
    hand-maintained ``device.yaml``, enters the pipeline."""
    ir = intermediate(doc.get("device") or {})
    for table in TABLES:
        for key, fields in (doc.get(table) or {}).items():
            tags: set[str] = set()
            if source:
                ha = fields.get("ha") or {}
                tags = {
                    f"source:{source}", f"table:{table}", f"rw:{_TABLE_RW[table]}",
                    f"raw-name:{ha.get('name') or key}",
                }
                if ha.get("platform"):
                    tags.add(f"platform:{ha['platform']}")
            add_entity(ir, table, key, tags=tags, **fields)
    for key, fields in (doc.get("template") or {}).items():
        add_entity(ir, "template", key, **fields)
    # Entities an importer leaves in the file as comments (see emit).
    disabled = {
        table: [{"key": key, **fields} for key, fields in entities.items()]
        for table, entities in (doc.get(DISABLED) or {}).items()
        if table in TABLES and entities
    }
    if disabled:
        ir[DISABLED] = disabled
    translations = doc.get("translations")
    if isinstance(translations, dict):
        # emit writes {source: {lang: text}}; the resolver wants the list-of-units
        # form, matched back to source strings by any of their language values -
        # and by the key itself, which need not be one of them.
        ir["translations"] = [
            {**texts, _UNIT_KEY: source} if isinstance(texts, dict) else texts
            for source, texts in translations.items()
        ]
    return ir


def _iter(ir: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(section, entity)`` for every entity across all sections."""
    for section in SECTIONS:
        for entity in ir.get(section, []):
            yield section, entity


# --------------------------------------------------------------------------- #
# apply: run the declarative augment.yaml ops against the intermediate
# --------------------------------------------------------------------------- #
def apply(ir: dict[str, Any], spec: dict[str, Any] | None, unmatched: list[str] | None = None) -> dict[str, Any]:
    """Apply an augment spec (``{device, ops}``) to the intermediate, in place.

    ``spec`` is ``None`` for a device with no ``augment.yaml`` — then this is a
    pure strip-only pass (emit still drops ``_tags``)."""
    if not spec:
        return ir
    if spec.get("device"):
        # Both sides with modbus_id in device.connection, so that a rule that
        # still names it at the old place replaces the source's value.
        ir["device"] = _deep_merge(
            with_connection(ir.get("device") or {}), with_connection(spec["device"])
        )
    if spec.get("translations"):
        ir["translations"] = [*(ir.get("translations") or []), *spec["translations"]]
    for op in spec.get("ops", []) or []:
        if not _apply_op(ir, op) and unmatched is not None:
            unmatched.append(_describe_op(op))
    return ir


def _describe_op(op: dict[str, Any]) -> str:
    verb = next((v for v in ("remove", "group", "set", "unset", "tag", "untag") if v in op), "?")
    where = op.get("where")
    if where is None and isinstance(op.get("remove"), dict):
        where = op["remove"].get("where")
    return f"{verb} where {where!r}"


def _apply_add(ir: dict[str, Any], add: dict[str, Any]) -> None:
    """Insert the entity of an ``add`` op into its table."""
    new = dict(add)
    table = new.pop("table", None)
    after = new.pop("after", None)
    before = new.pop("before", None)
    if table not in SECTIONS:
        raise ValueError(f"add: missing/invalid table {table!r} (one of {SECTIONS})")
    if "key" not in new:
        raise ValueError(f"add: entity needs a key ({new!r})")
    new["_tags"] = set(new.get("_tags", ()))
    section = ir.setdefault(table, [])
    if any(e.get("key") == new["key"] for e in section):
        raise ValueError(f"add: key {new['key']!r} already exists in {table!r}")
    # Optional positioning: `after`/`before` name an existing key in the same
    # table so a curated entity lands where it belongs (not just at the end).
    anchor = after if after is not None else before
    index = len(section)
    if anchor is not None:
        pos = next((i for i, e in enumerate(section) if e.get("key") == anchor), None)
        if pos is None:
            raise ValueError(f"add: anchor {anchor!r} not found in {table!r} (adding {new['key']!r})")
        index = pos + 1 if after is not None else pos
    section.insert(index, new)


def _unset_paths(entity: dict[str, Any], paths: list[Any]) -> None:
    for path in paths:
        _unset(entity, path)


# What a verb does to one matched entity, given the op's value as a list.
_ENTITY_VERBS: dict[str, Callable[[dict[str, Any], list[Any]], None]] = {
    "group": lambda entity, groups: _add_groups(entity, groups),
    "unset": _unset_paths,
    "tag": lambda entity, tags: entity.setdefault("_tags", set()).update(tags),
    "untag": lambda entity, tags: entity.get("_tags", set()).difference_update(tags),
}


def _apply_op(ir: dict[str, Any], op: dict[str, Any]) -> bool:
    """Apply one op; False when its ``where`` matched no entity (the source has
    changed since the rule was written)."""
    # One verb per op: the dispatch below is first-match-wins, so a second verb
    # would be silently ignored (half-applied policy) instead of applied.
    verbs = [v for v in ("add", "remove", "group", "set", "unset", "tag", "untag") if v in op]
    if len(verbs) > 1:
        raise ValueError(f"augment op combines {verbs}; split it into one op per verb: {op!r}")
    if "add" in op:
        _apply_add(ir, op["add"])
        return True

    if not verbs:
        raise ValueError(f"augment op has no known verb (add/remove/set/unset/group/tag/untag): {op!r}")
    verb = verbs[0]
    where = op.get("where")
    # A mislaid or misspelled `where` must not silently degrade into "match
    # everything": the nested form `{remove: {where: {...}}}` (as written in the
    # DSL docs) is taken for what it means, anything else is refused.
    mislaid = set(op) - {verb, "where"}
    if isinstance(op.get("remove"), dict):
        mislaid |= set(op["remove"]) - {"where"}
        if where is None:
            where = op["remove"].get("where")
    if mislaid:
        raise ValueError(
            f"augment op has unknown keys {sorted(mislaid, key=str)}; entities are "
            f"selected with 'where': {op!r}"
        )
    matched = [(s, e) for s, e in _iter(ir) if _match(s, e, where)]
    for section, entity in matched:
        if verb == "remove":
            ir[section].remove(entity)
        elif verb == "set":
            _deep_merge(entity, op["set"])
        else:
            _ENTITY_VERBS[verb](entity, _as_list(op[verb]))
    return bool(matched)


def _add_groups(entity: dict[str, Any], groups: list[Any]) -> None:
    current = list(entity.get("groups") or [])
    for group in groups:
        if group not in current:
            current.append(group)
    entity["groups"] = current


def _deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
    for key, value in src.items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            _deep_merge(dst[key], value)
        else:
            # A copy: a rule sets it on every entity it matches, and what a
            # later rule changes in one of them must not change the others.
            dst[key] = copy.deepcopy(value)
    return dst


def _unset(entity: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    node = entity
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return
        node = node[part]
    if isinstance(node, dict):
        node.pop(parts[-1], None)


# --------------------------------------------------------------------------- #
# where: the entity match predicate (all clauses AND together)
# --------------------------------------------------------------------------- #
def _tags(entity: dict[str, Any]) -> set[str]:
    return entity.get("_tags") or set()


def _raw_name(entity: dict[str, Any]) -> str:
    for tag in _tags(entity):
        if tag.startswith("raw-name:"):
            return tag[len("raw-name:"):]
    return (entity.get("ha") or {}).get("name") or ""


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


# The clauses of a ``where``: does the entity (in its table) pass for the value?
_CLAUSES: dict[str, Callable[[str, dict[str, Any], Any], bool]] = {
    "key": lambda _table, e, v: e.get("key", "") in _as_list(v),
    "not_key": lambda _table, e, v: e.get("key", "") not in _as_list(v),
    "key_matches": lambda _table, e, v: bool(re.search(v, e.get("key", ""))),
    "tag": lambda _table, e, v: v in _tags(e),
    "tag_any": lambda _table, e, v: bool(set(_as_list(v)) & _tags(e)),
    "tag_all": lambda _table, e, v: set(_as_list(v)) <= _tags(e),
    "not_tag": lambda _table, e, v: not set(_as_list(v)) & _tags(e),
    "tag_prefix": lambda _table, e, v: any(t.startswith(p) for p in _as_list(v) for t in _tags(e)),
    "tag_matches": lambda _table, e, v: any(re.search(v, t) for t in _tags(e)),
    "raw_name_matches": lambda _table, e, v: bool(re.search(v, _raw_name(e), re.I)),
    "table": lambda table, _e, v: table in _as_list(v),
    "platform": lambda _table, e, v: (e.get("ha") or {}).get("platform") in _as_list(v),
    "missing_group": lambda _table, e, v: bool(e.get("groups")) != bool(v),
}


def _match(section: str, entity: dict[str, Any], where: dict[str, Any] | None) -> bool:
    if not where:
        return True
    for clause, value in where.items():
        test = _CLAUSES.get(clause)
        if test is None:
            raise ValueError(f"where: unknown clause {clause!r}")
        if not test(section, entity, value):
            return False
    return True


# --------------------------------------------------------------------------- #
# emit: one canonical house style (strips _tags / _-prefixed metadata)
# --------------------------------------------------------------------------- #
def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, (list, tuple, dict)) and len(value) == 0)


def _float_str(value: float) -> str:
    text = repr(value)
    # YAML's float syntax needs a dot in the mantissa and a signed exponent;
    # repr(1e-05) == '1e-05' would load back as a *string*.
    if "e" in text:
        mantissa, _, exponent = text.partition("e")
        if "." not in mantissa:
            mantissa += ".0"
        if exponent[0] not in "+-":
            exponent = "+" + exponent
        text = f"{mantissa}e{exponent}"
    return text


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t"}


def _escaped_char(c: str) -> str:
    if c.isprintable() and c not in '"\\':
        return c
    if c in _ESCAPES:
        return _ESCAPES[c]
    if ord(c) < 0x100:
        return f"\\x{ord(c):02x}"
    if ord(c) < 0x10000:
        return f"\\u{ord(c):04x}"
    return f"\\U{ord(c):08x}"


def _needs_quotes(text: str) -> bool:
    """Would the bare token load as something other than this text?"""
    return (
        text == ""
        or any(c in text for c in ":#%°'\"\\{}[],&*!|>@`")
        or text[0] in "-+. ?=<~"
        or text[-1] == " "
        or text[0].isdigit()
        or text.lower() in ("null", "true", "false", "yes", "no", "on", "off", "~")
    )


def yaml_str(value: Any) -> str:
    """Scalar -> YAML text, quoting only when a bare token would misparse."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return _float_str(value)
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if not text.isprintable():
        # Control characters and line or paragraph separators would end the line.
        return '"' + "".join(_escaped_char(c) for c in text) + '"'
    if _needs_quotes(text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def _emit_key(key: Any) -> str:
    if isinstance(key, bool):
        return yaml_str(key)
    if isinstance(key, int):
        return str(key)
    return yaml_str(str(key))


def _emit_inline_list(values: Iterable[Any]) -> str:
    return "[" + ", ".join(yaml_str(v) for v in values) + "]"


def _emit_dict(buf: io.StringIO, indent: str, label: str, value: dict[Any, Any]) -> None:
    clean = {k: v for k, v in value.items() if not str(k).startswith("_") and not _is_empty(v)}
    if not clean:
        buf.write(f"{indent}{label}: {{}}\n")
        return
    buf.write(f"{indent}{label}:\n")
    for k, v in clean.items():
        _emit_value(buf, indent + "  ", k, v)


def _emit_list(buf: io.StringIO, indent: str, label: str, value: list[Any]) -> None:
    if all(not isinstance(v, (dict, list)) for v in value) and len(_emit_inline_list(value)) <= 70:
        buf.write(f"{indent}{label}: {_emit_inline_list(value)}\n")
        return
    buf.write(f"{indent}{label}:\n")
    for item in value:
        if isinstance(item, dict):
            buf.write(f"{indent}  -\n")
            for k, v in item.items():
                _emit_value(buf, indent + "    ", k, v)
        else:
            buf.write(f"{indent}  - {yaml_str(item)}\n")


def _emit_value(buf: io.StringIO, indent: str, key: Any, value: Any) -> None:
    """Emit ``key: value`` at ``indent`` for a device/ha/template field (block dicts,
    inline scalar lists, literal block scalars for multi-line Jinja)."""
    label = _emit_key(key)
    if isinstance(value, dict):
        _emit_dict(buf, indent, label, value)
    elif isinstance(value, list):
        _emit_list(buf, indent, label, value)
    elif isinstance(value, str) and "\n" in value:
        buf.write(f"{indent}{label}: |-\n")
        for line in value.rstrip("\n").split("\n"):
            buf.write(f"{indent}  {line}\n" if line else "\n")
    else:
        buf.write(f"{indent}{label}: {yaml_str(value)}\n")


def _emit_field(buf: io.StringIO, name: str, value: Any) -> None:
    """One ordered register field at 4-space indent."""
    if name == "mask" and isinstance(value, int) and not isinstance(value, bool):
        buf.write(f"    mask: 0x{value:X}\n")
    elif name == "groups":
        buf.write(f"    groups: {_emit_inline_list(value)}\n")
    elif name == "write_value" and isinstance(value, list):
        buf.write("    write_value:\n")
        for item in value:
            buf.write(f"      - {yaml_str(item)}\n")
    elif isinstance(value, list):
        buf.write(f"    {name}: {_emit_inline_list(value)}\n")
    else:
        buf.write(f"    {name}: {yaml_str(value)}\n")


def _comment_lines(text: object, prefix: str) -> list[str]:
    """Text as comment lines. It may come from an import: it stays on comment
    lines whatever it holds."""
    plain = " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())
    return [
        f"{prefix}{line}"
        for line in textwrap.wrap(
            plain, width=max(40, 96 - len(prefix)), break_long_words=False, break_on_hyphens=False
        )
    ]


def _emit_register_entity(buf: io.StringIO, entity: dict[str, Any]) -> None:
    buf.write(f"  {_emit_key(entity['key'])}:\n")
    comments = entity.get(COMMENTS) or {}
    for name in ENTITY_FIELD_ORDER:
        if not _is_empty(entity.get(name)):
            for line in _comment_lines(comments.get(name) or "", "    # "):
                buf.write(f"{line}\n")
            _emit_field(buf, name, entity[name])
    # any non-underscore key we do not know about — emit it too so validate() flags it
    for name, value in entity.items():
        if name not in _KNOWN_ENTITY_KEYS and not str(name).startswith("_") and not _is_empty(value):
            _emit_value(buf, "    ", name, value)
    for block in ("map", "flags"):
        if not _is_empty(entity.get(block)):
            buf.write(f"    {block}:\n")
            for k, v in entity[block].items():
                _emit_value(buf, "      ", k, v)
    if "read_register" in entity:
        buf.write(f"    read_register: {yaml_str(entity['read_register'])}\n")
    if entity.get("internal"):
        buf.write("    internal: true\n")
        return
    if entity.get("ha"):
        buf.write("    ha:\n")
        for k, v in _ordered_ha_items(entity["ha"]):
            if not _is_empty(v):
                _emit_value(buf, "      ", k, v)


def _emit_disabled_entity(buf: io.StringIO, entity: dict[str, Any]) -> None:
    """An entity as comments under its warning: ``## `` lines say why it is
    off, and removing the ``# `` of the lines after them turns it on."""
    buf.write("\n")
    for line in _comment_lines(entity.get("_warning") or "Disabled.", "  ## "):
        buf.write(f"{line}\n")
    body = io.StringIO()
    _emit_register_entity(body, entity)
    for line in body.getvalue().splitlines():
        buf.write(f"# {line}\n")


def enabled(ir: dict[str, Any]) -> dict[str, Any]:
    """The intermediate with its disabled entities turned on: what the file is
    once every such comment is removed."""
    out = {key: value for key, value in ir.items() if key != DISABLED}
    for table, entities in (ir.get(DISABLED) or {}).items():
        out[table] = [*ir.get(table, []), *entities]
    return out


def _emit_template_entity(buf: io.StringIO, entity: dict[str, Any]) -> None:
    buf.write(f"  {_emit_key(entity['key'])}:\n")
    if entity.get("ha"):
        buf.write("    ha:\n")
        for k, v in _ordered_ha_items(entity["ha"]):
            if not _is_empty(v):
                _emit_value(buf, "      ", k, v)
    for name, value in entity.items():
        if name in ("key", "ha") or str(name).startswith("_") or _is_empty(value):
            continue
        if name == "groups":
            buf.write(f"    groups: {_emit_inline_list(value)}\n")
        else:
            _emit_value(buf, "    ", name, value)


CONNECTION_FIELD_ORDER = (
    "protocol", "modbus_id", "port", "baudrate", "bytesize", "parity", "stopbits"
)


def with_connection(device: dict[str, Any]) -> dict[str, Any]:
    """The device block with its connection settings in one place and one
    order: ``modbus_id`` at the old place, right under ``device:``, moves into
    ``connection``, where the block stands, or where ``modbus_id`` stood."""
    if "modbus_id" not in device and not isinstance(device.get("connection"), dict):
        return dict(device)
    given = dict(device.get("connection") or {})
    if "modbus_id" in device:
        if "modbus_id" in given:
            raise ValueError("modbus_id is given twice: in device and in device.connection")
        given["modbus_id"] = device["modbus_id"]
    ordered = {key: given.pop(key) for key in CONNECTION_FIELD_ORDER if key in given}
    ordered.update(given)  # an unknown key stays, for the validation to name
    place = "connection" if "connection" in device else "modbus_id"
    body: dict[str, Any] = {}
    for key, value in device.items():
        if key == place:
            body["connection"] = ordered
        elif key not in ("connection", "modbus_id"):
            body[key] = value
    return body


def _emit_device(buf: io.StringIO, device: dict[str, Any]) -> None:
    buf.write(f"\n# {SECTION_COMMENTS['device']}\n")
    buf.write("device:\n")
    body = with_connection(device)
    default_groups = body.pop("default_groups", None)
    group_labels = body.pop("group_labels", None)
    split_before = body.pop("split_before", None)
    for key, value in body.items():
        if not str(key).startswith("_") and not _is_empty(value):
            _emit_value(buf, "  ", key, value)
    if split_before:
        inner = ", ".join(
            f"{table}: [{', '.join(str(a) for a in addrs)}]"
            for table, addrs in split_before.items()
        )
        buf.write(f"  split_before: {{ {inner} }}\n")
    if default_groups:
        buf.write(f"  default_groups: {_emit_inline_list(default_groups)}\n")
    if group_labels:
        buf.write("  group_labels:\n")
        for name, label in group_labels.items():
            buf.write(f"    {_emit_key(name)}: {yaml_str(label)}\n")


def _emit_translations(buf: io.StringIO, translations: dict[str, Any]) -> None:
    """The optional top-level ``translations:`` catalog (source string -> {lang: text})."""
    buf.write(f"\n# {SECTION_COMMENTS['translations']}\n")
    buf.write("translations:\n")
    for source, langs in translations.items():
        if not _is_empty(langs):
            _emit_value(buf, "  ", source, langs)


def _check_unique_keys(section: str, rows: list[dict[str, Any]]) -> None:
    """Duplicate keys in one section would be silently collapsed to the last
    entry by every YAML loader — the file would validate while an entity is
    lost. Cross-section duplicates are caught loudly by parse_device; only the
    same-section case is invisible downstream, so the single writer refuses it."""
    seen: set[str] = set()
    dupes: set[str] = set()
    for entity in rows:
        key = str(entity.get("key"))
        if key in seen:
            dupes.add(key)
        seen.add(key)
    if dupes:
        raise ValueError(f"duplicate {section} keys: {sorted(dupes)}")


def emit(ir: dict[str, Any], header: str | None = None) -> str:
    """Serialize the intermediate to canonical YAML (strips ``_``-prefixed metadata).

    The first line is always the ``yaml-language-server`` schema directive, so editors
    offer autocomplete + validation on every generated config (see ``SCHEMA_DIRECTIVE``)."""
    buf = io.StringIO()
    buf.write(f"{SCHEMA_DIRECTIVE}\n")
    if header:
        for raw in header.split("\n"):
            # Text of an import is untrusted: whatever a line holds stays a comment.
            line = "".join(c if c.isprintable() else " " for c in raw).rstrip()
            buf.write(f"# {line}\n" if line else "#\n")
    # Device first (the important part); each section writes its own leading blank line.
    _emit_device(buf, ir.get("device") or {})
    disabled: dict[str, list[dict[str, Any]]] = ir.get(DISABLED) or {}
    for table in TABLES:
        # Preserve each converter's natural entity order (upstream/source/curated);
        # a converter that wants address order sorts before handing entities over.
        rows = [e for e in ir.get(table, []) if e]
        if not rows and not disabled.get(table):
            continue
        # A disabled entity must be able to take its place when it is enabled.
        _check_unique_keys(table, [*rows, *disabled.get(table, [])])
        buf.write(f"\n# {SECTION_COMMENTS[table]}\n{table}:\n")
        for entity in rows:
            _emit_register_entity(buf, entity)
        for entity in disabled.get(table, []):
            _emit_disabled_entity(buf, entity)
    templates = ir.get("template") or []
    if templates:
        _check_unique_keys("template", templates)
        buf.write(f"\n# {SECTION_COMMENTS['template']}\ntemplate:\n")
        for entity in templates:
            _emit_template_entity(buf, entity)
    # Translations last: ``resolve_translations`` turned the input lists of {lang: text}
    # units into the per-device ``{source: {lang: text}}`` catalog; it is often long, so it
    # sits at the bottom, after the device/register sections.
    if isinstance(ir.get("translations"), dict) and ir["translations"]:
        _emit_translations(buf, ir["translations"])
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# validate + load + the single public entry point
# --------------------------------------------------------------------------- #
def validate(text: str, filename: str) -> None:
    """Round-trip the emitted YAML through the integration's schema, so an emitter
    or augment bug fails the conversion loudly instead of the config entry later.
    Imported lazily (unlike models above): schema pulls in Home Assistant."""
    from ..schema import parse_device

    parse_device(yaml.safe_load(text), filename=filename)


def load(path: str | Path) -> dict[str, Any] | None:
    """Parse a ``<device>/augment.yaml``; ``None`` if the file is absent (strip-only)."""
    path = Path(path)
    if not path.exists():
        return None
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_shared_translations(path: str | Path | None = None) -> list[Any]:
    """The shared translate-once memory: a list of ``{lang: text}`` translation
    units, each matched against a source string by *any* of its language values
    (so one unit serves the German source and the English source alike). ``[]`` if absent."""
    path = Path(path) if path else BUNDLED_SOURCES / TRANSLATIONS_FILE
    if not path.exists():
        return []
    return yaml.safe_load(path.read_text(encoding="utf-8")) or []


# A pure value label — a number with an optional unit ("-19 °C", "50 %", "3") —
# carries no translatable words, so it is never collected or reported.
_LABEL_UNITS = ("°C", "°F", "%", "K", "Ω", "V", "A", "W", "VA", "Hz", "kWh", "Wh", "rpm", "bar", "h", "min", "s")
_NUMERIC_LABEL = re.compile(rf"[+-]?[\d.,]+\s*({'|'.join(_LABEL_UNITS)})?", re.IGNORECASE)


def _worth_translating(text: str) -> bool:
    return not _NUMERIC_LABEL.fullmatch(text.strip())


def _collect_translatable(ir: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Every human-facing string the integration localizes, in first-seen order,
    split into ``(enum_like, names)``. ``enum_like`` — the device model, group
    labels, ``map:``/``flags:`` values, and a template select's ``options:`` —
    drives states, group switches, and
    template ``key()`` comparisons, so untranslated ones are worth listing;
    ``names`` (entity/template display names) are display-only. Pure numeric value
    labels are skipped (nothing to translate)."""
    enum_like: dict[str, None] = {}
    names: dict[str, None] = {}

    def add(bucket: dict[str, None], value: object) -> None:
        if isinstance(value, str) and value.strip() and _worth_translating(value):
            bucket.setdefault(value, None)

    device = ir.get("device") or {}
    add(enum_like, device.get("model"))
    for label in (device.get("group_labels") or {}).values():
        add(enum_like, label)
    for _section, entity in _iter(ir):
        add(names, (entity.get("ha") or {}).get("name"))
        for block in ("map", "flags"):
            for value in (entity.get(block) or {}).values():
                add(enum_like, value)
        for option in _as_list(entity.get("options")):
            add(enum_like, option)
    for shared in enum_like:  # a string used both ways counts as enum_like
        names.pop(shared, None)
    return list(enum_like), list(names)


# In a translation unit made from a keyed catalog: the source string it was under.
_UNIT_KEY = "_key"


def _translation_index(units: object, origin: str) -> dict[str, dict[str, str]]:
    """Index a list of ``{lang: text}`` translation units by *every* language value
    they contain, so a source string in any language finds its unit. The key a
    unit had in a keyed catalog finds it first of all. Warns when one
    value maps to two conflicting units (an ambiguous lookup — disambiguate by making
    the value unique, e.g. rename one, or override it in the device's augment.yaml)."""
    index: dict[str, dict[str, str]] = {}
    keyed: set[str] = set()
    parsed: list[dict[str, str]] = []
    for unit in units if isinstance(units, list) else []:
        if not isinstance(unit, dict):
            continue
        texts = {
            lang: t for lang, t in unit.items()
            if lang != _UNIT_KEY and isinstance(t, str) and t
        }
        parsed.append(texts)
        if texts and isinstance(key := unit.get(_UNIT_KEY), str):
            index[key] = texts
            keyed.add(key)
    for texts in parsed:
        for value in texts.values():
            if value in keyed:
                continue
            if value in index and index[value] != texts:
                _LOGGER.warning(
                    "%stranslations: %r maps to two different units (%s vs %s) - the "
                    "lookup is ambiguous; keeping the first. Make the value unique or "
                    "override it per device.",
                    origin, value, index[value], texts,
                )
                continue
            index[value] = texts
    return index


def resolve_translations(ir: dict[str, Any], shared_units: object) -> tuple[list[str], list[str]]:
    """Replace ``ir['translations']`` with this device's emitted catalog and report gaps.

    Both the shared memory and the device's own ``translations:`` are lists of
    ``{lang: text}`` units, matched against a source string by any of their language
    values. For every translatable string the file uses, the shared unit is looked up
    and the device unit (if any) overrides it per language. The emitted catalog is
    keyed by the actual source string, so the integration's lookup is unchanged and the
    file carries exactly what it needs. Returns ``(untranslated_enum, untranslated_names)``.
    """
    shared_index = _translation_index(shared_units, "shared ")
    device_index = _translation_index(ir.get("translations"), "")
    enum_like, names = _collect_translatable(ir)
    resolved: dict[str, dict[str, Any]] = {}
    for source in [*enum_like, *names]:
        merged = {**shared_index.get(source, {}), **device_index.get(source, {})}
        if merged:
            resolved[source] = merged
    _drop_colliding_names(ir, resolved)
    ir["translations"] = resolved
    return (
        [s for s in enum_like if s not in resolved],
        [s for s in names if s not in resolved],
    )


def _drop_colliding_names(ir: dict[str, Any], resolved: dict[str, dict[str, Any]]) -> None:
    """Entity names must be unique within a device in every language. A
    translation that makes two names equal ("Baudrate" -> "Baud Rate" next to a
    "Baud Rate") is left out, so the names stay as the source wrote them."""
    names = [
        name
        for _section, entity in _iter(ir)
        if isinstance(name := (entity.get("ha") or {}).get("name"), str)
    ]
    while True:
        colliding: set[str] = set()
        languages = {lang for name in names for lang in resolved.get(name, {})}
        for lang in languages:
            shown: dict[str, str] = {}
            for name in dict.fromkeys(names):
                text = resolved.get(name, {}).get(lang, name)
                other = shown.setdefault(text.casefold(), name)
                if other != name:
                    colliding.update(n for n in (name, other) if n in resolved)
        if not colliding:
            return
        for name in colliding:
            _LOGGER.info("translation of the name %r left out: it would not be unique", name)
            del resolved[name]


_JINJA_LITERAL = re.compile(r"""['"]([^'"]+)['"]""")


def _walk_strings(node: object) -> Iterator[str]:
    """Yield every string reachable inside a (possibly nested) template entity."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _walk_strings(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _walk_strings(value)


def label_comparisons_in_templates(ir: dict[str, Any], resolved: dict[str, Any]) -> dict[str, set[str]]:
    """Find template Jinja that still references a *translated* label as a quoted
    literal (``== 'Sommer'``, ``{'Zuluft': …}``, ``not in ['Stufe 1']``). These
    break the moment the language changes, because the decoded value moves but the
    literal does not — they must compare the stable map key via ``key('entity')``.
    Returns ``{template key: {offending labels}}``."""
    hits: dict[str, set[str]] = {}
    for entity in ir.get("template", []):
        for text in _walk_strings(entity):
            if "{{" not in text and "{%" not in text:
                continue  # only Jinja bodies; plain action-map labels are fine
            for literal in _JINJA_LITERAL.findall(text):
                if literal in resolved:
                    hits.setdefault(entity.get("key", "?"), set()).add(literal)
    return hits


def _warn_label_comparisons(source_name: str, ir: dict[str, Any]) -> None:
    for key, labels in label_comparisons_in_templates(ir, ir.get("translations") or {}).items():
        for label in sorted(labels):
            _LOGGER.warning(
                "%s: template '%s' compares the translated label %r as a literal - use "
                "key('<entity>') == <map key> instead, or it will break in other languages",
                source_name, key, label,
            )


def _report_translation_coverage(
    source_name: str, resolved: dict[str, Any], untranslated_enum: list[str], untranslated_names: list[str]
) -> None:
    """One-line coverage summary per translated device, plus the untranslated
    enum/label strings (the ones that matter for states and templates). A device
    with no translations at all stays silent — it is simply single-language."""
    if not resolved:
        return
    _LOGGER.info(
        "%s: translations - %d applied; untranslated: %d enum/label, %d name(s)",
        source_name, len(resolved), len(untranslated_enum), len(untranslated_names),
    )
    cap = 40
    for source in untranslated_enum[:cap]:
        _LOGGER.debug("%s: untranslated enum/label: %r", source_name, source)
    if len(untranslated_enum) > cap:
        _LOGGER.debug(
            "%s: ... and %d more enum/label strings", source_name, len(untranslated_enum) - cap
        )


def strip_disabled_by_default(ir: dict[str, Any]) -> None:
    """Drop every ``ha.enabled_by_default: false`` from an intermediate (in place).

    A ready-made ``transform=`` for ``write_augmented``: for device families whose
    visibility is fully controlled by the group/tier system, the upstream per-entity
    "disabled by default" flag is redundant and even conflicts with it (a ``basic``
    entity marked disabled). This filters the OUTPUT only — the source flags stay put,
    so a converter can restore them by not passing this transform."""
    for section in SECTIONS:
        for entity in ir.get(section, []) or []:
            ha = entity.get("ha")
            if isinstance(ha, dict) and ha.get("enabled_by_default") is False:
                ha.pop("enabled_by_default")


@dataclass
class Built:
    """A finished device file, and what was done on the way."""

    text: str
    slug: str | None  # the sources folder whose rules were applied, if any
    ir: dict[str, Any]
    filename: str = ""
    augmented: bool = False  # an augment.yaml was applied
    unmatched: list[str] = field(default_factory=list[Any])  # its rules that matched nothing
    untranslated: tuple[list[str], list[str]] = field(default_factory=lambda: ([], []))

    def counts(self) -> dict[str, int]:
        return {s: len(self.ir.get(s, [])) for s in SECTIONS if self.ir.get(s)}

    def platforms(self) -> dict[str, int]:
        """Entities per platform (registers read only for templates not counted)."""
        found: dict[str, int] = {}
        for _section, entity in _iter(self.ir):
            platform = (entity.get("ha") or {}).get("platform")
            if platform and not entity.get("internal"):
                found[platform] = found.get(platform, 0) + 1
        return dict(sorted(found.items()))


def build(
    ir: dict[str, Any],
    slug: str | None,
    *,
    header: str | Callable[[Built], str] | None = None,
    filename: str | None = None,
    sources: Sources | None = None,
    transform: Callable[[dict[str, Any]], None] | None = None,
) -> Built:
    """THE way an intermediate becomes a device file: apply the rules of
    ``sources/<slug>/augment.yaml`` (none for ``slug`` None or a folder without
    one), fold in the translations, emit the canonical YAML and validate it.

    ``header`` is the comment block of the file, or a function that writes it
    once the result is known (it gets the :class:`Built` without its text).
    ``transform`` is a final in-place tweak of the applied intermediate."""
    sources = sources or Sources()
    name = slug or filename or "device"
    spec = sources.spec(slug) if slug else None
    built = Built("", slug, ir, filename or f"{name}.yaml", augmented=spec is not None)
    apply(ir, spec, built.unmatched)
    if transform is not None:
        transform(ir)
    # Fold the shared translate-once memory (overridden by the device's own
    # translations:) into the per-device catalog, and report untranslated strings.
    built.untranslated = resolve_translations(ir, sources.shared_translations())
    _report_translation_coverage(name, ir.get("translations") or {}, *built.untranslated)
    _warn_label_comparisons(name, ir)
    for rule in built.unmatched:
        _LOGGER.warning("%s: augment rule matched nothing: %s", name, rule)
    built.text = emit(ir, header(built) if callable(header) else header)
    validate(built.text, built.filename)
    if ir.get(DISABLED):
        # What is left as a comment must load too, should the user enable it.
        validate(emit(enabled(ir)), built.filename)
    return built


def write_augmented(
    ir: dict[str, Any],
    slug: str,
    *,
    source: str | None = None,
    importer: str | None = None,
    note: str | None = None,
    owned: bool = False,
    transform: Callable[[dict[str, Any]], None] | None = None,
    augment_dir: str | Path | None = None,
    dest_dir: str | Path | None = None,
    sources: Sources | None = None,
) -> dict[str, Any] | None:
    """Write one *bundled* device file, ``device_configs/<slug>.yaml``, from an
    import: :func:`build` with the header of a generated file.

    Returns a ``{table: count}`` summary - or ``None`` when the device is owned
    (``sources/<slug>/device.yaml`` exists) and this is an *import* (``owned`` is
    false): the import is skipped so it can never clobber the hand-maintained
    source. ``write_owned`` passes ``owned=True`` to regenerate that same file."""
    sources = _sources(sources, augment_dir)
    dest_dir = Path(dest_dir) if dest_dir else BUNDLED_DIR
    if sources.folder(slug) is None:
        raise KeyError(f"{slug!r} has no folder in {SOURCES_NOTE}/")
    if not owned and sources.is_owned(slug):
        _LOGGER.info("%s: owned (%s/%s/device.yaml) - import skipped", slug, SOURCES_NOTE, slug)
        return None
    header = _compose_header(source or "(source unspecified)", importer, slug, note, owned=owned)
    built = build(ir, slug, header=header, sources=sources, transform=transform)
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / f"{slug}.yaml").write_text(built.text, encoding="utf-8")
    return built.counts()


def owned_intermediate(slug: str, sources: Sources | None = None) -> dict[str, Any]:
    """The intermediate of a hand-maintained ``sources/<slug>/device.yaml``."""
    sources = sources or Sources()
    path = sources.device_file(slug)
    if path is None:
        raise FileNotFoundError(f"{slug!r} has no {SOURCES_NOTE}/{slug}/device.yaml")
    doc = load(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: not a YAML mapping")
    return intermediate_from_device_file(doc, source="local")


def write_owned(
    slug: str,
    *,
    augment_dir: str | Path | None = None,
    dest_dir: str | Path | None = None,
    sources: Sources | None = None,
) -> dict[str, Any]:
    """Regenerate an owned device's bundled file from its hand-maintained
    ``sources/<slug>/device.yaml`` - no import.

    The device.yaml is the source of truth (same format as the emitted file); it
    runs through the same pipeline as every import. The shared translations merge
    in, and an ``augment.yaml`` next to it applies if there is one."""
    sources = _sources(sources, augment_dir)
    summary = write_augmented(
        owned_intermediate(slug, sources),
        slug,
        source=f"{SOURCES_NOTE}/{slug}/device.yaml (hand-maintained)",
        owned=True,
        dest_dir=dest_dir,
        sources=sources,
    )
    assert summary is not None
    return summary
