# Converters

The command lines of the importers, and the script that regenerates the
bundled device files (`custom_components/modbus_connect/device_configs/*.yaml`).
The importers themselves are part of the integration
(`custom_components/modbus_connect/importers/`), because the setup dialog uses
the same code; see [Importing a device](../../docs/importing_devices.md) for
the user's side. Everything here runs from the repository's virtualenv:

```bash
.venv/bin/python support/converter/convert_all.py
.venv/bin/python support/converter/<source>/<script>.py
```

`.venv/` does not exist after a fresh clone; create it once as described in
[Development → Set up](../../docs/development.md#set-up).

## Sources and results

Every bundled device file is **generated** from a *sources folder*,
`custom_components/modbus_connect/device_configs/sources/<slug>/`. The folder's name is the name of the device file.

| In the folder | Kind of device | Built from |
| --- | --- | --- |
| `device.yaml` (optionally with an `augment.yaml`) | **owned** — tested, hand-maintained (Anhui, Dimplex, Pichler, SolaX) | the `device.yaml`, which has the device file format |
| only `augment.yaml`, with `source:` | **imported** — an untested conversion | the file of another project that `source:` names, plus the rules |

```yaml
# custom_components/modbus_connect/device_configs/sources/eastron-sdm630/augment.yaml
source:
  importer: modbus_local_gateway
  file: "SDM630.yaml"
```

Every path ends in one writer, so every file comes out in one style:

```
sources/<slug>/device.yaml ───────────────────────────────┐
upstream file ─ importer ─ conversion (entities + tags) ──┤
                                                          ▼
      rules of sources/<slug>/augment.yaml → translations → canonical YAML
      → validated against the integration's schema → <slug>.yaml
```

An importer stamps `untested: true` into the `device:` block, which Home
Assistant shows after the model. A folder with a `device.yaml` is never
overwritten by an import, so taking a device over (see
[contributing](../../CONTRIBUTING.md#taking-over-an-untested-file)) is safe
from a later regeneration.

A user has the same folders in `<ha_config>/modbus_connect/sources/`. A folder
there replaces the bundled one of the same name completely, and what is built
from it is saved in `<ha_config>/modbus_connect/`
([details](../../docs/importing_devices.md#sources-folders-rules-for-an-import)).
On the command line, `--sources DIR` names such a directory.

## The code

| Module (`custom_components/modbus_connect/importers/`) | What it does |
| --- | --- |
| `augment.py` | the sources lookup (`Sources`), the rules, the translations, the emitter and the validation: the only code that writes a device file |
| `base.py` | what all importers share: the `Importer` description, a `Conversion`, the file header, `to_device_file()` |
| `mbmap.py` | converts an mbmap register map |
| `modbus_local_gateway.py` | converts a modbus_local_gateway device file; `REF` is the upstream commit the bundled rules were checked against |
| `library.py` | the setup dialog's side: lists a source's files, downloads one with a checksum, builds and saves |

An importer is pure: it takes the parsed document and returns a `Conversion`
(the device data, per-entity tags, and what it could not convert). It reads no
file and makes no request, which is why the dialog and the command line can
share it. Register fields follow `ENTITY_FIELD_ORDER` and the keys of every
`ha:` block `HA_FIELD_ORDER`, so the output never depends on insertion order.
Text from a source is untrusted: it is put on one line, and the header of a
file is always written as comments.

```
support/converter/
├── convert_all.py                        # regenerates every bundled device file
├── mbmap/mbmap-convert.py                # command line of the mbmap importer
├── modbus_local_gateway/…-convert.py     # command line of the modbus_local_gateway importer
├── solax/…-convert.py                    # wills106 solax-modbus plugin -> SolaX files
│                                         #   (runs upstream code: command line only)
└── _common/cli.py                        # the command line all of them share
```

The options (`--online`, `--ref`, `-o`, `--overwrite`, `--sources`, `--check`, `--bundled`, …)
are the same for every importer and are listed in
[Importing a device](../../docs/importing_devices.md#the-command-line).

## The rules in `augment.yaml`

Besides `source:`, an `augment.yaml` has a `device:` block that is merged into
the device metadata (`default_groups`, `group_labels`, …; a value of `null`
removes a key), a `translations:` list, and `ops:`.

`ops:` is an ordered list; each entry is one verb plus an optional `where`
selector (clauses AND together):

| verb | effect |
|---|---|
| `add` | insert a new entity (`table:` + full definition; also `table: template`), positioned with `after:` / `before:` an existing key, else appended |
| `remove` | delete matched entities |
| `set` | deep-merge fields into matched entities |
| `unset` | delete dotted paths (`ha.enabled_by_default`, or `ha` for the whole block) from matched entities |
| `group` | union groups onto matched entities |
| `tag` / `untag` | mutate matched entities' tags (for multi-pass rules) |

`where` clauses: `key` / `not_key` / `key_matches`, `tag` / `tag_any` / `tag_all`
/ `not_tag` / `tag_prefix` / `tag_matches`, `raw_name_matches`, `table`,
`platform`, `missing_group`. A rule that matches nothing is reported and does
not stop the run. Tags are facts an importer attaches to each entity
(`source:mlg`, `table:holding`, `rw:ro` or `rw:rw`, `raw-name:…`, `platform:sensor`);
they are never written to the file. `tests/test_augment.py` has worked
examples.

## Translations

Human-facing strings (device model, group labels, entity and template names,
`map:`/`flags:` values, the `options:` of a template select) carry per-language
text; the integration resolves them at load against Home Assistant's language, falling back to English and then the
source string. The inputs here are **lists of `{lang: text}` units**, matched to
a source string by **any** of their language values — one unit
`{de: Kühlen, en: Cool}` serves a German-sourced and an English-sourced device
alike. Two layers:

- `custom_components/modbus_connect/device_configs/sources/translations.yaml` — the shared translate-once memory
  (HVAC and domain vocabulary, group labels). Add a concept once; every device
  that uses any of its values gets it.
- per-device `translations:` — device-specific strings (the model) and
  overrides: a list of units in an imported device's `augment.yaml`, the resolved
  keyed block in an owned device's `device.yaml`. A device unit wins over a shared
  one that shares a value.

At emit time the library collects the strings each device actually uses and
writes **only those** into the file's `translations:` block, keyed by the source
string. It warns on stderr about any template that compares a *translated* label
as a literal, and about a value that maps to two different units (ambiguous —
keep every value unique: the mode is `Cool`, the group label `Cooling`). Used
strings with no translation are listed with `--verbose` (the scripts of the
imports have it). Templates must compare the stable map key via `key('entity') == N`, never the label; see the climate
templates in the Dimplex and Pichler `device.yaml` files.

## Regenerate

```bash
# One owned device file; needs nothing from outside.
.venv/bin/python support/converter/convert_all.py --owned solax-x3-hac
```

```bash
# All bundled files. The imports fetch their source repositories.
.venv/bin/python support/converter/convert_all.py
```

To read a checkout of your own instead of fetching, set `MLG_GATEWAY_REPO` or
`MBMAP_LIBRARY_REPO` to its path. modbus_local_gateway is fetched at the commit
in `importers/modbus_local_gateway.py` (`REF`); move it forward only together
with a regeneration and a look at the diff.

To change an owned device, edit its `device.yaml` and run its `--owned`
command. To change an imported one, edit its `augment.yaml` (or the importer)
and regenerate. Every file validates against the integration's schema before
it is written. `tests/test_owned_device_files.py` fails when an owned bundled
file differs from what its `device.yaml` builds; `tests/test_converter.py`,
`tests/test_mbmap.py`, `tests/test_mbmap_cli.py` and
`tests/test_import_flow.py` cover the importers, the command line and the
dialog.

`mbmap-convert.py --check --online` reports every map and register of the
mbmap library that does not convert — useful for the library's maintainers.
