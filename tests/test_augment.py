"""Unit tests for the common augmentation library (custom_components/modbus_connect/importers/augment.py).

Covers every DSL verb and every ``where`` predicate, the canonical emitter (tag
stripping, mask hex, block/inline choices), and an end-to-end round-trip through the
integration schema."""


from pathlib import Path

import pytest
import yaml

from custom_components.modbus_connect.importers import augment as aug
from custom_components.modbus_connect.schema import parse_device


def _ir():
    """A small tagged intermediate: two holding, one input, tagged for matching."""
    ir = aug.intermediate({"manufacturer": "Acme", "model": "X1"})
    aug.add_entity(ir, "holding", "cool_setpoint", tags={"raw-name:Kühlung Sollwert", "doc:extra"},
                   address=10, ha={"platform": "number", "name": "Kühlung Sollwert", "min": 0, "max": 40})
    aug.add_entity(ir, "holding", "solar_pump", tags={"raw-name:Solarpumpe", "doc:extra"},
                   address=11, ha={"platform": "switch", "name": "Solarpumpe"})
    aug.add_entity(ir, "input", "flow_temp", tags={"raw-name:Vorlauftemperatur", "internal"},
                   address=20, ha={"platform": "sensor", "name": "Vorlauftemperatur"})
    return ir


def _by_key(ir):
    return {e["key"]: e for _s, e in aug._iter(ir)}


# --- verbs ------------------------------------------------------------------ #
def test_group_by_raw_name_regex():
    ir = _ir()
    aug.apply(ir, {"ops": [{"group": ["cooling"], "where": {"raw_name_matches": r"K(ü|ue)hl"}}]})
    assert _by_key(ir)["cool_setpoint"]["groups"] == ["cooling"]
    assert "groups" not in _by_key(ir)["solar_pump"]


def test_group_is_union_not_replace():
    ir = _ir()
    aug.apply(ir, {"ops": [
        {"group": ["basic"], "where": {"key": "cool_setpoint"}},
        {"group": ["cooling"], "where": {"key": "cool_setpoint"}},
    ]})
    assert _by_key(ir)["cool_setpoint"]["groups"] == ["basic", "cooling"]


def test_add_and_remove():
    ir = _ir()
    aug.apply(ir, {"ops": [
        {"add": {"table": "holding", "key": "sync_clock", "address": 5006,
                 "write_value": ["{{ now().hour }}"], "groups": ["clock"],
                 "ha": {"platform": "button", "name": "Sync clock"}}},
        {"remove": True, "where": {"key": "solar_pump"}},
    ]})
    keys = _by_key(ir)
    assert "sync_clock" in keys and "solar_pump" not in keys
    assert keys["sync_clock"]["groups"] == ["clock"]


def test_add_after_and_before_position():
    ir = _ir()  # holding order: cool_setpoint, solar_pump
    aug.apply(ir, {"ops": [
        {"add": {"table": "holding", "key": "after_cool", "after": "cool_setpoint",
                 "address": 1, "ha": {"platform": "sensor", "name": "A"}}},
        {"add": {"table": "holding", "key": "at_front", "before": "cool_setpoint",
                 "address": 2, "ha": {"platform": "sensor", "name": "B"}}},
        {"add": {"table": "holding", "key": "at_end",
                 "address": 3, "ha": {"platform": "sensor", "name": "C"}}},
    ]})
    order = [e["key"] for _s, e in aug._iter(ir) if _s == "holding"]
    assert order == ["at_front", "cool_setpoint", "after_cool", "solar_pump", "at_end"]


def test_add_with_unknown_anchor_raises():
    ir = _ir()
    with pytest.raises(ValueError, match="anchor"):
        aug.apply(ir, {"ops": [{"add": {"table": "holding", "key": "x", "after": "nope",
                                         "address": 1, "ha": {"platform": "sensor", "name": "X"}}}]})


def test_emit_orders_ha_keys_canonically():
    ir = aug.intermediate({"manufacturer": "A", "model": "B"})
    # built in a deliberately non-canonical order (icon/enabled_by_default early, name late)
    aug.add_entity(ir, "input", "t", address=1, ha={
        "platform": "sensor", "enabled_by_default": False, "icon": "mdi:x",
        "state_class": "measurement", "device_class": "temperature",
        "unit_of_measurement": "°C", "name": "T"})
    lines = [ln.strip() for ln in aug.emit(ir).splitlines() if ln.startswith("      ")]
    keys = [ln.split(":", 1)[0] for ln in lines]
    assert keys == ["platform", "name", "unit_of_measurement", "device_class",
                    "state_class", "icon", "enabled_by_default"]


