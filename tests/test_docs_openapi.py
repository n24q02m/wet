"""Rendering edge cases of the OpenAPI/Swagger to markdown converter."""

from __future__ import annotations

import pytest

from wet.sources.docs import openapi
from wet.sources.docs.openapi import OpenAPIError, render_spec


def _spec(paths: dict, **extra) -> dict:
    return {"openapi": "3.0.3", "info": {"title": "Edge"}, "paths": paths, **extra}


def _render(spec: dict, split: str = "operation") -> str:
    return "\n\n".join(doc.markdown for doc in render_spec(spec, split))


def test_split_mode_is_validated() -> None:
    with pytest.raises(OpenAPIError, match="split must be one of"):
        render_spec(_spec({"/a": {"get": {}}}), "path")


def test_tags_paths_and_duplicate_ids() -> None:
    spec = _spec(
        {
            "/odd": ["not", "a", "path item"],
            "/a": {"get": {"operationId": "same", "tags": ["alpha"]}},
            "/b": {"get": {"operationId": "same", "tags": ["alpha"]}},
            "/c": {"get": {"operationId": "same"}},
        },
        tags=[{"name": "alpha"}, "loose", {"name": "beta", "description": "B"}],
    )
    docs = render_spec(spec)
    assert [doc.anchor for doc in docs] == [
        "operation/same",
        "operation/same-2",
        "operation/same-3",
    ]
    by_tag = render_spec(spec, "tag")
    assert [doc.title for doc in by_tag] == ["alpha", "default"]
    assert by_tag[0].markdown.startswith("# alpha\n\n## GET /a")
    assert render_spec(_spec({"/a": {"get": {}}}, tags="not-a-list"), "tag")


def test_schema_labels_cover_refs_and_shapes() -> None:
    nested: dict = {"type": "string"}
    for _ in range(8):
        nested = {"type": "object", "properties": {"inner": nested}}
    spec = _spec(
        {
            "/things": {
                "post": {
                    "parameters": [
                        {"in": "query"},
                        "not-a-parameter",
                        {"name": "id", "in": "path", "schema": {"$ref": "#/x/Id"}},
                        {"name": "flag", "in": "query", "schema": True},
                    ],
                    "requestBody": {
                        "description": "The thing to store.",
                        "content": {
                            "text/plain": {},
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "allOf": ["bad", {"$ref": "#/x/Loop"}],
                                    "properties": {
                                        "choice": {
                                            "anyOf": [
                                                {"type": "string"},
                                                {"type": "integer"},
                                            ]
                                        },
                                        "maybe": {"type": ["string", "null"]},
                                        "ext": {"$ref": "other.yaml#/Thing"},
                                        "gone": {"$ref": "#/x/Missing"},
                                        "deep": nested,
                                    },
                                }
                            },
                        },
                    },
                    "responses": {"200": "ok", "204": {"description": "Empty"}},
                }
            },
            "/bare": {"get": {"responses": {}}},
        },
        x={"Id": {"type": "string"}, "Loop": {"$ref": "#/x/Loop"}},
    )
    text = _render(spec)
    assert "`id` (path, Id (string), optional)" in text
    assert "`flag` (query, any, optional)" in text
    assert "The thing to store." in text
    assert "one of: string | integer" in text
    assert "string/null" in text
    assert "external reference `other.yaml#/Thing` (not resolved)" in text
    assert "unresolved reference `#/x/Missing`" in text
    assert "(nested too deep)" in text
    assert "`204`: Empty" in text
    assert "`200`" not in text
    assert "**Responses**" not in text.split("# GET /bare", 1)[1]


def test_schema_budgets_truncate_output(monkeypatch) -> None:
    props = {f"field{i}": {"type": "string"} for i in range(5)}
    spec = _spec(
        {
            "/big": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": props}
                            }
                        }
                    }
                }
            }
        }
    )
    monkeypatch.setattr(openapi, "_MAX_SCHEMA_LINES", 2)
    assert "- ... (schema truncated)" in _render(spec)
    monkeypatch.setattr(openapi, "_MAX_SCHEMA_LINES", 300)
    monkeypatch.setattr(openapi, "_MAX_SCHEMA_NODES", 2)
    assert "(...)" in _render(spec)


