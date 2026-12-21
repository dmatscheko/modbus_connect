# Device documentation

One folder per bundled device, with what the device file was checked against:
a local copy of the **manufacturer's register document**, and hand-written
**caveats**. The list of devices, with links into these folders, is on the
[supported devices](../../docs/supported_devices.md) page.

| File | What it is |
| --- | --- |
| PDF / XLSX / HTML | A local copy of the manufacturer's register document, so the reference stays checkable when the vendor's link dies |
| `caveats.md` | Hand-written notes on device quirks, firmware differences and known gaps |

Not every folder has both: for some devices, no document could be found or kept.

## Where the rest is

What a device file is *generated from* is not here but next to the bundled
files, because the integration uses it when a user imports a device:

```
custom_components/modbus_connect/device_configs/
├── <slug>.yaml               # the bundled device file (generated)
└── sources/
    ├── translations.yaml     # shared German/English vocabulary
    └── <slug>/
        ├── device.yaml       # a tested ("owned") device: the hand-written source
        └── augment.yaml      # an imported device: its upstream file and the rules
```

The first comment of a `device.yaml` or `augment.yaml` names the **primary
source**: the document, who published it, and how far the file was checked
against it.

- **official** — downloaded from the manufacturer's own site, CDN or wiki.
- **manufacturer-authored, community-hosted** — a genuine manufacturer document
  the vendor does not publish publicly (SolaX, Growatt), mirrored by a reputable
  community project.
- **none** — no public register document could be found; the map is community
  knowledge and the file is the only reference.

Addresses are either *verified* (every used register matched) or *partially*
checked. Treat a *partial* file as a starting point and report what you find
on real hardware.

The register list of a device is the device file itself: every entity states
its table, address, type and conversion
([reference](../../docs/device_files.md)). To change a bundled file, see
[contributing](../../CONTRIBUTING.md#changing-a-bundled-device-file); the
[converter README](../converter/README.md) explains how sources become files.
