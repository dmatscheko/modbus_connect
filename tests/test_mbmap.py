"""mbmap register maps through the converter and the device schema."""

import copy
from pathlib import Path

import pytest
import yaml
from homeassistant.components.sensor import DEVICE_CLASS_UNITS, SensorDeviceClass
from homeassistant.exceptions import ServiceValidationError

from custom_components.modbus_connect import codec
from custom_components.modbus_connect.entity import on_off_payload
from custom_components.modbus_connect.importers import augment, base, mbmap
from custom_components.modbus_connect.loader import load_yaml
from custom_components.modbus_connect.number import ModbusConnectTemplateNumber
from custom_components.modbus_connect.schema import parse_device
from custom_components.modbus_connect.sensor import ModbusConnectTemplateSensor

from .fakes import FakeClient, FakeTime, make_coordinator


def make(registers, **top):
    return {"mbmap": 2, "vendor": "Example Corp", "model": "EM-100", "registers": registers, **top}


def convert(registers, **top):
    """Convert, and prove the result loads: render it and parse it like the loader."""
    conversion = mbmap.convert(make(registers, **top))
    text = render(conversion)
    device = parse_device(load_yaml(text), conversion.filename)
    return conversion, device


# No sources folders and no shared translations: the bare conversion.
NO_SOURCES = augment.Sources(bundled=Path("/nonexistent/sources"))


def render(conversion, source="maps/example/em-100.mbmap.json", **kwargs):
    """The device file text, written the one way every import is written."""
    return base.to_device_file(
        conversion, mbmap.IMPORTER, source, sources=NO_SOURCES, **kwargs
    ).text


def entity_of(conversion, key):
    for table in mbmap.TABLES:
        if key in conversion.data.get(table, {}):
            return conversion.data[table][key]
    raise KeyError(key)


def defn_of(device, key):
    return next(e for e in device.entities if e.key == key)


def test_device_block_and_filename():
    conversion, device = convert(
        [{"name": "Voltage", "area": "input", "address": 0, "type": "float32", "unit": "V"}],
        unit_id=3, max_read_registers=40, revision=4, x_status="official",
        description="A meter.", port=1502, baudrate=19200, parity="E", databits=8,
        stopbits=1, protocol="rtu",
    )
    assert conversion.filename == "mbmap-example-corp-em-100.yaml"
    assert conversion.data["device"] == {
        "manufacturer": "Example Corp", "model": "EM-100", "untested": True,
        "connection": {
            "protocol": "rtu", "modbus_id": 3, "port": 1502, "baudrate": 19200,
            "bytesize": 8, "parity": "E", "stopbits": 1,
        },
        "max_register_read": 40,
    }
    assert list(conversion.data) == ["device", "input"]  # device: stays first
    assert (conversion.status, conversion.revision, conversion.description) == (
        "official", 4, "A meter.")
    assert (conversion.entities, conversion.registers, conversion.skipped) == (1, 1, 0)
    assert device.untested
    assert device.modbus_id == 3
    assert (device.port, device.baudrate, device.bytesize) == (1502, 19200, 8)
    assert (device.parity, device.stopbits, device.protocol) == ("E", 1, "rtu")
    assert device.max_read == 40


def test_read_limit_defaults_to_the_formats_125_and_bad_values_are_ignored():
    conversion, _ = convert(
        [{"name": "A", "area": "holding", "address": 0, "type": "uint16"}],
        unit_id=999, max_read_registers=500, port=0, baudrate=-1, parity="X", vendor=" ",
    )
    assert conversion.data["device"] == {
        "manufacturer": "Unknown", "model": "EM-100", "untested": True, "max_register_read": 125,
    }


def test_a_device_with_both_ports_keeps_that_and_a_map_without_defaults_has_no_block():
    register = [{"name": "A", "area": "holding", "address": 0, "type": "uint16"}]
    both, device = convert(register, protocol="tcp+rtu")
    assert both.data["device"]["connection"] == {"protocol": "tcp+rtu"}
    assert device.protocol == "tcp+rtu"
    none, _ = convert(register)
    assert "connection" not in none.data["device"]


def test_rendered_file_starts_with_the_header_as_comments():
    conversion, _ = convert([{"name": "A", "area": "holding", "address": 0, "type": "uint16"}])
    text = render(conversion, header="one\n\ntwo")
    assert text.startswith(f"{augment.SCHEMA_DIRECTIVE}\n# one\n#\n# two\n\n")
    assert "\ndevice:\n  manufacturer: Example Corp\n" in text


def test_filename_comes_from_the_path_in_the_library():
    doc = make([{"name": "A", "area": "holding", "address": 0, "type": "uint16"}])
    assert mbmap.convert(doc, "maps/acme/x-1.mbmap.json").filename == "mbmap-acme-x-1.yaml"
    assert mbmap.filename_for("Some Map.json") == "mbmap-some-map.yaml"
    assert mbmap.filename_for("") == "mbmap-device.yaml"
    assert mbmap.IMPORTER.file_id("acme", "x-1.mbmap.json") == "maps/acme/x-1.mbmap.json"
    assert mbmap.parse(b'{"mbmap": 2}') == {"mbmap": 2}
    with pytest.raises(mbmap.MbmapError):
        mbmap.parse(b"{not json")


def test_address_base_and_string_addresses():
    conversion, _ = convert(
        [
            {"name": "Hex", "area": "holding", "address": "0x0410", "type": "uint16"},
            {"name": "Decimal text", "area": "holding", "address": "12", "type": "uint16"},
            {"name": "Whole float", "area": "holding", "address": 20.0, "type": "uint16"},
        ],
        address_base=1,
    )
    assert entity_of(conversion, "hex")["address"] == 0x040F
    assert entity_of(conversion, "decimal_text")["address"] == 11
    assert entity_of(conversion, "whole_float")["address"] == 19


@pytest.mark.parametrize(
    ("byte_order", "word_order", "type_name", "swap"),
    [
        ("big", "big", "float32", None),
        ("little", "big", "float32", "byte"),
        ("big", "little", "float32", "word"),
        ("little", "little", "float32", "word_byte"),
        ("big", "little", "uint16", None),  # one register has no word order
        ("little", "little", "uint16", "byte"),
    ],
)
def test_byte_and_word_order(byte_order, word_order, type_name, swap):
    conversion, _ = convert(
        [{"name": "V", "area": "input", "address": 0, "type": type_name}],
        byte_order=byte_order, word_order=word_order,
    )
    assert entity_of(conversion, "v").get("swap") == swap


def test_register_order_overrides_the_file_and_decodes():
    _, device = convert(
        [{"name": "V", "area": "input", "address": 0, "type": "float32", "word_order": "little"}]
    )
    # 1.0 = 0x3F800000, low word first on the wire
    assert codec.decode(defn_of(device, "v"), [0x0000, 0x3F80]) == 1


