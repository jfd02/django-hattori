"""Build code discriminators from the actual serialized response alternatives."""

from typing import Any

# Documentation can be carried over from an inner union. Constraints must
# stay on their original branches, so a constrained union cannot be flattened.
_ANNOTATIONS = frozenset({
    "title",
    "description",
    "examples",
    "example",
    "deprecated",
    "readOnly",
    "writeOnly",
})

# Pydantic resolves component names after it visits individual fields.
# This temporary marker travels with the model until that point.
DEFAULTED_CODE = "__hattori_defaulted_code__"

REF_TEMPLATE = "#/components/schemas/{model}"
_PREFIX = REF_TEMPLATE.format(model="")


class CodeUnion:
    """Collect a response's leaves without modifying shared component schemas."""

    def __init__(self, definitions: dict[str, Any]) -> None:
        self.definitions = definitions
        self.branches: list[dict[str, Any]] = []
        self.mapping: dict[str, str] = {}
        self.annotations: dict[str, Any] = {}
        self._defaulted: list[dict[str, Any]] = []

    def _resolve(self, ref: str) -> Any:
        if ref.startswith(_PREFIX):
            return self.definitions.get(ref.removeprefix(_PREFIX))
        return None

    def _code(self, schema: dict[str, Any]) -> str | None:
        if "code" not in schema.get("required", []) and not schema.get(DEFAULTED_CODE):
            return None
        prop = schema.get("properties", {}).get("code")
        seen: set[str] = set()
        while True:
            match prop:
                case {"const": str(value)} | {"enum": [str(value)]}:
                    return value
                case {"$ref": str(ref)} if ref not in seen:
                    seen.add(ref)
                    prop = self._resolve(ref)
                case {"allOf": [inner]}:
                    prop = inner
                case _:
                    return None

    def _record_annotations(self, node: dict[str, Any]) -> None:
        for key, value in node.items():
            if key in _ANNOTATIONS and (key, value) != ("title", "Response"):
                self.annotations.setdefault(key, value)

    def _collect(self, branch: Any, seen: frozenset[str]) -> bool:
        if not isinstance(branch, dict):
            return False
        node = branch
        while isinstance(node.get("$ref"), str):
            ref = node["$ref"]
            definition = self._resolve(ref)
            if ref in seen or not isinstance(definition, dict):
                return False
            seen = seen | {ref}
            code = self._code(definition)
            if code is not None:
                if code in self.mapping:
                    return False
                self.mapping[code] = branch["$ref"]
                self.branches.append(branch)
                if definition.get(DEFAULTED_CODE):
                    self._defaulted.append(definition)
                return True
            if node.keys() - {"$ref"} - _ANNOTATIONS:
                return False
            self._record_annotations(node)
            node = definition

        keyword = "oneOf" if "oneOf" in node else "anyOf"
        if node.keys() - {keyword, "discriminator"} - _ANNOTATIONS:
            return False
        if node.get("discriminator", {}).get("propertyName", "code") != "code":
            return False
        variants = node.get(keyword)
        if not isinstance(variants, list) or not variants:
            return False
        self._record_annotations(node)
        return all(self._collect(child, seen) for child in variants)

    def _collect_response(self, schema: dict[str, Any]) -> bool:
        """Root constraints stay in place. Only nested unions are flattened."""
        if schema.get("discriminator", {}).get("propertyName", "code") != "code":
            return False
        if "$ref" in schema:
            return self._collect({"$ref": schema["$ref"]}, frozenset())
        variants = schema.get("anyOf", schema.get("oneOf"))
        return bool(
            isinstance(variants, list)
            and variants
            and all(self._collect(child, frozenset()) for child in variants)
        )

    def require_codes(self, schema: dict[str, Any], error: bool) -> None:
        """Make defaulted codes required only for actual discriminator candidates.

        A single error body can join another response of that status later.
        A successful response needs multiple distinguishable alternatives.
        """
        if error and schema.get(DEFAULTED_CODE) and self._code(schema) is not None:
            schema.setdefault("required", []).append("code")
        elif self._collect_response(schema) and (error or len(self.branches) > 1):
            for definition in self._defaulted:
                definition.setdefault("required", []).append("code")

    def apply(self, schema: dict[str, Any]) -> None:
        """Change the response only if the entire union can be discriminated."""
        if not self._collect_response(schema) or len(self.branches) < 2:
            return
        schema.pop("anyOf", None)
        schema.pop("$ref", None)
        schema["oneOf"] = self.branches
        discriminator = schema.setdefault("discriminator", {})
        discriminator["propertyName"] = "code"
        discriminator["mapping"] = {**self.mapping, **discriminator.get("mapping", {})}
        for key, value in self.annotations.items():
            schema.setdefault(key, value)
