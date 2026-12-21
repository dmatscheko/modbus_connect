# Security policy

Modbus Connect is a hobby project maintained in spare time. There is no budget
for paid audits or bug bounties.

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please do not open a public issue for a vulnerability. Report it privately
through GitHub instead: on the repository's
[Security tab](https://github.com/dmatscheko/modbus_connect/security), choose
**Report a vulnerability**.

A useful report names

- the version or commit,
- the file and the code path,
- how the problem can be triggered, and what an attacker gains by it.

Reports are answered as time allows, usually within two weeks. A confirmed
problem is fixed in the next release and credited to the reporter, unless they
prefer not to be named.

## What counts

The integration runs inside Home Assistant and talks to Modbus devices on the
local network. Problems that matter here are, for example,

- code execution or file access through a device file, an imported register map
  or a response from a device,
- a file written outside `<ha_config>/modbus_connect/`,
- a download in the setup dialog that reaches a host other than the documented
  sources.

These are not vulnerabilities of this project:

- Modbus itself has no authentication or encryption. Anyone on the same network
  as a device can read and write its registers.
- A device file is configuration. A file you install can write to any register
  of the device it is set up for, so only use files from sources you trust.
  Imported files are marked as untested for this reason.
- Findings of automated scanners without a way to trigger them.