def test_set_deep_merges():
    ir = _ir()
    aug.apply(ir, {"ops": [{"set": {"ha": {"entity_category": "config"}},
                            "where": {"platform": "number"}}]})
    ha = _by_key(ir)["cool_setpoint"]["ha"]
    assert ha["entity_category"] == "config" and ha["name"] == "Kühlung Sollwert"  # merged, not replaced


def test_unset_dotted_path():
    ir = _ir()
    _by_key(ir)["solar_pump"]["ha"]["enabled_by_default"] = False
    aug.apply(ir, {"ops": [{"unset": ["ha.enabled_by_default"], "where": {"key": "solar_pump"}}]})
    assert "enabled_by_default" not in _by_key(ir)["solar_pump"]["ha"]


def test_tag_then_match_multipass():
    ir = _ir()
    aug.apply(ir, {"ops": [
        {"tag": ["writable"], "where": {"platform": ["number", "switch"]}},
        {"group": ["settings"], "where": {"tag": "writable"}},
    ]})
    assert _by_key(ir)["cool_setpoint"]["groups"] == ["settings"]
    assert _by_key(ir)["solar_pump"]["groups"] == ["settings"]
    assert "groups" not in _by_key(ir)["flow_temp"]


# --- where predicates ------------------------------------------------------- #
@pytest.mark.parametrize("where,expected", [
    ({"key": "cool_setpoint"}, {"cool_setpoint"}),
    ({"key": ["cool_setpoint", "solar_pump"]}, {"cool_setpoint", "solar_pump"}),
    ({"not_key": "flow_temp"}, {"cool_setpoint", "solar_pump"}),
    ({"key_matches": r"_setpoint$"}, {"cool_setpoint"}),
    ({"tag": "internal"}, {"flow_temp"}),
    ({"not_tag": "internal"}, {"cool_setpoint", "solar_pump"}),
    ({"tag_any": ["doc:extra", "nope"]}, {"cool_setpoint", "solar_pump"}),
    ({"tag_all": ["doc:extra", "raw-name:Solarpumpe"]}, {"solar_pump"}),
    ({"tag_prefix": "raw-name:"}, {"cool_setpoint", "solar_pump", "flow_temp"}),
    ({"tag_matches": r"^doc:"}, {"cool_setpoint", "solar_pump"}),
    ({"raw_name_matches": "Solar"}, {"solar_pump"}),
    ({"table": "input"}, {"flow_temp"}),
    ({"platform": "number"}, {"cool_setpoint"}),
    ({"missing_group": True}, {"cool_setpoint", "solar_pump", "flow_temp"}),
    (None, {"cool_setpoint", "solar_pump", "flow_temp"}),
])
def test_where_predicates(where, expected):
    ir = _ir()
    aug.apply(ir, {"ops": [{"tag": ["hit"], "where": where}]})
    assert {e["key"] for _s, e in aug._iter(ir) if "hit" in aug._tags(e)} == expected


def test_where_clauses_and_together():
    ir = _ir()
    aug.apply(ir, {"ops": [{"group": ["g"], "where": {"table": "holding", "platform": "switch"}}]})
    assert _by_key(ir)["solar_pump"].get("groups") == ["g"]
    assert "groups" not in _by_key(ir)["cool_setpoint"]  # holding but not switch


def test_missing_group_fallback_tiering():
    """basic first, then everything still ungrouped (and not internal) -> advanced."""
    ir = _ir()
    aug.apply(ir, {"ops": [
        {"group": ["basic"], "where": {"key": "cool_setpoint"}},
        {"group": ["advanced"], "where": {"missing_group": True, "not_tag": "internal"}},
    ]})
    keys = _by_key(ir)
    assert keys["cool_setpoint"]["groups"] == ["basic"]
    assert keys["solar_pump"]["groups"] == ["advanced"]
    assert "groups" not in keys["flow_temp"]  # internal stays ungrouped (expert)


def test_device_block_merged():
    ir = _ir()
    aug.apply(ir, {"device": {"default_groups": ["basic"], "group_labels": {"cooling": "Cooling"}}})
    assert ir["device"]["default_groups"] == ["basic"]
    assert ir["device"]["manufacturer"] == "Acme"  # preserved


