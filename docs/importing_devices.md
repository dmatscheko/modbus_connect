# Importing a device

If your device is not in the [list of bundled files](supported_devices.md), you
do not have to type its register list from the manual. Modbus Connect can
build a device file from three places:

| Source | What it is |
| --- | --- |
| [mbmap library](https://github.com/nobrega8/mbmap-library) | an open collection of register maps: several hundred device models from more than two hundred manufacturers |
| [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway) | the device files of another Home Assistant integration |
| your own `sources` folder | a `device.yaml` you maintain yourself, with optional rules next to it |

All three work the same way, in the setup dialog and on the command line, and
all three save the result as a device file of your own.

- [What to expect](#what-to-expect)
- [Import in the setup dialog](#import-in-the-setup-dialog)
- [Where the file is and what you may do with it](#where-the-file-is-and-what-you-may-do-with-it)
- [Sources folders: rules for an import](#sources-folders-rules-for-an-import)
- [mbmap: what becomes what](#mbmap-what-becomes-what)
- [mbmap: what is left out](#mbmap-what-is-left-out)
- [modbus_local_gateway: what to know](#modbus_local_gateway-what-to-know)
- [The command line](#the-command-line)

## What to expect

A file imported from another project is a **starting point, not a supported
device**. Nobody here has run it against the hardware, so Home Assistant shows
*(untested)* after the model. The sources do not test everything either. The
mbmap library states it per map:

| Status | Meaning |
| --- | --- |
| `verified` | tested on a real device |
| `official` | written from the manufacturer's documentation, not tested |
| `unofficial` | taken from another catalogue, not checked |

Check the values against the device before you rely on them, and read the
device's manual before you write to it. A writable register for which the
source gives no limits accepts whatever its data type can hold — a `uint16`
setting takes 0 to 65535.

## Import in the setup dialog

Add the integration as usual (**Settings → Devices & services → Add
integration → Modbus Connect**). In the first step, open the device list. Its
first entries are the imports; the tested device files follow, then the
untested ones:

- *More devices: import from the mbmap library (online) …*
- *More devices: import from modbus_local_gateway (online) …*
- *Build a device file from your own sources folder …* — shown only when
  `<ha_config>/modbus_connect/sources/` holds a folder with a `device.yaml`

Then:

1. **Manufacturer** (mbmap only) — the list is downloaded from the library at
   this point. Type to search it.
2. **Model** or **file** — for mbmap each entry shows the number of registers
   and the map's status; modbus_local_gateway lists its files by name; your
   own sources are listed by folder.
3. **Save** — the file is downloaded, checked against the source's list and
   converted. The dialog shows how many entities it became, what was left out,
   which rules were applied, and where the file will be saved. For a large
   device without rules you also choose which
   [entity groups](entity_groups.md) start enabled; the others get a switch
   on the device page and can be turned on later.

After that the dialog continues with the connection, as for any other device
file. The Modbus device ID, the TCP port and the serial settings are prefilled
where the source states them. They are saved in the device file, as
[`device.connection`](device_files.md#factory-connection-settings), so every
further device set up with that file starts from the same values.

Home Assistant needs internet access for the online steps only, and nothing
about your installation is sent. The file is saved on your system; from then
on the integration does not contact the source again. A newer version of a
map or of the rules is not applied automatically, not even after an update of
the integration: import the model again to replace your file.

## Where the file is and what you may do with it

The file is saved in `<ha_config>/modbus_connect/` (on a normal Home Assistant
installation that is `/config/modbus_connect/`). The last step shows the full
path.

| Import | File name |
| --- | --- |
| mbmap | `mbmap-<vendor>-<model>.yaml` |
| modbus_local_gateway | `mlg-<name>.yaml` |
| an import for which a [sources folder](#sources-folders-rules-for-an-import) has rules | `<slug>.yaml`, after that folder |
| your own sources | `<slug>.yaml`, after the folder |

- The file is yours. Edit it like any [device file](device_files.md); an
  update of the integration never touches it.
- **Do not move it into
  `custom_components/modbus_connect/device_configs/`.** That folder belongs to
  the integration and is replaced on every update, so the file would be
  deleted.
- Nothing in your folder is ever overwritten. If you already have a file of
  the name the import would get, the dialog says so, saves nothing and sets
  the device up with the file that is there. To import afresh, rename or
  delete that file first.
- A file with the name of a bundled one is used instead of the bundled one, as
  for every file in this folder.
- Once you have checked an imported file against your device, you can remove
  `untested: true` from its `device:` block.
- A device that is already set up keeps its entities by their keys. If a
  re-import removes or renames a register, its entity stays in Home Assistant
  as unavailable until you delete it.

## Sources folders: rules for an import

A converted file is a plain list of registers. What makes a device pleasant to
use — groups, translations, a climate entity, a corrected scaling — is added by
**rules**. They live in a *sources folder*, one per device:

```
<ha_config>/modbus_connect/
├── my-meter.yaml                 # the device file (the result)
└── sources/
    ├── translations.yaml         # optional: your shared translations
    └── my-meter/
        ├── augment.yaml          # rules
        └── device.yaml           # or: a device you describe yourself
```

A folder holds one or both files:

| In the folder | Meaning |
| --- | --- |
| only `augment.yaml` | rules for an import. The file names the import it applies to with `source:` |
| only `device.yaml` | a device you describe yourself, in the [device file format](device_files.md). Nothing is changed except that translations are filled in |
| both | the rules are applied to the `device.yaml` next to them; `augment.yaml` then needs no `source:` |

```yaml
# sources/my-meter/augment.yaml
source:
  importer: modbus_local_gateway      # or: mbmap
  file: "SDM630.yaml"                 # mbmap: maps/<vendor>/<model>.mbmap.json
device:
  default_groups: [basic]
translations:
  - {en: Import, de: Bezug}
ops:
  - group: [basic]
    where: {key_matches: "^(voltage|current|power)"}
  - remove: {where: {key: frequency_2}}
```

When you import a file that a sources folder names, its rules are applied and
the result is called after the folder. The rule format (`add`, `remove`,
`set`, `unset`, `group`, with `where:` selectors) is described in the
[converter README](../support/converter/README.md#the-rules-in-augmentyaml).
A rule that matches nothing does not stop the import; the last step and the
header of the saved file name it.

The integration brings such folders for its bundled files, in
`custom_components/modbus_connect/device_configs/sources/`. Importing
`SDM630.yaml` from modbus_local_gateway therefore gives you the bundled
`eastron-sdm630.yaml` again, from the current upstream file. **Your folders
come first:**

- A folder in `<ha_config>/modbus_connect/sources/` replaces the bundled folder
  of the same name completely — whether it holds files or not.
- An **empty** folder of that name therefore means *no rules*: the import is
  saved as the converter made it.
- Copy a bundled folder there to change its rules; an update of the
  integration does not touch your copy.
- `sources/translations.yaml` of your own replaces the bundled shared
  translations.

Whatever is built from a folder of yours is saved as a file of yours, in
`<ha_config>/modbus_connect/`. Nothing in a `sources` folder is offered as a
device in the setup dialog; only the built file is.

## mbmap: what becomes what

| In the map | In the device file |
| --- | --- |
| `coil` / `discrete` | `switch` / `binary_sensor`. A write-only coil is a `button` if its name reads like a command (*Reset energy*), else a `switch` that shows what was last written |
| a `bool` bit of a register | `binary_sensor` or `switch`, with `mask` |
| a readable number | `sensor`, with unit, device class and display precision where the unit is unambiguous |
| a writable number | `number`; `select` if the map has a translation table for it. Missing limits come from the data type or bit field |
| a write-only register | `number` or `select` with `static_value`: it shows what was last written |
| `string` | `sensor`; writable: `text` (typed hidden if the name says *password*) |
| `scale`, `offset` | `multiplier`, `offset` |
| `byte_order`, `word_order` | `swap` |
| `bit`, `bits` | `mask` (a writable field also gets `read_modify_write`) |
| `enum` | `map` |
| `sentinels` | `invalid_values` |
| `scale_factor` | the value and the exponent register are read as `internal` registers, and a `template:` sensor multiplies them |
| `role` `firmware` / `serial` | the firmware version and serial number on the device page |
| `reference` | [`reference`](device_files.md#checking-the-device): the setup dialog reads the register and says so when the device holds something else |
| `role` `model` with `models` | a `reference` on the model register: the codes or names that stand for one of the map's models. A map without `models` gets none |
| `source`, `sources`, `notes` | comments at the top of the saved file: the documents the map was made from, with their links, and its author's notes |
| `read_alone`, `read_group` | `device.split_before` |
| `group` | an entity group |
| `protocol`, `unit_id`, `port`, `baudrate`, `databits`, `parity`, `stopbits` | [`device.connection`](device_files.md#factory-connection-settings): `protocol`, `modbus_id`, `port`, `baudrate`, `bytesize`, `parity`, `stopbits` |
| `max_read_registers` | `device.max_register_read` |
| a name of more than 120 characters | shortened, with a note |

A device with 30 entities or fewer gets no groups: everything is shown. A
larger one starts with its first groups, up to about 80 entities.

## mbmap: what is left out

Very little: of the library's roughly 240,000 registers, about 150 cannot be
converted. The import step and the header of the saved file name each of them
with the reason.

- **A write-only bit or bit field inside a register.** Writing it would need
  the register's other bits, which cannot be read; writing them as 0 could
  change other settings.
- **A string longer than 125 registers**, which no single Modbus read can
  hold.
- **A register the map describes incompletely or wrongly** — no address, an
  address past 65535, a string without a length, a scale factor that names no
  register.

Converted, but not as the map says:

- A register marked writable in a read-only area (`input`, `discrete`) is
  read-only.
- A writable register with a `scale_factor` is read-only.
- `identify`, `function_reads`, `parts` and the firmware range of the whole map
  are not used. A register with a firmware range of its own is
  converted, with the range in its name.

## modbus_local_gateway: what to know

- The dialog lists the files of one fixed version of that project, the last
  one against which the bundled rules were checked. The command line can read
  any other version (`--ref main`).
- Its files state no manufacturers in a form the dialog could group by, so
  there is no manufacturer step.
- A file with a writable entity that uses a bit mask is refused in some
  cases (the upstream format does not say how the other bits are kept); the
  dialog then shows *could not be converted* and the log has the reason.
- A writable entity without a control, an unknown platform and the like are
  left out and named in the notes.

## The command line

The same converters run from a checkout of this repository (set it up as in
[Development → Set up](development.md#set-up)). There is one script per
source, with the same options:

```bash
.venv/bin/python support/converter/mbmap/mbmap-convert.py MAP.mbmap.json -o converted
```

```bash
.venv/bin/python support/converter/modbus_local_gateway/modbus_local_gateway-convert.py --online -o converted
```

The input is one or more files or directories, or `--online` to fetch the
source's repository. Copy the result into `<ha_config>/modbus_connect/`.

`--check` writes nothing and prints a report instead: every file that cannot
be converted, and every register that was left out, with the reason. Run over
the whole mbmap library, it shows which maps have registers worth a second
look:

```bash
.venv/bin/python support/converter/mbmap/mbmap-convert.py --check --online
```

| Option | Effect |
| --- | --- |
| `--online` | fetch the files from the source's repository instead of reading inputs |
| `--ref REF` | with `--online`: the branch or commit to fetch |
| `-o DIR` | write the device files into this directory. A file that already exists there is left as it is and named in the output |
| `--overwrite` | replace files that exist in the `-o` directory, and the `--report` file |
| `--sources DIR` | a `sources` directory of your own; its folders replace bundled ones of the same name |
| `--check` | report files and registers that do not convert |
| `--changed` | with `--check`: also list registers that were converted differently from what the source says |
| `--markdown` | with `--check`: print the report as Markdown |
| `--report FILE` | with `--check`: write the report to a file |
| `--bundled` | for maintainers: regenerate the bundled device files that come from this source |

The SolaX converter (`support/converter/solax/`) is a command-line tool only.
It runs code of the upstream project to read its register tables, which the
setup dialog never does.
