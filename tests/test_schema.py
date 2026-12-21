"""Tests for YAML schema validation."""

import pytest
import yaml

from custom_components.modbus_connect.models import SwitchTarget, derive_name
from custom_components.modbus_connect.schema import DeviceSchemaError, parse_device

DEVICE = {"device": {"manufacturer": "Acme", "model": "X1"}}


def doc(section: str = "holding", **entities) -> dict:
    return {**DEVICE, section: entities}


def test_minimal_sensor():
    dev = parse_device(doc(temp={"address": 7, "ha": {"platform": "sensor"}}), "t.yaml")
    (e,) = dev.entities
    assert e.key == "temp"
    assert e.table == "holding"
    assert e.type == "uint16"
    assert e.count == 1


def test_section_sets_table():
    dev = parse_device(doc("input", v={"address": 3, "ha": {"platform": "sensor"}}), "t.yaml")
    assert dev.entities[0].table == "input"


def test_sensor_allowed_on_writable_table():
    # a holding register can be exposed read-only on purpose
    dev = parse_device(doc(x={"address": 1, "ha": {"platform": "sensor"}}), "t.yaml")
    assert dev.entities[0].table == "holding"
    assert not dev.entities[0].writes


def test_table_key_rejected():
    with pytest.raises(DeviceSchemaError, match="grouped by the"):
        parse_device(
            doc(x={"address": 1, "table": "input", "ha": {"platform": "sensor"}}), "t.yaml"
        )