def test_emit_moves_modbus_id_into_the_connection_block():
    ir = aug.intermediate({"manufacturer": "Acme", "modbus_id": 20, "model": "X1"})
    text = aug.emit(ir)
    # where modbus_id stood, and no longer right under device:
    assert "  manufacturer: Acme\n  connection:\n    modbus_id: 20\n  model: X1\n" in text
    assert "\n  modbus_id" not in text


def test_emit_writes_the_connection_block_in_one_order():
    ir = aug.intermediate({
        "manufacturer": "Acme", "model": "X1", "modbus_id": 3,
        "connection": {"stopbits": 2, "parity": "N", "baudrate": 9600, "protocol": "rtu"},
    })
    text = aug.emit(ir)
    assert (
        "  connection:\n    protocol: rtu\n    modbus_id: 3\n    baudrate: 9600\n"
        "    parity: N\n    stopbits: 2\n"
    ) in text
    assert yaml.safe_load(text)["device"]["connection"]["parity"] == "N"  # a string, not false


def test_emit_refuses_modbus_id_given_twice():
    ir = aug.intermediate({"manufacturer": "A", "model": "X", "modbus_id": 1,
                           "connection": {"modbus_id": 2}})
    with pytest.raises(ValueError, match="modbus_id is given twice"):
        aug.emit(ir)


def test_a_rule_with_modbus_id_at_the_older_place_replaces_the_sources_value():
    ir = aug.intermediate({"manufacturer": "A", "model": "X",
                           "connection": {"modbus_id": 1, "baudrate": 9600}})
    aug.apply(ir, {"device": {"modbus_id": 5}})
    assert ir["device"]["connection"] == {"modbus_id": 5, "baudrate": 9600}
    assert "modbus_id" not in ir["device"]


def test_emit_reference_as_a_value_or_an_inline_list():
    ir = aug.intermediate({"manufacturer": "A", "model": "X"})
    aug.add_entity(ir, "holding", "code", address=1, reference=362,
                   ha={"platform": "sensor", "name": "Code"})
    aug.add_entity(ir, "holding", "model", address=2, type="string", count=4,
                   reference=["PM5110", "5111"], ha={"platform": "sensor", "name": "Model"})
    text = aug.emit(ir)
    assert "    reference: 362\n" in text
    assert '    reference: [PM5110, "5111"]\n' in text  # a text of digits stays a text
    device = parse_device(yaml.safe_load(text), "t.yaml")
    assert [e.reference for e in device.entities] == [(362,), ("PM5110", "5111")]


def test_none_spec_is_noop():
    ir = _ir()
    assert aug.apply(ir, None) is ir


# --- emitter ---------------------------------------------------------------- #
def test_emit_strips_tags_and_metadata():
    ir = _ir()
    text = aug.emit(ir, header="hdr")
    assert "_tags" not in text and "raw-name" not in text and "doc:extra" not in text
    # the schema directive is always the first line; the provenance header follows it
    assert text.startswith(aug.SCHEMA_DIRECTIVE + "\n")
    assert "\n# hdr\n" in text


def test_emit_opens_with_the_schema_directive():
    """Every generated config's first line is the yaml-language-server modeline
    (CONTRIBUTING.md), so editors validate + autocomplete it — even with no header."""
    text = aug.emit(aug.intermediate({"manufacturer": "A", "model": "B"}))
    assert text.splitlines()[0] == aug.SCHEMA_DIRECTIVE
    assert aug.SCHEMA_DIRECTIVE.startswith("# yaml-language-server: $schema=https://")
    assert aug.SCHEMA_DIRECTIVE.endswith("/docs/device_files.schema.json")


def test_emit_mask_as_hex_and_groups_inline():
    ir = aug.intermediate({"manufacturer": "A", "model": "B"})
    aug.add_entity(ir, "holding", "flags_reg", address=1, mask=0x0F, groups=["basic", "diag"],
                   ha={"platform": "sensor", "name": "Flags"})
    text = aug.emit(ir)
    assert "mask: 0xF" in text
    assert "groups: [basic, diag]" in text


