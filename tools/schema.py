"""Minimal JSON-Schema subset for tool schemas.

The goal is not to implement the full JSON Schema specification. The goal is
to catch the failure modes we actually see from small local models:

- missing required arguments
- wrong scalar type (string vs integer vs boolean)
- invalid enum values
- out-of-range numbers
- malformed nested objects/arrays

Keeping this dependency-free makes it usable in the core loop without adding
`jsonschema` to every install.
"""
from __future__ import annotations

import re
from typing import Any


_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def _type_error(value: Any, expected: str, path: str) -> str | None:
    check = _TYPE_CHECKS.get(expected)
    if check is None:
        return f"{path}: unsupported schema type {expected!r}"
    if not check(value):
        return f"{path}: expected {expected}, got {type(value).__name__}"
    return None


def _value_error(value: Any, schema: dict, path: str) -> str | None:
    if not isinstance(schema, dict):
        return f"{path}: schema must be an object"

    expected = schema.get("type")
    if expected is not None:
        error = _type_error(value, expected, path)
        if error:
            return error

    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return f"{path}: must be one of {enum!r}"

    if isinstance(value, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        if isinstance(min_len, int) and len(value) < min_len:
            return f"{path}: shorter than minLength={min_len}"
        if isinstance(max_len, int) and len(value) > max_len:
            return f"{path}: longer than maxLength={max_len}"
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    return f"{path}: does not match pattern {pattern!r}"
            except re.error:
                return f"{path}: schema has an invalid pattern"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return f"{path}: below minimum={minimum}"
        if isinstance(maximum, (int, float)) and value > maximum:
            return f"{path}: above maximum={maximum}"

    if isinstance(value, dict):
        error = _object_error(value, schema, path)
        if error:
            return error

    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            error = _value_error(item, schema["items"], f"{path}[{index}]")
            if error:
                return error

    return None


def _object_error(value: dict, schema: dict, path: str) -> str | None:
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return f"{path}: properties must be an object"

    required = schema.get("required", [])
    if not isinstance(required, list):
        return f"{path}: required must be an array"
    for name in required:
        if not isinstance(name, str):
            return f"{path}: required entries must be strings"
        if name not in value:
            return f"{path}: missing required argument {name!r}"

    additional = schema.get("additionalProperties", True)
    for name, item in value.items():
        child = properties.get(name)
        if child is None:
            if additional is False:
                return f"{path}: unexpected argument {name!r}"
            continue
        error = _value_error(item, child, f"{path}.{name}")
        if error:
            return error

    return None


def validate_arguments(schema: dict | None, arguments: Any) -> str | None:
    """Return an error string, or None when the arguments look valid."""
    if schema is None:
        return None
    if not isinstance(arguments, dict):
        return "arguments must be a JSON object"
    return _object_error(arguments, schema, "arguments")


def validate_tool_schema(schema: Any, expected_name: str | None = None) -> str | None:
    """Validate the shape of an OpenAI-style tool definition.

    Accepts either a full ``{"type": "function", "function": {...}}`` entry or
    the inner function object. Returns an error string or None.
    """
    if not isinstance(schema, dict):
        return "tool schema must be an object"

    function = schema.get("function") if "function" in schema else schema
    if not isinstance(function, dict):
        return "tool schema.function must be an object"

    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        return "tool schema.function.name is required"
    if not _NAME_RE.match(name):
        return f"tool name {name!r} must contain only letters, numbers, and underscores"
    if expected_name is not None and name != expected_name:
        return f"tool name {name!r} does not match file name {expected_name!r}"

    description = function.get("description")
    if not isinstance(description, str) or not description.strip():
        return f"tool {name!r} needs a non-empty description"

    parameters = function.get("parameters", {"type": "object", "properties": {}})
    if not isinstance(parameters, dict):
        return f"tool {name!r} parameters must be an object"
    if parameters.get("type", "object") != "object":
        return f"tool {name!r} parameters.type must be 'object'"

    return _object_schema_error(parameters, f"{name}.parameters")


def _object_schema_error(schema: dict, path: str) -> str | None:
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return f"{path}.properties must be an object"

    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        return f"{path}.required must be an array of strings"

    for name in required:
        if name not in properties:
            return f"{path}: required argument {name!r} is not declared in properties"

    for name, child in properties.items():
        if not isinstance(child, dict):
            return f"{path}.{name}: schema must be an object"
        child_type = child.get("type")
        if child_type is not None and child_type not in _TYPE_CHECKS:
            return f"{path}.{name}: unsupported type {child_type!r}"
        if child_type == "object" or "properties" in child:
            error = _object_schema_error(child, f"{path}.{name}")
            if error:
                return error
        if child_type == "array" and "items" in child:
            if not isinstance(child["items"], dict):
                return f"{path}.{name}.items must be an object"

    return None
