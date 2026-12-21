"""Tests for the symmetric codec."""

import math
import struct
from datetime import time

import pytest

from custom_components.modbus_connect.codec import (
    CodecError,
    NotWritableError,
    decode,
    decode_raw,
    encode,
    matches_reference,
)
from custom_components.modbus_connect.entity import on_off_payload, resolve_on_off
from custom_components.modbus_connect.models import EntityDef


def e(**kwargs) -> EntityDef:
    kwargs.setdefault("key", "test")
    kwargs.setdefault("platform", "sensor")
    return EntityDef(**kwargs)


# --- plain integer types ---------------------------------------------------


def test_uint16_roundtrip():
    defn = e(type="uint16")
    assert decode(defn, [1234]) == 1234
    assert encode(defn, 1234) == [1234]


def test_int16_negative_roundtrip():
    defn = e(type="int16")
    assert decode(defn, [0xFFFE]) == -2
    assert encode(defn, -2) == [0xFFFE]


def test_uint32_roundtrip():
    defn = e(type="uint32", count=2)
    assert decode(defn, [0x0001, 0x86A0]) == 100000
    assert encode(defn, 100000) == [0x0001, 0x86A0]


def test_int32_roundtrip():
    defn = e(type="int32", count=2)
    words = encode(defn, -123456)
    assert decode(defn, words) == -123456


def test_uint64_roundtrip():
    defn = e(type="uint64", count=4)
    value = 2**48 + 5
    words = encode(defn, value)
    assert len(words) == 4
    assert decode(defn, words) == value


def test_uint16_out_of_range():
    with pytest.raises(CodecError):
        encode(e(type="uint16"), 70000)
    with pytest.raises(CodecError):
        encode(e(type="uint16"), -1)


# --- floats ------------------------------------------------------------------


def test_float32_roundtrip():
    defn = e(type="float32", count=2)
    words = encode(defn, 21.5)
    assert decode(defn, words) == pytest.approx(21.5)


def test_float64_roundtrip():
    defn = e(type="float64", count=4)
    words = encode(defn, math.pi)
    assert decode(defn, words) == pytest.approx(math.pi)


def test_float_nan_decodes_to_none():
    defn = e(type="float32", count=2)
    assert decode(defn, [0x7FC0, 0x0000]) is None


# --- strings -----------------------------------------------------------------


def test_string_roundtrip_with_padding():
    defn = e(type="string", count=4)
    words = encode(defn, "Hi!")
    assert len(words) == 4
    assert decode(defn, words) == "Hi!"


def test_string_too_long():
    with pytest.raises(CodecError):
        encode(e(type="string", count=1), "toolong")


def test_string_stops_at_nul():
    defn = e(type="string", count=2)
    # "AB", NUL, junk
    assert decode(defn, [0x4142, 0x0043]) == "AB"


def test_string_byte_swap():
    # byte-swapped strings (e.g. SolaX serial numbers) decode with swap: byte
    defn = e(type="string", count=2, swap="byte")
    assert decode(defn, [0x4E53, 0x3234]) == "SN42"  # stored "NS24" -> "SN42"
    assert decode(defn, encode(defn, "SN42")) == "SN42"  # symmetric


# --- time -------------------------------------------------------------------


def test_time_roundtrip():
    # one register, high byte = hour, low byte = minute (SolaX GEN4: hour*256 + minute)
    defn = e(type="time", platform="time")
    assert decode(defn, [3102]) == time(12, 30)  # 12*256 + 30
    assert encode(defn, time(12, 30)) == [3102]
    assert decode(defn, [5947]) == time(23, 59)
    assert decode(defn, [0]) == time(0, 0)


def test_time_invalid_is_none():
    defn = e(type="time", platform="time")
    assert decode(defn, [(25 << 8)]) is None  # hour 25 out of range
    assert decode(defn, [61]) is None  # minute 61 out of range


def test_time_byte_swap():
    # devices packing minute-high / hour-low select swap: byte
    defn = e(type="time", platform="time", swap="byte")
    assert decode(defn, [(30 << 8) | 12]) == time(12, 30)
    assert decode(defn, encode(defn, time(12, 30))) == time(12, 30)  # symmetric


def test_time_requires_time_value():
    with pytest.raises(CodecError):
        encode(e(type="time", platform="time"), "12:30")