def test_sensor_unit_class_and_precision():
    conversion, _ = convert(
        [
            {"name": "Voltage", "area": "input", "address": 0, "type": "uint16", "scale": 0.1,
             "unit": "V"},
            {"name": "Energy", "area": "input", "address": 1, "type": "uint32", "unit": "kWh"},
            {"name": "Reactive", "area": "input", "address": 3, "type": "int16", "unit": "kVAr",
             "offset": -5},
            {"name": "Humidity", "area": "input", "address": 4, "type": "uint16", "unit": "%RH"},
            {"name": "Speed", "area": "input", "address": 5, "type": "uint16", "unit": "rpm"},
            {"name": "Code", "area": "input", "address": 6, "type": "uint16", "unit": "----"},
            {"name": "Plain", "area": "input", "address": 7, "type": "uint16", "scale": 0},
        ]
    )
    assert entity_of(conversion, "voltage") == {
        "address": 0, "multiplier": 0.1,
        "ha": {"platform": "sensor", "unit_of_measurement": "V", "device_class": "voltage",
               "state_class": "measurement", "precision": 1, "name": "Voltage"},
    }
    assert entity_of(conversion, "energy")["ha"]["state_class"] == "total_increasing"
    reactive = entity_of(conversion, "reactive")
    assert reactive["offset"] == -5
    assert reactive["type"] == "int16"
    assert reactive["ha"]["unit_of_measurement"] == "kvar"
    assert reactive["ha"]["device_class"] == "reactive_power"
    assert entity_of(conversion, "humidity")["ha"]["device_class"] == "humidity"
    assert entity_of(conversion, "humidity")["ha"]["unit_of_measurement"] == "%"
    assert entity_of(conversion, "speed")["ha"] == {
        "platform": "sensor", "unit_of_measurement": "rpm", "state_class": "measurement",
        "name": "Speed"}
    assert entity_of(conversion, "code")["ha"] == {"platform": "sensor", "name": "Code"}
    assert "multiplier" not in entity_of(conversion, "plain")  # a scale of 0 means none


def test_every_unit_class_is_one_home_assistant_accepts():
    for unit, (device_class, _state_class) in mbmap.UNIT_CLASSES.items():
        assert unit in DEVICE_CLASS_UNITS[SensorDeviceClass(device_class)], unit


def test_bit_tables():
    conversion, _ = convert(
        [
            {"name": "Input", "area": "discrete", "address": 0, "type": "bool"},
            {"name": "Relay", "area": "coil", "address": 0, "type": "bool", "access": "RW"},
            {"name": "Coil state", "area": "coil", "address": 1, "type": "bool"},
            {"name": "Reset energy", "area": "coil", "address": 2, "type": "bool", "access": "W"},
            {"name": "Output 3", "area": "coil", "address": 3, "type": "bool", "access": "W"},
            {"name": "Odd", "area": "discrete", "address": 4, "type": "bool", "access": "RW"},
            {"name": "Lost", "area": "discrete", "address": 5, "type": "bool", "access": "W"},
            {"name": "Wrong", "area": "coil", "address": 6, "type": "uint16"},
        ]
    )
    assert entity_of(conversion, "input")["ha"]["platform"] == "binary_sensor"
    assert entity_of(conversion, "relay")["ha"]["platform"] == "switch"
    assert entity_of(conversion, "coil_state")["ha"]["platform"] == "binary_sensor"
    assert entity_of(conversion, "reset_energy") == {
        "address": 2, "write_value": True, "ha": {"platform": "button", "name": "Reset energy"}}
    assert entity_of(conversion, "output_3") == {
        "address": 3, "static_value": False, "ha": {"platform": "switch", "name": "Output 3"}}
    assert entity_of(conversion, "odd")["ha"]["platform"] == "binary_sensor"
    assert conversion.skipped == 2
    assert conversion.platforms == {"binary_sensor": 3, "button": 1, "switch": 2}
    # a write-only discrete input is skipped for that, and for nothing else
    assert sum("Lost" in str(note) for note in conversion.notes) == 1


def test_bool_bits_of_a_register():
    conversion, device = convert(
        [
            {"name": "Alarm", "area": "input", "address": 5, "type": "bool", "bit": 3},
            {"name": "Enable", "area": "holding", "address": 6, "type": "bool", "bit": 15,
             "access": "RW", "byte_order": "little"},
            {"name": "Whole", "area": "holding", "address": 7, "type": "bool", "access": "RW"},
            {"name": "Command", "area": "holding", "address": 8, "type": "bool", "access": "W"},
            {"name": "Odd", "area": "input", "address": 9, "type": "bool", "bit": 0,
             "access": "RW"},
            {"name": "Blind bit", "area": "holding", "address": 10, "type": "bool", "bit": 1,
             "access": "W"},
            {"name": "Bad bit", "area": "holding", "address": 11, "type": "bool", "bit": 16},
            {"name": "Lost", "area": "input", "address": 12, "type": "bool", "access": "W"},
        ]
    )
    assert entity_of(conversion, "alarm") == {
        "address": 5, "mask": 8, "ha": {"platform": "binary_sensor", "name": "Alarm"}}
    assert entity_of(conversion, "enable") == {
        "address": 6, "mask": 0x8000, "swap": "byte", "read_modify_write": True,
        "ha": {"platform": "switch", "entity_category": "config", "name": "Enable"}}
    assert "mask" not in entity_of(conversion, "whole")
    assert entity_of(conversion, "command")["static_value"] is False
    assert entity_of(conversion, "odd")["ha"]["platform"] == "binary_sensor"
    assert conversion.skipped == 3
    assert codec.decode(defn_of(device, "alarm"), [0b1000]) == 1
    # the write-only bit is not an entity; it is in the file as a comment
    assert [d.key for d in device.entities if d.key == "blind_bit"] == []
    assert list(conversion.data["_disabled"]["holding"]) == ["blind_bit"]


def test_strings():
    conversion, _ = convert(
        [
            {"name": "Serial", "area": "holding", "address": 0, "type": "string", "length": 8,
             "role": "serial"},
            {"name": "Label", "area": "holding", "address": 8, "type": "string", "length": 4,
             "access": "RW", "byte_order": "little"},
            {"name": "Odd", "area": "input", "address": 0, "type": "string", "length": 2,
             "access": "RW"},
            {"name": "No length", "area": "holding", "address": 20, "type": "string"},
            {"name": "Too long", "area": "holding", "address": 30, "type": "string",
             "length": 126},
            {"name": "Message", "area": "holding", "address": 40, "type": "string", "length": 2,
             "access": "W"},
            {"name": "FTP Password", "area": "holding", "address": 50, "type": "string",
             "length": 8, "access": "W"},
            {"name": "Lost", "area": "input", "address": 60, "type": "string", "length": 2,
             "access": "W"},
        ]
    )
    assert entity_of(conversion, "message") == {
        "address": 40, "type": "string", "count": 2, "static_value": "",
        "ha": {"platform": "text", "entity_category": "config", "name": "Message"}}
    assert entity_of(conversion, "ftp_password")["ha"]["mode"] == "password"
    assert "1 x is a string without a length (No length)" in conversion.notes
    assert entity_of(conversion, "serial") == {
        "address": 0, "type": "string", "count": 8,
        "ha": {"platform": "sensor", "name": "Serial", "entity_category": "diagnostic"}}
    assert entity_of(conversion, "label") == {
        "address": 8, "type": "string", "count": 4, "swap": "byte",
        "ha": {"platform": "text", "entity_category": "config", "name": "Label"}}
    assert entity_of(conversion, "odd")["ha"]["platform"] == "sensor"
    assert conversion.data["device"]["serial_number"] == "{{ serial }}"
    assert conversion.skipped == 3


def test_writable_number_takes_its_limits_from_the_map():
    conversion, _ = convert(
        [{"name": "Setpoint", "area": "holding", "address": 100, "type": "uint16", "scale": 0.1,
          "unit": "degC", "access": "RW", "write_min": 5, "write_max": 30}]
    )
    assert entity_of(conversion, "setpoint") == {
        "address": 100, "multiplier": 0.1,
        "ha": {"platform": "number", "entity_category": "config", "min": 5, "max": 30,
               "step": 0.1, "mode": "box", "unit_of_measurement": "°C", "name": "Setpoint"},
    }
    assert conversion.notes == []