def test_emit_map_block_and_write_value_sequence():
    ir = aug.intermediate({"manufacturer": "A", "model": "B"})
    aug.add_entity(ir, "holding", "mode", address=1, map={0: "Off", 1: "On"},
                   ha={"platform": "select", "name": "Mode"})
    aug.add_entity(ir, "holding", "sync", address=2, write_value=["{{ now().hour }}", "{{ now().minute }}"],
                   ha={"platform": "button", "name": "Sync"})
    text = aug.emit(ir)
    assert '    map:\n      0: "Off"\n      1: "On"\n' in text  # YAML 1.1 bool-likes quoted
    assert "    write_value:\n      - " in text


def test_round_trip_validates_against_schema():
    """emit -> parse_device: the canonical output is a legal device file."""
    ir = _ir()
    aug.apply(ir, {
        "device": {"default_groups": ["basic"], "group_labels": {"cooling": "Cooling"}},
        "ops": [
            {"group": ["basic"], "where": {"key": ["cool_setpoint", "flow_temp"]}},
            {"group": ["cooling"], "where": {"raw_name_matches": r"K(ü|ue)hl"}},
            {"set": {"ha": {"entity_category": "config"}}, "where": {"platform": "number"}},
        ],
    })
    text = aug.emit(ir, header="test")
    device = parse_device(yaml.safe_load(text), filename="test.yaml")
    entities = {e.key: e for e in device.entities}
    assert set(entities["cool_setpoint"].groups) == {"basic", "cooling"}
    assert device.default_groups == ("basic",)
    # tags did not survive into the parsed model or the text
    assert "_tags" not in text


# --- shared translation memory -------------------------------------------------

# A list of {lang: text} units, matched against a source string by any of its values.
_SHARED = [
    {"de": "Sommer", "en": "Summer"},
    {"de": "Auto", "en": "Automatic"},
    {"en": "Cooling", "de": "Kühlung"},
]


def _translations_ir():
    ir = aug.intermediate({"manufacturer": "Acme", "model": "Model X",
                           "group_labels": {"cooling": "Cooling", "x": "Custom Label"}})
    aug.add_entity(ir, "holding", "mode", address=1,
                   map={0: "Sommer", 1: "Auto", 9: "ObskurerModus"},
                   ha={"platform": "select", "name": "Betriebsart"})
    aug.add_entity(ir, "holding", "offset", address=2, map={0: "-5 °C", 1: "0 °C"},
                   ha={"platform": "select", "name": "Offset"})
    ir["translations"] = [{"de": "Model X", "en": "Model One"}]  # device-specific (the model)
    return ir


def test_shared_translations_applied_used_only():
    ir = _translations_ir()
    u_enum, u_names = aug.resolve_translations(ir, _SHARED)
    cat = ir["translations"]
    # model resolves from the device unit; enum + group label from shared (matched by value)
    assert cat["Model X"] == {"de": "Model X", "en": "Model One"}
    assert cat["Sommer"] == {"de": "Sommer", "en": "Summer"}
    assert cat["Auto"] == {"de": "Auto", "en": "Automatic"}
    assert cat["Cooling"] == {"en": "Cooling", "de": "Kühlung"}
    # untranslated used strings are reported, not emitted
    assert "ObskurerModus" not in cat and "ObskurerModus" in u_enum
    assert "Custom Label" not in cat and "Custom Label" in u_enum
    assert "Betriebsart" in u_names
    # pure numeric value labels are neither collected nor reported
    assert "-5 °C" not in cat and "-5 °C" not in u_enum


def test_shared_unit_matches_source_in_either_language():
    # a device whose source string is the ENGLISH value still finds the shared unit
    ir = aug.intermediate({"manufacturer": "Acme", "model": "M"})
    aug.add_entity(ir, "holding", "mode", address=1, map={0: "Summer"},
                   ha={"platform": "select"})
    aug.resolve_translations(ir, _SHARED)
    assert ir["translations"]["Summer"] == {"de": "Sommer", "en": "Summer"}


def test_device_translations_override_shared_per_language():
    ir = _translations_ir()
    # device unit shares 'Auto' with the shared unit, and overrides just the English
    ir["translations"] = [{"de": "Auto", "en": "Auto mode"}]
    aug.resolve_translations(ir, _SHARED)
    assert ir["translations"]["Auto"] == {"de": "Auto", "en": "Auto mode"}