def test_duplicate_key_across_sections():
    data = {
        **DEVICE,
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
        "input": {"x": {"address": 2, "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match="unique across sections"):
        parse_device(data, "t.yaml")


def test_no_entities_rejected():
    with pytest.raises(DeviceSchemaError, match="no entities"):
        parse_device(dict(DEVICE), "t.yaml")


def test_old_format_detected():
    with pytest.raises(DeviceSchemaError, match="convert"):
        parse_device({"device": {}, "read_write_word": {}}, "t.yaml")


def test_unknown_modbus_key_names_entity():
    with pytest.raises(DeviceSchemaError, match=r"entity 'x'.*multiplyer"):
        parse_device(doc(x={"address": 1, "multiplyer": 2, "ha": {"platform": "sensor"}}), "t.yaml")


def test_unknown_ha_field_rejected():
    with pytest.raises(DeviceSchemaError, match=r"ha\.icom"):
        parse_device(doc(x={"address": 1, "ha": {"platform": "sensor", "icom": "mdi:x"}}), "t.yaml")


def test_ha_aliases_resolved():
    dev = parse_device(
        doc(x={"address": 1, "ha": {
            "platform": "sensor",
            "unit_of_measurement": "W",
            "precision": 1,
            "enabled_by_default": False,
        }}),
        "t.yaml",
    )
    ha = dev.entities[0].ha
    assert ha["native_unit_of_measurement"] == "W"
    assert ha["suggested_display_precision"] == 1
    assert ha["entity_registry_enabled_default"] is False


def test_invalid_device_class_lists_alternatives():
    with pytest.raises(DeviceSchemaError, match="carbon_dioxide"):
        parse_device(
            doc(x={"address": 1, "ha": {"platform": "sensor", "device_class": "co2"}}),
            "t.yaml",
        )


def test_sum_scale_sets_count():
    dev = parse_device(
        doc(x={"address": 1, "sum_scale": [1, 10000, 100000000], "ha": {"platform": "sensor"}}),
        "t.yaml",
    )
    assert dev.entities[0].count == 3


@pytest.mark.parametrize(
    ("typ", "weights", "count"),
    [
        ("uint16", 3, 3),
        ("uint8", 3, 2),  # 1.5 registers -> read 2
        ("uint8", 6, 3),
        ("int8", 2, 1),
        ("bit", 20, 2),
        ("int1", 4, 1),
        ("uint32", 2, 4),
        ("float32", 2, 4),
    ],
)
def test_sum_scale_count_follows_type(typ, weights, count):
    dev = parse_device(
        doc(x={"address": 1, "type": typ, "sum_scale": [1] * weights,
               "ha": {"platform": "sensor"}}),
        "t.yaml",
    )
    assert dev.entities[0].count == count


@pytest.mark.parametrize("typ", ["bit", "int1", "uint8", "int8", "float16"])
def test_small_types_read_one_register(typ):
    dev = parse_device(
        doc(x={"address": 1, "type": typ, "ha": {"platform": "sensor"}}), "t.yaml"
    )
    assert dev.entities[0].count == 1
    assert dev.entities[0].type == ("bit" if typ == "int1" else typ)


_ONE_SENSOR = {"x": {"address": 1, "ha": {"platform": "sensor"}}}


def test_device_connection_parsed():
    connection = {
        "protocol": "tcp+rtu", "modbus_id": 0, "port": 1502, "baudrate": 19200,
        "bytesize": 7, "parity": "e", "stopbits": 2,
    }
    dev = parse_device(
        {"device": {"manufacturer": "A", "model": "X", "connection": connection},
         "holding": _ONE_SENSOR},
        "t.yaml",
    )
    assert (dev.protocol, dev.modbus_id, dev.port) == ("tcp+rtu", 0, 1502)
    assert (dev.baudrate, dev.bytesize, dev.stopbits) == (19200, 7, 2)
    assert dev.parity == "E"  # read in either case, kept in upper case


def test_device_connection_is_optional_and_may_be_empty():
    for device in ({}, {"connection": {}}, {"connection": None}):
        dev = parse_device(
            {"device": {"manufacturer": "A", "model": "X", **device}, "holding": _ONE_SENSOR},
            "t.yaml",
        )
        assert (dev.modbus_id, dev.port, dev.baudrate, dev.protocol) == (None, None, None, None)


def test_modbus_id_at_its_older_place_is_read_next_to_a_connection_block():
    dev = parse_device(
        {"device": {"manufacturer": "A", "model": "X", "modbus_id": 9,
                    "connection": {"baudrate": 2400}},
         "holding": _ONE_SENSOR},
        "t.yaml",
    )
    assert (dev.modbus_id, dev.baudrate) == (9, 2400)


@pytest.mark.parametrize(
    ("table", "entity", "expected"),
    [
        ("holding", {"reference": 0x016A}, (0x016A,)),
        ("holding", {"reference": [1, 2]}, (1, 2)),
        ("holding", {"type": "string", "count": 4, "reference": "PM5110"}, ("PM5110",)),
        ("input", {"type": "float32", "reference": 1.5}, (1.5,)),
        ("holding", {"mask": 0xFF00, "reference": 3}, (3,)),
        ("holding", {"mask": 0xFF00, "reference": 255}, (255,)),
        ("holding", {"type": "int16", "reference": [-32768, 32767]}, (-32768, 32767)),
        ("holding", {"type": "string", "count": 2, "reference": " ABCD "}, (" ABCD ",)),
        ("discrete", {"reference": True}, (True,)),
        ("holding", {}, ()),
    ],
)
def test_reference_parsed(table, entity, expected):
    platform = "binary_sensor" if table == "discrete" else "sensor"
    dev = parse_device(
        {"device": {"manufacturer": "A", "model": "X"},
         table: {"x": {"address": 1, **entity, "ha": {"platform": platform}}}},
        "t.yaml",
    )
    assert dev.entities[0].reference == expected


def test_reference_on_an_internal_register():
    dev = parse_device(
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"code": {"address": 1, "internal": True, "reference": 7},
                     "x": {"address": 2, "ha": {"platform": "sensor"}}}},
        "t.yaml",
    )
    assert dev.entities[0].reference == (7,)


def test_device_defaults_parsed():
    data = {
        "device": {
            "manufacturer": "Acme",
            "model": "X1",
            "modbus_id": 247,
            "prefix": "acme_x1",
            "scan_interval": 15,
        },
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    dev = parse_device(data, "t.yaml")
    assert dev.modbus_id == 247
    assert dev.prefix == "acme_x1"
    assert dev.scan_interval == 15


def test_interval_and_planning_hints_parsed():
    data = {
        "device": {
            "manufacturer": "Acme",
            "model": "X1",
            "min_scan_interval": 10,
            "scan_interval": 30,
            "bad_addresses": {"holding": [0x99], "input": [5]},
            "split_before": {"holding": [0x30, 400]},
        },
        "holding": {"x": {"address": 1, "scan_interval": 60,
                          "ha": {"platform": "sensor"}}},
    }
    dev = parse_device(data, "t.yaml")
    assert dev.min_scan_interval == 10
    assert dev.scan_interval == 30
    assert dev.bad_addresses == frozenset({("holding", 0x99), ("input", 5)})
    assert dev.boundaries == frozenset({("holding", 0x30), ("holding", 400)})
    assert dev.entities[0].scan_interval == 60


def test_connection_tuning_parsed():
    data = {
        "device": {
            "manufacturer": "Acme",
            "model": "X1",
            "timeout": 5,
            "retries": 3,
            "request_delay": 0.05,
        },
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    dev = parse_device(data, "t.yaml")
    assert dev.timeout == 5
    assert dev.retries == 3
    assert dev.request_delay == pytest.approx(0.05)


def test_connection_tuning_defaults_absent():
    dev = parse_device(doc(x={"address": 1, "ha": {"platform": "sensor"}}), "t.yaml")
    assert dev.timeout is None
    assert dev.retries is None
    assert dev.request_delay is None


@pytest.mark.parametrize(
    ("field", "match"),
    [
        ({"timeout": 0}, "device.timeout"),
        ({"timeout": 61}, "device.timeout"),
        ({"timeout": "fast"}, "device.timeout"),
        ({"retries": 11}, "device.retries"),
        ({"request_delay": -0.1}, "device.request_delay"),
        ({"request_delay": 6}, "device.request_delay"),
    ],
)
def test_connection_tuning_invalid(field, match):
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", **field},
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


@pytest.mark.parametrize(
    ("hints", "match"),
    [
        ({"bad_addresses": {"nosuch": [1]}}, "unknown table"),
        ({"bad_addresses": {"holding": []}}, "non-empty list"),
        ({"bad_addresses": [1, 2]}, "mapping of table"),
        ({"split_before": {"holding": [70000]}}, "between 0 and 65535"),
    ],
)
def test_planning_hints_invalid(hints, match):
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", **hints},
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


def test_button_single_template_write_value_parsed():
    dev = parse_device(
        doc(b={"address": 0, "write_value": "{{ now().hour }}",
               "ha": {"platform": "button"}}),
        "t.yaml",
    )
    assert dev.entities[0].write_value == "{{ now().hour }}"


def test_button_blank_template_write_value_rejected():
    with pytest.raises(DeviceSchemaError, match="must not be empty"):
        parse_device(
            doc(b={"address": 0, "write_value": "  ", "ha": {"platform": "button"}}),
            "t.yaml",
        )


def test_button_list_write_value_parsed():
    dev = parse_device(
        doc(sync={"address": 0, "write_value": [1, "{{ now().hour }}"],
                  "ha": {"platform": "button", "name": "S"}}),
        "t.yaml",
    )
    (e,) = dev.entities
    assert e.write_value == (1, "{{ now().hour }}")  # stored as an immutable tuple


@pytest.mark.parametrize(
    ("write_value", "match"),
    [
        ([], "must not be empty"),
        ([1, True], "numbers or template strings"),
        ([1, "  "], "must not be empty"),  # blank template string
    ],
)
def test_button_list_write_value_invalid(write_value, match):
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(
            doc(sync={"address": 0, "write_value": write_value,
                      "ha": {"platform": "button"}}),
            "t.yaml",
        )


def test_list_write_value_on_non_button_rejected():
    with pytest.raises(DeviceSchemaError, match="only valid for buttons"):
        parse_device(
            doc(x={"address": 0, "write_value": [1, 2], "ha": {"platform": "sensor"}}),
            "t.yaml",
        )


def test_list_write_value_on_coil_rejected():
    data = {
        "device": {"manufacturer": "A", "model": "X"},
        "coil": {"b": {"address": 0, "write_value": [1, 2],
                       "ha": {"platform": "button"}}},
    }
    with pytest.raises(DeviceSchemaError, match="can't target a coil"):
        parse_device(data, "t.yaml")


def test_device_defaults_absent():
    dev = parse_device(doc(x={"address": 1, "ha": {"platform": "sensor"}}), "t.yaml")
    assert dev.modbus_id is None
    assert dev.prefix is None
    assert dev.sw_version is None
    assert dev.hw_version is None
    assert dev.serial_number is None


def test_device_info_fields_parsed():
    data = {
        "device": {
            "manufacturer": "Acme", "model": "X1",
            "sw_version": "FW {{ fw }}", "hw_version": "Gen4", "serial_number": "{{ sn }}",
        },
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    dev = parse_device(data, "t.yaml")
    assert dev.sw_version == "FW {{ fw }}"
    assert dev.hw_version == "Gen4"
    assert dev.serial_number == "{{ sn }}"


def test_device_info_field_must_be_string():
    with pytest.raises(DeviceSchemaError, match="sw_version"):
        parse_device(
            {"device": {"manufacturer": "Acme", "model": "X1", "sw_version": 159},
             "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}}},
            "t.yaml",
        )


def test_count_conflict_rejected():
    with pytest.raises(DeviceSchemaError, match="contradicts"):
        parse_device(
            doc(x={"address": 1, "type": "uint32", "count": 3, "ha": {"platform": "sensor"}}),
            "t.yaml",
        )


def test_string_requires_count():
    with pytest.raises(DeviceSchemaError, match="count"):
        parse_device(doc(x={"address": 1, "type": "string", "ha": {"platform": "sensor"}}), "t.yaml")


def test_float_with_map_allowed():
    dev = parse_device(
        doc(x={"address": 1, "type": "float32", "map": {0: "A"}, "ha": {"platform": "sensor"}}),
        "t.yaml",
    )
    assert dev.entities[0].value_map == {0: "A"}


def test_flags_bit_out_of_range():
    with pytest.raises(DeviceSchemaError, match="the value has the bits 0 to 15"):
        parse_device(doc(x={"address": 1, "flags": {16: "A"}, "ha": {"platform": "sensor"}}), "t.yaml")


def test_bit_table_rejects_numeric_options():
    with pytest.raises(DeviceSchemaError, match="not valid for a coil"):
        parse_device(
            doc("coil", x={"address": 1, "multiplier": 2, "ha": {"platform": "switch"}}),
            "t.yaml",
        )


def test_writing_platform_needs_writable_table():
    with pytest.raises(DeviceSchemaError, match="read-only"):
        parse_device(
            doc("input", x={"address": 1, "ha": {"platform": "number", "min": 0, "max": 5}}),
            "t.yaml",
        )


def test_button_requires_write_value():
    with pytest.raises(DeviceSchemaError, match="write_value"):
        parse_device(doc(x={"address": 1, "ha": {"platform": "button"}}), "t.yaml")


def test_select_requires_map():
    with pytest.raises(DeviceSchemaError, match="map"):
        parse_device(doc(x={"address": 1, "ha": {"platform": "select"}}), "t.yaml")


def test_number_requires_min_max():
    with pytest.raises(DeviceSchemaError, match=r"ha\.min"):
        parse_device(doc(x={"address": 1, "ha": {"platform": "number"}}), "t.yaml")


def test_read_modify_write_needs_mask():
    with pytest.raises(DeviceSchemaError, match="mask"):
        parse_device(
            doc(x={"address": 1, "read_modify_write": True,
                   "ha": {"platform": "number", "min": 0, "max": 5}}),
            "t.yaml",
        )


NUMBER = {"platform": "number", "min": 0, "max": 100}


@pytest.mark.parametrize("key", ["values", "key", "value"])
def test_entity_key_that_templates_could_not_see_is_refused(key):
    with pytest.raises(DeviceSchemaError, match=f"entity '{key}' in 'holding:' needs another key"):
        parse_device(doc(**{key: {"address": 1, "ha": {"platform": "sensor"}}}), "t.yaml")
    # a template entity is no variable, so it may have the name
    data = {
        **DEVICE,
        "holding": {"t": {"address": 0, "internal": True}},
        "template": {key: {"state": "{{ t }}", "ha": {"platform": "sensor"}}},
    }
    assert parse_device(data, "t.yaml").templates[0].key == key


SENSOR = {"platform": "sensor"}


def test_groups_of_an_internal_entity_make_no_group():
    dev = parse_device(
        doc(
            raw={"address": 1, "internal": True, "groups": ["service"]},
            shown={"address": 2, "ha": SENSOR},
        ),
        "t.yaml",
    )
    assert dev.group_names == ()  # no switch for a group without entities
    assert dev.entities[0].groups == ()
    # the tags are still checked
    with pytest.raises(DeviceSchemaError, match="groups"):
        parse_device(doc(raw={"address": 1, "internal": True, "groups": "x y"},
                         shown={"address": 2, "ha": SENSOR}), "t.yaml")
    # and a group only an internal entity has cannot be a default
    with pytest.raises(DeviceSchemaError, match="default_groups"):
        parse_device(
            {"device": {**DEVICE["device"], "default_groups": ["service"]},
             "holding": {"raw": {"address": 1, "internal": True, "groups": ["service"]},
                         "shown": {"address": 2, "ha": SENSOR}}},
            "t.yaml",
        )


def test_number_on_a_coil_is_refused():
    with pytest.raises(DeviceSchemaError, match="a number needs a register, not a coil"):
        parse_device(doc("coil", x={"address": 1, "ha": NUMBER}), "t.yaml")


@pytest.mark.parametrize(
    ("holding", "match"),
    [
        (
            {"x": {"address": 1, "duplicate_as_sensor": True, "ha": NUMBER},
             "x_sensor": {"address": 2, "ha": SENSOR}},
            "entity 'x_sensor' and the sensor twin of 'x' would both be the sensor 'x_sensor'",
        ),
        (
            {"failed_reads": {"address": 1, "ha": SENSOR}},
            "entity 'failed_reads' and an entity every device has would both be the sensor",
        ),
        (
            {"reads_per_refresh": {"address": 1, "ha": SENSOR}},
            "would both be the sensor 'reads_per_refresh'",
        ),
        (
            {"read_failures": {"address": 1, "ha": {"platform": "binary_sensor"}}},
            "would both be the binary_sensor 'read_failures'",
        ),
        (
            {"show_all_entities": {"address": 1, "ha": {"platform": "switch"}}},
            "would both be the switch 'show_all_entities'",
        ),
        (
            {"group_pumps": {"address": 1, "ha": {"platform": "switch"}},
             "a": {"address": 2, "groups": ["pumps"], "ha": SENSOR}},
            "entity 'group_pumps' and the switch of the group 'pumps' would both be the switch",
        ),
    ],
)
def test_two_entities_with_one_unique_id_are_refused(holding, match):
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(doc(**holding), "t.yaml")


def test_the_basic_group_has_no_switch_to_collide_with():
    parse_device(
        doc("coil", group_basic={"address": 1, "groups": ["basic"], "ha": {"platform": "switch"}}),
        "t.yaml",
    )


def test_equal_ids_on_different_platforms_are_fine():
    dev = parse_device(
        doc(
            # the same words, but another platform or an entity that is never created
            failed_reads={"address": 1, "ha": NUMBER},
            read_failures={"address": 2, "ha": SENSOR},
            group_pumps={"address": 3, "ha": SENSOR},
            x={"address": 4, "duplicate_as_sensor": True, "ha": NUMBER},
            x_sensor={"address": 5, "internal": True},
            a={"address": 6, "groups": ["pumps"], "ha": SENSOR},
        ),
        "t.yaml",
    )
    assert len(dev.entities) == 6


@pytest.mark.parametrize(
    ("entity", "merged"),
    [
        # read as a part of the register, written as that part
        ({"type": "uint8", "ha": NUMBER}, True),
        ({"type": "int8", "ha": NUMBER}, True),
        ({"type": "bit", "ha": {"platform": "switch"}}, True),
        ({"type": "uint8", "internal": True}, True),  # may be the target of an action
        # stated: the whole register is written, 0 around the value
        ({"type": "uint8", "read_modify_write": False, "ha": NUMBER}, False),
        ({"type": "uint8", "read_modify_write": True, "ha": {"platform": "button"},
          "write_value": 1}, True),
        # never read, so there is nothing to merge into
        ({"type": "uint8", "static_value": 0, "ha": NUMBER}, False),
        ({"type": "uint8", "write_value": 1, "ha": {"platform": "button"}}, False),
        # nothing is written
        ({"type": "uint8", "ha": {"platform": "sensor"}}, False),
        # a whole register, and several values in several registers
        ({"ha": NUMBER}, False),
        ({"type": "uint8", "sum_scale": [1, 256, 65536], "ha": {"platform": "sensor"}}, False),
    ],
)
def test_narrow_type_is_merged_into_its_register(entity, merged):
    dev = parse_device(doc(x={"address": 1, **entity}), "t.yaml")
    assert dev.entities[0].read_modify_write is merged


def test_narrow_type_in_a_read_only_table_is_not_merged():
    dev = parse_device(doc("input", x={"address": 1, "type": "uint8", "internal": True}), "t.yaml")
    assert dev.entities[0].read_modify_write is False


def test_read_register_parsed():
    dev = parse_device(
        doc(x={"address": 36, "read_register": "{{ y }}",
               "ha": {"platform": "number", "min": 0, "max": 50}}),
        "t.yaml",
    )
    assert dev.entities[0].read_register == "{{ y }}"


def test_read_register_rejected_on_read_only_platform():
    with pytest.raises(DeviceSchemaError, match="read_register"):
        parse_device(
            doc(x={"address": 1, "read_register": "{{ y }}", "ha": {"platform": "sensor"}}),
            "t.yaml",
        )


def test_duplicate_as_sensor_only_for_writers():
    with pytest.raises(DeviceSchemaError, match="duplicate_as_sensor"):
        parse_device(
            doc(x={"address": 1, "duplicate_as_sensor": True, "ha": {"platform": "sensor"}}),
            "t.yaml",
        )


def test_device_section_required():
    with pytest.raises(DeviceSchemaError, match="device"):
        parse_device({"holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}}}, "t.yaml")


# --- internal entities ------------------------------------------------------------


def test_internal_entity():
    dev = parse_device(doc(x={"address": 1, "internal": True, "multiplier": 0.1}), "t.yaml")
    (e,) = dev.entities
    assert e.internal
    assert e.platform == "internal"
    assert not e.writes
    assert e.ha == {}


def test_internal_rejects_ha_block():
    with pytest.raises(DeviceSchemaError, match="internal"):
        parse_device(
            doc(x={"address": 1, "internal": True, "ha": {"platform": "sensor"}}), "t.yaml"
        )


def test_internal_rejects_platform_specific_keys():
    with pytest.raises(DeviceSchemaError, match="write_value"):
        parse_device(doc(x={"address": 1, "internal": True, "write_value": 1}), "t.yaml")


def test_template_can_target_internal_entity():
    data = {
        **DEVICE,
        "holding": {
            "target": {"address": 1, "internal": True},
            "temp": {"address": 0, "ha": {"platform": "sensor"}},
        },
        "template": {
            "c": {
                "ha": {"platform": "climate"},
                "current_temperature": "{{ temp }}",
                "set_temperature": {"entity": "target"},
            },
        },
    }
    dev = parse_device(data, "t.yaml")
    assert dev.templates[0].config["set_temperature"].entity == "target"


# --- template: section -----------------------------------------------------------


def tdoc(**templates) -> dict:
    return {
        **DEVICE,
        "holding": {
            "temp": {"address": 1, "multiplier": 0.1, "ha": {"platform": "sensor"}},
            "setpoint": {"address": 2, "ha": {"platform": "number", "min": 0, "max": 60}},
            "mode": {"address": 3, "map": {0: "Off", 1: "Auto"}, "ha": {"platform": "select"}},
        },
        "input": {"power": {"address": 10, "ha": {"platform": "sensor"}}},
        "template": templates,
    }


def test_template_sensor():
    dev = parse_device(
        tdoc(cop={"state": "{{ power / 1000 }}", "ha": {"platform": "sensor", "precision": 2}}),
        "t.yaml",
    )
    (t,) = dev.templates
    assert t.platform == "sensor"
    assert t.config["state"] == "{{ power / 1000 }}"
    assert t.ha["suggested_display_precision"] == 2


def test_template_sensor_integrate():
    dev = parse_device(
        tdoc(energy={
            "state": "{{ [power or 0, 0] | max }}",
            "integrate": "trapezoidal",
            "ha": {"platform": "sensor", "unit_of_measurement": "kWh"},
        }),
        "t.yaml",
    )
    assert dev.templates[0].config["integrate"] == "trapezoidal"


def test_template_integrate_rejects_unknown_method():
    with pytest.raises(DeviceSchemaError, match="integrate"):
        parse_device(
            tdoc(energy={
                "state": "{{ power }}",
                "integrate": "simpson",
                "ha": {"platform": "sensor"},
            }),
            "t.yaml",
        )


def test_template_integrate_requires_kwh_unit():
    def integrating(unit):
        ha = {"platform": "sensor", "unit_of_measurement": unit}
        return {**doc(p={"address": 0, "ha": {"platform": "sensor"}}),
                "template": {"e": {"ha": ha, "state": "{{ p }}", "integrate": "left"}}}

    assert parse_device(integrating("kWh"), "t.yaml").templates[0].config["integrate"]
    with pytest.raises(DeviceSchemaError, match="use the mapping form"):
        parse_device(integrating("Wh"), "t.yaml")


def test_template_integrate_mapping_form_takes_any_unit():
    def integrating(integrate, unit="L"):
        ha = {"platform": "sensor", "unit_of_measurement": unit}
        return {**doc(f={"address": 0, "ha": {"platform": "sensor"}}),
                "template": {"v": {"ha": ha, "state": "{{ f }}", "integrate": integrate}}}

    config = parse_device(
        integrating({"method": "trapezoidal", "per": "min"}), "t.yaml"
    ).templates[0].config
    assert config["integrate"] == "trapezoidal"
    assert config["integrate_divisor"] == 60
    # the shorthand stays watts -> kWh
    shorthand = parse_device(integrating("left", "kWh"), "t.yaml").templates[0].config
    assert shorthand["integrate_divisor"] == 3_600_000
    for bad, match in (
        ({"method": "left"}, "integrate.per"),
        ({"method": "left", "per": "week"}, "integrate.per"),
        ({"method": "simpson", "per": "h"}, "method must be one of"),
        ({"method": "left", "per": "h", "prefix": "k"}, "unknown keys"),
    ):
        with pytest.raises(DeviceSchemaError, match=match):
            parse_device(integrating(bad), "t.yaml")


def test_write_always_only_where_writes_could_be_skipped():
    number = {"address": 0, "ha": {"platform": "number", "min": 0, "max": 9}}
    dev = parse_device(doc(n={**number, "write_always": True}), "t.yaml")
    assert dev.entities[0].write_always
    assert not dev.entities[0].skips_unchanged_writes
    internal = parse_device(doc(i={"address": 0, "internal": True, "write_always": True}), "t.yaml")
    assert internal.entities[0].write_always  # template actions may write it
    for section, entity in (
        ("holding", {"address": 0, "write_always": True, "ha": {"platform": "sensor"}}),
        ("holding", {"address": 0, "write_always": True, "write_value": 1,
                     "ha": {"platform": "button"}}),
        ("holding", {**number, "write_always": True, "static_value": 1}),
        ("holding", {**number, "write_always": True, "read_register": "{{ 1 }}"}),
        ("input", {"address": 0, "internal": True, "write_always": True}),
    ):
        with pytest.raises(DeviceSchemaError, match="write_always"):
            parse_device(doc(section, x=entity), "t.yaml")


def test_template_integrate_is_sensor_only():
    with pytest.raises(DeviceSchemaError, match="unknown binary_sensor template keys"):
        parse_device(
            tdoc(x={
                "state": "{{ power > 0 }}",
                "integrate": "trapezoidal",
                "ha": {"platform": "binary_sensor"},
            }),
            "t.yaml",
        )


def test_template_requires_state():
    with pytest.raises(DeviceSchemaError, match="state"):
        parse_device(tdoc(x={"ha": {"platform": "sensor"}}), "t.yaml")


def test_template_key_collision():
    with pytest.raises(DeviceSchemaError, match="collides"):
        parse_device(tdoc(temp={"state": "{{ 1 }}", "ha": {"platform": "sensor"}}), "t.yaml")


def test_template_platform_restricted():
    with pytest.raises(DeviceSchemaError, match="template platform"):
        parse_device(tdoc(x={"state": "{{ 1 }}", "ha": {"platform": "button"}}), "t.yaml")


def test_climate_template_full():
    dev = parse_device(
        tdoc(hot_water={
            "ha": {"platform": "climate", "name": "Hot water"},
            "current_temperature": "{{ temp }}",
            "target_temperature": "{{ setpoint }}",
            "hvac_mode": "{{ 'heat' if mode == 'Auto' else 'off' }}",
            "min_temp": 30,
            "max_temp": 60,
            "temp_step": 0.5,
            "set_temperature": {"entity": "setpoint"},
            "set_hvac_mode": {"entity": "mode", "map": {"heat": "Auto", "off": "Off"}},
        }),
        "t.yaml",
    )
    (t,) = dev.templates
    assert t.platform == "climate"
    assert t.config["set_temperature"].entity == "setpoint"
    assert t.config["set_hvac_mode"].value_map == {"heat": "Auto", "off": "Off"}
    assert t.config["hvac_modes"] == ["heat", "off"]  # derived from the map


def test_climate_action_must_target_writable_table():
    with pytest.raises(DeviceSchemaError, match="read-only"):
        parse_device(
            tdoc(c={
                "ha": {"platform": "climate"},
                "set_temperature": {"entity": "power"},  # input table
            }),
            "t.yaml",
        )


def test_climate_action_unknown_entity():
    with pytest.raises(DeviceSchemaError, match="unknown entity"):
        parse_device(
            tdoc(c={"ha": {"platform": "climate"}, "set_temperature": {"entity": "nope"}}),
            "t.yaml",
        )


def test_climate_invalid_hvac_mode():
    with pytest.raises(DeviceSchemaError, match="hvac_modes"):
        parse_device(
            tdoc(c={"ha": {"platform": "climate"}, "hvac_modes": ["warp_drive"]}),
            "t.yaml",
        )


def test_switch_template_requires_both_actions():
    with pytest.raises(DeviceSchemaError, match="turn_off"):
        parse_device(
            tdoc(s={
                "ha": {"platform": "switch"},
                "state": "{{ temp > 0 }}",
                "turn_on": {"entity": "setpoint", "value": 1},
            }),
            "t.yaml",
        )


def test_fixed_action_requires_value():
    with pytest.raises(DeviceSchemaError, match="needs a 'value'"):
        parse_device(
            tdoc(s={
                "ha": {"platform": "switch"},
                "state": "{{ temp > 0 }}",
                "turn_on": {"entity": "setpoint"},
                "turn_off": {"entity": "setpoint", "value": 0},
            }),
            "t.yaml",
        )


def test_value_action_rejects_map():
    with pytest.raises(DeviceSchemaError, match="unknown keys"):
        parse_device(
            tdoc(n={
                "ha": {"platform": "number", "min": 0, "max": 100},
                "state": "{{ temp }}",
                "set_value": {"entity": "setpoint", "map": {"a": 1}},
            }),
            "t.yaml",
        )


def test_select_template_options_from_target_map():
    dev = parse_device(
        tdoc(s={
            "ha": {"platform": "select"},
            "state": "{{ mode }}",
            "select_option": {"entity": "mode"},
        }),
        "t.yaml",
    )
    assert dev.templates[0].config["options"] == ["Off", "Auto"]


def test_select_template_without_option_source():
    with pytest.raises(DeviceSchemaError, match="options"):
        parse_device(
            tdoc(s={
                "ha": {"platform": "select"},
                "state": "{{ setpoint }}",
                "select_option": {"entity": "setpoint"},  # no map anywhere
            }),
            "t.yaml",
        )


def test_cover_template_needs_state_or_position():
    with pytest.raises(DeviceSchemaError, match="is_closed"):
        parse_device(
            tdoc(c={
                "ha": {"platform": "cover"},
                "open_cover": {"entity": "setpoint", "value": 1},
            }),
            "t.yaml",
        )


def test_fan_preset_needs_modes():
    with pytest.raises(DeviceSchemaError, match="preset_modes"):
        parse_device(
            tdoc(f={
                "ha": {"platform": "fan"},
                "state": "{{ temp > 0 }}",
                "preset_mode": "{{ mode }}",
                "turn_on": {"entity": "setpoint", "value": 1},
                "turn_off": {"entity": "setpoint", "value": 0},
            }),
            "t.yaml",
        )


def test_template_number_requires_min_max():
    with pytest.raises(DeviceSchemaError, match=r"ha\.min"):
        parse_device(
            tdoc(n={
                "ha": {"platform": "number"},
                "state": "{{ temp }}",
                "set_value": {"entity": "setpoint"},
            }),
            "t.yaml",
        )


def test_unknown_template_key_lists_valid():
    with pytest.raises(DeviceSchemaError, match="set_percentage"):
        parse_device(
            tdoc(f={
                "ha": {"platform": "fan"},
                "state": "{{ temp > 0 }}",
                "set_speed": {"entity": "setpoint"},
                "turn_on": {"entity": "setpoint", "value": 1},
                "turn_off": {"entity": "setpoint", "value": 0},
            }),
            "t.yaml",
        )


# --- error branches, exhaustively -------------------------------------------------

VALID_SENSOR = {"address": 0, "ha": {"platform": "sensor"}}

ERROR_CASES = [
    ("not_mapping", [], "YAML mapping"),
    ("unknown_top_level", {**DEVICE, "holdings": {}}, "unknown top-level keys"),
    ("device_missing", {"holding": {"x": VALID_SENSOR}}, "missing 'device:'"),
    ("manufacturer_missing", {"device": {"model": "X"}}, "device.manufacturer"),
    (
        "unknown_device_key",
        {"device": {"manufacturer": "A", "model": "X", "foo": 1}},
        "unknown device keys",
    ),
    (
        "bad_device_scan_interval",
        {"device": {"manufacturer": "A", "model": "X", "scan_interval": 0}},
        "device.scan_interval",
    ),
    (
        "bad_max_register_read",
        {"device": {"manufacturer": "A", "model": "X", "max_register_read": 0}},
        "device.max_register_read",
    ),
    (
        "bad_device_modbus_id",
        {"device": {"manufacturer": "A", "model": "X", "modbus_id": 256}},
        "device.modbus_id",
    ),
    (
        "reference_of_the_wrong_kind",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": "abc", "ha": {"platform": "sensor"}}}},
        "'reference' must be an integer",
    ),
    (
        "reference_true_is_not_an_integer",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": True, "ha": {"platform": "sensor"}}}},
        "'reference' must be an integer",
    ),
    (
        "reference_too_large_for_the_type",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": 70000, "ha": {"platform": "sensor"}}}},
        "'reference' value 70000 does not fit uint16",
    ),
    (
        "reference_negative_for_an_unsigned_type",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": [1, -1], "ha": {"platform": "sensor"}}}},
        "'reference' value -1 does not fit uint16",
    ),
    (
        "reference_too_large_for_the_mask",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "mask": 0x0F, "reference": 16,
                           "ha": {"platform": "sensor"}}}},
        "'reference' value 16 does not fit mask 0xf",
    ),
    (
        "reference_text_longer_than_the_registers",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "type": "string", "count": 2, "reference": "ABCDEFGH",
                           "ha": {"platform": "sensor"}}}},
        "is longer than the 4 characters",
    ),
    (
        "reference_out_of_range_for_the_float",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "type": "float32", "reference": 1e40,
                           "ha": {"platform": "sensor"}}}},
        "'reference' value 1e\\+40 is out of range for float32",
    ),
    (
        "reference_text_for_a_string",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "type": "string", "count": 2, "reference": 5,
                           "ha": {"platform": "sensor"}}}},
        "'reference' must be a text",
    ),
    (
        "reference_number_for_a_float",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "type": "float32", "reference": "1.5",
                           "ha": {"platform": "sensor"}}}},
        "'reference' must be a number",
    ),
    (
        "reference_boolean_for_a_coil",
        {"device": {"manufacturer": "A", "model": "X"},
         "coil": {"x": {"address": 1, "reference": 1, "ha": {"platform": "binary_sensor"}}}},
        "'reference' must be true or false",
    ),
    (
        "reference_empty_list",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": [], "ha": {"platform": "sensor"}}}},
        "'reference' must be a value or a non-empty list",
    ),
    (
        "reference_on_a_time",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "type": "time", "reference": 5,
                           "ha": {"platform": "time"}}}},
        "'reference' is not valid for a time",
    ),
    (
        "reference_on_a_register_that_is_not_read",
        {"device": {"manufacturer": "A", "model": "X"},
         "holding": {"x": {"address": 1, "reference": 5, "write_value": 1,
                           "ha": {"platform": "button"}}}},
        "'reference' needs a register that is read",
    ),
    (
        "bad_connection_modbus_id",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"modbus_id": 256}}},
        "device.connection.modbus_id",
    ),
    (
        "modbus_id_given_twice",
        {"device": {"manufacturer": "A", "model": "X", "modbus_id": 1,
                    "connection": {"modbus_id": 1}}},
        "modbus_id is given twice",
    ),
    (
        "connection_not_a_mapping",
        {"device": {"manufacturer": "A", "model": "X", "connection": [1]}},
        "device.connection must be a mapping",
    ),
    (
        "unknown_connection_key",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"databits": 8}}},
        "unknown device.connection keys",
    ),
    (
        "bad_connection_port",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"port": 0}}},
        "device.connection.port",
    ),
    (
        "bad_connection_baudrate",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"baudrate": "9600"}}},
        "device.connection.baudrate",
    ),
    (
        "bad_connection_bytesize",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"bytesize": 9}}},
        "device.connection.bytesize",
    ),
    (
        "bad_connection_stopbits",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"stopbits": 3}}},
        "device.connection.stopbits",
    ),
    (
        "bad_connection_parity",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"parity": "X"}}},
        "device.connection.parity",
    ),
    (
        "bad_connection_protocol",
        {"device": {"manufacturer": "A", "model": "X", "connection": {"protocol": "udp"}}},
        "device.connection.protocol",
    ),
    (
        "untested_not_a_boolean",
        {"device": {"manufacturer": "A", "model": "X", "untested": "yes"}},
        "device.untested",
    ),
    (
        "bad_device_prefix",
        {"device": {"manufacturer": "A", "model": "X", "prefix": ""}},
        "device.prefix",
    ),
    ("section_not_mapping", {**DEVICE, "holding": []}, "must be a mapping of entity"),
    (
        "template_not_mapping",
        {**DEVICE, "holding": {"x": VALID_SENSOR}, "template": [1]},
        "'template:' must be a mapping",
    ),
    (
        "template_collides",
        {
            **DEVICE,
            "holding": {"x": VALID_SENSOR},
            "template": {"x": {"state": "{{ 1 }}", "ha": {"platform": "sensor"}}},
        },
        "collides with an entity",
    ),
    ("entity_not_mapping", doc(x=5), "entity must be a mapping"),
    (
        "internal_with_ha",
        doc(x={"address": 0, "internal": True, "ha": {"platform": "sensor"}}),
        "must not have an 'ha:' block",
    ),
    (
        "internal_with_on",
        doc(x={"address": 0, "internal": True, "on_value": 1}),
        "not valid for internal",
    ),
    (
        "internal_with_mirror",
        doc(x={"address": 0, "internal": True, "duplicate_as_sensor": True}),
        "not valid for internal",
    ),
    ("internal_not_bool", doc(x={"address": 0, "internal": "yes"}), "true or false"),
    ("address_missing", doc(x={"ha": {"platform": "sensor"}}), "'address' is required"),
    (
        "address_out_of_range",
        doc(x={"address": 70000, "ha": {"platform": "sensor"}}),
        "address must be an integer",
    ),
    (
        "sum_scale_not_list",
        doc(x={"address": 0, "sum_scale": 5, "ha": {"platform": "sensor"}}),
        "sum_scale must be a non-empty list",
    ),
    (
        "bit_table_with_type",
        doc("coil", x={"address": 0, "type": "uint16", "ha": {"platform": "switch"}}),
        "not valid for a coil",
    ),
    (
        "bit_table_with_multiplier",
        doc("coil", x={"address": 0, "multiplier": 2, "ha": {"platform": "switch"}}),
        "'multiplier' is not valid for a coil",
    ),
    (
        "unknown_type",
        doc(x={"address": 0, "type": "uint24", "ha": {"platform": "sensor"}}),
        "unknown type",
    ),
    (
        "type_not_a_string",
        doc(x={"address": 0, "type": 16, "ha": {"platform": "sensor"}}),
        "unknown type",
    ),
    (
        "unknown_swap",
        doc(x={"address": 0, "swap": "nibble", "ha": {"platform": "sensor"}}),
        "unknown swap",
    ),
    (
        "mask_on_float",
        doc(x={"address": 0, "type": "float32", "mask": 1, "ha": {"platform": "sensor"}}),
        "'mask' requires an integer type",
    ),
    (
        "multiplier_zero",
        doc(x={"address": 0, "multiplier": 0, "ha": {"platform": "sensor"}}),
        "multiplier must not be 0",
    ),
    (
        "multiplier_nan",
        doc(x={"address": 0, "multiplier": float("nan"), "ha": {"platform": "sensor"}}),
        "multiplier must be a number",
    ),
    (
        "sum_scale_inf",
        doc(x={"address": 0, "sum_scale": [1, float("inf")], "ha": {"platform": "sensor"}}),
        "sum_scale must be a non-empty list of numbers",
    ),
    (
        # NaN compares false against both bounds, so only the finiteness check
        # stops it from passing a range test
        "device_timeout_nan",
        {"device": {"manufacturer": "Acme", "model": "X1", "timeout": float("nan")},
         "holding": {"x": {"address": 0, "ha": {"platform": "sensor"}}}},
        "device.timeout must be a number",
    ),
    (
        "string_with_conversion",
        doc(x={"address": 0, "type": "string", "count": 2, "multiplier": 2,
               "ha": {"platform": "sensor"}}),
        "string cannot be combined",
    ),
    (
        "float_with_flags",
        doc(x={"address": 0, "type": "float32", "flags": {0: "A"},
               "ha": {"platform": "sensor"}}),
        "floats cannot be combined",
    ),
    (
        "map_and_flags",
        doc(x={"address": 0, "map": {0: "a"}, "flags": {0: "A"},
               "ha": {"platform": "sensor"}}),
        "mutually exclusive",
    ),
    (
        "map_with_multiplier",
        doc(x={"address": 0, "map": {0: "a"}, "multiplier": 2,
               "ha": {"platform": "sensor"}}),
        "cannot be combined with multiplier",
    ),
    (
        "rmw_without_mask",
        doc(x={"address": 0, "read_modify_write": True,
               "ha": {"platform": "number", "min": 0, "max": 1}}),
        "requires a 'mask'",
    ),
    (
        "max_change_negative",
        doc(x={"address": 0, "max_change": -1, "ha": {"platform": "sensor"}}),
        "max_change must be >= 0",
    ),
    (
        "bad_entity_scan_interval",
        doc(x={"address": 0, "scan_interval": 0, "ha": {"platform": "sensor"}}),
        "scan_interval must be an integer",
    ),
    (
        "on_not_int",
        doc(x={"address": 0, "on_value": "x", "ha": {"platform": "switch"}}),
        "'on_value' must be an integer or boolean",
    ),
    (
        "write_value_bad_type",
        doc(x={"address": 0, "write_value": {"a": 1}, "ha": {"platform": "button"}}),
        "write_value must be a number",
    ),
    (
        "string_without_count",
        doc(x={"address": 0, "type": "string", "ha": {"platform": "sensor"}}),
        "strings require 'count'",
    ),
    (
        "string_with_sum_scale",
        doc(x={"address": 0, "type": "string", "count": 2, "sum_scale": [1, 2],
               "ha": {"platform": "sensor"}}),
        "sum_scale is not valid for strings",
    ),
    (
        "sum_scale_count_conflict",
        doc(x={"address": 0, "count": 3, "sum_scale": [1, 2],
               "ha": {"platform": "sensor"}}),
        "contradicts sum_scale",
    ),
    (
        "count_contradicts_type",
        doc(x={"address": 0, "type": "uint32", "count": 3, "ha": {"platform": "sensor"}}),
        "contradicts type",
    ),
    (
        "map_bad_key",
        doc(x={"address": 0, "map": {"a": "x"}, "ha": {"platform": "sensor"}}),
        "keys must be integers",
    ),
    (
        "flags_key_out_of_range",
        doc(x={"address": 0, "flags": {17: "x"}, "ha": {"platform": "sensor"}}),
        "out of range",
    ),
    (
        "map_not_dict",
        doc(x={"address": 0, "map": 5, "ha": {"platform": "sensor"}}),
        "'map' must be a non-empty mapping",
    ),
    (
        "bad_entity_category",
        doc(x={"address": 0, "ha": {"platform": "sensor", "entity_category": "diagnostics"}}),
        "is invalid",
    ),
    (
        "bad_device_class",
        doc(x={"address": 0, "ha": {"platform": "sensor", "device_class": "warmth"}}),
        "is invalid",
    ),
    (
        "button_without_write_value",
        doc(x={"address": 0, "ha": {"platform": "button"}}),
        "buttons require 'write_value'",
    ),
    (
        "write_value_on_sensor",
        doc(x={"address": 0, "write_value": 1, "ha": {"platform": "sensor"}}),
        "only valid for buttons",
    ),
    (
        "select_without_map",
        doc(x={"address": 0, "ha": {"platform": "select"}}),
        "selects require 'map'",
    ),
    (
        "select_map_not_unique",
        doc(x={"address": 0, "map": {0: "a", 1: "a"}, "ha": {"platform": "select"}}),
        "several values the same label",
    ),
    (
        "config_category_on_a_sensor",
        doc(x={"address": 0, "ha": {"platform": "sensor", "entity_category": "config"}}),
        "a sensor only shows a value, so it cannot be 'config'",
    ),
    (
        "config_category_on_a_binary_sensor",
        doc(x={"address": 0, "ha": {"platform": "binary_sensor", "entity_category": "config"}}),
        "a binary_sensor only shows a value",
    ),
    (
        "writable_sum_scale_of_a_signed_type",
        doc(x={"address": 0, "type": "int16", "sum_scale": [1, 65536],
               "ha": {"platform": "number", "min": 0, "max": 9}}),
        "this number cannot be written: a 'sum_scale' write needs an unsigned integer type",
    ),
    (
        "writable_sum_scale_with_a_fraction",
        doc(x={"address": 0, "sum_scale": [0.1, 6553.6],
               "ha": {"platform": "number", "min": 0, "max": 9}}),
        "needs positive whole-number scales",
    ),
    (
        "text_without_string",
        doc(x={"address": 0, "ha": {"platform": "text"}}),
        "require type 'string'",
    ),
    (
        "number_without_min_max",
        doc(x={"address": 0, "ha": {"platform": "number"}}),
        "numbers require ha.min and ha.max",
    ),
    (
        "number_with_map",
        doc(x={"address": 0, "map": {0: "a"},
               "ha": {"platform": "number", "min": 0, "max": 1}}),
        "numbers cannot use map/flags",
    ),
    (
        "switch_with_string",
        doc(x={"address": 0, "type": "string", "count": 1, "ha": {"platform": "switch"}}),
        "plain numeric or bit value",
    ),
    (
        "on_off_on_sensor",
        doc(x={"address": 0, "on_value": 1, "ha": {"platform": "sensor"}}),
        "only valid for switch, binary_sensor, and valve",
    ),
    (
        "on_off_on_position_valve",
        doc(x={"address": 0, "on_value": 1,
               "ha": {"platform": "valve", "reports_position": True}}),
        "only for binary valves",
    ),
    (
        "position_valve_on_coil",
        doc("coil", x={"address": 0,
                       "ha": {"platform": "valve", "reports_position": True}}),
        "needs a register",
    ),
    (
        "position_valve_with_map",
        doc(x={"address": 0, "map": {0: "shut"},
               "ha": {"platform": "valve", "reports_position": True}}),
        "plain numeric value",
    ),
    (
        "binary_valve_with_map",
        doc(x={"address": 0, "map": {0: "shut"}, "ha": {"platform": "valve"}}),
        "plain numeric or bit value",
    ),
    (
        "flags_on_button",
        doc(x={"address": 0, "write_value": 1, "flags": {0: "A"},
               "ha": {"platform": "button"}}),
        "only valid for sensors",
    ),
    (
        "mirror_on_sensor",
        doc(x={"address": 0, "duplicate_as_sensor": True, "ha": {"platform": "sensor"}}),
        "only makes sense for writable",
    ),
    (
        "write_on_read_only_table",
        doc("input", x={"address": 0, "ha": {"platform": "number", "min": 0, "max": 1}}),
        "read-only",
    ),
    # YAML shapes no specific check anticipates must still fail as a device-file
    # error (the config flow and setup only handle DeviceSchemaError).
    (
        "unknown_keys_of_mixed_types",
        {**DEVICE, True: 1, "foo": 2, "holding": {"x": VALID_SENSOR}},
        "unknown top-level keys",
    ),
    (
        "unknown_entity_keys_of_mixed_types",
        doc(x={**VALID_SENSOR, 5: 1, "zz": 2}),
        "unknown keys",
    ),
    (
        "list_where_a_platform_belongs",
        doc(x={"address": 0, "ha": {"platform": ["sensor"]}}),
        "malformed device file",
    ),
    (
        "list_where_a_name_belongs",
        doc(x={"address": 0, "ha": {"platform": "sensor", "name": ["a"]}}),
        "ha.name must be a text",
    ),
]