def test_time_rectify_clamps_out_of_range():
    defn = e(type="time", platform="time", rectify_time=True)
    assert decode(defn, [24 << 8]) == time(23, 59)  # 24:00 (end of day) -> 23:59
    assert decode(defn, [0xFFFF]) == time(23, 59)  # far out of range -> 23:59
    assert decode(defn, [(12 << 8) | 60]) == time(12, 59)  # minute overflow, hour kept
    assert decode(defn, [3102]) == time(12, 30)  # in-range value untouched


def test_time_two_register_roundtrip():
    # two registers, first = hour, second = minute (SolaX EV charger separate form)
    defn = e(type="time", platform="time", count=2)
    assert decode(defn, [12, 30]) == time(12, 30)
    assert encode(defn, time(12, 30)) == [12, 30]
    assert decode(defn, [0, 0]) == time(0, 0)
    assert decode(defn, [23, 59]) == time(23, 59)


def test_time_two_register_invalid_and_rectify():
    defn = e(type="time", platform="time", count=2)
    assert decode(defn, [24, 0]) is None  # 24:00 without rectify_time drops out
    assert decode(defn, [12, 60]) is None  # minute out of range
    rect = e(type="time", platform="time", count=2, rectify_time=True)
    assert decode(rect, [24, 0]) == time(23, 59)  # 24:00 -> end of day
    assert decode(rect, [12, 60]) == time(12, 59)  # minute overflow, hour kept


# --- swaps -------------------------------------------------------------------


@pytest.mark.parametrize("swap", ["byte", "word", "word_byte"])
def test_swap_roundtrip(swap):
    defn = e(type="uint32", count=2, swap=swap)
    words = encode(defn, 0x12345678)
    assert decode(defn, words) == 0x12345678


def test_word_swap_layout():
    defn = e(type="uint32", count=2, swap="word")
    # little-endian word order: low word first on the wire
    assert decode(defn, [0x5678, 0x1234]) == 0x12345678
    assert encode(defn, 0x12345678) == [0x5678, 0x1234]


def test_byte_swap_layout():
    defn = e(type="uint16", swap="byte")
    assert decode(defn, [0x3412]) == 0x1234
    assert encode(defn, 0x1234) == [0x3412]


# --- multiplier / offset -------------------------------------------------------


def test_multiplier_and_offset_roundtrip():
    defn = e(type="int16", multiplier=0.1, offset=-40)
    assert decode(defn, [500]) == 10  # 500*0.1 - 40
    assert encode(defn, 10) == [500]


def test_multiplier_float_result():
    defn = e(type="uint16", multiplier=0.1)
    assert decode(defn, [215]) == pytest.approx(21.5)
    assert encode(defn, 21.5) == [215]


def test_encode_rejects_non_integer_register_value():
    defn = e(type="uint16", multiplier=0.1)
    with pytest.raises(CodecError):
        encode(defn, 21.55)  # 215.5 registers — not representable


# --- sum_scale -----------------------------------------------------------------


def test_sum_scale_decode():
    defn = e(type="uint16", count=3, sum_scale=(1, 10000, 100000000))
    assert decode(defn, [6789, 12345, 2]) == 6789 + 12345 * 10000 + 2 * 100000000


def test_sum_scale_roundtrip():
    defn = e(type="uint16", count=3, sum_scale=(1, 10000, 100000000))
    value = 323456789
    words = encode(defn, value)
    assert decode(defn, words) == value
    assert all(0 <= w <= 0xFFFF for w in words)


def test_sum_scale_with_multiplier():
    defn = e(type="uint16", count=2, sum_scale=(1, 10000), multiplier=0.1)
    assert decode(defn, [5, 3]) == pytest.approx(3000.5)
    assert encode(defn, 3000.5) == [5, 3]


def test_sum_scale_unrepresentable():
    defn = e(type="uint16", count=2, sum_scale=(3, 7))
    with pytest.raises(CodecError):
        encode(defn, 5)


def test_sum_scale_negative_rejected():
    defn = e(type="uint16", count=2, sum_scale=(1, 10000))
    with pytest.raises(CodecError):
        encode(defn, -1)


# --- small types (bit / uint8 / int8 / float16) --------------------------------


def test_bit_reads_lsb_and_roundtrips():
    defn = e(type="bit")
    assert decode(defn, [0b0101]) == 1
    assert decode(defn, [0b0100]) == 0
    assert encode(defn, 1) == [1]
    assert encode(defn, 0) == [0]
    with pytest.raises(CodecError):
        encode(defn, 2)