def test_catalog_key_that_is_none_of_its_texts_is_found():
    # a device.yaml catalog: the source string only has to be the key
    doc = {
        "device": {"manufacturer": "Acme", "model": "M"},
        "holding": {
            "a": {"address": 1, "map": {0: "mode_a", 1: "B"}, "ha": {"platform": "sensor"}},
        },
        "translations": {
            "mode_a": {"en": "B", "de": "Betrieb A"},
            "B": {"en": "Mode B", "de": "Betrieb B"},  # also a text of the other entry
        },
    }
    ir = aug.intermediate_from_device_file(doc)
    aug.resolve_translations(ir, [])
    assert ir["translations"] == doc["translations"]


def test_ambiguous_translation_value_warns(caplog):
    # the same value in two units with different text is ambiguous -> warn, keep first
    index = aug._translation_index(
        [{"de": "Kühlen", "en": "Cooling"}, {"en": "Cooling", "de": "Kühlung"}], "test "
    )
    assert "ambiguous" in caplog.text
    assert index["Cooling"] == {"de": "Kühlen", "en": "Cooling"}  # first wins


def test_label_comparison_lint_flags_translated_literal():
    ir = _translations_ir()
    aug.add_entity(ir, "template", "clim", ha={"platform": "climate"},
                   hvac_mode="{{ 'x' if mode == 'Sommer' else 'y' }}",
                   hvac_action="{{ 'z' if key('mode') == 0 else 'w' }}")
    aug.resolve_translations(ir, _SHARED)
    hits = aug.label_comparisons_in_templates(ir, ir["translations"])
    # the '== Sommer' literal is flagged; the key('mode') == 0 comparison is not
    assert hits == {"clim": {"Sommer"}}


def test_load_shared_translations_is_a_list_matched_by_value():
    shared = aug.load_shared_translations()
    assert isinstance(shared, list)
    index = aug._translation_index(shared, "")
    # one unit, found from either language value
    assert index["Sommer"] == index["Summer"] == {"de": "Sommer", "en": "Summer"}
    assert index["Energy & runtime"]["de"] == "Energie & Laufzeit"


def test_translation_that_makes_two_names_equal_is_left_out():
    ir = aug.intermediate({"manufacturer": "Acme", "model": "M"})
    aug.add_entity(ir, "holding", "a", address=1, ha={"platform": "sensor", "name": "Baudrate"})
    aug.add_entity(ir, "holding", "b", address=2, ha={"platform": "sensor", "name": "Baud Rate"})
    aug.add_entity(ir, "holding", "c", address=3, ha={"platform": "sensor", "name": "Sommer"})
    aug.resolve_translations(
        ir, [{"de": "Baudrate", "en": "Baud Rate"}, {"de": "Sommer", "en": "Summer"}]
    )
    # 'Baudrate' would read 'Baud Rate' in English, like its neighbour: not translated
    assert ir["translations"] == {"Sommer": {"de": "Sommer", "en": "Summer"}}
    parse_device(yaml.safe_load(aug.emit(ir)), "x.yaml", language="en")


# --- comments and disabled entities -----------------------------------------


def test_emit_a_comment_above_a_field():
    ir = aug.intermediate({"manufacturer": "A", "model": "X"})
    aug.add_entity(ir, "holding", "t", address=1, invalid_values=[65535],
                   _comments={"invalid_values": "65535 = none\nholding: {}", "mask": "unused",
                              "address": "x " * 80},
                   ha={"platform": "sensor", "name": "T"})
    text = aug.emit(ir)
    assert "    # 65535 = none holding: {}\n    invalid_values: [65535]\n" in text
    assert "unused" not in text  # the field is not there
    lines = text.split("  t:\n")[1].split("\n")
    assert lines[0].startswith("    # x x") and lines[1].startswith("    # x")  # wrapped
    assert all(len(line) <= 96 for line in lines)
    assert parse_device(yaml.safe_load(text), "t.yaml").entities[0].invalid_values == {65535}