def test_swagger_body_defaults_to_json() -> None:
    spec = {
        "swagger": "2.0",
        "info": {"title": "Old"},
        "paths": {
            "/items": {
                "post": {
                    "parameters": [
                        {
                            "name": "body",
                            "in": "body",
                            "description": "The new item.",
                            "schema": {"type": "object"},
                        }
                    ],
                    "responses": {"201": {"description": "Created"}},
                }
            }
        },
    }
    text = _render(spec)
    assert "**Request body** (application/json)" in text
    assert "The new item." in text


def _fanout_yaml(branches: int, levels: int) -> bytes:
    """A small YAML spec whose allOf parts alias the next level ``branches`` times."""
    lines = [
        "openapi: 3.0.3",
        "info: {title: Fanout}",
        "components:",
        "  schemas:",
        f"    L{levels - 1}: &l{levels - 1} "
        "{type: object, properties: {leaf: {type: string}}}",
    ]
    for level in range(levels - 2, -1, -1):
        parts = ", ".join([f"*l{level + 1}"] * branches)
        lines.append(f"    L{level}: &l{level} {{allOf: [{parts}]}}")
    lines += [
        "paths:",
        "  /fanout:",
        "    post:",
        "      requestBody: {content: {application/json: {schema: *l0}}}",
    ]
    return "\n".join(lines).encode()


def _fanout_refs(branches: int, levels: int) -> dict:
    """The same fan-out through repeated local ``$ref`` pointers."""
    schemas: dict = {
        f"L{levels - 1}": {"type": "object", "properties": {"leaf": {"type": "string"}}}
    }
    for level in range(levels - 2, -1, -1):
        ref = {"$ref": f"#/components/schemas/L{level + 1}"}
        schemas[f"L{level}"] = {"allOf": [dict(ref) for _ in range(branches)]}
    body = {
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/L0"}}}
    }
    return _spec(
        {"/fanout": {"post": {"requestBody": body}}},
        components={"schemas": schemas},
    )


@pytest.mark.parametrize("form", ["yaml-alias", "ref"])
def test_allof_fanout_renders_fast(form: str) -> None:
    import time

    if form == "yaml-alias":
        spec = openapi.parse_spec(_fanout_yaml(30, 7))
    else:
        spec = _fanout_refs(30, 7)
    started = time.perf_counter()
    text = _render(spec)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f"allOf fan-out took {elapsed:.2f} s"
    assert "`leaf` (string)" in text


def test_allof_merge_spends_the_node_budget(monkeypatch) -> None:
    parts = [{"properties": {f"f{i}": {"type": "string"}}} for i in range(100)]
    spec = _spec(
        {
            "/wide": {
                "post": {
                    "requestBody": {
                        "content": {"application/json": {"schema": {"allOf": parts}}}
                    }
                }
            }
        }
    )
    monkeypatch.setattr(openapi, "_MAX_SCHEMA_NODES", 40)
    text = _render(spec)
    # One node for the schema itself, then one per merged allOf part.
    assert "`f38`" in text
    assert "`f39`" not in text


def test_allof_distinct_fanout_stops_at_the_node_budget() -> None:
    def tree(depth: int, prefix: str) -> dict:
        if depth == 0:
            return {"properties": {prefix: {"type": "string"}}}
        return {"allOf": [tree(depth - 1, f"{prefix}_{i}") for i in range(30)]}

    root = tree(3, "p")
    renderer = openapi._Renderer({}, "openapi3")
    properties, _required = renderer._merged_properties(root, frozenset())
    assert renderer._nodes_left == 0
    assert 0 < len(properties) < openapi._MAX_SCHEMA_NODES


def test_render_deadline_raises(monkeypatch) -> None:
    spec = openapi.parse_spec(_fanout_yaml(4, 4))
    monkeypatch.setattr(openapi, "_MAX_RENDER_SECONDS", 0.0)
    with pytest.raises(OpenAPIError, match="took longer than"):
        _render(spec)