def test_uint8_reads_low_byte_and_roundtrips():
    defn = e(type="uint8")
    assert decode(defn, [0x1234]) == 0x34
    assert encode(defn, 0xAB) == [0x00AB]
    with pytest.raises(CodecError):
        encode(defn, 256)


def test_int8_sign_extends():
    defn = e(type="int8")
    assert decode(defn, [0x00FB]) == -5
    assert encode(defn, -5) == [0x00FB]
    with pytest.raises(CodecError):
        encode(defn, 128)


def test_float16_roundtrip_and_nan():
    defn = e(type="float16")
    words = encode(defn, 1.5)
    assert words == [0x3E00]
    assert decode(defn, words) == pytest.approx(1.5)
    assert decode(defn, [0x7E00]) is None  # NaN
    with pytest.raises(CodecError):
        encode(defn, 1e6)  # not representable in half precision


# --- sum_scale over typed elements ----------------------------------------------


def test_sum_scale_uint8_packs_two_per_register():
    defn = e(type="uint8", count=1, sum_scale=(1, 100))
    assert decode(defn, [0x0305]) == 5 + 3 * 100
    assert encode(defn, 305) == [0x0305]


def test_sum_scale_uint8_across_registers():
    # 3 byte elements -> 1.5 registers, stored in 2
    defn = e(type="uint8", count=2, sum_scale=(1, 100, 10000))
    words = encode(defn, 987)
    assert words == [0x0957, 0x0000]  # 87 low byte, 9 high byte, 0 pad
    assert decode(defn, words) == 987


def test_sum_scale_bits():
    defn = e(type="bit", count=1, sum_scale=(1, 2, 4, 8))
    assert decode(defn, [0b1010]) == 10
    assert encode(defn, 10) == [0b1010]


def test_sum_scale_signed_elements_decode_only():
    defn = e(type="int16", count=2, sum_scale=(1, 10))
    assert decode(defn, [0xFFFE, 2]) == -2 + 2 * 10
    with pytest.raises(NotWritableError):
        encode(defn, 18)


def test_sum_scale_uint32_elements():
    defn = e(type="uint32", count=4, sum_scale=(1, 1000000))
    words = encode(defn, 2_100_000)
    assert words == [0x0001, 0x86A0, 0x0000, 0x0002]
    assert decode(defn, words) == 2_100_000


def test_sum_scale_float_elements_decode_only():
    defn = e(type="float32", count=4, sum_scale=(1, 10))
    one_and_two = encode(e(type="float32", count=2), 1.0) + encode(
        e(type="float32", count=2), 2.0
    )
    assert decode(defn, one_and_two) == 21  # 1.0 + 2.0*10
    with pytest.raises(NotWritableError):
        encode(defn, 21)


def test_sum_scale_uint8_with_byte_swap():
    # device packs the first element into the high byte: swap flips it back
    defn = e(type="uint8", count=1, sum_scale=(1, 100), swap="byte")
    assert decode(defn, [0x0503]) == 5 + 3 * 100
    assert encode(defn, 305) == [0x0503]


# --- mask ----------------------------------------------------------------------


def test_mask_decode():
    defn = e(type="uint16", mask=0x00F0)
    assert decode(defn, [0x0A5F]) == 0x5


@pytest.mark.parametrize(
    ("typ", "value", "current", "written"),
    [
        ("uint8", 0x12, 0xAB00, 0xAB12),
        ("uint8", 0, 0xABFF, 0xAB00),
        ("int8", -1, 0x1200, 0x12FF),
        ("int8", 5, 0x12FF, 0x1205),
        ("bit", 1, 0x8000, 0x8001),
        ("bit", 0, 0xFFFF, 0xFFFE),
    ],
)
def test_narrow_type_write_keeps_the_rest_of_the_register(typ, value, current, written):
    defn = e(type=typ, read_modify_write=True, platform="number")
    assert encode(defn, value, current_raw=current) == [written]
    assert decode(defn, [written]) == value


def test_narrow_type_write_with_swap_merges_in_the_decoded_word():
    defn = e(type="uint8", swap="byte", read_modify_write=True, platform="number")
    # the wire holds the value's byte first; the other byte stays
    assert encode(defn, 0x12, current_raw=0x00AB) == [0x12AB]
    assert decode(defn, [0x12AB]) == 0x12