def test_emit_disabled_entities_as_comments_and_enable_them():
    doc = {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {"t": {"address": 1, "ha": {"platform": "sensor", "name": "T"}}},
        "_disabled": {
            "holding": {"cmd": {"address": 2, "on_value": 4, "static_value": False,
                                "_warning": "Careful.",
                                "ha": {"platform": "switch", "name": "Cmd"}}},
            "coil": {"c": {"address": 0, "ha": {"platform": "switch", "name": "C"}}},
            "bogus": {"x": {"address": 0}},
            "input": {},
        },
    }
    ir = aug.intermediate_from_device_file(doc, source="test")
    assert set(ir["_disabled"]) == {"holding", "coil"}
    text = aug.emit(ir)
    assert "\n  ## Careful.\n#   cmd:\n#     address: 2\n#     on_value: 4\n" in text
    assert "\ncoil:\n\n  ## Disabled.\n#   c:\n" in text  # a warning even when none is given
    assert [e.key for e in parse_device(yaml.safe_load(text), "t.yaml").entities] == ["t"]
    on = aug.enabled(ir)
    assert "_disabled" not in on
    assert [e["key"] for e in on["holding"]] == ["t", "cmd"]
    assert [e.key for e in parse_device(yaml.safe_load(aug.emit(on)), "t.yaml").entities] == [
        "t", "cmd", "c"]
    assert len(ir["holding"]) == 1  # the intermediate itself is as it was


def test_a_disabled_entity_takes_a_key_and_must_load_when_enabled():
    ir = aug.intermediate({"manufacturer": "A", "model": "X"})
    aug.add_entity(ir, "holding", "t", address=1, ha={"platform": "sensor", "name": "T"})
    ir["_disabled"] = {"holding": [{"key": "t", "address": 2,
                                    "ha": {"platform": "sensor", "name": "T2"}}]}
    with pytest.raises(ValueError, match="t"):
        aug.emit(ir)
    ir["_disabled"] = {"holding": [{"key": "bad", "address": 2, "mask": 4,
                                    "ha": {"platform": "switch", "name": "Bad"}}]}
    with pytest.raises(Exception, match="read_modify_write"):
        aug.build(ir, None, sources=aug.Sources(bundled=Path("/nonexistent/sources")))


def test_rules_do_not_see_disabled_entities():
    ir = aug.intermediate({"manufacturer": "A", "model": "X"})
    aug.add_entity(ir, "holding", "t", address=1, ha={"platform": "sensor", "name": "T"})
    ir["_disabled"] = {"holding": [{"key": "cmd", "address": 2, "static_value": False,
                                    "ha": {"platform": "switch", "name": "Cmd"}}]}
    aug.apply(ir, {"ops": [{"remove": True, "where": {"platform": "switch"}},
                           {"group": ["g"], "where": {"table": "holding"}}]})
    assert "groups" not in ir["_disabled"]["holding"][0]
    assert "#   cmd:" in aug.emit(ir)


def test_a_value_set_on_several_entities_is_not_shared_between_them():
    ir = _ir()
    aug.apply(ir, {"ops": [
        {"set": {"map": {0: "Off"}}, "where": {"table": "holding"}},
        {"set": {"map": {1: "On"}}, "where": {"key": "solar_pump"}},
    ]})
    assert _by_key(ir)["cool_setpoint"]["map"] == {0: "Off"}
    assert _by_key(ir)["solar_pump"]["map"] == {0: "Off", 1: "On"}


@pytest.mark.parametrize(
    "op",
    [
        {"set": {"groups": ["x"]}, "were": {"key": "solar_pump"}},
        {"remove": {"key": "solar_pump"}},
        {"remove": {"where": {"key": "solar_pump"}, "table": "holding"}},
    ],
)
def test_a_misplaced_selector_is_refused_and_not_taken_for_every_entity(op):
    ir = _ir()
    with pytest.raises(ValueError, match="where"):
        aug.apply(ir, {"ops": [op]})
    assert len(_by_key(ir)) == 3


def test_a_users_folder_wins_over_a_bundled_one_for_the_same_import(tmp_path):
    rules = "source: {importer: mbmap, file: x.json}\n"
    for root, slug in (("bundled", "acme-x"), ("user", "my-x")):
        (tmp_path / root / slug).mkdir(parents=True)
        (tmp_path / root / slug / "augment.yaml").write_text(rules, encoding="utf-8")
    # a folder that cannot be read concerns no other device
    (tmp_path / "user" / "a-broken").mkdir()
    (tmp_path / "user" / "a-broken" / "augment.yaml").write_bytes("a: ä".encode("latin-1"))
    sources = aug.Sources(bundled=tmp_path / "bundled", user=tmp_path / "user")
    assert sources.find("mbmap", "x.json") == "my-x"


def test_the_options_of_a_template_select_keep_their_translations():
    ir = _ir()
    aug.add_entity(ir, "template", "mode", options=["Foo", "2"], ha={"platform": "select"})
    enum_like, _names = aug._collect_translatable(ir)
    assert "Foo" in enum_like and "2" not in enum_like