def test_writable_number_with_a_tiny_scale_keeps_a_step():
    conversion, _ = convert(
        [{"name": "Tiny", "area": "holding", "address": 1, "type": "uint16", "scale": 1e-11,
          "access": "RW"}]
    )
    assert entity_of(conversion, "tiny")["ha"]["step"] == 1e-11


@pytest.mark.parametrize(
    ("register", "low", "high", "step"),
    [
        ({"type": "uint16"}, 0, 65535, 1),
        ({"type": "int16", "scale": 0.1}, -3276.8, 3276.7, 0.1),
        ({"type": "uint16", "scale": -1, "offset": 10}, -65525, 10, 1),
        ({"type": "uint16", "write_min": 10}, 10, 65535, 1),
        ({"type": "uint16", "write_max": 10}, 0, 10, 1),
        ({"type": "uint16", "write_min": 9, "write_max": 3}, 0, 65535, 1),  # nonsense limits
        ({"type": "uint16", "write_min": True}, 0, 65535, 1),
        ({"type": "uint32"}, 0, 4294967295, 1),
        ({"type": "float32"}, -1e12, 1e12, 0.001),
        ({"type": "uint16", "bit": 4, "bits": 3}, 0, 7, 1),
    ],
)
def test_writable_number_without_limits_stays_writable(register, low, high, step):
    conversion, _ = convert(
        [{"name": "Setting", "area": "holding", "address": 0, "access": "RW", **register}]
    )
    ha = entity_of(conversion, "setting")["ha"]
    assert (ha["platform"], ha["min"], ha["max"], ha["step"]) == ("number", low, high, step)
    assert len(conversion.notes) == 1
    assert "data type can hold" in conversion.notes[0]


def test_small_range_keeps_the_slider():
    conversion, _ = convert(
        [{"name": "Level", "area": "holding", "address": 0, "type": "uint16", "access": "RW",
          "write_min": 0, "write_max": 100}]
    )
    assert "mode" not in entity_of(conversion, "level")["ha"]


def test_bit_fields():
    conversion, device = convert(
        [
            {"name": "Alarm A", "area": "holding", "address": 100, "type": "uint16", "bit": 12,
             "bits": 4, "enum": {"0": "None", "1": "High"}},
            {"name": "Mode", "area": "holding", "address": 100, "type": "uint16", "bit": 0,
             "bits": 2, "access": "RW", "enum": {"0": "Off", "1": "On"}},
            {"name": "Level", "area": "holding", "address": 101, "type": "uint16", "bit": 4,
             "bits": 4, "access": "RW"},
            {"name": "Whole", "area": "holding", "address": 102, "type": "uint16", "bit": 0,
             "bits": 16},
            {"name": "Wide", "area": "holding", "address": 103, "type": "uint32", "bit": 20,
             "bits": 4, "access": "RW"},
            {"name": "Signed", "area": "holding", "address": 105, "type": "int16", "bit": 2},
            {"name": "Signed field", "area": "holding", "address": 108, "type": "int16",
             "bit": 12, "bits": 4, "access": "RW"},
            {"name": "Float", "area": "holding", "address": 109, "type": "float32", "bit": 2},
            {"name": "Blind", "area": "holding", "address": 106, "type": "uint16", "bit": 2,
             "access": "W"},
            {"name": "Overflow", "area": "holding", "address": 107, "type": "uint16", "bit": 14,
             "bits": 4},
        ]
    )
    assert entity_of(conversion, "alarm_a")["mask"] == 0xF000
    assert codec.decode(defn_of(device, "alarm_a"), [0x1000]) == "High"
    mode = entity_of(conversion, "mode")
    assert mode["read_modify_write"] is True
    assert mode["ha"]["platform"] == "select"
    level = entity_of(conversion, "level")
    assert (level["mask"], level["ha"]["max"], level["read_modify_write"]) == (0x00F0, 15, True)
    assert "mask" not in entity_of(conversion, "whole")
    wide = entity_of(conversion, "wide")  # a masked write needs a single register
    assert wide["ha"]["platform"] == "sensor"
    assert "read_modify_write" not in wide
    # a field of a signed register is a field all the same, never the whole register
    assert entity_of(conversion, "signed")["mask"] == 0x0004
    assert codec.decode(defn_of(device, "signed"), [0xFFFB]) == 0
    field = entity_of(conversion, "signed_field")
    assert (field["mask"], field["read_modify_write"]) == (0xF000, True)
    assert (field["ha"]["min"], field["ha"]["max"]) == (0, 15)
    signed_field = defn_of(device, "signed_field")
    assert codec.decode(signed_field, [0xA123]) == 10
    assert codec.encode(signed_field, 5, current_raw=0xA123) == [0x5123]
    # a float has no bits to pick
    assert [d.key for d in device.entities if d.key == "float"] == []
    assert any("bit field of a float register" in note for note in conversion.notes)
    assert conversion.skipped == 3


def test_translation_tables():
    conversion, device = convert(
        [
            {"name": "State", "area": "holding", "address": 0, "type": "uint16", "enum": "run",
             "scale": 0.1, "unit": "V"},
            {"name": "Mode", "area": "holding", "address": 1, "type": "int16", "access": "RW",
             "enum": {"-1": "Fault", "0x1": "Run", "2": "Run", "x": "junk", "3": ""}},
            {"name": "Unsigned", "area": "holding", "address": 2, "type": "uint16",
             "enum": {"-1": "never", "0": "Zero"}},
            {"name": "Missing table", "area": "holding", "address": 3, "type": "uint16",
             "enum": "nope"},
            {"name": "Empty table", "area": "holding", "address": 4, "type": "uint16",
             "enum": {"x": "junk"}},
        ],
        enums={"run": {"0": "Stopped", "1": "Running"}},
    )
    state = entity_of(conversion, "state")
    # compared with the raw value: the scale does not apply, and it has no unit
    assert state == {"address": 0, "map": {0: "Stopped", 1: "Running"},
                     "ha": {"platform": "sensor", "name": "State"}}
    mode = entity_of(conversion, "mode")
    assert mode["map"] == {-1: "Fault", 1: "Run (1)", 2: "Run (2)"}  # unique for the select
    assert mode["ha"]["platform"] == "select"
    assert entity_of(conversion, "unsigned")["map"] == {0: "Zero"}
    assert "map" not in entity_of(conversion, "missing_table")
    assert "map" not in entity_of(conversion, "empty_table")
    assert any("translation table" in note for note in conversion.notes)
    assert codec.decode(defn_of(device, "mode"), [0xFFFF]) == "Fault"


def test_write_only_registers_show_what_was_written():
    conversion, _ = convert(
        [
            {"name": "Command", "area": "holding", "address": 0, "type": "uint16", "access": "W",
             "enum": {"1": "Start", "2": "Stop"}},
            {"name": "Target", "area": "holding", "address": 1, "type": "uint16", "access": "W",
             "write_min": 10, "write_max": 20},
            {"name": "Free", "area": "holding", "address": 2, "type": "int16", "access": "W"},
            {"name": "Lost", "area": "input", "address": 3, "type": "uint16", "access": "W"},
            {"name": "Odd", "area": "input", "address": 4, "type": "uint16", "access": "RW"},
        ]
    )
    assert entity_of(conversion, "command")["static_value"] == "Start"
    assert entity_of(conversion, "target")["static_value"] == 10  # 0 is outside 10-20
    assert entity_of(conversion, "free")["static_value"] == 0
    assert entity_of(conversion, "odd")["ha"]["platform"] == "sensor"
    assert conversion.skipped == 1