def test_narrow_type_write_needs_the_current_register():
    defn = e(type="uint8", read_modify_write=True, platform="number")
    with pytest.raises(CodecError, match="current register value"):
        encode(defn, 1)
    with pytest.raises(CodecError, match="out of range"):
        encode(defn, 256, current_raw=0)


def test_narrow_type_write_of_the_whole_register_when_told_so():
    assert encode(e(type="uint8", platform="number"), 0x12, current_raw=0xAB00) == [0x0012]


def test_mask_write_requires_read_modify_write():
    defn = e(type="uint16", mask=0x00F0)
    with pytest.raises(NotWritableError):
        encode(defn, 3, current_raw=0x0A5F)


def test_mask_write_merges_bits():
    defn = e(type="uint16", mask=0x00F0, read_modify_write=True, platform="number")
    assert encode(defn, 0x3, current_raw=0x0A5F) == [0x0A3F]


def test_mask_write_value_too_big():
    defn = e(type="uint16", mask=0x00F0, read_modify_write=True)
    with pytest.raises(CodecError):
        encode(defn, 0x1F, current_raw=0)


def test_mask_write_requires_current_value():
    defn = e(type="uint16", mask=0x00F0, read_modify_write=True)
    with pytest.raises(CodecError):
        encode(defn, 1, current_raw=None)


# --- map / flags -----------------------------------------------------------------


def test_map_decode_and_reverse():
    defn = e(type="uint16", value_map={0: "Off", 1: "Auto", 2: "Party"})
    assert decode(defn, [1]) == "Auto"
    assert encode(defn, "Party") == [2]


def test_map_unknown_value_decodes_to_none():
    defn = e(type="uint16", value_map={0: "Off"})
    assert decode(defn, [9]) is None


def test_map_unknown_option_rejected_on_write():
    defn = e(type="uint16", value_map={0: "Off"})
    with pytest.raises(CodecError):
        encode(defn, "On")


def test_map_with_mask():
    defn = e(
        type="uint16",
        mask=0x0F00,
        value_map={1: "A", 2: "B"},
        read_modify_write=True,
    )
    assert decode(defn, [0x0200]) == "B"
    assert encode(defn, "A", current_raw=0x0234) == [0x0134]


def test_flags_decode_and_not_writable():
    defn = e(type="uint16", flags={0: "Pump", 2: "Mill", 5: "Fan"})
    assert decode(defn, [0b100101]) == "Pump, Mill, Fan"
    assert decode(defn, [0b000100]) == "Mill"
    assert decode(defn, [0]) == ""
    with pytest.raises(NotWritableError):
        encode(defn, "Pump")


# --- bit tables -------------------------------------------------------------------


def test_coil_decode_encode():
    defn = e(table="coil", type="bool", platform="switch")
    assert decode(defn, [True]) is True
    assert decode(defn, [0]) is False
    assert encode(defn, 1) is True
    assert encode(defn, False) is False


# --- regressions: masked-write swap, encode robustness, float artifacts -----


def test_masked_write_honours_byte_swap():
    # decode: wire 0x3412 -> byte-swap -> 0x1234 -> mask 0x0F00 -> 2
    defn = e(type="uint16", mask=0x0F00, swap="byte", read_modify_write=True)
    assert decode(defn, [0x3412]) == 2
    # encode must merge in the swapped domain and swap back for the wire
    words = encode(defn, 5, current_raw=0x3412)
    assert words == [0x3415]  # logical 0x1534, byte-swapped
    assert decode(defn, words) == 5


def test_masked_write_without_swap_unchanged():
    defn = e(type="uint16", mask=0x0F00, read_modify_write=True)
    words = encode(defn, 5, current_raw=0x1234)
    assert words == [0x1534]
    assert decode(defn, words) == 5


def test_encode_string_non_ascii_raises_codec_error():
    with pytest.raises(CodecError, match="non-ASCII"):
        encode(e(type="string", count=4), "Grüße")


def test_encode_non_finite_number_raises_codec_error():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(CodecError):
            encode(e(type="uint16"), bad)


