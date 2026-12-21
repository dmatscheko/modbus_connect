# Supported devices

Modbus Connect bundles device files of two very different kinds. Only the
first kind is supported.

- [Tested devices](#tested-devices) — verified on real hardware and maintained
  here.
- [Untested device files](#untested-device-files) — automatic conversions of
  community files. They may be incomplete or wrong.

A third list names what is not bundled but can be imported:
[the manufacturers in the mbmap library](#importable-from-the-mbmap-library).

A device that is in neither list needs a device file of its own: import one
[online](importing_devices.md) if the mbmap library or modbus_local_gateway has it, or
see [writing a device file](writing_a_device_file.md).

## Tested devices

These six files have been tested on real hardware and are actively maintained.
Each is generated from a hand-written source
(`custom_components/modbus_connect/device_configs/sources/<slug>/device.yaml`).

| Manufacturer | Model | File | Docs | Source |
| --- | --- | --- | --- | --- |
| Anhui | QDF70B Pressure Sensor | `anhui-qdf70b-pressure-sensor.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/anhui-qdf70b-pressure-sensor/device.yaml) · [documents](../support/devicedocs/anhui-qdf70b-pressure-sensor/) · [caveats](../support/devicedocs/anhui-qdf70b-pressure-sensor/caveats.md) | official |
| Dimplex | Sole/Wasser-Wärmepumpe SI 11TU | `dimplex-si-11tu.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/dimplex-si-11tu/device.yaml) · [documents](../support/devicedocs/dimplex-si-11tu/) · [caveats](../support/devicedocs/dimplex-si-11tu/caveats.md) | official |
| Pichler | Lüftungsgerät LG 150 – LG 250 | `pichler-lg150-lg250.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/pichler-lg150-lg250/device.yaml) · [documents](../support/devicedocs/pichler-lg150-lg250/) · [caveats](../support/devicedocs/pichler-lg150-lg250/caveats.md) | official |
| Pichler | Lüftungsgerät LG 350 – LG 450 | `pichler-lg350-lg450.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/pichler-lg350-lg450/device.yaml) · [documents](../support/devicedocs/pichler-lg350-lg450/) · [caveats](../support/devicedocs/pichler-lg350-lg450/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Pichler-LG350-LG450.yaml), modified |
| SolaX Power | X3-Hybrid G4 | `solax-x3-hybrid-g4.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/solax-x3-hybrid-g4/device.yaml) · [documents](../support/devicedocs/solax-x3-hybrid-g4/) · [caveats](../support/devicedocs/solax-x3-hybrid-g4/caveats.md) | [homeassistant-solax-modbus](https://github.com/wills106/homeassistant-solax-modbus/blob/main/custom_components/solax_modbus/plugin_solax.py), modified |
| SolaX Power | X3-HAC (11 kW EV charger) | `solax-x3-hac.yaml` | [source](../custom_components/modbus_connect/device_configs/sources/solax-x3-hac/device.yaml) · [documents](../support/devicedocs/solax-x3-hac/) · [caveats](../support/devicedocs/solax-x3-hac/caveats.md) | [homeassistant-solax-modbus](https://github.com/wills106/homeassistant-solax-modbus/blob/main/custom_components/solax_modbus/plugin_solax_ev_charger.py), modified |

## Untested device files

These 18 files were converted automatically from the community device files
of [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway).
**Nobody here has run them against the hardware.** A file may work as it is,
miss entities, or contain wrong addresses or scalings.

So that this is visible where it matters, each of these files declares itself
untested, and Home Assistant shows **(untested)** after the model — in the
device picker during setup and on the device page.

These files will be removed from the integration in a later version; the
[imports](importing_devices.md) replace them. A file that one of your devices
uses is therefore copied to `<ha_config>/modbus_connect/` when the device is set
up (at the latest at the next start of Home Assistant), and a notice under
**Settings → Repairs** says so. From then on that copy
is the file in use: it is yours, you can edit it, and an update neither
changes nor removes it. It also no longer follows changes to the bundled
file; delete the copy to return to the bundled one while it still exists.

If you own one of these devices:

- Expect to check the values against the device's own display or app.
  [Troubleshooting](troubleshooting.md) explains unavailable entities and wrong
  values.
- Please [report](https://github.com/dmatscheko/modbus_connect/issues/new/choose)
  what works and what does not — or fix the file and send it in. A file
  becomes *tested* when someone who has the hardware takes it over; see
  [contributing](../CONTRIBUTING.md#changing-a-bundled-device-file).

| Manufacturer | Model | File | Docs | Source |
| --- | --- | --- | --- | --- |
| Eastron | SDM-230 | `eastron-sdm230.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/eastron-sdm230/augment.yaml) · [documents](../support/devicedocs/eastron-sdm230/) · [caveats](../support/devicedocs/eastron-sdm230/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/SDM230.yaml) |
| Eastron | SDM-630 | `eastron-sdm630.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/eastron-sdm630/augment.yaml) · [documents](../support/devicedocs/eastron-sdm630/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/SDM630.yaml) |
| ebyte | ME31-AXAX404 | `ebyte-me31-axax404.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/ebyte-me31-axax404/augment.yaml) · [documents](../support/devicedocs/ebyte-me31-axax404/) · [caveats](../support/devicedocs/ebyte-me31-axax404/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/ME31-AXAX404.yaml) |
| Finder | 7M.24 | `finder-7m24.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/finder-7m24/augment.yaml) · [documents](../support/devicedocs/finder-7m24/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/7M_24.yaml) |
| Finder | 7M.38 | `finder-7m38.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/finder-7m38/augment.yaml) · [documents](../support/devicedocs/finder-7m38/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/7M_38.yaml) |
| Fröling | BWP300 PV | `froeling-bwp300-pv.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/froeling-bwp300-pv/augment.yaml) · [documents](../support/devicedocs/froeling-bwp300-pv/) · [caveats](../support/devicedocs/froeling-bwp300-pv/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Fr%C3%B6ling_BWP300PV.yaml) |
| Growatt | MIC 2500TL-X | `growatt-mic-2500tl-x.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/growatt-mic-2500tl-x/augment.yaml) · [documents](../support/devicedocs/growatt-mic-2500tl-x/) · [caveats](../support/devicedocs/growatt-mic-2500tl-x/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/MIC-2500TL-X.yaml) |
| Growatt | MIN 6000TL-XH | `growatt-min-6000tl-xh.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/growatt-min-6000tl-xh/augment.yaml) · [documents](../support/devicedocs/growatt-min-6000tl-xh/) · [caveats](../support/devicedocs/growatt-min-6000tl-xh/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/MIN-6000TL-XH.yaml) |
| Growatt | MOD 6000TL-X | `growatt-mod-6000tl-x.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/growatt-mod-6000tl-x/augment.yaml) · [documents](../support/devicedocs/growatt-mod-6000tl-x/) · [caveats](../support/devicedocs/growatt-mod-6000tl-x/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/MOD-6000TL-X.yaml) |
| Growatt | MOD 10KTL3-XH | `growatt-mod-10ktl3-xh.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/growatt-mod-10ktl3-xh/augment.yaml) · [documents](../support/devicedocs/growatt-mod-10ktl3-xh/) · [caveats](../support/devicedocs/growatt-mod-10ktl3-xh/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/MOD-10KTL3-XH.yaml) |
| Growatt | SPH3600TL BL_UP | `growatt-sph-3600tl-bl-up.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/growatt-sph-3600tl-bl-up/augment.yaml) · [documents](../support/devicedocs/growatt-sph-3600tl-bl-up/) · [caveats](../support/devicedocs/growatt-sph-3600tl-bl-up/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/SPH-3600TL-BL_UP.yaml) |
| Husdata | H60 | `husdata-h60.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/husdata-h60/augment.yaml) · [documents](../support/devicedocs/husdata-h60/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Husdata_H60.yaml) |
| Salda | RIS / RIRS (MCB) | `salda-ris-mcb.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/salda-ris-mcb/augment.yaml) · [documents](../support/devicedocs/salda-ris-mcb/) · [caveats](../support/devicedocs/salda-ris-mcb/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Salda_RIS_MCB.yaml) |
| Schneider Electric | Altivar ATV312 | `schneider-atv312.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/schneider-atv312/augment.yaml) · [documents](../support/devicedocs/schneider-atv312/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Schneider_ATV312.yaml) |
| Schneider Electric | Altivar ATV312 Expert | `schneider-atv312-expert.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/schneider-atv312-expert/augment.yaml) · [documents](../support/devicedocs/schneider-atv312-expert/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Schneider_ATV312_expert.yaml) |
| Varmann | Qtherm | `varmann-qtherm.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/varmann-qtherm/augment.yaml) · [documents](../support/devicedocs/varmann-qtherm/) · [caveats](../support/devicedocs/varmann-qtherm/caveats.md) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Varmann%20Qtherm.yaml) |
| Waveshare | Modbus POE ETH Relay 30CH | `waveshare-modbus-poe-eth-relay-30ch.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/waveshare-modbus-poe-eth-relay-30ch/augment.yaml) · [documents](../support/devicedocs/waveshare-modbus-poe-eth-relay-30ch/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Waveshare_30_POE.yaml) |
| Waveshare | Modbus RTU Relay (D) | `waveshare-modbus-rtu-relay-d.yaml` | [rules](../custom_components/modbus_connect/device_configs/sources/waveshare-modbus-rtu-relay-d/augment.yaml) · [documents](../support/devicedocs/waveshare-modbus-rtu-relay-d/) | [modbus_local_gateway](https://github.com/timlaing/modbus_local_gateway/blob/main/custom_components/modbus_local_gateway/device_configs/Waveshare_RTU_Relay_D.yaml) |

The device picker also lists a *Test Model (DO NOT USE)*. It is an example file
the project tests itself with, not a real device.

## Importable from the mbmap library

Beyond the bundled files, the setup dialog can
[import a device file](importing_devices.md) from the
[mbmap library](https://github.com/nobrega8/mbmap-library), a community
collection of Modbus register maps. Many thanks to its maintainer for building
the library, for releasing it into the public domain (CC0) and for proposing
this import.

These imports are **untested** in the same sense as the files above: the
conversion is automatic and nobody here has run the result against the
hardware. They are not bundled; a map is fetched when you import it.

On 2026-12-20 the library held 859 maps from 222 manufacturers. The number
after each name is how many maps that manufacturer has; the dialog always
shows the library's current content, model by model.

A. Eberle (1) · ABB (15) · Accuenergy (3) · Acquanativa (1) · Acrel (1) · Active Power (1) · Advantech (26) · AEPH do Brasil (3) · AERCO (1) · Ageon (2) · Alfa Instrumentos (4) · Alfen (1) · Algodue (4) · Allen-Bradley (1) · Altus (6) · Analo (3) · Arch (2) · ARIAN (1) · Armstrong (1) · ATO (2) · Autonics (1) · BEKO TECHNOLOGIES (1) · Belimo (4) · BMR (7) · Bosch Rexroth (1) · Brasiltec (1) · Bronkhorst (1) · BTicino (1) · Buderus (1) · BYD (1) · Bytronic (1) · Caipe (1) · Carlo Gavazzi (22) · CCK (1) · CET (4) · Chauvin Arnoux (3) · Chint (2) · Ciber (1) · Circutor (11) · Coester (1) · ComAp (1) · Contech (2) · Contemp (4) · Continental Control Systems (2) · Contrel (1) · Crompton (3) · CTM Electrónica (5) · Cummins (5) · D&T Technology (2) · Daikin (5) · Danfoss (5) · Datakom (1) · Deep Sea Electronics (3) · DEIF (1) · Delab (1) · Delta (6) · DENT Instruments (2) · Deye (1) · Digitrol (1) · Disproel (3) · DLG Automação (7) · Dualbase (1) · Eastron (13) · Eaton (5) · Electools (3) · Electrex (3) · Electro Industries (5) · Electron do Brasil (15) · Eletechsup (1) · Elmeasure (2) · Elnet (1) · Elspec (2) · Embrasul (1) · Emerson (1) · Endress+Hauser (1) · Entes (16) · EQUYSIS (1) · eTactica (1) · Eurotherm (2) · Exemys (18) · F&F (1) · Finder (3) · Flexit (1) · Forlong (1) · FoxESS (1) · Frako (1) · Fronius (4) · Fuji Electric (1) · GE (4) · GoodWe (1) · Grameyer (1) · Grant (1) · Growatt (2) · Grundfos (3) · Hager (1) · Herholdt Controls (3) · Heyuan (3) · HI Tecnologia (10) · Honeywell (1) · Huawei (2) · IEA (1) · IME (4) · Inepro Metering (3) · Integra (2) · Intesis (12) · INVT (2) · ISE (5) · Iskra (2) · Janitza (16) · Jiangsu Sfere Electric (3) · JK BMS (1) · JXCT (2) · KACO new energy (1) · Kael (11) · Kaspian (1) · KEBA (1) · Klemsan (5) · Kohler (7) · Korenix (3) · Kostal (2) · KROHNE (2) · KRON (4) · KVA (1) · Landis+Gyr (1) · Larsen & Toubro (1) · LaskaKit (1) · LC Technology (1) · Legrand (1) · LG (1) · Lifasa (2) · LinkedGo (1) · Lochinvar (2) · Lovato Electric (10) · LS Electric (1) · Lumel (2) · Líder Balanças (2) · Masibus (2) · Mayekawa (1) · Meatrol (4) · MENNEKES (1) · Mercato Automação (7) · Metaltex (4) · Microidea (2) · Midea (1) · Mikro (2) · Mitsubishi Electric (3) · Moxa (30) · Nettra (1) · Northern Design (2) · Novus (23) · Omron (2) · Orno (2) · Outback (1) · Panasonic (1) · Pextron (6) · Phoenix Contact (1) · Pilot (5) · Power-One (1) · Powerside (1) · Presys (7) · Produal (2) · PROSER (3) · Raedian (1) · Raritan (1) · Rayleigh Instruments (5) · REDZ (3) · Regin (1) · Reinhausen (4) · Rish (6) · SACI (3) · Samrello (5) · Samsung (2) · SATEC (1) · Schneider Electric (43) · Schrack (1) · Schweitzer Engineering Laboratories (1) · Secure (5) · Seeed Studio (1) · Selec (1) · Seneca (2) · Sensym (1) · Shelly (4) · SIBRATEC (1) · Siemens (12) · SIPEL (3) · Sistemas Industriales (1) · SMA (4) · SmartGen (4) · Smartprocess (1) · Socomec (19) · SolarEdge (2) · SolaX (2) · Solis (2) · Stiebel Eltron (1) · Sultech (2) · Sungrow (2) · SunSpec Alliance (2) · Tech OVN (1) · Tecnolog (3) · Teltonika (4) · Tense (2) · Therma (3) · Thermtronic (1) · Toshiba (1) · Treetech (7) · Trinity (4) · Unipi Technology (53) · Veris (4) · Victron Energy (11) · WAGO (1) · Waveshare (1) · Webasto (1) · WEG (25) · Weidmüller (1) · Wellpro (1) · West (1) · Woodward (1) · XY (1) · Yaskawa (5) · YTL (1) · Zhongsheng (1) · Ziegler (1)

## Reading the columns

**File** is the name of the bundled device file
(in [`custom_components/modbus_connect/device_configs/`](../custom_components/modbus_connect/device_configs/)).
Do not add personal files to that directory: HACS replaces it on update. A file
of your own with the same name in `<ha_config>/modbus_connect/` — normally
`/config/modbus_connect/`, outside `custom_components/` — overrides it.

**Docs** links what is known about the device:

- *source* — the hand-written `device.yaml` a tested file is generated from.
  Its first comment names the manufacturer document it was checked against.
- *rules* — the `augment.yaml` of an untested file: which upstream file it is
  converted from, and what is changed on the way.
- *documents* — local copies of the manufacturer's register documents.
- *caveats* — hand-written notes on quirks, firmware differences and known
  gaps.

The [device documentation overview](../support/devicedocs/README.md) says more
about these folders.

**Source** says where the file comes from:

- **official** — the file was written for this integration from the
  manufacturer's own register document.
- A link — the upstream file it was converted from; *modified* where it has
  been reworked here. The Pichler LG 350 – LG 450 file was first written for
  `modbus_local_gateway` and ported; the two SolaX files started as conversions
  of [homeassistant-solax-modbus](https://github.com/wills106/homeassistant-solax-modbus).
  All three have been heavily modified and tested since.