@pytest.mark.parametrize("data,match", [c[1:] for c in ERROR_CASES], ids=[c[0] for c in ERROR_CASES])
def test_error_branches(data, match):
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


TEMPLATE_ERROR_CASES = [
    (
        "bad_platform",
        {"x": {"state": "{{ 1 }}", "ha": {"platform": "vacuum"}}},
        "template platform must be one of",
    ),
    (
        "not_mapping",
        {"x": 5},
        "template entry must be a mapping",
    ),
    (
        "no_ha",
        {"x": {"state": "{{ 1 }}"}},
        "'ha:' block with a 'platform:'",
    ),
    (
        "unknown_keys",
        {"x": {"state": "{{ 1 }}", "wobble": 1, "ha": {"platform": "sensor"}}},
        "unknown sensor template keys",
    ),
    (
        "state_not_string",
        {"x": {"state": 5, "ha": {"platform": "sensor"}}},
        "must be a template string",
    ),
    (
        "missing_state",
        {"x": {"ha": {"platform": "sensor"}}},
        "'state' \\(a template string\\) is required",
    ),
    (
        "missing_action",
        {"x": {"state": "{{ 1 }}", "ha": {"platform": "switch"}}},
        "'turn_on' action is required",
    ),
    (
        "action_not_mapping",
        {"x": {"state": "{{ 1 }}", "turn_on": 5, "turn_off": {"entity": "t", "value": 0},
               "ha": {"platform": "switch"}}},
        "must be a mapping with an 'entity' key",
    ),
    (
        "action_unknown_keys",
        {"x": {"state": "{{ 1 }}", "turn_on": {"entity": "t", "value": 1, "foo": 2},
               "turn_off": {"entity": "t", "value": 0}, "ha": {"platform": "switch"}}},
        "unknown keys",
    ),
    (
        "action_unknown_entity",
        {"x": {"state": "{{ 1 }}", "turn_on": {"entity": "ghost", "value": 1},
               "turn_off": {"entity": "t", "value": 0}, "ha": {"platform": "switch"}}},
        "references unknown entity",
    ),
    (
        "action_read_only_target",
        {"x": {"state": "{{ 1 }}", "turn_on": {"entity": "ro", "value": 1},
               "turn_off": {"entity": "t", "value": 0}, "ha": {"platform": "switch"}}},
        "read-only 'input:' section",
    ),
    (
        "fixed_without_value",
        {"x": {"state": "{{ 1 }}", "turn_on": {"entity": "t"},
               "turn_off": {"entity": "t", "value": 0}, "ha": {"platform": "switch"}}},
        "needs a 'value'",
    ),
    (
        "mapped_map_empty",
        {"x": {"state": "{{ 1 }}", "select_option": {"entity": "t", "map": {}},
               "ha": {"platform": "select"}}},
        "must be a non-empty mapping",
    ),
    (
        "select_options_underivable",
        {"x": {"state": "{{ 1 }}", "select_option": {"entity": "t"},
               "ha": {"platform": "select"}}},
        "cannot determine the options",
    ),
    (
        "select_options_not_list",
        {"x": {"state": "{{ 1 }}", "options": 5, "select_option": {"entity": "t"},
               "ha": {"platform": "select"}}},
        "must be a non-empty list",
    ),
    (
        "climate_bad_hvac_mode",
        {"x": {"current_temperature": "{{ 1 }}", "hvac_modes": ["banana"],
               "ha": {"platform": "climate"}}},
        "is invalid",
    ),
    (
        "climate_bad_unit",
        {"x": {"current_temperature": "{{ 1 }}", "temperature_unit": "X",
               "ha": {"platform": "climate"}}},
        "is invalid",
    ),
    (
        "climate_mode_without_modes",
        {"x": {"current_temperature": "{{ 1 }}", "set_hvac_mode": {"entity": "t"},
               "ha": {"platform": "climate"}}},
        "needs 'hvac_modes'",
    ),
    (
        "fan_preset_without_modes",
        {"x": {"state": "{{ 1 }}", "preset_mode": "{{ 'eco' }}",
               "turn_on": {"entity": "t", "value": 1},
               "turn_off": {"entity": "t", "value": 0}, "ha": {"platform": "fan"}}},
        "fan presets need",
    ),
    (
        "cover_without_state",
        {"x": {"open_cover": {"entity": "t", "value": 1}, "ha": {"platform": "cover"}}},
        "covers need an 'is_closed' or 'position'",
    ),
    (
        "number_without_min_max",
        {"x": {"state": "{{ 1 }}", "set_value": {"entity": "t"},
               "ha": {"platform": "number"}}},
        "template numbers require ha.min and ha.max",
    ),
    (
        "switch_target_unknown_key",
        {"x": {"set_temperature": {"by": "{{ 1 }}", "cases": {"A": {"entity": "t"}},
                                   "bogus": 1}, "ha": {"platform": "climate"}}},
        "unknown keys",
    ),
    (
        "switch_target_empty_cases",
        {"x": {"set_temperature": {"by": "{{ 1 }}", "cases": {}},
               "ha": {"platform": "climate"}}},
        "non-empty",
    ),
    (
        "switch_target_missing_selector",
        {"x": {"set_temperature": {"cases": {"A": {"entity": "t"}}},
               "ha": {"platform": "climate"}}},
        "template string",
    ),
    (
        "switch_target_case_read_only",
        {"x": {"set_temperature": {"by": "{{ 1 }}", "cases": {"A": {"entity": "ro"}}},
               "ha": {"platform": "climate"}}},
        "read-only",
    ),
]


