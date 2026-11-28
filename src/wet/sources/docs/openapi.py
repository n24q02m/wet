"""Render an OpenAPI 3.x or Swagger 2.0 spec as markdown documents.

The docs store indexes markdown, so an API spec is turned into one markdown
document per operation (``split="operation"``) or one per tag
(``split="tag"``). Only local ``$ref`` pointers (``#/...``) are resolved;
external references are named but never fetched. Cycles, nesting depth, the
number of operations and the work spent per operation (including ``allOf``
merging) are all bounded, and the whole render has a deadline, so a hostile
or very large spec cannot blow up memory or time.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
SPLIT_MODES = ("operation", "tag")
DEFAULT_TAG = "default"

# Nesting depth of rendered schemas, plus per-operation budgets for rendered
# property lines and visited schema nodes (YAML aliases and repeated $ref
# pointers can share one node many times over, so the node budget is what
# bounds the work). Every allOf part merged also spends one node. A wall-clock
# deadline caps the whole render on top of the budgets.
_MAX_SCHEMA_DEPTH = 6
_MAX_SCHEMA_LINES = 300
_MAX_SCHEMA_NODES = 2000
_MAX_ENUM_VALUES = 20
_MAX_RENDER_SECONDS = 30.0


class OpenAPIError(ValueError):
    """The spec cannot be parsed or rendered."""


@dataclass(frozen=True)
class SpecDocument:
    """One markdown document rendered from a spec."""

    anchor: str  # "operation/<id>" or "tag/<name>"
    title: str
    topic: str | None
    markdown: str


@dataclass(frozen=True)
class _Operation:
    method: str
    path: str
    op_id: str
    tags: tuple[str, ...]
    node: dict
    shared_params: tuple[Any, ...]


def parse_spec(raw: bytes) -> dict:
    """Parse JSON or YAML bytes and check that they hold an OpenAPI/Swagger spec."""
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        import yaml

        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise OpenAPIError("spec is not valid JSON or YAML") from exc
    if not isinstance(data, dict):
        raise OpenAPIError("spec must be a mapping at the top level")
    spec_flavor(data)
    if not isinstance(data.get("paths"), dict):
        raise OpenAPIError("spec 'paths' must be a mapping of path to operations")
    return data


def spec_flavor(spec: dict) -> str:
    """Return ``"openapi3"`` or ``"swagger2"``, or raise for anything else."""
    openapi = spec.get("openapi")
    if openapi is not None and str(openapi).startswith("3."):
        return "openapi3"
    swagger = spec.get("swagger")
    if swagger is not None and str(swagger) in ("2", "2.0"):
        return "swagger2"
    raise OpenAPIError("document is not an OpenAPI 3.x or Swagger 2.0 spec")


def spec_title(spec: dict) -> str:
    """Return ``info.title`` or an empty string."""
    info = spec.get("info")
    title = info.get("title") if isinstance(info, dict) else None
    return str(title).strip() if title else ""


def render_spec(
    spec: dict, split: str = "operation", *, max_operations: int = 2000
) -> list[SpecDocument]:
    """Render ``spec`` into markdown documents, one per operation or per tag."""
    if split not in SPLIT_MODES:
        raise OpenAPIError(f"split must be one of {', '.join(SPLIT_MODES)}")
    renderer = _Renderer(spec, spec_flavor(spec))
    operations = _collect_operations(spec, renderer, max_operations)
    if not operations:
        raise OpenAPIError("spec has no operations to import")
    if split == "operation":
        return [
            SpecDocument(
                anchor=f"operation/{op.op_id}",
                title=f"{op.method.upper()} {op.path}",
                topic=op.tags[0] if op.tags else None,
                markdown=renderer.operation_markdown(op, level=1),
            )
            for op in operations
        ]

    by_tag: dict[str, list[_Operation]] = {}
    for op in operations:
        for tag in op.tags or (DEFAULT_TAG,):
            by_tag.setdefault(tag, []).append(op)
    descriptions = _tag_descriptions(spec)
    docs: list[SpecDocument] = []
    for tag, ops in by_tag.items():
        parts = [f"# {tag}"]
        if descriptions.get(tag):
            parts.append(descriptions[tag])
        parts.extend(renderer.operation_markdown(op, level=2) for op in ops)
        docs.append(
            SpecDocument(
                anchor=f"tag/{tag}",
                title=tag,
                topic=tag,
                markdown="\n\n".join(parts) + "\n",
            )
        )
    return docs


def _tag_descriptions(spec: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    tags = spec.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, dict) and tag.get("name") and tag.get("description"):
                out[str(tag["name"])] = _one_line(tag["description"])
    return out


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "operation"


def _collect_operations(
    spec: dict, renderer: _Renderer, max_operations: int
) -> list[_Operation]:
    operations: list[_Operation] = []
    seen_ids: set[str] = set()
    for path, raw_item in spec["paths"].items():
        item = renderer.deref(raw_item)[0]
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters")
        shared_params = tuple(shared) if isinstance(shared, list) else ()
        for method in HTTP_METHODS:
            node = item.get(method)
            if not isinstance(node, dict):
                continue
            if len(operations) >= max_operations:
                raise OpenAPIError(f"spec has more than {max_operations} operations")
            base_id = str(node.get("operationId") or _slug(f"{method}{path}"))
            op_id = base_id
            suffix = 2
            while op_id in seen_ids:
                op_id = f"{base_id}-{suffix}"
                suffix += 1
            seen_ids.add(op_id)
            raw_tags = node.get("tags")
            tags = (
                tuple(str(t) for t in raw_tags if t)
                if isinstance(raw_tags, list)
                else ()
            )
            operations.append(
                _Operation(
                    method=method,
                    path=str(path),
                    op_id=op_id,
                    tags=tags,
                    node=node,
                    shared_params=shared_params,
                )
            )
    return operations


class _Renderer:
    """Turns operations and schemas into markdown with bounded expansion."""

    def __init__(self, spec: dict, flavor: str) -> None:
        self.spec = spec
        self.flavor = flavor
        self._lines_left = _MAX_SCHEMA_LINES
        self._nodes_left = _MAX_SCHEMA_NODES
        # allOf merges already done in the current operation, keyed by the
        # node identity and depth: a shared node is merged once, not once per
        # reference to it.
        self._merged: dict[tuple[int, int], tuple[dict, set[str]]] = {}
        self._deadline = time.monotonic() + _MAX_RENDER_SECONDS

    # -- references -------------------------------------------------------

    def deref(self, node: Any, stack: frozenset[str] = frozenset()) -> tuple:
        """Follow local ``$ref`` chains.

        Returns ``(node, ref_name, refs, cycle)``: the resolved node, the last
        reference name, every reference followed, and whether a reference
        pointed back into ``stack`` (or the chain was too long).
        """
        name: str | None = None
        refs: list[str] = []
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            ref = node["$ref"]
            name = ref.rsplit("/", 1)[-1] or ref
            if ref in stack or ref in refs or len(refs) >= _MAX_SCHEMA_DEPTH:
                return node, name, tuple(refs), True
            refs.append(ref)
            if not ref.startswith("#/"):
                note = f"external reference `{ref}` (not resolved)"
                return {"description": note}, name, tuple(refs), False
            target: Any = self.spec
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    note = f"unresolved reference `{ref}`"
                    return {"description": note}, name, tuple(refs), False
                target = target[part]
            node = target
        return node, name, tuple(refs), False

    # -- schemas ----------------------------------------------------------

    def _take_line(self) -> bool:
        if self._lines_left <= 0:
            return False
        self._lines_left -= 1
        return True

    def _take_node(self) -> bool:
        """Spend one unit of the node budget; False once it is used up."""
        if time.monotonic() > self._deadline:
            raise OpenAPIError(
                f"spec rendering took longer than {_MAX_RENDER_SECONDS:g} s"
            )
        if self._nodes_left <= 0:
            return False
        self._nodes_left -= 1
        return True

    def schema_label(
        self, schema: Any, stack: frozenset[str], depth: int
    ) -> tuple[str, list[str]]:
        """Return a one-line type label and the nested property lines."""
        if not self._take_node():
            return "...", []
        node, name, refs, cycle = self.deref(schema, stack)
        if cycle:
            return f"{name} (circular)", []
        if not isinstance(node, dict):
            return "any", []
        stack = stack | set(refs)
        if depth > _MAX_SCHEMA_DEPTH:
            return f"{name or 'object'} (nested too deep)", []

        for combinator in ("oneOf", "anyOf"):
            options = node.get(combinator)
            if isinstance(options, list) and options:
                labels = [self.schema_label(o, stack, depth + 1)[0] for o in options]
                return f"one of: {' | '.join(labels)}", []

        typ = node.get("type")
        if isinstance(typ, list):
            typ = "/".join(str(t) for t in typ)
        if typ == "array" or "items" in node:
            item_label, item_lines = self.schema_label(
                node.get("items", {}), stack, depth
            )
            return f"array of {item_label}", item_lines
        properties, required = self._merged_properties(node, stack)
        if properties:
            lines = self._property_lines(properties, required, stack, depth)
            return name or "object", lines

        label = str(typ) if typ else (name or "any")
        if name and typ and name != typ:
            label = f"{name} ({typ})"
        fmt = node.get("format")
        if fmt:
            label += f", {fmt}"
        enum = node.get("enum")
        if isinstance(enum, list) and enum:
            values = ", ".join(str(v) for v in enum[:_MAX_ENUM_VALUES])
            more = ", ..." if len(enum) > _MAX_ENUM_VALUES else ""
            label += f", one of: {values}{more}"
        return label, []

    def _merged_properties(
        self, node: dict, stack: frozenset[str], depth: int = 0
    ) -> tuple[dict, set[str]]:
        """Collect ``properties``/``required`` of ``node`` and its ``allOf`` parts.

        Each part spends one node of the budget, so a wide or deeply shared
        ``allOf`` tree stops merging once the budget is gone. Results are
        memoised per node for the current operation; callers must not
        mutate the returned values.
        """
        key = (id(node), depth)
        cached = self._merged.get(key)
        if cached is not None:
            return cached
        properties: dict = {}
        required: set[str] = set()
        all_of = node.get("allOf")
        if isinstance(all_of, list) and depth <= _MAX_SCHEMA_DEPTH:
            for part in all_of:
                if not self._take_node():
                    break
                resolved, _name, refs, cycle = self.deref(part, stack)
                if cycle or not isinstance(resolved, dict):
                    continue
                props, req = self._merged_properties(
                    resolved, stack | set(refs), depth + 1
                )
                properties.update(props)
                required |= req
        props = node.get("properties")
        if isinstance(props, dict):
            properties.update(props)
        req = node.get("required")
        if isinstance(req, list):
            required.update(str(r) for r in req)
        self._merged[key] = (properties, required)
        return properties, required

    def _property_lines(
        self,
        properties: dict,
        required: set[str],
        stack: frozenset[str],
        depth: int,
    ) -> list[str]:
        pad = "  " * depth
        lines: list[str] = []
        for prop_name, prop_schema in properties.items():
            if not self._take_line():
                lines.append(f"{pad}- ... (schema truncated)")
                break
            label, children = self.schema_label(prop_schema, stack, depth + 1)
            flag = ", required" if str(prop_name) in required else ""
            desc = _description(self.deref(prop_schema, stack)[0])
            tail = f": {desc}" if desc else ""
            lines.append(f"{pad}- `{prop_name}` ({label}{flag}){tail}")
            lines.extend(children)
        return lines

    def _schema_block(self, schema: Any) -> list[str]:
        label, lines = self.schema_label(schema, frozenset(), 0)
        return [f"Schema: {label}", *lines]

    # -- operations -------------------------------------------------------

    def _parameters(self, op: _Operation) -> list[dict]:
        own = op.node.get("parameters")
        own_params = own if isinstance(own, list) else []
        merged: dict[tuple[str, str], dict] = {}
        for raw in (*op.shared_params, *own_params):
            param = self.deref(raw)[0]
            if isinstance(param, dict) and param.get("name"):
                key = (str(param["name"]), str(param.get("in", "")))
                merged[key] = param
        return list(merged.values())

    def operation_markdown(self, op: _Operation, level: int) -> str:
        """Render one operation under a heading of the given level."""
        self._lines_left = _MAX_SCHEMA_LINES
        self._nodes_left = _MAX_SCHEMA_NODES
        self._merged = {}
        node = op.node
        out = [f"{'#' * level} {op.method.upper()} {op.path}"]
        meta = [f"**Operation:** `{op.op_id}`"]
        if op.tags:
            meta.append(f"**Tags:** {', '.join(op.tags)}")
        if node.get("deprecated"):
            meta.append("**Deprecated:** yes")
        out.append("\n".join(meta))
        for key in ("summary", "description"):
            if node.get(key):
                out.append(str(node[key]).strip())

        params = self._parameters(op)
        plain = [p for p in params if p.get("in") != "body"]
        if plain:
            lines = ["**Parameters**", ""]
            for param in plain:
                label, _ = self.schema_label(param.get("schema", param), frozenset(), 1)
                flag = "required" if param.get("required") else "optional"
                desc = _description(param)
                tail = f": {desc}" if desc else ""
                lines.append(
                    f"- `{param['name']}` ({param.get('in', '?')}, {label}, "
                    f"{flag}){tail}"
                )
            out.append("\n".join(lines))

        body_params = [p for p in params if p.get("in") == "body"]
        body = self._request_body(node, body_params)
        if body:
            out.append(body)
        responses = self._responses(node)
        if responses:
            out.append(responses)
        return "\n\n".join(out)

    def _request_body(self, node: dict, body_params: list[dict]) -> str:
        if self.flavor == "swagger2":
            if not body_params:
                return ""
            param = body_params[0]
            media = _media_types(node.get("consumes") or self.spec.get("consumes"))
            flag = ", required" if param.get("required") else ""
            lines = [f"**Request body** ({media}{flag})"]
            if _description(param):
                lines.append(_description(param))
            lines.extend(["", *self._schema_block(param.get("schema", {}))])
            return "\n".join(lines)

        raw = node.get("requestBody")
        body = self.deref(raw)[0] if raw is not None else None
        if not isinstance(body, dict):
            return ""
        content = body.get("content")
        content = content if isinstance(content, dict) else {}
        media = ", ".join(str(k) for k in content) or "no content"
        flag = ", required" if body.get("required") else ""
        lines = [f"**Request body** ({media}{flag})"]
        if _description(body):
            lines.append(_description(body))
        for media_type, media_node in content.items():
            if isinstance(media_node, dict) and "schema" in media_node:
                lines.extend(
                    ["", f"{media_type}:", *self._schema_block(media_node["schema"])]
                )
        return "\n".join(lines)

    def _responses(self, node: dict) -> str:
        responses = node.get("responses")
        if not isinstance(responses, dict) or not responses:
            return ""
        lines = ["**Responses**", ""]
        for status, raw in responses.items():
            response = self.deref(raw)[0]
            if not isinstance(response, dict):
                continue
            desc = _description(response)
            lines.append(f"- `{status}`" + (f": {desc}" if desc else ""))
            for media_type, schema in self._response_schemas(node, response):
                label, nested = self.schema_label(schema, frozenset(), 2)
                lines.append(f"  - {media_type}: {label}")
                lines.extend(nested)
        return "\n".join(lines)

    def _response_schemas(self, node: dict, response: dict) -> list[tuple[str, Any]]:
        if self.flavor == "swagger2":
            if "schema" not in response:
                return []
            media = _media_types(node.get("produces") or self.spec.get("produces"))
            return [(media, response["schema"])]
        content = response.get("content")
        if not isinstance(content, dict):
            return []
        return [
            (str(media_type), media["schema"])
            for media_type, media in content.items()
            if isinstance(media, dict) and "schema" in media
        ]


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _description(node: Any) -> str:
    if isinstance(node, dict) and node.get("description"):
        return _one_line(node["description"])
    return ""


def _media_types(value: Any) -> str:
    if isinstance(value, list) and value:
        return ", ".join(str(v) for v in value)
    return "application/json"