def test_sentinels_become_invalid_values():
    conversion, device = convert(
        [
            {"name": "Temp", "area": "input", "address": 0, "type": "int16", "scale": 0.1},
            {"name": "Count", "area": "input", "address": 1, "type": "uint16",
             "enum": {"0xFFFF": "Off"}},
            {"name": "Field", "area": "input", "address": 2, "type": "uint16", "bit": 0,
             "bits": 4},
            {"name": "Setting", "area": "holding", "address": 3, "type": "uint16",
             "access": "RW"},
            {"name": "Float", "area": "input", "address": 4, "type": "float32"},
        ],
        sentinels={
            "int16": {"0x8000": "Unimplemented", "0x7FFF": "Over range", "x": "junk",
                      "70000": "does not fit"},
            "uint16": {"0xFFFF": "Unimplemented", "0xFFFE": "Over range"},
            "float32": {"0": "not allowed"},
            "uint32": "junk",
        },
    )
    assert entity_of(conversion, "temp")["invalid_values"] == [-32768, 32767]
    assert entity_of(conversion, "count")["invalid_values"] == [0xFFFE]  # the enum label wins
    assert "invalid_values" not in entity_of(conversion, "field")
    assert "invalid_values" not in entity_of(conversion, "setting")
    assert "invalid_values" not in entity_of(conversion, "float")
    assert codec.decode(defn_of(device, "temp"), [0x8000]) is None
    assert codec.decode(defn_of(device, "temp"), [215]) == 21.5


SUNSPEC = [
    {"name": "AC power", "group": "AC", "area": "holding", "address": 40083, "type": "int16",
     "unit": "W", "scale_factor": "W_SF"},
    {"name": "W_SF", "area": "holding", "address": 40084, "type": "int16"},
    {"name": "Energy", "area": "holding", "address": 40085, "type": "uint32", "unit": "Wh",
     "scale_factor": "WH_SF", "scale": 0.5, "offset": 2, "access": "RW"},
    {"name": "WH_SF", "area": "holding", "address": 40087, "type": "uint16"},
]


def test_scale_factor_becomes_a_template_over_two_internal_registers():
    conversion, _ = convert(SUNSPEC, sentinels={"int16": {"0x8000": "Unimplemented"}})
    named = {"invalid_values": "-32768 = Unimplemented"}
    assert entity_of(conversion, "ac_power_raw") == {
        "address": 40083, "type": "int16", "invalid_values": [-32768], "internal": True,
        "_comments": named}
    assert entity_of(conversion, "w_sf") == {
        "address": 40084, "internal": True, "type": "int16", "invalid_values": [-32768],
        "_comments": named}
    template = conversion.data["template"]
    assert template["ac_power"]["ha"] == {
        "platform": "sensor", "unit_of_measurement": "W", "device_class": "power",
        "state_class": "measurement", "name": "AC power"}
    assert "ac_power_raw * 10 ** w_sf" in template["ac_power"]["state"]
    assert "energy_raw * 10 ** wh_sf * 0.5 + 2" in template["energy"]["state"]
    assert conversion.entities == 2  # the exponent registers are read, not shown
    # the writable one is a number that applies the inverse when it is written
    assert template["energy"]["ha"] == {
        "platform": "number", "entity_category": "config", "min": 2, "max": 2147483647502,
        "step": 0.0005, "mode": "box", "unit_of_measurement": "Wh", "name": "Energy"}
    assert template["energy"]["set_value"] == {
        "entity": "energy_raw",
        "value": "{{ ((value - 2) / (10 ** wh_sf * 0.5)) | round | int "
                 "if wh_sf is number and wh_sf | abs <= 12 else none }}",
    }
    assert "set_value" not in template["ac_power"]
    assert conversion.platforms == {"number": 1, "sensor": 1}
    assert any(
        "writable with a scale factor register and without both limits" in note
        for note in conversion.notes
    )


async def test_a_writable_scale_factor_value_writes_the_inverse(hass, monkeypatch):
    _, device = convert(SUNSPEC)
    client = FakeClient({40085: 0, 40086: 10, 40087: 1})
    clock = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, clock)
    await coordinator.async_refresh()
    number = ModbusConnectTemplateNumber(
        coordinator, next(t for t in device.templates if t.key == "energy"))
    number.hass = hass
    assert number.native_value == pytest.approx(52)  # 10 * 10^1 * 0.5 + 2
    await number.async_set_native_value(152)
    assert client.written[-1] == (40085, [0, 30])  # (152 - 2) / (10^1 * 0.5)

    client.values[("holding", 40087)] = 13  # not an exponent anyone uses
    clock.now += 3600
    await coordinator.async_refresh()
    written = len(client.written)
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(152)
    assert len(client.written) == written


def test_writable_scale_factor_values_that_stay_read_only_and_limits():
    conversion, _ = convert(
        [
            {"name": "Field", "area": "holding", "address": 0, "type": "uint16", "bit": 0,
             "bits": 4, "access": "RW", "scale_factor": "SF"},
            {"name": "Measured", "area": "input", "address": 0, "type": "int16", "access": "RW",
             "scale_factor": "SF"},
            {"name": "Limit", "area": "holding", "address": 1, "type": "int16", "access": "RW",
             "scale_factor": "SF", "write_min": 0, "write_max": 100, "unit": "%"},
            {"name": "Real", "area": "holding", "address": 2, "type": "float32", "access": "RW",
             "scale_factor": "SF"},
            {"name": "SF", "area": "holding", "address": 4, "type": "int16"},
        ]
    )
    template = conversion.data["template"]
    assert template["field"]["ha"]["platform"] == "sensor"
    assert template["measured"]["ha"]["platform"] == "sensor"
    assert any("writable bit field with a scale factor register: read-only" in n
               for n in conversion.notes)
    assert any("lies in a read-only area" in n for n in conversion.notes)
    assert template["limit"]["ha"] == {
        "platform": "number", "entity_category": "config", "min": 0, "max": 100,
        "step": 0.001, "mode": "box", "unit_of_measurement": "%", "name": "Limit"}
    # a float register is not rounded to a whole number
    assert template["real"]["set_value"]["value"].startswith("{{ value / (10 ** sf) if ")


async def test_scale_factor_template_at_runtime(hass, monkeypatch):
    _, device = convert(SUNSPEC, sentinels={"int16": {"0x8000": "Unimplemented"}})
    client = FakeClient({40083: 1234, 40084: 0xFFFE, 40085: 0, 40086: 10, 40087: 1})
    clock = FakeTime()
    coordinator = await make_coordinator(hass, device, client, monkeypatch, clock)
    await coordinator.async_refresh()

    def state(key):
        sensor = ModbusConnectTemplateSensor(
            coordinator, next(t for t in device.templates if t.key == key))
        sensor.hass = hass
        return sensor.native_value

    assert state("ac_power") == pytest.approx(12.34)  # 1234 * 10^-2
    assert state("energy") == pytest.approx(52)  # 10 * 10^1 * 0.5 + 2

    client.values[("holding", 40084)] = 0x8000  # the exponent is "not implemented"
    clock.now += 3600
    await coordinator.async_refresh()
    assert state("ac_power") is None