@pytest.mark.parametrize(
    ("holding", "template", "match"),
    [
        (  # the mode name itself would be written to a number register
            {"t": {"address": 0, "internal": True}},
            {"x": {"hvac_mode": "{{ 'heat' }}", "hvac_modes": ["heat", "off"],
                   "set_hvac_mode": {"entity": "t"}, "ha": {"platform": "climate"}}},
            "'set_hvac_mode: 'heat'': 'heat' is a string, but 't' expects a number",
        ),
        (  # ... or to a register whose map has no such label
            {"t": {"address": 0, "internal": True, "map": {0: "Aus", 1: "Heizen"}}},
            {"x": {"hvac_mode": "{{ 'heat' }}", "hvac_modes": ["heat", "off"],
                   "set_hvac_mode": {"entity": "t"}, "ha": {"platform": "climate"}}},
            "'heat' is not one of the map labels of 't'",
        ),
        (
            {"t": {"address": 0, "internal": True}},
            {"x": {"state": "{{ t }}", "turn_on": {"entity": "t", "value": 1},
                   "turn_off": {"entity": "t", "value": 0},
                   "preset_modes": ["eco"], "set_preset_mode": {"entity": "t"},
                   "ha": {"platform": "fan"}}},
            "'set_preset_mode: 'eco'': 'eco' is a string",
        ),
        (  # a payload that is no value at all
            {"t": {"address": 0, "internal": True}},
            {"x": {"hvac_mode": "{{ 'heat' }}",
                   "set_hvac_mode": {"entity": "t", "map": {"heat": [1, 2], "off": 0}},
                   "ha": {"platform": "climate"}}},
            r"\[1, 2\] cannot be written",
        ),
        (  # two values with one label: the label names neither
            {"t": {"address": 0, "internal": True, "map": {0: "a", 1: "a"}}},
            {"x": {"state": "{{ t }}", "select_option": {"entity": "t"},
                   "ha": {"platform": "select"}}},
            "targets 't', which cannot be written: its 'map' gives several values the same label",
        ),
        (
            {"t": {"address": 0, "internal": True, "type": "int16", "sum_scale": [1, 65536]}},
            {"x": {"state": "{{ t }}", "set_value": {"entity": "t"},
                   "ha": {"platform": "number", "min": 0, "max": 9}}},
            "which cannot be written: a 'sum_scale' write needs an unsigned integer type",
        ),
    ],
)
def test_action_that_could_only_fail_when_used_is_refused(holding, template, match):
    data = {**DEVICE, "holding": holding, "template": template}
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