def test_decode_multiplier_drops_binary_float_artifacts():
    assert decode(e(type="uint16", multiplier=0.1), [127]) == 12.7
    assert decode(e(type="uint16", multiplier=0.001), [1234]) == 1.234
    assert decode(e(type="int16", multiplier=0.1, offset=-40), [123]) == -27.7


def test_bool_payload_on_register_means_1_0():
    # on_value: true / fixed action value: true on a holding register — the
    # schema and docs allow booleans there, so encode treats them as 1/0
    # (mirroring the coil path, which accepts integers).
    defn = e(platform="switch", on_value=True, off_value=False)
    assert encode(defn, True) == [1]
    assert encode(defn, False) == [0]


# --- reference values -------------------------------------------------------


def test_decode_raw_stops_before_map_scaling_and_filters():
    scaled = e(type="int16", multiplier=0.1, offset=5, invalid_values=frozenset({0x7FFF}))
    assert decode(scaled, [100]) == 15
    assert decode_raw(scaled, [100]) == 100
    assert decode(scaled, [0x7FFF]) is None
    assert decode_raw(scaled, [0x7FFF]) == 0x7FFF  # a filtered value is still what is there
    mapped = e(type="uint16", value_map={1: "On"})
    assert decode_raw(mapped, [7]) == 7  # not in the map, and still a value
    assert decode_raw(e(type="uint16", mask=0xFF00), [0x1234]) == 0x12  # the field, not the word
    assert decode_raw(e(type="uint32", swap="word"), [0x0002, 0x0001]) == 0x00010002
    assert decode_raw(e(type="string", count=2), [0x4142, 0x4300]) == "ABC"
    assert decode_raw(e(table="coil"), [True]) is True


def test_matches_reference():
    code = e(type="uint16", reference=(0x016A, 0x016B))
    assert matches_reference(code, 0x016B)
    assert not matches_reference(code, 0)
    name = e(type="string", count=4, reference=("PM5110",))
    assert matches_reference(name, " pm5110 ")  # without case and surrounding spaces
    assert not matches_reference(name, "PM5111")
    single = e(type="float32", reference=(0.1,))
    assert matches_reference(single, decode_raw(single, [0x3DCC, 0xCCCD]))  # 0.1 as a float32
    assert not matches_reference(single, 0.2)
    assert not matches_reference(e(type="float32", reference=(1e300,)), 1.0)  # cannot be held
    assert matches_reference(e(table="coil", reference=(True,)), True)
    assert not matches_reference(e(table="coil", reference=(True,)), False)
    assert not matches_reference(e(type="uint16"), 5)  # nothing is known


def test_decode_raw_keeps_a_float_unrounded():
    """A reference is compared with what the register holds, not with the
    ten-decimal rounding of an entity's state."""
    tiny = e(type="float32", count=2, reference=(1e-12,))
    words = list(struct.unpack(">HH", struct.pack(">f", 1e-12)))
    assert decode(tiny, words) == 0  # the state is rounded
    assert matches_reference(tiny, decode_raw(tiny, words))


def test_decode_raw_shows_a_float_as_short_as_its_type_allows():
    single = e(type="float32", count=2)
    words = list(struct.unpack(">HH", struct.pack(">f", 230.1)))
    assert decode_raw(single, words) == 230.1  # not 230.10000610351562
    double = e(type="float64", count=4, reference=(1 / 3,))
    words = list(struct.unpack(">HHHH", struct.pack(">d", 1 / 3)))
    assert decode_raw(double, words) == 1 / 3
    assert matches_reference(double, decode_raw(double, words))


# --- the payload of turn on / turn off ----------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "on", "off"),
    [
        ({}, 1, 0),
        ({"table": "coil"}, True, False),
        ({"on_value": 5}, 5, 0),
        ({"on_value": 2, "off_value": 4}, 2, 4),
        # zero means on: off is the other state, never the on value again
        ({"on_value": 0}, 0, 1),
        ({"on_value": False}, False, 1),
        ({"table": "coil", "on_value": False}, False, True),
        ({"on_value": 0, "off_value": 3}, 0, 3),
    ],
)
def test_on_off_payload(kwargs, on, off):
    defn = e(platform="switch", **kwargs)
    assert (on_off_payload(defn, True), on_off_payload(defn, False)) == (on, off)
    # what is written reads back as the state it was written for
    assert resolve_on_off(defn, on_off_payload(defn, True)) is True
    assert resolve_on_off(defn, on_off_payload(defn, False)) is False