def test_scale_factor_edge_cases():
    conversion, _ = convert(
        [
            {"name": "Orphan", "area": "holding", "address": 0, "type": "int16",
             "scale_factor": "Nowhere"},
            {"name": "Blind", "area": "holding", "address": 1, "type": "int16", "access": "W",
             "scale_factor": "SF"},
            {"name": "Value", "area": "holding", "address": 2, "type": "int16",
             "scale_factor": "Float SF"},
            # a float cannot be an exponent: it stays an ordinary register
            {"name": "Float SF", "area": "holding", "address": 3, "type": "float32"},
            {"name": "Other", "area": "holding", "address": 5, "type": "uint16"},
        ]
    )
    assert "template" not in conversion.data
    assert sorted(conversion.data["holding"]) == ["float_sf", "other"]
    assert conversion.skipped == 3
    assert mbmap.Problem(
        "Orphan",
        "names a scale factor register that the map does not have (or one that cannot be "
        "an exponent)",
        True, "holding", 0,
    ) in conversion.problems
    assert conversion.platforms == {"sensor": 2}


def test_write_only_exponent_register_is_not_an_exponent():
    conversion, _ = convert(
        [
            {"name": "Value", "area": "holding", "address": 0, "type": "int16",
             "scale_factor": "SF"},
            {"name": "SF", "area": "holding", "address": 1, "type": "int16", "access": "W"},
        ]
    )
    assert conversion.data["holding"]["sf"]["ha"]["platform"] == "number"
    assert conversion.skipped == 1


def test_roles_fill_the_device_info():
    conversion, device = convert(
        [
            {"name": "Major", "area": "holding", "address": 0, "type": "uint16", "bit": 8,
             "bits": 8, "role": "firmware"},
            {"name": "Minor", "area": "holding", "address": 0, "type": "uint16", "bit": 0,
             "bits": 8, "role": "firmware"},
            {"name": "Serial", "area": "holding", "address": 1, "type": "uint32", "role": "serial"},
            {"name": "Second serial", "area": "holding", "address": 3, "type": "uint32",
             "role": "serial"},
            {"name": "Model", "area": "holding", "address": 5, "type": "uint16", "role": "model"},
            {"name": "Ident", "area": "holding", "address": 6, "type": "uint16", "access": "W",
             "role": "serial"},
        ]
    )
    assert conversion.data["device"]["sw_version"] == "{{ major }}.{{ minor }}"
    assert conversion.data["device"]["serial_number"] == "{{ serial }}"
    assert entity_of(conversion, "model")["ha"]["entity_category"] == "diagnostic"
    assert device.sw_version == "{{ major }}.{{ minor }}"


def test_read_alone_and_read_group_become_block_boundaries():
    conversion, device = convert(
        [
            {"name": "A", "area": "holding", "address": 768, "type": "uint32", "read_alone": True},
            {"name": "B", "area": "holding", "address": 800, "type": "uint16",
             "read_group": "status"},
            {"name": "End", "area": "input", "address": 65535, "type": "uint16",
             "read_alone": True},
            {"name": "V", "area": "holding", "address": 900, "type": "int16", "read_alone": True,
             "scale_factor": "SF"},
            {"name": "SF", "area": "holding", "address": 901, "type": "int16",
             "read_alone": True},
        ]
    )
    assert conversion.data["device"]["split_before"] == {
        "holding": [768, 770, 800, 801, 900, 901, 902], "input": [65535]}
    assert device.boundaries


def test_register_named_like_a_template_name_gets_another_key():
    conversion, device = convert(
        [{"name": name, "area": "holding", "address": i, "type": "uint16"}
         for i, name in enumerate(["Value", "Values", "Key", "Plain"])]
    )
    assert [d.key for d in device.entities] == ["value_value", "values_value", "key_value", "plain"]
    assert entity_of(conversion, "value_value")["ha"]["name"] == "Value"


def test_names_and_keys_are_made_unique():
    conversion, _ = convert(
        [
            {"name": "Energy", "area": "input", "address": 20, "type": "uint32",
             "firmware_max": "2.0"},
            {"name": "Energy", "area": "input", "address": 40, "type": "uint64",
             "firmware_min": "2.1"},
            {"name": "Energy", "area": "input", "address": 60, "type": "uint16",
             "firmware_min": "3", "firmware_max": "4"},
            {"name": "Temp", "area": "input", "address": 70, "type": "uint16"},
            {"name": "temp", "area": "input", "address": 71, "type": "uint16"},
            {"name": "3-phase", "area": "input", "address": 72, "type": "uint16"},
            {"name": "Values", "area": "input", "address": 73, "type": "uint16"},
            {"name": "°°", "area": "input", "address": 74, "type": "uint16"},
        ]
    )
    names = {key: entity["ha"]["name"] for key, entity in conversion.data["input"].items()}
    assert names == {
        "energy": "Energy (firmware up to 2.0)",
        "energy_2": "Energy (firmware 2.1 or newer)",
        "energy_3": "Energy (firmware 3 to 4)",
        "temp": "Temp",
        "temp_2": "temp (2)",
        "r_3_phase": "3-phase",
        "values_value": "Values",  # 'values' is a template name
        "register": "°°",
    }


def test_unusable_registers_are_left_out_with_a_note():
    conversion, _ = convert(
        [
            "not an object",
            {"area": "holding", "address": 0, "type": "uint16"},
            {"name": "Area", "area": "nowhere", "address": 0, "type": "uint16"},
            {"name": "Type", "area": "holding", "address": 0, "type": "decimal128"},
            {"name": "Access", "area": "holding", "address": 0, "type": "uint16", "access": "X"},
            {"name": "No address", "area": "holding", "type": "uint16"},
            {"name": "Text address", "area": "holding", "address": "ten", "type": "uint16"},
            {"name": "Bool address", "area": "holding", "address": True, "type": "uint16"},
            {"name": "Negative", "area": "holding", "address": 0, "type": "uint16"},
            {"name": "Past the end", "area": "holding", "address": 65536, "type": "uint32"},
            {"name": "Good", "area": "holding", "address": 5, "type": "uint16"},
        ],
        address_base=1,
    )
    assert list(conversion.data["holding"]) == ["good"]
    assert (conversion.registers, conversion.skipped) == (11, 10)
    assert "2 x has an address outside 0-65535 (Negative, Past the end)" in conversion.notes
    assert "1 x is not an object (register 1)" in conversion.notes
    assert "3 x has no usable address (No address, Text address, Bool address)" in conversion.notes
    assert mbmap.Problem("Past the end", "has an address outside 0-65535", True, "holding",
                         65536) in conversion.problems
    assert conversion.problems[0] == mbmap.Problem("register 1", "is not an object", True)
    assert all(problem.skipped for problem in conversion.problems)


def test_note_examples_are_capped():
    conversion, _ = convert(
        [{"name": f"S{i}", "area": "holding", "address": i, "type": "uint16", "access": "RW"}
         for i in range(5)]
    )
    assert conversion.notes[0].endswith("(S0, S1, S2, …)")
    assert [(p.register, p.skipped, p.address) for p in conversion.problems][:2] == [
        ("S0", False, 0), ("S1", False, 1)]


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ([], "not a JSON object"),
        ({"mbmap": 1, "registers": []}, "only mbmap version 2"),
        ({"mbmap": True, "registers": []}, "only mbmap version 2"),
        ({"mbmap": 2}, "no 'registers' list"),
        ({"mbmap": 2, "registers": [{"name": "x"}]}, "no register of the map"),
    ],
)
def test_not_a_usable_map(doc, message):
    with pytest.raises(mbmap.MbmapError, match=message):
        mbmap.convert(doc)


def big_map(groups):
    """``groups``: label -> number of registers (None = no group)."""
    registers = []
    for label, count in groups.items():
        for _ in range(count):
            register = {"name": f"R{len(registers)}", "area": "holding",
                        "address": len(registers), "type": "uint16"}
            if label is not None:
                register["group"] = label
            registers.append(register)
    return registers