def test_action_values_that_can_be_written_load():
    data = {
        **DEVICE,
        "holding": {
            "mode": {"address": 0, "internal": True, "map": {0: "off", 1: "heat"}},
            "raw": {"address": 1, "internal": True},
            # read-only use of a map with a repeated label is fine
            "status": {"address": 2, "map": {0: "idle", 1: "idle", 2: "run"},
                       "ha": {"platform": "sensor"}},
        },
        "template": {
            "direct": {"hvac_mode": "{{ mode }}", "hvac_modes": ["heat", "off"],
                       "set_hvac_mode": {"entity": "mode"}, "ha": {"platform": "climate"}},
            # a map may cover a part of the modes: the rest is refused when chosen
            "partial": {"hvac_mode": "{{ 'heat' }}", "hvac_modes": ["heat", "off", "cool"],
                        "set_hvac_mode": {"entity": "raw", "map": {"heat": 1, "off": 0}},
                        "ha": {"platform": "climate"}},
        },
    }
    assert len(parse_device(data, "t.yaml").templates) == 2


@pytest.mark.parametrize(
    "template,match",
    [c[1:] for c in TEMPLATE_ERROR_CASES],
    ids=[c[0] for c in TEMPLATE_ERROR_CASES],
)
def test_template_error_branches(template, match):
    data = {
        **DEVICE,
        "holding": {"t": {"address": 0, "ha": {"platform": "sensor"}}},
        "input": {"ro": {"address": 1, "ha": {"platform": "sensor"}}},
        "template": template,
    }
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


def test_switch_target_parses_cases():
    dev = parse_device(
        tdoc(klima={
            "ha": {"platform": "climate"},
            "target_temperature": "{{ setpoint }}",
            "set_temperature": {
                "by": "{{ mode }}",
                "cases": {"Auto": {"entity": "setpoint"}, "Off": {"entity": "temp"}},
            },
        }),
        "t.yaml",
    )
    (t,) = dev.templates
    st = t.config["set_temperature"]
    assert isinstance(st, SwitchTarget)
    assert st.selector == "{{ mode }}"
    assert set(st.cases) == {"Auto", "Off"}
    assert st.cases["Auto"].entity == "setpoint"


def test_static_value_parses():
    dev = parse_device(
        doc(pc={
            "address": 124, "static_value": "Off", "write_multiple": True,
            "map": {0: "Off", 1: "On"}, "ha": {"platform": "select"},
        }),
        "t.yaml",
    )
    e = dev.entities[0]
    assert e.static_value == "Off" and e.write_multiple and e.optimistic_default is None


def test_optimistic_default_parses():
    dev = parse_device(
        doc(pc={
            "address": 50, "optimistic_default": "Off",
            "map": {0: "Off", 1: "On"}, "ha": {"platform": "select"},
        }),
        "t.yaml",
    )
    e = dev.entities[0]
    assert e.optimistic_default == "Off" and e.static_value is None


@pytest.mark.parametrize("key", ["static_value", "optimistic_default"])
def test_write_only_default_requires_writable_platform(key):
    with pytest.raises(DeviceSchemaError, match=key):
        parse_device(doc(x={"address": 1, key: "x", "ha": {"platform": "sensor"}}), "t.yaml")


@pytest.mark.parametrize("key", ["static_value", "optimistic_default"])
def test_write_only_default_conflicts_with_read_register(key):
    with pytest.raises(DeviceSchemaError, match="mutually exclusive"):
        parse_device(
            doc(x={
                "address": 1, key: "a", "read_register": "{{ y }}",
                "map": {0: "a", 1: "b"}, "ha": {"platform": "select"},
            }),
            "t.yaml",
        )


def test_static_value_and_optimistic_default_conflict():
    with pytest.raises(DeviceSchemaError, match="mutually exclusive"):
        parse_device(
            doc(x={
                "address": 1, "static_value": "a", "optimistic_default": "b",
                "map": {0: "a", 1: "b"}, "ha": {"platform": "select"},
            }),
            "t.yaml",
        )


@pytest.mark.parametrize("key", ["static_value", "optimistic_default"])
@pytest.mark.parametrize("seed", [0, False, "None", "unavailable", "0", "Off"])
def test_write_only_default_preserves_falsy_and_special_seeds(key, seed):
    # the marker is "value present", not "value truthy": 0 / false / "None" /
    # "unavailable" are real seeds, shown as-is, not treated as absent
    dev = parse_device(
        doc(pc={"address": 1, key: seed, "map": {0: "a", 1: "b"}, "ha": {"platform": "select"}}),
        "t.yaml",
    )
    val = getattr(dev.entities[0], key)
    assert val == seed and type(val) is type(seed)


@pytest.mark.parametrize("key", ["static_value", "optimistic_default"])
def test_write_only_default_null_rejected(key):
    # a present-but-null seed is a likely mistake (it would silently do nothing)
    with pytest.raises(DeviceSchemaError, match=key):
        parse_device(
            doc(x={"address": 1, key: None, "map": {0: "a", 1: "b"}, "ha": {"platform": "select"}}),
            "t.yaml",
        )


def test_write_multiple_rejected_on_non_writable():
    with pytest.raises(DeviceSchemaError, match="write_multiple"):
        parse_device(
            doc(x={"address": 1, "write_multiple": True, "ha": {"platform": "sensor"}}), "t.yaml"
        )


def test_confirm_delay_parses_on_writable():
    dev = parse_device(
        doc(x={"address": 1, "confirm_delay": 0.5,
               "ha": {"platform": "number", "min": 0, "max": 9}}),
        "t.yaml",
    )
    assert dev.entities[0].confirm_delay == pytest.approx(0.5)


@pytest.mark.parametrize(
    "entity",
    [
        {"address": 1, "confirm_delay": 1, "ha": {"platform": "sensor"}},
        {"address": 1, "confirm_delay": 1, "write_value": 1, "ha": {"platform": "button"}},
        {"address": 1, "confirm_delay": 1, "read_register": "{{ y }}",
         "ha": {"platform": "number", "min": 0, "max": 9}},
        {"address": 1, "confirm_delay": 1, "static_value": 0,
         "ha": {"platform": "number", "min": 0, "max": 9}},
    ],
    ids=["sensor", "button", "read_register", "static_value"],
)
def test_confirm_delay_needs_own_readback(entity):
    with pytest.raises(DeviceSchemaError, match="confirm_delay"):
        parse_device(doc(x=entity), "t.yaml")


