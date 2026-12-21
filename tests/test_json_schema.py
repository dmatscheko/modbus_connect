"""The generated editor JSON Schema: fresh, sound, and matching the parser."""

import importlib.util
import json
from pathlib import Path

import jsonschema
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO / "docs" / "device_files.schema.json"
DEVICE_DIR = REPO / "custom_components" / "modbus_connect" / "device_configs"

# The generator is a standalone script (like the converters), loaded by path.
_spec = importlib.util.spec_from_file_location(
    "build_json_schema", REPO / "support" / "build_json_schema.py"
)
_gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gen)


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft7Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft7Validator.check_schema(schema)
    return jsonschema.Draft7Validator(schema)


def test_committed_schema_is_fresh():
    """docs/device_files.schema.json must match a fresh generator run.

    On failure: .venv/bin/python support/build_json_schema.py
    """
    assert SCHEMA_PATH.read_text(encoding="utf-8") == _gen.render()


def _stringify_keys(node):
    """YAML integer keys as a language server sees them (JSON: string keys)."""
    if isinstance(node, dict):
        return {
            str(key).lower() if isinstance(key, bool) else str(key): _stringify_keys(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_stringify_keys(value) for value in node]
    return node


BUNDLED = sorted(DEVICE_DIR.glob("*.yaml"))


@pytest.mark.parametrize("path", BUNDLED, ids=[p.name for p in BUNDLED])
def test_bundled_files_validate(validator, path: Path):
    data = _stringify_keys(yaml.safe_load(path.read_text(encoding="utf-8")))
    errors = [
        f"{error.json_path}: {error.message}" for error in validator.iter_errors(data)
    ]
    assert not errors, "\n".join(errors)


# The editor modeline every generated config opens with (see CONTRIBUTING.md); it points
# editors at the very schema this test file validates against.
SCHEMA_DIRECTIVE = (
    "# yaml-language-server: $schema=https://raw.githubusercontent.com/"
    "dmatscheko/modbus_connect/main/docs/device_files.schema.json"
)


@pytest.mark.parametrize("path", BUNDLED, ids=[p.name for p in BUNDLED])
def test_bundled_files_declare_the_schema(path: Path):
    """Every generated config's first line is the yaml-language-server modeline, so an
    editor validates + autocompletes it against docs/device_files.schema.json."""
    first_line = path.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == SCHEMA_DIRECTIVE


BAD_DOCS = {
    "modbus_typo": {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {"t": {"address": 1, "multiplyer": 2, "ha": {"platform": "sensor"}}},
    },
    "ha_typo": {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {"t": {"address": 1, "ha": {"platform": "sensor", "icom": "x"}}},
    },
    "bad_device_class": {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {
            "t": {"address": 1, "ha": {"platform": "sensor", "device_class": "warmth"}}
        },
    },
    "conversion_on_bit_table": {
        "device": {"manufacturer": "A", "model": "X"},
        "coil": {"t": {"address": 1, "multiplier": 2, "ha": {"platform": "switch"}}},
    },
    "number_as_bit_reference": {
        "device": {"manufacturer": "A", "model": "X"},
        "coil": {"t": {"address": 1, "reference": 1, "ha": {"platform": "switch"}}},
    },
    "field_of_other_platform": {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {"t": {"address": 1, "ha": {"platform": "sensor", "min": 1}}},
    },
    "template_missing_required": {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": {"t": {"address": 1, "ha": {"platform": "sensor"}}},
        "template": {"x": {"ha": {"platform": "sensor"}}},
    },
}


@pytest.mark.parametrize("doc", BAD_DOCS.values(), ids=BAD_DOCS.keys())
def test_schema_rejects_mistakes(validator, doc):
    assert list(validator.iter_errors(doc)), "schema accepted a known-bad document"


def test_schema_accepts_what_the_parser_and_the_import_allow(validator):
    """A reference value on a bit table, and a section left without entities
    (an import comments out the ones it cannot convert)."""
    doc = {
        "device": {"manufacturer": "A", "model": "X"},
        "holding": None,
        "coil": {"t": {"address": 1, "reference": True, "ha": {"platform": "switch"}}},
    }
    assert not list(validator.iter_errors(doc))


_SENSOR = {"address": 1, "ha": {"platform": "sensor"}}
_BUTTON = {"address": 2, "write_value": 1, "ha": {"platform": "button"}}
_MODE = {"address": 3, "map": {"0": "Off", "1": "On"}, "internal": True}
_SWITCH = {
    "ha": {"platform": "switch"}, "state": "{{ 1 }}",
    "turn_on": {"entity": "mode", "value": "On"},
    "turn_off": {"entity": "mode", "value": "Off"},
}


@pytest.mark.parametrize(
    ("sections", "valid"),
    [
        ({"holding": {"mode": _MODE}, "template": {"t": _SWITCH}}, True),
        ({"coil": {"t": {"address": 1, "type": "bool", "ha": {"platform": "switch"}}}}, True),
        ({"holding": {"t": _SENSOR}, "template": None}, True),
        ({"holding": {"t": {**_SENSOR, "reference": 1}}}, True),
        ({"holding": {"t": {**_BUTTON, "reference": 1}}}, False),
        ({"holding": {"t": {**_SENSOR, "static_value": 1, "reference": 1}}}, False),
        ({"holding": None, "coil": {}}, False),
        ({}, False),
        ({"holding": {"t": {**_SENSOR, "map": {"0": False}}}}, False),
    ],
)
def test_schema_and_parser_agree(validator, sections, valid):
    from custom_components.modbus_connect.schema import DeviceSchemaError, parse_device

    doc = {"device": {"manufacturer": "A", "model": "X"}, **sections}
    assert (not list(validator.iter_errors(doc))) is valid
    # The parser gets integer keys, as YAML has them.
    parsed = json.loads(json.dumps(doc))
    for entity in (parsed.get("holding") or {}).values():
        if "map" in entity:
            entity["map"] = {int(k): v for k, v in entity["map"].items()}
    if valid:
        parse_device(parsed, "t.yaml")
    else:
        with pytest.raises(DeviceSchemaError):
            parse_device(parsed, "t.yaml")


@pytest.mark.parametrize(
    "entry", [{"ha": {"platform": "sensr"}, "stat": 1}, {"ha": {"name": "x"}},
              {"ha": {"platform": "valve"}}]
)
def test_schema_rejects_a_template_without_a_known_platform(validator, entry):
    doc = {"device": {"manufacturer": "A", "model": "X"},
           "holding": {"t": {"address": 1, "ha": {"platform": "sensor"}}}, "template": {"x": entry}}
    assert list(validator.iter_errors(doc))
