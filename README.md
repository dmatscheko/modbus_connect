<picture>
  <source media="(prefers-color-scheme: dark)" srcset="custom_components/modbus_connect/brand/dark_logo@2x.png">
  <img alt="Modbus Connect" src="custom_components/modbus_connect/brand/logo@2x.png" width="480">
</picture>

[![HACS: custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)
[![Tests](https://github.com/dmatscheko/modbus_connect/actions/workflows/test.yml/badge.svg)](https://github.com/dmatscheko/modbus_connect/actions/workflows/test.yml)
[![Validate](https://github.com/dmatscheko/modbus_connect/actions/workflows/validate.yml/badge.svg)](https://github.com/dmatscheko/modbus_connect/actions/workflows/validate.yml)

Modbus Connect is a Home Assistant custom integration for Modbus devices. It
connects through a Modbus TCP gateway, a transparent RTU-over-TCP bridge, or a
serial (RS-485/RS-232) adapter attached to the Home Assistant machine.

Each device is described by a YAML *device file* that maps its registers to
Home Assistant entities. A few device files are bundled. For any other device
you write one yourself, or [import one](docs/importing_devices.md) from an
online collection of register maps.

<p align="center">
  <img src="docs/img/dimplex_si_dashboard.png" alt="Device page of a Dimplex heat pump: climate controls for heating and hot water, temperature sensors, and the activity log" width="800">
  <br><em>The device page of a Dimplex heat pump, set up from its bundled device file.</em>
</p>

## Features

- Sensors, binary sensors, numbers, selects, switches, buttons, texts, times
  and valves from single registers; climate, fan, cover and light entities
  composed from several registers.
- Registers are read in merged blocks rather than one request per entity.
- [Entity groups](docs/entity_groups.md): parts of a device can be switched on
  and off; entities that are off are not polled.
- A register the device refuses is taken out of polling and reported as a
  repair issue; the other entities keep working.
- Several devices can share one gateway or serial adapter.
- The setup dialog can [import a device](docs/importing_devices.md) from the
  mbmap library (an open collection of register maps) or from the device files
  of modbus_local_gateway. Imported files are untested.
- Your own [device files](docs/writing_a_device_file.md) are loaded from the
  Home Assistant configuration folder. A browser-based register scanner in
  this repository helps with writing them.

## Requirements

- Home Assistant **2026.11** or newer.
- A Modbus device reachable over the network, or through a serial adapter that
  Home Assistant can see.

## Supported devices

These six device files have been tested on real hardware and are maintained
here:

| Manufacturer | Model |
| --- | --- |
| Anhui | QDF70B pressure sensor |
| Dimplex | SI 11TU brine/water heat pump |
| Pichler | LG 150 – LG 250 ventilation unit |
| Pichler | LG 350 – LG 450 ventilation unit |
| SolaX Power | X3-Hybrid G4 inverter |
| SolaX Power | X3-HAC 11 kW EV charger |

**Untested device files.** A further 18 files are bundled that were converted
automatically from community files of another integration. Nobody here has
run them against the hardware, so they may be incomplete or wrong; they are
not counted as supported. Home Assistant shows them with *(untested)* after
the model. They cover devices from Eastron, ebyte, Finder, Fröling, Growatt,
Husdata, Salda, Schneider Electric, Varmann and Waveshare — see the
[device list](docs/supported_devices.md). Reports from people who own one of
these devices are welcome.

## Installation

**With HACS (recommended)**

1. In HACS, open the three-dot menu, choose **Custom repositories**, and add
   `https://github.com/dmatscheko/modbus_connect` with type **Integration** —
   or click
   [![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dmatscheko&repository=modbus_connect&category=integration).
2. Install **Modbus Connect** and restart Home Assistant.

> [!WARNING]
> `custom_components/modbus_connect/` is the integration's installed code and
> bundled device-file directory. HACS replaces its contents during an update.
> **Never save your own device files anywhere below
> `<ha_config>/custom_components/modbus_connect/`**, including
> `device_configs/`. Save them in `<ha_config>/modbus_connect/` instead. For
> the normal Home Assistant installation, `<ha_config>` is `/config`, so this
> means `/config/modbus_connect/`.

**Manually**

Copy the `custom_components/modbus_connect/` folder into
`<ha_config>/custom_components/` and restart Home Assistant.

## Setup

Add the integration once per Modbus device: **Settings → Devices & services →
Add integration → Modbus Connect**, or click
[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=modbus_connect).

1. **Device type** — pick the definition that matches your hardware and give
   the device a name. Entries marked *(untested)* are
   [unverified conversions](#supported-devices). The first entries of the list
   [import a device](docs/importing_devices.md) that is not listed.
2. **Connection type** — *Network* (Modbus TCP, or RTU over TCP for transparent
   bridges) or *Serial port* (an adapter attached to the Home Assistant
   machine).
3. **Connection** — enter the host and port, or the serial port and its line
   settings. The entity-ID prefix and the device's factory settings (Modbus
   device ID, TCP port, baud rate, data bits, parity, stop bits) are prefilled
   where the device definition states them.

Before the entry is created, the integration reads from the device once, so a
wrong address or Modbus device ID is reported in the dialog. Where the device
definition knows what a register of the right model holds, that is checked
too, and a device that does not match is reported before it is set up.

<p align="center">
  <img src="docs/img/add_device_dialog.png" alt="The add-device dialog: pick a device definition from the bundled and user files, then name the device" width="800">
  <br><em>Step 1: pick the device definition and name the device.</em>
</p>

Notes:

- **Changing things later.** *Reconfigure* (three-dot menu of the entry)
  changes the device definition, name or connection without removing the
  entry. The entry's options (gear icon) set a *minimum* update interval — it
  can only slow polling down.
- **Entity IDs** are assigned when an entity is first created, so changing the
  prefix later does not rename existing entities.
- **Showing more or fewer entities.** A device file that uses entity groups
  gets one switch per group on the device's companion *Configuration* device —
  see [entity groups](docs/entity_groups.md).

## Documentation

| Topic | Page |
| --- | --- |
| Tested devices and untested device files | [Supported devices](docs/supported_devices.md) |
| Showing and hiding parts of a device | [Entity groups](docs/entity_groups.md) |
| Energy Dashboard wiring, automation examples | [Examples](docs/examples.md) |
| Connection problems, unavailable entities, wrong values | [Troubleshooting](docs/troubleshooting.md) |
| Polling, writes, read-health sensors | [How it works](docs/how_it_works.md) |
| Importing a device from an online collection, and rules for imports | [Importing a device](docs/importing_devices.md) |
| Adding a device that is not bundled | [Writing a device file](docs/writing_a_device_file.md) |
| Every key of the device-file format | [Device file reference](docs/device_files.md) |
| Contributing a device file or code | [Contributing](CONTRIBUTING.md) · [Development](docs/development.md) |

All pages are listed in the [documentation index](docs/README.md).

## Getting help

Start with [troubleshooting](docs/troubleshooting.md). If that does not solve
it, open an
[issue](https://github.com/dmatscheko/modbus_connect/issues/new/choose) and
attach the diagnostics file (device page → ⋮ → *Download diagnostics*).

A security problem is reported privately instead; see the
[security policy](SECURITY.md).

## Removal

Remove the integration entry in **Settings → Devices & services** (this
deletes its entities and devices), then remove **Modbus Connect** in HACS — or
delete `custom_components/modbus_connect/` — and restart Home Assistant. Your
own device files in `<ha_config>/modbus_connect/` are never deleted
automatically.

## Credits

Modbus Connect is a ground-up rewrite of
[modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway) by Tim
Laing — it can be installed side by side with it; the integrations are independent
— and also draws on
[homeassistant-solax-modbus](https://github.com/wills106/homeassistant-solax-modbus).

The larger online import in the setup dialog reads the
[mbmap library](https://github.com/nobrega8/mbmap-library) by Afonso Nóbrega, a
community collection of Modbus register maps released into the public domain
(CC0).

Released under the [MIT License](LICENSE).