@pytest.mark.parametrize("value", [0, -1, 11, "slow"])
def test_confirm_delay_range(value):
    with pytest.raises(DeviceSchemaError, match="confirm_delay"):
        parse_device(
            doc(x={"address": 1, "confirm_delay": value,
                   "ha": {"platform": "number", "min": 0, "max": 9}}),
            "t.yaml",
        )


def test_time_entity_parses():
    dev = parse_device(
        doc(t={"address": 104, "type": "time", "ha": {"platform": "time"}}), "t.yaml"
    )
    e = dev.entities[0]
    assert e.platform == "time" and e.type == "time" and e.count == 1


def test_time_two_register_parses():
    # SolaX EV charger form: hour in the first register, minute in the second
    dev = parse_device(
        doc(t={"address": 0x634, "type": "time", "count": 2, "ha": {"platform": "time"}}),
        "t.yaml",
    )
    e = dev.entities[0]
    assert e.type == "time" and e.count == 2


def test_time_count_over_two_rejected():
    with pytest.raises(DeviceSchemaError, match="time occupies one register"):
        parse_device(
            doc(t={"address": 1, "type": "time", "count": 3, "ha": {"platform": "time"}}),
            "t.yaml",
        )


def test_time_platform_requires_time_type():
    with pytest.raises(DeviceSchemaError, match="time entities require type"):
        parse_device(doc(t={"address": 1, "ha": {"platform": "time"}}), "t.yaml")


def test_time_type_requires_time_platform():
    with pytest.raises(DeviceSchemaError, match="only valid for the time platform"):
        parse_device(
            doc(t={"address": 1, "type": "time", "ha": {"platform": "sensor"}}), "t.yaml"
        )


def test_legacy_on_off_key_gets_pointed_hint():
    # 'on'/'off' are named on_value/off_value; unquoted on/off keys are YAML 1.1
    # booleans (the key parses as True/False), so both spellings get the hint
    for key in ("on", True):
        with pytest.raises(DeviceSchemaError, match="on_value"):
            parse_device(
                doc(x={"address": 0, key: 1, "ha": {"platform": "switch"}}), "t.yaml"
            )


def test_rectify_time_parses_on_time_entity():
    dev = parse_device(
        doc(t={"address": 1, "type": "time", "rectify_time": True, "ha": {"platform": "time"}}),
        "t.yaml",
    )
    assert dev.entities[0].rectify_time is True


def test_rectify_time_rejected_on_non_time():
    with pytest.raises(DeviceSchemaError, match="rectify_time"):
        parse_device(
            doc(x={"address": 1, "rectify_time": True, "ha": {"platform": "sensor"}}), "t.yaml"
        )


def test_internal_time_readback_allows_rectify_time():
    # a linked time's read-back mirror: internal, time-typed, byte-swapped (SolaX GEN4)
    dev = parse_device(
        doc(t={"address": 151, "type": "time", "swap": "byte", "rectify_time": True,
               "internal": True}),
        "t.yaml",
    )
    assert dev.entities[0].rectify_time is True
    assert dev.entities[0].swap == "byte"


def test_internal_rectify_time_requires_time_type():
    with pytest.raises(DeviceSchemaError, match="rectify_time"):
        parse_device(
            doc(t={"address": 151, "rectify_time": True, "internal": True}), "t.yaml"
        )


# --- entity groups -----------------------------------------------------------


def test_entity_groups_parse_and_dedup():
    dev = parse_device(
        doc(x={"address": 0, "groups": ["basic", "extra", "basic"], "ha": {"platform": "sensor"}}),
        "t.yaml",
    )
    assert dev.entities[0].groups == ("basic", "extra")


def test_all_is_an_ordinary_group_name():
    # nothing reserved about "all": a file may declare a group of that name
    dev = parse_device(
        doc(x={"address": 0, "groups": ["all"], "ha": {"platform": "sensor"}}), "t.yaml"
    )
    assert dev.entities[0].groups == ("all",)
    assert dev.group_names == ("all",)


def test_entity_without_groups_defaults_empty():
    dev = parse_device(doc(x={"address": 0, "ha": {"platform": "sensor"}}), "t.yaml")
    assert dev.entities[0].groups == ()


def test_groups_must_be_nonempty_string_list():
    with pytest.raises(DeviceSchemaError, match="non-empty list"):
        parse_device(doc(x={"address": 0, "groups": [], "ha": {"platform": "sensor"}}), "t.yaml")
    with pytest.raises(DeviceSchemaError, match="non-empty strings"):
        parse_device(doc(x={"address": 0, "groups": [1], "ha": {"platform": "sensor"}}), "t.yaml")


def test_template_groups_parse():
    data = {
        **DEVICE,
        "holding": {"x": {"address": 0, "ha": {"platform": "sensor"}}},
        "template": {
            "y": {
                "ha": {"platform": "sensor", "name": "Y"},
                "state": "{{ x }}",
                "groups": ["basic", "extra"],
            }
        },
    }
    dev = parse_device(data, "t.yaml")
    assert dev.templates[0].groups == ("basic", "extra")


def test_default_groups_parse_and_group_names():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", "default_groups": ["basic"]},
        "holding": {
            "x": {"address": 0, "groups": ["basic"], "ha": {"platform": "sensor"}},
            "y": {"address": 1, "groups": ["advanced"], "ha": {"platform": "sensor"}},
        },
    }
    dev = parse_device(data, "t.yaml")
    assert dev.default_groups == ("basic",)
    assert dev.group_names == ("basic", "advanced")  # first-seen order


def test_default_groups_unknown_group_rejected():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", "default_groups": ["nope"]},
        "holding": {"x": {"address": 0, "groups": ["basic"], "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match="name groups no entity uses"):
        parse_device(data, "t.yaml")


def test_default_groups_accepts_reserved_basic():
    # "basic" is always enabled, so it is a valid default even without any tags
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", "default_groups": ["basic"]},
        "holding": {
            "x": {"address": 0, "groups": ["advanced"], "ha": {"platform": "sensor"}}
        },
    }
    assert parse_device(data, "t.yaml").default_groups == ("basic",)


def test_default_groups_all_needs_a_declared_group():
    # "all" is not reserved: as a default it must name a declared group like any other
    data = {
        "device": {"manufacturer": "Acme", "model": "X1", "default_groups": ["all"]},
        "holding": {
            "x": {"address": 0, "groups": ["advanced"], "ha": {"platform": "sensor"}}
        },
    }
    with pytest.raises(DeviceSchemaError, match="name groups no entity uses"):
        parse_device(data, "t.yaml")


def test_group_labels_parse_and_resolve():
    data = {
        "device": {
            "manufacturer": "Acme", "model": "X1",
            "group_labels": {"pm_i1": "Parallel mode Inverter 1", "eps": "EPS"},
        },
        "holding": {
            "a": {"address": 0, "groups": ["pm_i1"], "ha": {"platform": "sensor"}},
            "b": {"address": 1, "groups": ["eps"], "ha": {"platform": "sensor"}},
            "c": {"address": 2, "groups": ["advanced"], "ha": {"platform": "sensor"}},
        },
    }
    dev = parse_device(data, "t.yaml")
    assert dev.group_label("pm_i1") == "Parallel mode Inverter 1"  # override
    assert dev.group_label("eps") == "EPS"                          # override
    assert dev.group_label("advanced") == "Advanced"                # derived fallback


def test_derive_name_preserves_inner_case():
    """The shared display-name default: first letter up, underscores to spaces,
    the rest of the key keeps its case (entity names and group labels alike)."""
    assert derive_name("parallel_mode") == "Parallel mode"
    assert derive_name("CO2_level") == "CO2 level"
    assert derive_name("AcChargeEnable") == "AcChargeEnable"


def test_duplicate_display_names_rejected():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1"},
        "holding": {
            "a": {"address": 0, "ha": {"platform": "sensor", "name": "Power"}},
            "b": {"address": 1, "ha": {"platform": "sensor", "name": "Power"}},
        },
    }
    with pytest.raises(DeviceSchemaError, match="'a' and 'b' would both be named 'Power'"):
        parse_device(data, "t.yaml")


def test_explicit_name_colliding_with_derived_default_rejected():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1"},
        "holding": {
            "grid_power": {"address": 0, "ha": {"platform": "sensor"}},  # -> "Grid power"
            "gp": {"address": 1, "ha": {"platform": "sensor", "name": "Grid power"}},
        },
    }
    with pytest.raises(DeviceSchemaError, match="display names must be unique"):
        parse_device(data, "t.yaml")


def test_template_name_colliding_with_entity_rejected():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1"},
        "holding": {"p": {"address": 0, "ha": {"platform": "sensor", "name": "Power"}}},
        "template": {
            "tp": {"state": "{{ p }}", "ha": {"platform": "sensor", "name": "Power"}}
        },
    }
    with pytest.raises(DeviceSchemaError, match="'p' and 'tp'"):
        parse_device(data, "t.yaml")


def test_translation_collapsing_two_names_rejected_per_language():
    data = {
        "device": {"manufacturer": "Acme", "model": "X1"},
        "translations": {
            "Power A": {"de": "Leistung"},
            "Power B": {"de": "Leistung"},
        },
        "holding": {
            "a": {"address": 0, "ha": {"platform": "sensor", "name": "Power A"}},
            "b": {"address": 1, "ha": {"platform": "sensor", "name": "Power B"}},
        },
    }
    parse_device(data, "t.yaml")  # the English names stay distinct
    with pytest.raises(DeviceSchemaError, match="'Leistung'"):
        parse_device(data, "t.yaml", language="de")


def test_internal_entities_exempt_from_name_uniqueness():
    # internal registers never become HA entities, so their derived name may
    # coincide with a real entity's name
    data = {
        "device": {"manufacturer": "Acme", "model": "X1"},
        "holding": {
            "power": {"address": 0, "internal": True},  # derived name "Power"
            "p2": {"address": 1, "ha": {"platform": "sensor", "name": "Power"}},
        },
    }
    parse_device(data, "t.yaml")


