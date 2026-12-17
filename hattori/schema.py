"""
`Schema` is a thin alias for `pydantic.BaseModel`, kept separate because "Model"
is already overloaded in Django for ORM models.

Schemas are *strict data types*: they validate from dicts and accept explicit
kwargs. Unlike pydantic's `from_attributes=True`, hattori does **not** coerce
arbitrary Django ORM instances into schemas automatically. If you want to turn
a `User` model into a `UserSchema`, construct it explicitly:

    return UserSchema(id=user.id, username=user.username, email=user.email)

That coupling is the user's to own, not the framework's.
"""

from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    dataclass_transform,
    get_args,
    get_origin,
    no_type_check,
)

import pydantic
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import (
    DEFAULT_REF_TEMPLATE,
    CoreRef,
    DefsRef,
    GenerateJsonSchema,
    JsonSchemaMode,
    JsonSchemaValue,
)
from pydantic_core import core_schema

if TYPE_CHECKING:
    from pydantic._internal._model_construction import ModelMetaclass
else:
    ModelMetaclass = type(BaseModel)


type CoreSchemaField = (
    core_schema.ModelField
    | core_schema.DataclassField
    | core_schema.TypedDictField
    | core_schema.ComputedField
)


pydantic_version = list(map(int, pydantic.VERSION.split(".")[:2]))

__all__ = ["BaseModel", "Field", "Schema"]


# Keys whose value is a payload rather than schema, so its own keys are data.
_PAYLOAD_KEYWORDS = frozenset({"default", "example", "examples"})


def _sorted_schema(value: Any, parent_key: str | None) -> Any:
    if parent_key in _PAYLOAD_KEYWORDS:
        return value
    if isinstance(value, dict):
        keys = value if parent_key == "properties" else sorted(value)
        return {key: _sorted_schema(value[key], key) for key in keys}
    if isinstance(value, list):
        return [_sorted_schema(item, parent_key) for item in value]
    return value


# Node types a model validator wraps a model's own node in. The model's ref
# moves out onto the outermost of them.
_MODEL_VALIDATOR_NODES = frozenset({
    "function-before",
    "function-after",
    "function-wrap",
})


def _literal_values(params: tuple[Any, ...]) -> list[str]:
    values: list[str] = []
    for param in params:
        if get_origin(param) is Literal:
            values.extend(
                str(arg.value) if isinstance(arg, Enum) else str(arg)
                for arg in get_args(param)
            )
        elif isinstance(param, Enum):
            values.append(str(param.value))
    return values


class _SchemaNames(GenerateJsonSchema):
    use_titles = False

    def _component_name(self, schema: Any) -> str | None:
        while schema["type"] in _MODEL_VALIDATOR_NODES:
            schema = schema["schema"]
        if schema["type"] != "model" or not isinstance(schema["cls"], _SchemaMetaclass):
            return None
        model: type[Schema] = schema["cls"]
        if self.use_titles and (title := model.model_config.get("title")):
            return title
        # Pydantic builds generic refs from the origin and arguments even
        # when model_parametrized_name gives the class a different name.
        if _literal_values(model.__pydantic_generic_metadata__["args"]):
            return model.__name__
        return None

    def generate_inner(
        self, schema: core_schema.CoreSchema | CoreSchemaField
    ) -> JsonSchemaValue:
        if "ref" in schema and (name := self._component_name(schema)):
            self._prefer_name(CoreRef(schema["ref"]), name)  # type: ignore[typeddict-item]
        return super().generate_inner(schema)

    def _prefer_name(self, core_ref: CoreRef, title: str) -> None:
        # The component name goes ahead of Pydantic's own choices, which stay as the
        # fallbacks when two schemas want the same name. Pydantic picks among
        # the choices only once the whole document is generated, so adding to
        # them holds even for a ref it handed out before reaching its node.
        defs_ref, _ = self.get_cache_defs_ref_schema(core_ref)
        choices = self._prioritized_defsref_choices[defs_ref]
        name = DefsRef(self.normalize_name(title))
        if choices[0] == name:
            return
        # Pydantic's first two choices are the bare name and the name with the
        # mode suffix (`-Input` or `-Output`) it adds when a schema differs
        # between validation and serialization.
        mode_suffix = choices[1].removeprefix(choices[0])
        choices[:0] = [name, DefsRef(name + mode_suffix)]


