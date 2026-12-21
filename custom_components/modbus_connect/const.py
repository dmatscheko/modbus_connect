"""Constants for the Modbus Connect integration."""

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "modbus_connect"

PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.TIME,
    Platform.VALVE,
]

# Config entry data keys
# The Modbus unit address is called device_id everywhere at runtime (following
# pymodbus 3 and the UI label "Modbus device ID"); this stored key keeps the
# name existing entries already carry, and device files call their factory
# default modbus_id. These two boundary names are the only places "device id"
# does not appear.
CONF_SLAVE_ID: Final = "slave_id"
CONF_FILENAME: Final = "filename"
CONF_PREFIX: Final = "prefix"
CONF_FRAMER: Final = "framer"

# Wire framing of the TCP connection (values follow pymodbus FramerType):
# regular Modbus TCP, or raw RTU frames for transparent RS-485 bridges
# (Elfin/USR boxes in transparent mode, ser2net, ...). Entries without the
# key predate the option and mean Modbus TCP.
FRAMER_SOCKET: Final = "socket"
FRAMER_RTU: Final = "rtu"
FRAMER_OPTIONS: Final = [FRAMER_SOCKET, FRAMER_RTU]

# Serial (RTU) entry data keys. An entry either has CONF_SERIAL_PORT (directly
# attached RS-485/RS-232 adapter) or CONF_HOST/CONF_PORT (network gateway).
CONF_SERIAL_PORT: Final = "serial_port"
CONF_BAUDRATE: Final = "baudrate"
CONF_BYTESIZE: Final = "bytesize"
CONF_PARITY: Final = "parity"
CONF_STOPBITS: Final = "stopbits"

# Form choices (SelectSelector wants strings; the flow coerces numbers back)
BAUDRATE_OPTIONS: Final = [
    "1200", "2400", "4800", "9600", "19200", "38400", "57600", "115200",
]
BYTESIZE_OPTIONS: Final = ["7", "8"]
# Lowercase because selector option translation keys must be [a-z0-9-_]+
# (hassfest); the flow upper-cases back to pymodbus's "N"/"E"/"O" on submit.
PARITY_OPTIONS: Final = ["n", "e", "o"]
STOPBITS_OPTIONS: Final = ["1", "2"]

# Config entry option keys
OPTION_MIN_SCAN_INTERVAL: Final = "min_scan_interval"
# List of enabled group names; absent means "use the device file's default_groups".
OPTION_ENABLED_GROUPS: Final = "enabled_groups"
# Bypass group handling entirely while true: every non-internal entity is shown,
# whatever the group selection says (the "Enable all entities" switch).
OPTION_SHOW_ALL: Final = "show_all_entities"
# The show-all switch is offered only where it adds something: when entities are
# tagged into no group (nothing else can reveal them), or when a file has at least
# this many toggleable groups, so enabling them one by one would be a chore.
SHOW_ALL_MIN_GROUPS: Final = 4

# The one reserved group name: always enabled, no toggle switch. Tagging an
# entity ``groups: [basic]`` keeps it out of other groups without ever hiding it.
BASIC_GROUP: Final = "basic"

DEFAULT_PORT: Final = 502
DEFAULT_SLAVE_ID: Final = 1
DEFAULT_SCAN_INTERVAL: Final = 30

# Valid Modbus unit-address range — the one value the config flow calls slave_id,
# the runtime device_id, and a device file its modbus_id (see the note up top).
MODBUS_ID_MIN: Final = 0
MODBUS_ID_MAX: Final = 255

# (DEFAULT_MAX_READ / DEFAULT_MAX_GAP live in models — the HA-import-free module
# whose DeviceDef defaults use them; schema.py imports them from there.)

# Directory (relative to the HA config dir) where users can drop their own
# device YAML files; they override built-in files with the same name.
USER_CONFIG_DIR: Final = DOMAIN

# Backoff cap for repeatedly failing devices (seconds)
MAX_BACKOFF_SECONDS: Final = 300

# How far back the read-failures health indicator looks (seconds)
HEALTH_WINDOW_SECONDS: Final = 300

# Quarantine for a register the device keeps refusing while it answers other
# reads (usually a wrong address in the device file): after this many
# consecutive unread polls — or one explicit illegal-address answer — the
# entity's registers leave the read plan ...
QUARANTINE_AFTER: Final = 3
# ... and are re-probed standalone this often (seconds); success lifts the
# quarantine, as does reloading the entry.
QUARANTINE_RETRY_SECONDS: Final = 600
# A refresh in which this many reads in a row got no answer, and none got one,
# asks a register that is known alive; if that is silent too the device is
# offline and the rest of the refresh is not read.
SILENT_READS_BEFORE_CHECK: Final = 3
# A register answered on this many consecutive polls is known alive: it is never
# quarantined afterwards, so a device that is power-cycled (and refuses or times
# out on reads while it boots) is polled again the moment it answers.
ALIVE_AFTER: Final = 2
# A bridged block that fails while its entities then read fine on their own may just
# have hit a transient timeout, and a fragmented plan costs an extra read on every
# later cycle: its filler addresses are learned as holes (never bridged again) only
# after this many consecutive such misses — and never for a block whose entities are
# all known alive, since the device has served exactly that read before.
HOLE_AFTER: Final = 2
