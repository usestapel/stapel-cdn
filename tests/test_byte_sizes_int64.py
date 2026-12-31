"""Byte sizes in the public contract are declared ``format: int64``.

An ``integer`` without a format is 32-bit to a typed client generator. The
fields are found by a rule on their names, so a new byte size is checked
without anyone remembering this file.
"""
import json
from pathlib import Path

import pytest

from stapel_core.comm.functions import function_registry

ROOT = Path(__file__).resolve().parent.parent
OPENAPI = ("docs/schema.json", "docs/schema.v2.json")
MODELS = ("Audio", "FileModel", "Image", "Video")
EXPECTED = sorted(
    f"{doc}:{field}"
    for doc in OPENAPI
    for field in (
        *(f"{model}.original_size" for model in MODELS),
        *(f"{model}.render_meta.bytes" for model in MODELS),
        "DescribeManyResponse.items.bytes",
    )
)


def _is_byte_size(name):
    return "bytes" in name.split("_") or name == "size" or name.endswith("_size")


def _is_integer(schema):
    kind = schema.get("type")
    return "integer" in (kind if isinstance(kind, list) else [kind])


def _integers(node, owner):
    """``(owner.name, schema)`` of every integer property or parameter."""
    if isinstance(node, list):
        for item in node:
            yield from _integers(item, owner)
        return
    if not isinstance(node, dict):
        return
    for name, schema in (node.get("properties") or {}).items():
        if _is_integer(schema):
            yield f"{owner}.{name}", schema
        yield from _integers(schema, f"{owner}.{name}")
    if "in" in node and _is_integer(node.get("schema") or {}):
        yield f"{owner}.{node['name']}", node["schema"]
    for key, child in node.items():
        if key != "properties":
            yield from _integers(child, owner)


def _byte_sizes(node, owner):
    return {
        name: schema for name, schema in _integers(node, owner)
        if _is_byte_size(name.rsplit(".", 1)[-1])
    }


def _contract():
    found = {}
    for doc in OPENAPI:
        spec = json.loads((ROOT / doc).read_text())
        for section in (spec["components"]["schemas"], spec["paths"]):
            for owner, node in section.items():
                found.update(_byte_sizes(node, f"{doc}:{owner}"))
    for path in sorted((ROOT / "schemas").rglob("*.json")):
        found.update(_byte_sizes(json.loads(path.read_text()), path.stem))
    return found


def _functions():
    import stapel_cdn.functions  # noqa: F401 - registers them

    found = {}
    names = [n for n in function_registry.names() if n.startswith("cdn.")]
    assert "cdn.describe" in names
    for name in names:
        schema = function_registry._schemas.get(name)
        found.update(_byte_sizes(schema or {}, name))
    return found


def test_every_byte_size_in_the_contract_is_int64():
    found = _contract()
    assert sorted(found) == EXPECTED
    assert [k for k, v in found.items() if v.get("format") != "int64"] == []


def test_every_byte_size_in_a_function_schema_is_int64():
    assert [k for k, v in _functions().items() if v.get("format") != "int64"] == []


@pytest.mark.parametrize("name,yes", [
    ("bytes", True), ("original_size", True), ("max_bytes", True), ("size", True),
    ("width", False), ("resized", False),
])
def test_the_name_rule(name, yes):
    assert _is_byte_size(name) is yes