class HattoriGenerateJsonSchema(_SchemaNames):
    use_titles = True

    def get_decimal_pattern(self, schema: Any) -> str | None:
        # Pydantic 2.14 stopped documenting which strings a decimal accepts.
        # Keep the pattern, which reflects `max_digits` and `decimal_places`,
        # so the spec still states the limits the API validates. Earlier
        # Pydantic versions add the pattern themselves and never call this.
        pattern: str = self.build_decimal_pattern(schema)
        return pattern

    def _get_alias_name(self, field: CoreSchemaField, name: str) -> str:
        # A model that does not validate by alias (`validate_by_alias=False`)
        # reads each field by its name, so that is the name it documents.
        # Pydantic names it by its validation alias whatever the config says.
        if (
            self.mode == "validation"
            and field["type"] != "computed-field"
            and not self._config.validate_by_alias
        ):
            return name
        return super()._get_alias_name(field, name)

    def sort(
        self, value: JsonSchemaValue, parent_key: str | None = None
    ) -> JsonSchemaValue:
        # Pydantic sorts every key alphabetically, sparing only `properties` and
        # the top level of a `default`. An example object would come out with
        # its fields in a different order from the model it is an example of.
        sorted_schema: JsonSchemaValue = _sorted_schema(value, parent_key)
        return sorted_schema

    def default_schema(self, schema: Any) -> JsonSchemaValue:
        # Pydantic default renders null's and default_factory's, which breaks
        # swagger and django model callable defaults. Override accordingly.
        json_schema = self.generate_inner(schema["schema"])

        default = None
        if "default" in schema and schema["default"] is not None:
            default = self.encode_default(schema["default"])

        if "$ref" in json_schema:
            result = {"allOf": [json_schema]}
        else:
            result = json_schema

        if default is not None:
            result["default"] = default

        return result


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class _SchemaMetaclass(ModelMetaclass):
    @no_type_check
    def __new__(cls, name, bases, namespace, **kwargs):
        # A title names only the class that declares it. Pydantic copies
        # `model_config`, title included, into every subclass, which is a
        # different schema, so a subclass that declares none goes back to its
        # class name. Read before Pydantic writes the merged config back into
        # `namespace`.
        titled = "title" in kwargs or "title" in namespace.get("model_config", {})
        if not titled and any(
            getattr(base, "model_config", {}).get("title") for base in bases
        ):
            kwargs["title"] = None
        return super().__new__(cls, name, bases, namespace, **kwargs)


class Schema(BaseModel, metaclass=_SchemaMetaclass):
    model_config = ConfigDict()

    @classmethod
    def model_parametrized_name(cls, params: tuple[Any, ...]) -> str:
        """Give literal specializations names such as ErrorResponse_not_found."""
        values = _literal_values(params)
        if values:
            return "_".join([cls.__name__, *values])
        return super().model_parametrized_name(params)

    @classmethod
    def model_json_schema(
        cls,
        by_alias: bool | None = None,
        ref_template: str = DEFAULT_REF_TEMPLATE,
        schema_generator: type[GenerateJsonSchema] = _SchemaNames,
        mode: JsonSchemaMode = "validation",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Keep Pydantic's schema defaults and use the model's literal names for $defs."""
        if by_alias is not None:
            kwargs["by_alias"] = by_alias
        return super().model_json_schema(
            ref_template=ref_template,
            schema_generator=schema_generator,
            mode=mode,
            **kwargs,
        )

    @classmethod
    def json_schema(cls) -> dict[str, Any]:
        return cls.model_json_schema(schema_generator=HattoriGenerateJsonSchema)
