# Importing a device from the mbmap library

The [mbmap library](https://github.com/nobrega8/mbmap-library) is an open
collection of Modbus register maps: several hundred device models from more
than two hundred manufacturers. If your device is in it, Modbus Connect can
turn its map into a device file, so you do not have to type the register list
from the manual.

- [What to expect](#what-to-expect)
- [Import in the setup dialog](#import-in-the-setup-dialog)
- [Where the file is and what you may do with it](#where-the-file-is-and-what-you-may-do-with-it)
- [What becomes what](#what-becomes-what)
- [What is left out](#what-is-left-out)
- [The command line](#the-command-line)

## What to expect

An imported file is a **starting point, not a supported device**. Nobody here
has run it against the hardware, so Home Assistant shows *(untested)* after the
model. Most maps in the library were written from the manufacturer's
documentation and not tested either; the library states this per map:

| Status | Meaning |
| --- | --- |
| `verified` | tested on a real device |
| `official` | written from the manufacturer's documentation, not tested |
| `unofficial` | taken from another catalogue, not checked |

Check the values against the device before you rely on them, and read the
device's manual before you write to it. A writable register for which the map
gives no limits accepts whatever its data type can hold — a `uint16` setting
takes 0 to 65535.

## Import in the setup dialog

Add the integration as usual (**Settings → Devices & services → Add
integration → Modbus Connect**). In the first step, open the device list and
pick its last entry, *More devices: import from the mbmap library (online) …*.

1. **Manufacturer** — the list is downloaded from the library at this point.
   Type to search it.
2. **Model** — each entry shows the number of registers and the map's status.
3. **Import** — the map is downloaded, checked against the library's list and
   converted. The dialog shows how many entities it became, what was left out,
   and where the file will be saved. For a large map you also choose which
   [entity groups](entity_groups.md) start enabled; the others get a switch
   on the device page and can be turned on later.

After that the dialog continues with the connection, as for any other device
file. The Modbus device ID, the TCP port and the serial settings are prefilled
from the map where it states them.

Home Assistant needs internet access for these three steps only. The file is
saved on your system; from then on the integration does not contact the
library again. A newer revision of a map is not fetched automatically: import
the model again to replace your file.

## Where the file is and what you may do with it

The file is saved as `<ha_config>/modbus_connect/mbmap-<vendor>-<model>.yaml`
(on a normal Home Assistant installation that is
`/config/modbus_connect/…`). The import step shows the full path.

- The file is yours. Edit it like any [device file](device_files.md); an
  update of the integration never touches it.
- **Do not move it into
  `custom_components/modbus_connect/device_configs/`.** That folder belongs to
  the integration and is replaced on every update, so the file would be
  deleted.
- Importing the same model again replaces the file. The previous one is kept
  next to it as `<name>.yaml.bak`, in case you had edited it.
- Once you have checked the file against your device, you can remove
  `untested: true` from its `device:` block.

## What becomes what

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
| `read_alone`, `read_group` | `device.split_before` |
| `group` | an entity group |
| `unit_id`, `max_read_registers` | `device.modbus_id`, `device.max_register_read` |

A device with 30 entities or fewer gets no groups: everything is shown. A
larger one starts with its first groups, up to about 80 entities.

## What is left out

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
- `identify`, `function_reads`, `parts`, `reference` and the firmware range of
  the whole map are not used. A register with a firmware range of its own is
  converted, with the range in its name.

## The command line

The same converter runs from a checkout of this repository (set it up as in
[Development → Set up](development.md#set-up)). It reads `.mbmap.json` files,
or every map below a directory:

```bash
.venv/bin/python support/converter/mbmap/mbmap-convert.py MAP.mbmap.json -o converted
```

Copy the result into `<ha_config>/modbus_connect/`.

`--check` converts nothing to disk and prints a report instead: every map
that cannot be converted, and every register that was left out, with the
reason. Run over a clone of the library, it shows which maps have registers
worth a second look:

```bash
git clone --depth 1 https://github.com/nobrega8/mbmap-library
.venv/bin/python support/converter/mbmap/mbmap-convert.py --check mbmap-library/maps
```

| Option | Effect |
| --- | --- |
| `--changed` | also list registers that were converted differently from what the map says |
| `--markdown` | print the report as Markdown |
| `--report FILE` | write the report to a file |
| `-o DIR` | write the device files as well |