def test_small_device_gets_no_groups():
    conversion, _ = convert(big_map({"Measurements": 20, "Settings": 10}))
    assert conversion.groups == []
    assert conversion.default_groups == []
    assert all("groups" not in e for e in conversion.data["holding"].values())
    assert "default_groups" not in conversion.data["device"]


def test_large_device_without_groups_shows_everything():
    conversion, _ = convert(big_map({None: 40}))
    assert conversion.groups == []
    assert all("groups" not in e for e in conversion.data["holding"].values())


def test_large_device_starts_with_its_first_groups():
    conversion, device = convert(
        big_map({"Measurements": 50, "AC side": 20, "Huge": 200, "Basic": 5, None: 3,
                 "ac_side": 2})
    )
    assert [(g.key, g.label, g.entities) for g in conversion.groups] == [
        ("measurements", "Measurements", 50), ("ac_side", "AC side", 20), ("huge", "Huge", 200),
        ("basic_values", "Basic", 5), ("other", "Other", 3), ("ac_side_2", "ac_side", 2),
    ]
    # in file order while they fit the budget; the huge one stays off
    assert conversion.default_groups == ["measurements", "ac_side", "basic_values", "other",
                                         "ac_side_2"]
    assert conversion.data["device"]["default_groups"] == conversion.default_groups
    assert conversion.data["device"]["group_labels"] == {
        "ac_side": "AC side", "basic_values": "Basic", "ac_side_2": "ac_side"}
    assert conversion.data["holding"]["r0"]["groups"] == ["measurements"]
    assert device.default_groups == tuple(conversion.default_groups)
    assert not any(e.groups == ("basic",) for e in device.entities)


def test_first_group_is_enabled_even_when_it_is_over_the_budget():
    conversion, _ = convert(big_map({"Everything": 300, "More": 10}))
    assert conversion.default_groups == ["everything"]


def test_all_groups_fit():
    conversion, _ = convert(big_map({"A": 20, "B": 20}))
    assert conversion.default_groups == ["a", "b"]
    assert "default_groups" not in conversion.data["device"]  # all on is the format's default


def test_user_choice_of_default_groups():
    conversion, _ = convert(big_map({"A": 60, "B": 60, "C": 60}))
    before = copy.deepcopy(conversion.data)
    assert conversion.default_groups == ["a"]
    chosen = base.with_default_groups(conversion, ["c", "a", "unknown"])
    assert chosen["device"]["default_groups"] == ["a", "c"]
    everything = base.with_default_groups(conversion, ["a", "b", "c"])
    assert "default_groups" not in everything["device"]
    # nothing chosen keeps the converter's own choice
    assert base.with_default_groups(conversion, [])["device"]["default_groups"] == ["a"]
    assert conversion.data == before  # the conversion itself is not changed

    ungrouped, _ = convert(big_map({None: 5}))
    assert base.with_default_groups(ungrouped, ["a"]) == ungrouped.data


INDEX = {
    "mbmap_index": 1,
    "maps": [
        {"path": "maps/zeta/z-9.mbmap.json", "sha256": "b" * 64, "vendor": "Zeta", "model": "Z9",
         "status": "verified", "registers": 12, "description": "A meter."},
        {"path": "maps/abb/acs580.mbmap.json", "sha256": "a" * 64, "vendor": "ABB",
         "model": "ACS580"},
        {"path": "maps/../../etc/passwd", "sha256": "a" * 64, "vendor": "Evil", "model": "X"},
        {"path": "maps/abb/UPPER.mbmap.json", "sha256": "a" * 64, "vendor": "ABB", "model": "U"},
        {"path": "https://example.com/x.mbmap.json", "sha256": "a" * 64, "vendor": "E",
         "model": "X"},
        {"path": "maps/abb/x..y.mbmap.json", "sha256": "a" * 64, "vendor": "ABB", "model": "Dots"},
        {"path": "maps/abb/short.mbmap.json", "sha256": "abc", "vendor": "ABB", "model": "S"},
        {"path": "maps/abb/noname.mbmap.json", "sha256": "a" * 64, "vendor": "ABB"},
        {"path": 5, "sha256": "a" * 64, "vendor": "ABB", "model": "N"},
        "junk",
    ],
}


def test_index_keeps_only_well_formed_entries():
    entries = mbmap.parse_index(INDEX)
    assert [(e.vendor, e.model, e.status, e.registers) for e in entries] == [
        ("ABB", "ACS580", "unknown", 0), ("Zeta", "Z9", "verified", 12)]
    assert entries[0].filename == "mbmap-abb-acs580.yaml"
    assert entries[1].filename == "mbmap-zeta-z-9.yaml"
    assert entries[1].description == "A meter."


@pytest.mark.parametrize("doc", [[], {}, {"maps": {}}, {"maps": ["junk"]}])
def test_not_an_index(doc):
    with pytest.raises(mbmap.MbmapError):
        mbmap.parse_index(doc)


def test_file_header_without_a_known_location():
    conversion, _ = convert(
        [{"name": "A", "area": "holding", "address": 0, "type": "uint16"}],
        revision=2, x_status="verified",
    )
    lines = base.file_header(conversion, mbmap.IMPORTER, "em-100.mbmap.json").split("\n")
    assert lines[0] == "Example Corp EM-100"
    assert lines[2] == "Imported from the mbmap library (https://github.com/nobrega8/mbmap-library):"
    assert '  em-100.mbmap.json, revision 2, status "verified".' in lines
    assert "configuration directory." in lines
    assert f"Do NOT move it into {base.BUNDLED_DIR}" in lines
    assert "Notes of the converter:" not in lines
    bare, _ = convert([{"name": "A", "area": "holding", "address": 0, "type": "uint16"}])
    assert "  x.mbmap.json." in base.file_header(bare, mbmap.IMPORTER, "x.mbmap.json")


def test_text_of_a_map_cannot_leave_the_comment_header():
    evil = "Evil\nholding:\n  x: {address: 1}\u2028y: 1\x85z: 2\ttab"
    conversion, _ = convert(
        [{"name": evil, "area": "holding", "address": 70000, "type": "uint16"},
         {"name": "Ok", "area": "holding", "address": 0, "type": "uint16"}],
        vendor="Acme\r\ndevice: {}", model="M\x00odel",
    )
    assert conversion.manufacturer == "Acme device: {}"
    assert conversion.model == "M odel"
    assert conversion.problems[0].register == "Evil holding: x: {address: 1} y: 1 z: 2 tab"
    rendered = render(conversion)
    head = rendered.partition("\n\n")[0]
    assert all(line.startswith("#") for line in head.splitlines())
    assert "#   - 1 x has an address" in head
    assert sorted(yaml.safe_load(rendered)) == ["device", "holding"]
    assert sorted(yaml.safe_load(rendered)["holding"]) == ["ok"]
    # ... and a header someone passes in stays a comment too, whatever it holds
    hostile = render(conversion, header="a\nb: 1\u2028c: 2\x85d: 3")
    assert "\n# a\n# b: 1 c: 2 d: 3\n" in hostile
    assert sorted(yaml.safe_load(hostile)) == ["device", "holding"]


def test_odd_text_survives_the_writer():
    """Names are untrusted: whatever a map calls a register or a table entry
    must come back from the written file unchanged, never as YAML."""
    names = ["? key", "= x", "<<", "~", "a: b", "- item", "'q'", '"d"', "#c", "@at", "100 %",
             "yes", "null", "1e3", "x\\y", "[l]", "{m}", "*a", "&b", "!t", "|p", ">f", "`b", "%d"]
    _, device = convert(
        [{"name": name, "area": "holding", "address": i, "type": "uint16",
          "enum": {"0": name, "1": f"{name} two"}} for i, name in enumerate(names)]
    )
    by_address = sorted(device.entities, key=lambda e: e.address)
    assert [e.ha["name"] for e in by_address] == names
    assert [e.value_map[0] for e in by_address] == names
    # A key that YAML takes for a boolean or for nothing is one in the file too.
    assert {"yes", "null"} <= {e.key for e in device.entities}


