"""Validate the JSON Schema subset used by the registered tools."""

import math


class SchemaDefinitionError(ValueError):
    pass


def check_schema(schema):
    allowed = {"type", "properties", "required", "additionalProperties", "items", "enum", "minItems", "maxItems",
               "minLength", "maxLength", "minimum", "maximum", "description", "default", "title"}
    if not isinstance(schema, dict) or schema.keys() - allowed:
        raise SchemaDefinitionError("Tool schema contains unsupported keywords")
    if schema.get("type") not in {"object", "array", "string", "integer", "number", "boolean", "null", None}:
        raise SchemaDefinitionError("Unsupported schema type")
    if isinstance(schema.get("additionalProperties"), dict):
        raise SchemaDefinitionError("Schema-valued additionalProperties is unsupported")
    for child in schema.get("properties", {}).values():
        check_schema(child)
    if "items" in schema:
        check_schema(schema["items"])


class ValidationError(ValueError):
    def __init__(self, path, reason):
        self.path, self.reason = path, reason
        super().__init__(f"{path}: {reason}")


def validate(value, schema, path="arguments"):
    kind = schema.get("type")
    checks = {"object": isinstance(value, dict), "array": isinstance(value, list),
              "string": isinstance(value, str), "integer": type(value) is int,
              "number": type(value) in (int, float), "boolean": type(value) is bool,
              "null": value is None}
    if kind and not checks.get(kind, False):
        raise ValidationError(path, f"expected {kind}, received {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValidationError(path, f"expected one of {schema['enum']}")
    if kind == "object":
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                raise ValidationError(f"{path}.{name}", "required field is missing")
        for name, item in value.items():
            if name not in properties:
                if schema.get("additionalProperties") is False:
                    raise ValidationError(f"{path}.{name}", "unexpected field")
            else:
                validate(item, properties[name], f"{path}.{name}")
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
            raise ValidationError(path, "array length is outside the allowed range")
        for index, item in enumerate(value):
            validate(item, schema.get("items", {}), f"{path}[{index}]")
    if kind == "string" and not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", float("inf")):
        raise ValidationError(path, "string length is outside the allowed range")
    if kind in {"integer", "number"} and ((type(value) is float and not math.isfinite(value)) or not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf"))):
        raise ValidationError(path, "number is outside the allowed range")


def error_result(exc):
    return {"status": "invalid_arguments", "executed": False, "field": getattr(exc, "path", "arguments"),
            "error": str(exc)}