def test_group_labels_unknown_group_rejected():
    data = {
        "device": {
            "manufacturer": "Acme", "model": "X1",
            "group_labels": {"ghost": "Nope"},
        },
        "holding": {"x": {"address": 0, "groups": ["advanced"], "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match="name groups no entity uses"):
        parse_device(data, "t.yaml")


def test_group_labels_reject_non_string_label():
    data = {
        "device": {
            "manufacturer": "Acme", "model": "X1",
            "group_labels": {"advanced": 5},
        },
        "holding": {"x": {"address": 0, "groups": ["advanced"], "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match="non-empty string label"):
        parse_device(data, "t.yaml")


# --- regressions: newly rejected combinations, alias error message -----------


def test_switch_with_map_rejected():
    with pytest.raises(DeviceSchemaError, match="plain numeric or bit value"):
        parse_device(
            doc(x={"address": 0, "map": {0: "Off", 1: "On"}, "ha": {"platform": "switch"}}),
            "t.yaml",
        )


def test_binary_sensor_with_map_rejected():
    with pytest.raises(DeviceSchemaError, match="plain numeric or bit value"):
        parse_device(
            doc(x={"address": 0, "map": {0: "No", 1: "Yes"},
                   "ha": {"platform": "binary_sensor"}}),
            "t.yaml",
        )


def test_writable_mask_without_rmw_rejected():
    # would raise NotWritableError on every write; catch it at parse time
    with pytest.raises(DeviceSchemaError, match="read_modify_write"):
        parse_device(
            doc(x={"address": 0, "mask": 0xFF,
                   "ha": {"platform": "number", "min": 0, "max": 10}}),
            "t.yaml",
        )


def test_sensor_mask_without_rmw_still_valid():
    dev = parse_device(
        doc(x={"address": 0, "mask": 0xFF, "ha": {"platform": "sensor"}}), "t.yaml"
    )
    assert dev.entities[0].mask == 0xFF


def test_button_list_write_value_with_mask_still_valid():
    # a list write_value bypasses the codec, so the mask stays decode-only
    dev = parse_device(
        doc(x={"address": 0, "mask": 0xFF, "write_value": [1, 2],
               "ha": {"platform": "button"}}),
        "t.yaml",
    )
    assert dev.entities[0].write_value == (1, 2)


def test_string_with_zero_offset_rejected():
    # offset 0 is still a conversion; truthiness must not let it slip through
    with pytest.raises(DeviceSchemaError, match="string cannot be combined"):
        parse_device(
            doc(x={"address": 0, "type": "string", "count": 2, "offset": 0,
                   "ha": {"platform": "sensor"}}),
            "t.yaml",
        )


def test_ha_field_error_lists_only_applicable_aliases():
    with pytest.raises(DeviceSchemaError, match="not a select entity field") as err:
        parse_device(
            doc(x={"address": 0, "map": {0: "A", 1: "B"},
                   "ha": {"platform": "select", "unit": "V"}}),
            "t.yaml",
        )
    valid = str(err.value).split("valid: ")[1].rstrip(")")
    names = {n.strip() for n in valid.split(",")}
    assert "unit" not in names  # aliases native_unit_of_measurement: not on selects
    assert "enabled_by_default" in names  # its target exists on every platform


# --- translations: central catalog (Approach B) --------------------------------

# A device file exercising every localizable surface via source strings that
# also appear as translation keys.
TL_DOC = {
    "translations": {
        "Brine/water heat pump": {
            "en": "Brine/water heat pump",
            "de": "Sole/Wasser-Wärmepumpe",
        },
        "Schedule / time program": {
            "en": "Schedule / time program",
            "de": "Zeitplan / Zeitprogramm",
        },
        "Operating mode": {"en": "Operating mode", "de": "Betriebsart"},
        "Summer": {"en": "Summer", "de": "Sommer"},
        "Fault A": {"en": "Fault A", "de": "Fehler A"},
    },
    "device": {
        "manufacturer": "Dimplex",
        "model": "Brine/water heat pump",
        "group_labels": {"schedule": "Schedule / time program"},
    },
    "holding": {
        "operating_mode": {
            "address": 1,
            "map": {0: "Summer", 1: "Winter"},  # "Winter" has no catalog entry
            "groups": ["schedule"],
            "ha": {"platform": "select", "name": "Operating mode"},
        },
        "faults": {
            "address": 2,
            "flags": {0: "Fault A"},
            "ha": {"platform": "sensor", "name": "Faults"},
        },
    },
}


def test_translations_localize_all_surfaces_de():
    dev = parse_device(TL_DOC, "t.yaml", language="de")
    assert dev.model == "Sole/Wasser-Wärmepumpe"
    assert dev.group_label("schedule") == "Zeitplan / Zeitprogramm"
    mode = next(e for e in dev.entities if e.key == "operating_mode")
    assert mode.ha["name"] == "Betriebsart"
    assert mode.value_map == {0: "Sommer", 1: "Winter"}  # untranslated key kept
    faults = next(e for e in dev.entities if e.key == "faults")
    assert faults.flags == {0: "Fehler A"}


def test_translations_english_uses_source_strings():
    dev = parse_device(TL_DOC, "t.yaml", language="en")
    assert dev.model == "Brine/water heat pump"
    assert dev.group_label("schedule") == "Schedule / time program"
    mode = next(e for e in dev.entities if e.key == "operating_mode")
    assert mode.ha["name"] == "Operating mode"
    assert mode.value_map == {0: "Summer", 1: "Winter"}


def test_translations_region_tag_falls_back_to_primary_subtag():
    # de-DE has no entries of its own; it must resolve through "de".
    dev = parse_device(TL_DOC, "t.yaml", language="de-DE")
    assert dev.model == "Sole/Wasser-Wärmepumpe"
    mode = next(e for e in dev.entities if e.key == "operating_mode")
    assert mode.value_map[0] == "Sommer"


def test_translations_unknown_language_falls_back_to_english():
    dev = parse_device(TL_DOC, "t.yaml", language="fr")
    assert dev.model == "Brine/water heat pump"
    assert dev.group_label("schedule") == "Schedule / time program"


def test_translations_default_language_is_english():
    dev = parse_device(TL_DOC, "t.yaml")  # no language kwarg
    assert dev.model == "Brine/water heat pump"


def test_translations_missing_target_and_no_english_keeps_source():
    doc_de_only = {
        "translations": {"Only DE": {"de": "Nur DE"}},
        "device": {"manufacturer": "Acme", "model": "Only DE"},
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    # Requested language present -> translated.
    assert parse_device(doc_de_only, "t.yaml", language="de").model == "Nur DE"
    # Requested language absent and no "en" fallback -> source string verbatim.
    assert parse_device(doc_de_only, "t.yaml", language="en").model == "Only DE"


def test_no_translations_block_is_verbatim():
    doc_plain = {
        "device": {"manufacturer": "Acme", "model": "Wärmepumpe X"},
        "holding": {
            "m": {"address": 1, "map": {0: "Sommer"},
                  "ha": {"platform": "select", "name": "Betriebsart"}},
        },
    }
    dev = parse_device(doc_plain, "t.yaml", language="de")
    assert dev.model == "Wärmepumpe X"
    assert dev.entities[0].ha["name"] == "Betriebsart"
    assert dev.entities[0].value_map == {0: "Sommer"}


def test_translations_top_level_key_accepted():
    # 'translations' must not trip the unknown-top-level-key guard.
    data = {
        "translations": {"A": {"en": "A"}},
        "device": {"manufacturer": "Acme", "model": "A"},
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    assert parse_device(data, "t.yaml").entities[0].key == "x"


@pytest.mark.parametrize(
    "block, match",
    [
        ([], "must be a non-empty mapping"),
        ({}, "must be a non-empty mapping"),
        ({"": {"en": "x"}}, "keys must be non-empty strings"),
        ({"A": "x"}, r"translations\['A'\].*mapping of language"),
        ({"A": {}}, r"translations\['A'\].*mapping of language"),
        ({"A": {"": "x"}}, "language codes must be non-empty"),
        ({"A": {"en": 5}}, r"translations\['A'\]\['en'\] must be a non-empty string"),
        ({"A": {"en": ""}}, r"translations\['A'\]\['en'\] must be a non-empty string"),
    ],
)
def test_translations_validation_errors(block, match):
    data = {
        "translations": block,
        "device": {"manufacturer": "Acme", "model": "A"},
        "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}},
    }
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(data, "t.yaml")


def test_translations_localize_action_map_in_lockstep():
    # A template action writing an option label of a (translated) target must
    # translate that label in lockstep, or the write would miss the target's map.
    # Numbers and untranslated labels pass through untouched.
    data = {
        "translations": {"Auto": {"en": "Auto", "de": "Automatik"}},
        "device": {"manufacturer": "Acme", "model": "M"},
        "holding": {
            "mode": {"address": 0, "map": {0: "Off", 1: "Auto"},
                     "ha": {"platform": "select"}},
            "setpoint": {"address": 1, "ha": {"platform": "number", "min": 0, "max": 60}},
        },
        "template": {
            "clim": {
                "ha": {"platform": "climate", "name": "Clim"},
                "current_temperature": "{{ 20 }}",
                "target_temperature": "{{ 21 }}",
                "hvac_mode": "{{ 'heat' }}",
                "min_temp": 20, "max_temp": 60, "temp_step": 0.5,
                "set_temperature": {"entity": "setpoint"},
                "set_hvac_mode": {"entity": "mode", "map": {"heat": "Auto", "off": "Off"}},
            },
        },
    }
    dev = parse_device(data, "t.yaml", language="de")
    clim = next(t for t in dev.templates if t.key == "clim")
    # "Auto" tracks the target's translated map; "Off" (not in catalog) stays.
    assert clim.config["set_hvac_mode"].value_map == {"heat": "Automatik", "off": "Off"}


# --- write-action payload / target guards (bug review 2026-07-12) --------------

MAPPED_MODE = {"address": 0, "map": {0: "Off", 1: "On"}, "ha": {"platform": "select"}}


def switch_tpl(**action_overrides) -> dict:
    actions = {
        "turn_on": {"entity": "mode", "value": "On"},
        "turn_off": {"entity": "mode", "value": "Off"},
    }
    actions.update(action_overrides)
    return {
        **DEVICE,
        "holding": {"mode": dict(MAPPED_MODE)},
        "template": {"s": {"ha": {"platform": "switch"}, "state": "{{ mode }}", **actions}},
    }


def test_fixed_action_accepts_map_label():
    dev = parse_device(switch_tpl(), "t.yaml")
    tdef = dev.templates[0]
    assert tdef.config["turn_on"].value == "On"
    assert tdef.config["turn_off"].value == "Off"


def test_fixed_action_label_localizes_in_lockstep():
    data = switch_tpl()
    data["translations"] = {"On": {"de": "Ein"}, "Off": {"de": "Aus"}}
    dev = parse_device(data, "t.yaml", language="de")
    tdef = dev.templates[0]
    # the target's map values are translated, and the fixed payloads follow
    assert dev.entities[0].value_map == {0: "Aus", 1: "Ein"}
    assert tdef.config["turn_on"].value == "Ein"


def test_fixed_action_number_against_mapped_target_rejected():
    with pytest.raises(DeviceSchemaError, match="not one of the map labels"):
        parse_device(switch_tpl(turn_on={"entity": "mode", "value": 1}), "t.yaml")


def test_fixed_action_unknown_label_rejected():
    with pytest.raises(DeviceSchemaError, match="not one of the map labels"):
        parse_device(switch_tpl(turn_on={"entity": "mode", "value": "Onn"}), "t.yaml")


def test_value_action_against_mapped_target_rejected():
    data = {
        **DEVICE,
        "holding": {"mode": dict(MAPPED_MODE)},
        "template": {
            "n": {
                "ha": {"platform": "number", "min": 0, "max": 10},
                "state": "{{ 1 }}",
                "set_value": {"entity": "mode"},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="accepts only its labels"):
        parse_device(data, "t.yaml")


def test_mapped_action_payloads_checked_against_target_map():
    data = {
        **DEVICE,
        "holding": {"mode": dict(MAPPED_MODE)},
        "template": {
            "c": {
                "ha": {"platform": "climate"},
                "hvac_modes": ["heat", "off"],
                "set_hvac_mode": {"entity": "mode", "map": {"heat": "Onn", "off": "Off"}},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="not one of the map labels"):
        parse_device(data, "t.yaml")


def test_action_map_boolean_key_rejected():
    # YAML 1.1 parses an unquoted `off:` map key as the boolean False
    data = {
        **DEVICE,
        "holding": {"mode": dict(MAPPED_MODE)},
        "template": {
            "c": {
                "ha": {"platform": "climate"},
                "hvac_modes": ["heat", "off"],
                "set_hvac_mode": {"entity": "mode", "map": {"heat": "On", False: "Off"}},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="is a YAML boolean, not a text"):
        parse_device(data, "t.yaml")


def test_switch_cases_boolean_key_rejected():
    data = {
        **DEVICE,
        "holding": {
            "mode": dict(MAPPED_MODE),
            "setp": {"address": 1, "ha": {"platform": "number", "min": 0, "max": 9}},
        },
        "template": {
            "n": {
                "ha": {"platform": "number", "min": 0, "max": 9},
                "state": "{{ 1 }}",
                "set_value": {"by": "{{ mode }}", "cases": {True: {"entity": "setp"}}},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="is a YAML boolean, not a text"):
        parse_device(data, "t.yaml")


def test_action_target_time_entity_rejected():
    data = {
        **DEVICE,
        "holding": {
            "wake": {"address": 0, "type": "time", "ha": {"platform": "time"}},
        },
        "template": {
            "s": {
                "ha": {"platform": "switch"},
                "state": "{{ 1 }}",
                "turn_on": {"entity": "wake", "value": 1},
                "turn_off": {"entity": "wake", "value": 0},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="time entity"):
        parse_device(data, "t.yaml")


def test_action_target_button_rejected():
    data = {
        **DEVICE,
        "holding": {"btn": {"address": 0, "write_value": 1, "ha": {"platform": "button"}}},
        "template": {
            "s": {
                "ha": {"platform": "switch"},
                "state": "{{ 1 }}",
                "turn_on": {"entity": "btn", "value": 1},
                "turn_off": {"entity": "btn", "value": 0},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="targets the button"):
        parse_device(data, "t.yaml")


def test_action_target_masked_internal_needs_rmw():
    def data(**extra):
        return {
            **DEVICE,
            "holding": {"raw": {"address": 0, "internal": True, "mask": 0xF0, **extra}},
            "template": {
                "n": {
                    "ha": {"platform": "number", "min": 0, "max": 15},
                    "state": "{{ raw }}",
                    "set_value": {"entity": "raw"},
                }
            },
        }

    with pytest.raises(DeviceSchemaError, match="read_modify_write"):
        parse_device(data(), "t.yaml")
    dev = parse_device(data(read_modify_write=True), "t.yaml")  # the fix the error names
    assert dev.templates[0].config["set_value"].entity == "raw"


def test_action_string_payload_on_coil_rejected():
    data = {
        **DEVICE,
        "coil": {"relay": {"address": 0, "ha": {"platform": "switch"}}},
        "template": {
            "s": {
                "ha": {"platform": "switch"},
                "state": "{{ relay }}",
                "turn_on": {"entity": "relay", "value": "On"},
                "turn_off": {"entity": "relay", "value": False},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="coil write needs"):
        parse_device(data, "t.yaml")


def test_action_string_payload_on_plain_number_rejected():
    data = {
        **DEVICE,
        "holding": {"setp": {"address": 0, "ha": {"platform": "number", "min": 0, "max": 9}}},
        "template": {
            "s": {
                "ha": {"platform": "switch"},
                "state": "{{ setp }}",
                "turn_on": {"entity": "setp", "value": "On"},
                "turn_off": {"entity": "setp", "value": 0},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="expects a number"):
        parse_device(data, "t.yaml")


def test_action_target_flags_entity_rejected():
    data = {
        **DEVICE,
        "holding": {"status": {"address": 0, "flags": {0: "Run"}, "ha": {"platform": "sensor"}}},
        "template": {
            "s": {
                "ha": {"platform": "switch"},
                "state": "{{ status }}",
                "turn_on": {"entity": "status", "value": 1},
                "turn_off": {"entity": "status", "value": 0},
            }
        },
    }
    with pytest.raises(DeviceSchemaError, match="flags entities are read-only"):
        parse_device(data, "t.yaml")


# --- entity-level guards (bug review 2026-07-12) --------------------------------


def test_off_value_requires_on_value():
    with pytest.raises(DeviceSchemaError, match="'off_value' requires 'on_value'"):
        parse_device(
            doc(x={"address": 0, "off_value": 5, "ha": {"platform": "switch"}}), "t.yaml"
        )


def test_number_string_type_rejected():
    with pytest.raises(DeviceSchemaError, match="numeric type"):
        parse_device(
            doc(x={"address": 0, "type": "string", "count": 2,
                   "ha": {"platform": "number", "min": 0, "max": 9}}),
            "t.yaml",
        )


def test_button_duplicate_as_sensor_rejected():
    with pytest.raises(DeviceSchemaError, match="not valid for buttons"):
        parse_device(
            doc(x={"address": 0, "write_value": 1, "duplicate_as_sensor": True,
                   "ha": {"platform": "button"}}),
            "t.yaml",
        )


def test_span_past_address_space_rejected():
    with pytest.raises(DeviceSchemaError, match="past the last address"):
        parse_device(
            doc(x={"address": 65535, "type": "string", "count": 4,
                   "ha": {"platform": "text"}}),
            "t.yaml",
        )


def test_static_value_and_optimistic_default_localize():
    data = {
        **DEVICE,
        "translations": {"Off": {"de": "Aus"}},
        "holding": {
            "a": {"address": 0, "map": {0: "Off", 1: "On"}, "static_value": "Off",
                  "ha": {"platform": "select"}},
            "b": {"address": 1, "map": {0: "Off", 1: "On"}, "optimistic_default": "Off",
                  "ha": {"platform": "select"}},
        },
    }
    dev = parse_device(data, "t.yaml", language="de")
    by_key = {e.key: e for e in dev.entities}
    # the seed/fallback labels follow the map into the target language, so the
    # select's state matches its (translated) options
    assert by_key["a"].value_map == {0: "Aus", 1: "On"}
    assert by_key["a"].static_value == "Aus"
    assert by_key["b"].optimistic_default == "Aus"


def test_select_explicit_options_checked_and_localized():
    def data(options):
        return {
            **DEVICE,
            "translations": {"On": {"de": "Ein"}, "Off": {"de": "Aus"}},
            "holding": {"mode": dict(MAPPED_MODE)},
            "template": {
                "sel": {
                    "ha": {"platform": "select"},
                    "state": "{{ mode }}",
                    "options": options,
                    "select_option": {"entity": "mode"},
                }
            },
        }

    # options localize in lockstep with the target's map labels
    dev = parse_device(data(["On", "Off"]), "t.yaml", language="de")
    assert dev.templates[0].config["options"] == ["Ein", "Aus"]
    # an option the target can never encode is rejected at parse time
    with pytest.raises(DeviceSchemaError, match="not one of the map labels"):
        parse_device(data(["On", "Onn"]), "t.yaml")


def test_untested_flag_and_its_display():
    """A file can declare itself untested; the mark is added where the model is
    shown, in the server's language, and never to the stored model."""
    from custom_components.modbus_connect.models import display_model

    assert parse_device(doc(x=VALID_SENSOR), "t.yaml").untested is False
    data = doc(x=VALID_SENSOR)
    data["device"] = {**data["device"], "untested": True}
    device = parse_device(data, "t.yaml")
    assert device.untested is True
    assert "untested" not in device.model

    assert display_model("X1", False, "de") == "X1"
    assert display_model("X1", True) == "X1 (untested)"
    assert display_model("X1", True, "de-AT") == "X1 (ungetestet)"
    assert display_model("X1", True, "fr") == "X1 (untested)"


# --- a template for the value an action writes ------------------------------


def _number_action(action, **raw):
    return {
        **DEVICE,
        "holding": {"raw": {"address": 0, "internal": True, **raw},
                    "exp": {"address": 1, "type": "int16", "internal": True}},
        "template": {
            "n": {
                "ha": {"platform": "number", "min": 0, "max": 15},
                "state": "{{ raw * 10 ** exp }}",
                "set_value": action,
            }
        },
    }


def test_action_value_template_parsed():
    source = "{{ (value / 10 ** exp) | round | int }}"
    dev = parse_device(_number_action({"entity": "raw", "value": source}), "t.yaml")
    target = dev.templates[0].config["set_value"]
    assert (target.entity, target.template, target.value, target.value_map) == (
        "raw", source, None, None)
    plain = parse_device(_number_action({"entity": "raw"}), "t.yaml")
    assert plain.templates[0].config["set_value"].template is None


def test_action_value_template_in_a_case_and_for_a_mapped_target():
    dev = parse_device(
        _number_action({"by": "{{ exp }}", "cases": {"1": {"entity": "raw", "value": "{{ value }}"}}}),
        "t.yaml",
    )
    assert dev.templates[0].config["set_value"].cases["1"].template == "{{ value }}"
    # a template may give a label, so a mapped target is allowed with one
    mapped = _number_action({"entity": "raw", "value": "{{ 'A' if value else 'B' }}"},
                            map={0: "A", 1: "B"})
    assert parse_device(mapped, "t.yaml").templates[0].config["set_value"].template


@pytest.mark.parametrize("value", [5, "five", True, ["{{ value }}"]])
def test_action_value_that_is_not_a_template_rejected(value):
    with pytest.raises(DeviceSchemaError, match="must be a template that computes"):
        parse_device(_number_action({"entity": "raw", "value": value}), "t.yaml")


# --- device.source ----------------------------------------------------------


def test_device_source_accepted():
    source = {"importer": "mbmap", "file": "maps/a/b.mbmap.json", "revision": 4,
              "checksum": "ab" * 32}
    for given in (source, {"importer": "mbmap"}, {}):
        parse_device(
            {"device": {"manufacturer": "A", "model": "X", "source": given},
             "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}}},
            "t.yaml",
        )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("mbmap", "device.source must be a mapping"),
        ({"url": "x"}, "unknown device.source keys"),
        ({"revision": "4"}, "device.source.revision must be an integer"),
        ({"revision": True}, "device.source.revision must be an integer"),
        ({"file": 5}, "device.source.file must be a text"),
    ],
)
def test_device_source_rejected(source, message):
    with pytest.raises(DeviceSchemaError, match=message):
        parse_device(
            {"device": {"manufacturer": "A", "model": "X", "source": source},
             "holding": {"x": {"address": 1, "ha": {"platform": "sensor"}}}},
            "t.yaml",
        )


_BOOL = "is a YAML boolean, not a text"


@pytest.mark.parametrize(
    "text",
    [
        "holding: {x: {address: 1, map: {0: off, 1: Auto}, ha: {platform: sensor}}}",
        "holding: {x: {address: 1, flags: {0: on}, ha: {platform: sensor}}}",
        "holding: {x: {address: 1, ha: {platform: sensor, name: On}}}",
        "holding: {on: {address: 1, ha: {platform: sensor}}}",
        "holding: {x: {address: 1, groups: [off], ha: {platform: sensor}}}",
        "holding: {x: {address: 1, ha: {platform: sensor}}}\ntranslations: {off: {de: Aus}}",
        "holding: {x: {address: 1, ha: {platform: sensor}}}\ntranslations: {A: {no: B}}",
        "holding: {x: {address: 1, ha: {platform: sensor}}}\ntranslations: {A: {de: off}}",
        "holding: {x: {address: 1, internal: true}}\n"
        "template: {t: {ha: {platform: climate}, hvac_modes: [heat, off]}}",
        "holding: {x: {address: 1, map: {0: 'on'}, internal: true}}\n"
        "template: {t: {ha: {platform: select}, state: a, options: [on],"
        " select_option: {entity: x}}}",
        "holding: {x: {address: 1, map: {0: 'on'}, internal: true}}\n"
        "template: {t: {ha: {platform: switch}, state: a, turn_on: {entity: x, value: on},"
        " turn_off: {entity: x, value: 'on'}}}",
        "holding: {x: {address: 1, internal: true}}\n"
        "template: {yes: {ha: {platform: sensor}, state: a}}",
    ],
)
def test_an_unquoted_on_or_off_is_named_as_the_mistake(text):
    data = {**DEVICE, **yaml.safe_load(text)}
    with pytest.raises(DeviceSchemaError, match=_BOOL):
        parse_device(data, "t.yaml")


@pytest.mark.parametrize(
    ("ha", "match"),
    [
        ({"name": 5}, "ha.name must be a text, got 5"),
        ({"precision": "2"}, "ha.precision must be an integer"),
        ({"precision": True}, "ha.precision must be an integer"),
        ({"enabled_by_default": "no"}, "ha.enabled_by_default must be true or false"),
        ({"device_class": 5}, "ha.device_class must be a text"),
        ({"device_class": "enum", "options": "a"}, "'ha.options' must be a non-empty list"),
        ({"device_class": "enum", "options": [1]}, "ha.options must be a list of texts"),
        ({"platform": "number", "min": "0", "max": 5}, "ha.min must be a number"),
    ],
)
def test_ha_values_of_the_wrong_kind_are_refused(ha, match):
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(doc(x={"address": 1, "ha": {"platform": "sensor", **ha}}), "t.yaml")


def test_ha_values_may_be_empty_or_of_a_field_not_listed():
    dev = parse_device(
        doc(x={"address": 1, "ha": {"platform": "sensor", "icon": None, "last_reset": 5}}),
        "t.yaml",
    )
    assert dev.entities[0].ha["icon"] is None


@pytest.mark.parametrize(
    ("entity", "match"),
    [
        ({"type": "uint8", "mask": 0x100}, "mask 0x100 reaches beyond the 8 bit"),
        ({"type": "bit", "mask": 2}, "beyond the 1 bit"),
        ({"type": "int8", "flags": {8: "a"}}, "bits 0 to 7"),
        ({"type": "bit", "flags": {1: "a"}}, "bits 0 to 0"),
        ({"type": "uint32", "flags": {32: "a"}}, "bits 0 to 31"),
    ],
)
def test_bits_beyond_the_type_are_refused(entity, match):
    with pytest.raises(DeviceSchemaError, match=match):
        parse_device(doc(x={"address": 1, **entity, "ha": {"platform": "sensor"}}), "t.yaml")


def test_bits_up_to_the_end_of_the_type_are_fine():
    parse_device(
        doc(
            a={"address": 1, "type": "uint8", "mask": 0x80, "ha": {"platform": "sensor"}},
            b={"address": 2, "type": "uint32", "flags": {31: "x"}, "ha": {"platform": "sensor"}},
        ),
        "t.yaml",
    )


def test_reports_position_must_be_true_or_false():
    with pytest.raises(DeviceSchemaError, match="must be true or false"):
        parse_device(doc(v={"address": 1, "ha": {"platform": "valve", "reports_position": "no"}}))


_LOCALIZED_MODE = {
    **DEVICE,
    "translations": {"Eco": {"de": "Spar"}},
    "holding": {
        "mode": {"address": 1, "internal": True},
        "mapped": {"address": 2, "map": {0: "Eco", 1: "Boost"}, "ha": {"platform": "select"}},
    },
}


@pytest.mark.parametrize("language", ["en", "de"])
def test_explicit_options_and_the_map_that_writes_them_are_translated_alike(language):
    action = {"entity": "mode", "map": {"Eco": 0, "Boost": 1}}
    for target in (action, {"by": "{{ 1 }}", "cases": {1: action}}):
        device = parse_device(
            {**_LOCALIZED_MODE, "template": {"t": {
                "ha": {"platform": "select"}, "state": "{{ 'Boost' }}",
                "options": ["Eco", "Boost"], "select_option": target}}},
            language=language,
        )
        config = device.templates[0].config
        written = config["select_option"]
        if isinstance(written, SwitchTarget):
            written = written.cases["1"]
        assert config["options"] == ["Spar" if language == "de" else "Eco", "Boost"]
        assert written.value_map == {config["options"][0]: 0, "Boost": 1}


@pytest.mark.parametrize("language", ["en", "de"])
def test_fan_presets_that_are_labels_of_the_target_are_translated_with_them(language):
    device = parse_device(
        {**_LOCALIZED_MODE, "template": {"t": {
            "ha": {"platform": "fan"}, "state": "{{ true }}",
            "turn_on": {"entity": "mode", "value": 1}, "turn_off": {"entity": "mode", "value": 0},
            "preset_mode": "{{ mapped }}", "preset_modes": ["Eco", "Boost"],
            "set_preset_mode": {"entity": "mapped"}}}},
        language=language,
    )
    assert device.templates[0].config["preset_modes"] == [
        "Spar" if language == "de" else "Eco", "Boost"]