def test_a_paragraph_in_the_name_field_is_shortened():
    long = "Motor phase order " + "0 no op " * 400
    conversion, device = convert(
        [{"name": long, "area": "holding", "address": 0, "type": "uint16"},
         {"name": long, "area": "holding", "address": 1, "type": "uint16"}]
    )
    keys = sorted(conversion.data["holding"])
    assert all(len(key) <= 70 for key in keys)
    assert keys[1] == f"{keys[0]}_2"
    names = [e.ha["name"] for e in device.entities]
    assert 100 < len(names[0]) <= 120
    assert names[0].endswith("…")
    assert names[1].endswith("… (2)")
    assert conversion.notes[0].startswith("2 x has a name longer than 120 characters: shortened")
    assert not conversion.problems[0].skipped


# --- reference values and the model register --------------------------------


def _references(registers, **top):
    _, device = convert(registers, **top)
    return {e.key: e.reference for e in device.entities if e.reference}


def test_reference_values_become_raw_references():
    found = _references([
        {"name": "Code", "area": "holding", "address": 0, "type": "uint16", "reference": "0x016A"},
        {"name": "Prefix", "area": "holding", "address": 1, "type": "uint32", "reference": 65538},
        {"name": "Name", "area": "holding", "address": 3, "type": "string", "length": 4,
         "reference": "ACME"},
        {"name": "Gain", "area": "input", "address": 0, "type": "float32", "reference": 1.5},
        {"name": "Flag", "area": "discrete", "address": 0, "type": "bool", "reference": True},
        {"name": "Scaled", "area": "holding", "address": 9, "type": "int16", "scale": 0.1,
         "reference": 230},  # the raw value: the scale is not applied to it
        {"name": "Plain", "area": "holding", "address": 10, "type": "uint16"},
    ])
    assert found == {
        "code": (0x016A,), "prefix": (65538,), "name": ("ACME",), "gain": (1.5,),
        "flag": (True,), "scaled": (230,),
    }


def test_a_reference_that_does_not_fit_the_type_is_left_out():
    assert _references([
        {"name": "A", "area": "holding", "address": 0, "type": "uint16", "reference": "abc"},
        {"name": "B", "area": "holding", "address": 1, "type": "uint16", "reference": True},
        {"name": "C", "area": "holding", "address": 2, "type": "string", "length": 2, "reference": 5},
        {"name": "D", "area": "coil", "address": 0, "type": "bool", "reference": 1},
    ]) == {}


def test_a_reference_the_register_cannot_hold_is_left_out_with_a_note():
    registers = [
        # the map's model name in a register of 10 characters
        {"name": "Model", "area": "holding", "address": 0, "type": "string", "length": 5,
         "role": "model"},
        {"name": "Code", "area": "holding", "address": 10, "type": "uint16", "reference": 70000},
        {"name": "Signed", "area": "holding", "address": 11, "type": "int16", "reference": -40000},
        {"name": "Gain", "area": "holding", "address": 12, "type": "float32", "reference": 1e40},
        {"name": "Fits", "area": "holding", "address": 14, "type": "int16", "reference": -5},
    ]
    conversion, device = convert(registers, models=["PowerScout 3 Plus", "PS3"])
    # the long name is left out, the short one of the same register stays
    assert {e.key: e.reference for e in device.entities if e.reference} == {
        "model": ("PS3",), "fits": (-5,),
    }
    noted = [p.register for p in conversion.problems if "cannot hold" in p.reason]
    assert noted == ["Model", "Code", "Signed", "Gain"]
    assert not any(p.skipped for p in conversion.problems)  # the registers themselves stay


def test_model_register_with_an_enum_gets_the_codes_of_the_maps_models():
    register = {"name": "Type", "area": "holding", "address": 0, "type": "uint16", "role": "model",
                "enum": {"9331": "Island 3.0M-12", "9332": "Island 4.4M-12", "1": "Other"}}
    # a label may say more than the model's name
    assert _references([register], models=["Island 3.0M", "island 4.4m"]) == {"type": (9331, 9332)}
    assert _references([register], models=["Unrelated"]) == {}
    assert _references([register]) == {}  # no models: `model` is a name for people


def test_model_register_as_text_or_number():
    text = {"name": "Model", "area": "holding", "address": 0, "type": "string", "length": 4,
            "role": "model"}
    assert _references([text], models=["PM5110", "PM5111"]) == {"model": ("PM5110", "PM5111")}
    number = {"name": "Model", "area": "holding", "address": 0, "type": "uint16", "role": "model"}
    assert _references([number], models=["5110", "0x1400", "PM5"]) == {"model": (5110, 0x1400)}
    real = {"name": "Model", "area": "input", "address": 0, "type": "float32", "role": "model"}
    assert _references([real], models=["5110"]) == {}


def test_reference_and_model_codes_are_joined_without_repeating():
    register = {"name": "Type", "area": "holding", "address": 0, "type": "uint16", "role": "model",
                "reference": 7, "enum": {"7": "EM-100", "8": "EM-110"}}
    assert _references([register], models=["EM-100", "EM-110"]) == {"type": (7, 8)}


def test_a_write_only_register_gets_no_reference():
    conversion, _ = convert([
        {"name": "Reset", "area": "coil", "address": 0, "type": "bool", "access": "W",
         "reference": True},
        {"name": "A", "area": "holding", "address": 0, "type": "uint16"},
    ])
    assert "reference" not in conversion.data["coil"]["reset"]


def test_the_maps_documents_and_notes_are_in_the_header():
    conversion, _ = convert(
        [{"name": "A", "area": "holding", "address": 0, "type": "uint16"}],
        source="Manual 1.3, chapter 4",
        sources=[
            {"title": "Protocol", "version": "1.3", "date": "2024-02",
             "url": "https://example.com/p.pdf", "note": "tables 4.1-4.24"},
            {"title": "Other", "url": "javascript:alert(1)"},
            {"version": "no title"},
            "not an object",
        ],
        notes=["Checked on a device.", 5, "x" * 200 + " tail", "two\nlines"],
    )
    assert conversion.documents == [
        "Manual 1.3, chapter 4",
        "Protocol, version 1.3, 2024-02: https://example.com/p.pdf (tables 4.1-4.24)",
        "Other",  # only an http(s) link is kept
    ]
    assert conversion.source_notes == ["Checked on a device.", "x" * 200 + " tail", "two lines"]
    text = render(conversion)
    header = text.split("\ndevice:")[0]
    assert "# Documents the source was made from:\n#   - Manual 1.3, chapter 4\n" in header
    assert "# Notes of the source:\n#   - Checked on a device.\n" in header
    assert f"#   - {'x' * 200}\n#     tail\n" in header  # wrapped, a long word kept whole
    assert "#   - two lines\n" in header
    assert all(line.startswith("#") for line in header.strip().split("\n")[1:] if line)


def test_a_map_without_documents_or_notes_has_no_such_header_part():
    conversion, _ = convert([{"name": "A", "area": "holding", "address": 0, "type": "uint16"}])
    text = render(conversion)
    assert "Documents the source" not in text
    assert "Notes of the source" not in text


# --- comments: sentinel labels, write-only bit fields -----------------------


