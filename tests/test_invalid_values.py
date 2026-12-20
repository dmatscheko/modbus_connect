"""invalid_values (a device's "no reading" markers) and negative map keys."""

import pytest

from custom_components.modbus_connect import codec
from custom_components.modbus_connect.schema import DeviceSchemaError, parse_device


def device(**entity):
    doc = {"device": {"manufacturer": "Acme", "model": "X"}, "holding": {"x": entity}}
    return parse_device(doc, "t.yaml").entities[0]


def test_invalid_value_decodes_to_nothing():
    defn = device(address=0, type="int16", invalid_values=[-32768, 0x7FFF], multiplier=0.1,
                  ha={"platform": "sensor"})
    assert codec.decode(defn, [0x8000]) is None
    assert codec.decode(defn, [0x7FFF]) is None
    assert codec.decode(defn, [250]) == 25


def test_invalid_value_is_compared_before_the_mask():
    defn = device(address=0, invalid_values=[0xFFFF], mask=0x00F0, ha={"platform": "sensor"})
    assert codec.decode(defn, [0xFFFF]) is None
    assert codec.decode(defn, [0x0030]) == 3


@pytest.mark.parametrize(
    ("entity", "message"),
    [
        ({"type": "float32", "invalid_values": [1]}, "plain integer type"),
        ({"type": "string", "count": 2, "invalid_values": [1]}, "plain integer type"),
        ({"sum_scale": [1, 10], "invalid_values": [1]}, "plain integer type"),
        ({"invalid_values": []}, "non-empty list"),
        ({"invalid_values": 5}, "non-empty list"),
        ({"invalid_values": [True]}, "must be integers"),
        ({"invalid_values": [-1]}, "does not fit uint16"),
        ({"type": "int16", "invalid_values": [40000]}, "does not fit int16"),
    ],
)
def test_invalid_values_rejected(entity, message):
    with pytest.raises(DeviceSchemaError, match=message):
        device(address=0, ha={"platform": "sensor"}, **entity)


def test_negative_map_key_on_a_signed_type():
    defn = device(address=0, type="int16", map={-1: "Fault", 0: "Ok"}, ha={"platform": "select"})
    assert codec.decode(defn, [0xFFFF]) == "Fault"
    assert codec.encode(defn, "Fault") == [0xFFFF]


@pytest.mark.parametrize(
    "entity",
    [
        {"map": {-1: "x"}},  # unsigned: never decodes to -1
        {"type": "int16", "mask": 0x00FF, "map": {-1: "x"}},  # a masked field is unsigned
        {"flags": {-1: "x"}},
    ],
)
def test_negative_key_rejected_where_it_can_never_match(entity):
    with pytest.raises(DeviceSchemaError, match="non-negative integers"):
        device(address=0, ha={"platform": "sensor"}, **entity)
