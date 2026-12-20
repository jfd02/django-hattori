"""Build code discriminators from the actual serialized response alternatives."""

from collections.abc import Callable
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

REF_TEMPLATE = "#/components/schemas/{model}"
_PREFIX = REF_TEMPLATE.format(model="")


def constant_string(schema: Any, resolve: Callable[[str], Any]) -> str | None:
    """Read a literal or a single-member string enum, including named aliases."""
    seen: set[str] = set()
    while True:
        match schema:
            case {"const": str(value)} | {"enum": [str(value)]}:
                return value
            case {"$ref": str(ref)} if ref not in seen:
                seen.add(ref)
                schema = resolve(ref)
            case {"allOf": [inner]}:
                schema = inner
            case _:
                return None


class CodeUnion:
    """Collect a response's leaves without modifying shared component schemas."""

    def __init__(self, definitions: dict[str, Any]) -> None:
        self.definitions = definitions
        self.branches: list[dict[str, Any]] = []
        self.mapping: dict[str, str] = {}
        self.annotations: dict[str, Any] = {}

    def _resolve(self, ref: str) -> Any:
        if ref.startswith(_PREFIX):
            return self.definitions.get(ref.removeprefix(_PREFIX))
        return None

    def _code(self, schema: dict[str, Any]) -> str | None:
        if "code" not in schema.get("required", []):
            return None
        return constant_string(schema.get("properties", {}).get("code"), self._resolve)

    def _can_omit_code(self, node: Any, seen: frozenset[str]) -> bool:
        if not isinstance(node, dict) or "code" in node.get("required", []):
            return False
        ref = node.get("$ref")
        if isinstance(ref, str) and ref not in seen:
            return self._can_omit_code(self._resolve(ref), seen | {ref})
        if "properties" in node:
            return True
        return any(
            self._can_omit_code(branch, seen)
            for keyword in ("anyOf", "oneOf")
            for branch in node.get(keyword, [])
        )

    def allow_omitted_code(self, schema: dict[str, Any]) -> None:
        """A tag required for Pydantic validation can be absent on the wire."""
        if (
            schema.get("discriminator", {}).get("propertyName") != "code"
            or "oneOf" not in schema
            or not any(
                self._can_omit_code(branch, frozenset()) for branch in schema["oneOf"]
            )
        ):
            return
        del schema["discriminator"]
        alternatives = schema.pop("oneOf")
        if "anyOf" in schema:
            # The existing anyOf is an independent constraint.
            schema.setdefault("allOf", []).append({"anyOf": alternatives})
        else:
            schema["anyOf"] = alternatives

    def _record_annotations(self, node: dict[str, Any]) -> None:
        for key, value in node.items():
            if key in _ANNOTATIONS and (key, value) != ("title", "Response"):
                self.annotations.setdefault(key, value)

    def _collect(self, branch: Any, seen: frozenset[str]) -> bool:
        if not isinstance(branch, dict):
            return False
        node = branch
        aliases = []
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
                return True
            if node.keys() - {"$ref"} - _ANNOTATIONS:
                return False
            aliases.append(node)
            node = definition

        keyword = "oneOf" if "oneOf" in node else "anyOf"
        if node.keys() - {keyword, "discriminator"} - _ANNOTATIONS:
            return False
        if node.get("discriminator", {}).get("propertyName", "code") != "code":
            return False
        variants = node.get(keyword)
        if not isinstance(variants, list) or not variants:
            return False
        # A leaf's annotations stay on its own reference. Only annotations
        # of unions being flattened move to the combined response.
        for alias in aliases:
            self._record_annotations(alias)
        self._record_annotations(node)
        return all(self._collect(child, seen) for child in variants)

    def _collect_response(self, schema: dict[str, Any]) -> bool:
        """Root constraints stay in place. Only nested unions are flattened."""
        # Sibling keywords are conjunctive. Replacing any of these with
        # another union would silently drop part of the response contract.
        if len(schema.keys() & {"$ref", "anyOf", "oneOf"}) != 1:
            return False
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

    def apply(self, schema: dict[str, Any]) -> None:
        """Change the response only if the entire union can be discriminated."""
        if not self._collect_response(schema) or len(self.branches) < 2:
            return
        schema.pop("anyOf", None)
        schema.pop("$ref", None)
        schema["oneOf"] = self.branches
        discriminator = schema.setdefault("discriminator", {})
        discriminator["propertyName"] = "code"
        # An earlier mapping can point to an alias we just flattened. The
        # final branches supply all of the codes and their actual targets.
        discriminator["mapping"] = self.mapping
        for key, value in self.annotations.items():
            schema.setdefault(key, value)