def test_sentinel_labels_are_a_comment_above_the_filtered_values():
    conversion, _ = convert(
        [{"name": "Temp", "area": "input", "address": 0, "type": "uint16"},
         {"name": "Count", "area": "input", "address": 1, "type": "int16"}],
        sentinels={"uint16": {"0xFFFF": "Unimplemented\nholding:", "0xFFFE": "Over range"},
                   "int16": {"0x7FFF": 5}},
    )
    text = render(conversion)
    assert (
        "    # 65534 = Over range, 65535 = Unimplemented holding:\n"
        "    invalid_values: [65534, 65535]\n"
    ) in text  # text of a map stays on the comment line
    assert "    address: 1\n    type: int16\n    invalid_values: [32767]\n" in text  # no label


BLIND = [
    {"name": "Temp", "area": "holding", "address": 1, "type": "uint16"},
    {"name": "Reset alarm", "area": "holding", "address": 10, "type": "bool", "bit": 3,
     "access": "W", "byte_order": "little"},
    {"name": "Run command", "area": "holding", "address": 20, "type": "uint16", "access": "W",
     "bit": 4, "bits": 2, "enum": {"0": "Stop", "1": "Run", "9": "does not fit"}},
    {"name": "Level", "area": "holding", "address": 21, "type": "uint16", "access": "W",
     "bit": 8, "bits": 4, "scale": 0.5, "unit": "%"},
    {"name": "Single", "area": "holding", "address": 22, "type": "uint16", "access": "W",
     "bit": 0},
    {"name": "Wide", "area": "holding", "address": 30, "type": "uint32", "access": "W",
     "bit": 0, "bits": 4},
    {"name": "No codes", "area": "holding", "address": 32, "type": "uint16", "access": "W",
     "bit": 0, "bits": 2, "enum": {"7": "does not fit"}},
]


def _uncommented(text):
    """The file with every disabled entity turned on, as a user would do it."""
    header, body = text.split("\ndevice:\n")
    return f"{header}\ndevice:\n" + "\n".join(
        line[2:] if line.startswith("#   ") else line for line in body.split("\n")
    )


def test_write_only_bit_fields_are_comments_under_a_warning():
    conversion, device = convert(BLIND)
    assert [d.key for d in device.entities] == ["temp"]
    assert conversion.entities == 1
    assert conversion.skipped == 6
    assert any("left in the file as a comment under a warning" in n for n in conversion.notes)
    assert any("wider than one register" in n for n in conversion.notes)
    assert any("a table that does not fit it" in n for n in conversion.notes)
    assert list(conversion.data["_disabled"]["holding"]) == [
        "reset_alarm", "run_command", "level", "single"]

    text = render(conversion)
    body = text.split("\nholding:\n")[1]
    assert body.count("## DANGER - DISABLED ON PURPOSE.") == 4  # one above each of them
    assert '  ## DANGER - DISABLED ON PURPOSE. "Reset alarm" is bit 3 of a register that can' in body
    assert '"Run command" is bits 4-5 of a register' in body
    assert "ALL OTHER BITS AS 0" in body
    assert "cannot be read back or restored" in body
    assert (
        "#   reset_alarm:\n"
        "#     address: 10\n"
        "#     swap: byte\n"
        "#     # bit 3 alone: every other bit of the register is written as 0\n"
        "#     on_value: 8\n"
        "#     static_value: false\n"
        "#     ha:\n"
        "#       platform: switch\n"
        "#       name: Reset alarm\n"
        "#       entity_category: config\n"
    ) in body
    # nothing of a disabled entity is live YAML
    after = body.split("  ## DANGER", 1)[1].split("\n")[1:]
    assert all(line.startswith(("#", "  ##")) or not line for line in after)


def test_an_enabled_write_only_bit_field_writes_the_whole_register():
    conversion, _ = convert(BLIND)
    text = _uncommented(render(conversion))
    device = parse_device(load_yaml(text), "enabled.yaml")
    assert [d.key for d in device.entities] == ["temp", "reset_alarm", "run_command", "level",
                                                "single"]
    # exactly what the warning says: the field at its place, 0 everywhere else
    def switched(key, on):
        defn = defn_of(device, key)
        return codec.encode(defn, on_off_payload(defn, on))

    assert switched("reset_alarm", True) == [0x0800]  # bit 3, bytes swapped
    assert switched("reset_alarm", False) == [0]
    assert codec.encode(defn_of(device, "run_command"), "Run") == [0x0010]
    assert codec.encode(defn_of(device, "level"), 7.5) == [0x0F00]
    assert switched("single", True) == [1]
    assert defn_of(device, "level").ha["native_max_value"] == 7.5


def test_a_table_with_only_disabled_entities_keeps_its_header():
    conversion, _ = convert([
        {"name": "Temp", "area": "input", "address": 1, "type": "uint16"},
        {"name": "Reset", "area": "holding", "address": 10, "type": "bool", "bit": 0,
         "access": "W"},
    ])
    text = render(conversion)
    assert "\nholding:\n\n  ## DANGER" in text  # so that enabling it gives valid YAML
    enabled = parse_device(load_yaml(_uncommented(text)), "e.yaml")
    assert [d.key for d in enabled.entities] == ["reset", "temp"]


def test_a_name_from_the_map_cannot_leave_the_warning():
    conversion, _ = convert([
        {"name": "A", "area": "holding", "address": 1, "type": "uint16"},
        {"name": "Evil\nholding:\n  x: {address: 1}", "area": "holding", "address": 10,
         "type": "bool", "bit": 0, "access": "W"},
    ])
    text = render(conversion)
    assert '"Evil holding: x: {address: 1}" is bit 0' in text.replace("\n  ## ", " ")
    assert text.count("\nholding:\n") == 1


def test_the_saved_file_says_what_it_was_made_from():
    conversion, _ = convert(
        [{"name": "A", "area": "holding", "address": 0, "type": "uint16"}], revision=4)
    conversion.checksum = "ab" * 32
    text = render(conversion)
    assert (
        "device:\n  manufacturer: Example Corp\n  model: EM-100\n  source:\n"
        "    importer: mbmap\n    file: maps/example/em-100.mbmap.json\n    revision: 4\n"
        f"    checksum: {'ab' * 32}\n  untested: true\n"
    ) in text
    conversion.checksum = conversion.revision = None
    assert "    file: maps/example/em-100.mbmap.json\n  untested: true\n" in render(conversion)


@pytest.mark.parametrize(("scale", "bit"), [(1, 12), (1, 11), (0.1, 10), (0.1, 12), (4, 2)])
def test_every_value_of_a_write_only_bit_field_can_be_written(scale, bit):
    conversion, _ = convert(
        [
            {"name": "Volt", "area": "input", "address": 0, "type": "uint16"},
            {"name": "Field", "area": "holding", "address": 1, "type": "uint16", "access": "W",
             "bit": bit, "bits": 4, "scale": scale},
        ]
    )
    field = dict(conversion.data["_disabled"]["holding"]["field"])
    field = {k: v for k, v in field.items() if not k.startswith("_")}
    text = yaml.safe_dump({"device": {"manufacturer": "A", "model": "B"}, "holding": {"f": field}})
    (defn,) = parse_device(yaml.safe_load(text), "f.yaml").entities
    for raw in range(16):
        assert codec.encode(defn, raw * scale) == [raw << bit]


def test_a_scale_factor_name_is_compared_like_the_name_it_names():
    conversion, _ = convert(
        [
            {"name": "Power", "area": "holding", "address": 0, "type": "int16",
             "scale_factor": "A  SF"},
            {"name": "A  SF", "area": "holding", "address": 1, "type": "int16"},
        ]
    )
    assert conversion.skipped == 0
