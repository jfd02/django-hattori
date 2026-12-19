from copy import copy
from dataclasses import dataclass
from typing import Annotated, Any, get_args, get_origin

from pydantic import BaseModel, GetCoreSchemaHandler, create_model
from pydantic_core import core_schema

from hattori import Body

__all__ = ["PatchDict", "PatchName", "create_patch_schema"]


@dataclass(frozen=True)
class PatchName:
    """Name the schema ``PatchDict`` generates, independently of the source class.

    By default the generated model is named ``<SourceSchema>Patch``, which puts
    an internal class name in the OpenAPI document and in every generated
    client. Annotate the source schema to set it explicitly::

        payload: PatchDict[Annotated[FlagsSchema, PatchName("UserFlags")]]

    The name is used verbatim — no ``Patch`` suffix is appended — so renaming
    ``FlagsSchema`` no longer renames a client-facing type.
    """

    name: str


def _submitted_fields(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(exclude_unset=True)


def create_patch_schema(
    schema_cls: type[BaseModel], *, name: str | None = None
) -> type[dict[str, Any]]:
    """Build the all-omittable ``dict``-producing model behind ``PatchDict``.

    ``name`` overrides the generated model's name (and so its OpenAPI
    component name), which otherwise defaults to ``f"{schema_cls.__name__}Patch"``.
    """
    fields: dict[str, Any] = {}
    for f, model_field in schema_cls.model_fields.items():
        field_info = copy(model_field)
        # A default makes the field omittable without widening its type, so an
        # explicit ``null`` is still rejected unless the source schema allows
        # it. The default itself is never validated or seen: it would fail a
        # non-nullable annotation, and ``exclude_unset`` drops it on dump.
        field_info.default = None
        field_info.default_factory = None
        field_info.validate_default = False
        # Pydantic has already resolved string annotations on the source model.
        fields[f] = (model_field.annotation, field_info)
    schema_name = name if name is not None else f"{schema_cls.__name__}Patch"
    optional = create_model(schema_name, __base__=schema_cls, **fields)

    class OptionalDictSchema(dict[str, Any]):
        _wrapped_model = optional

        @classmethod
        def __get_pydantic_core_schema__(
            cls, source: Any, handler: GetCoreSchemaHandler
        ) -> core_schema.CoreSchema:
            return core_schema.no_info_after_validator_function(
                _submitted_fields, handler.generate_schema(cls._wrapped_model)
            )

    return OptionalDictSchema


def _unwrap_annotated(item: Any) -> tuple[Any, str | None]:
    """Split ``Annotated[Schema, PatchName(...)]`` into the schema and the name."""
    if get_origin(item) is not Annotated:
        return item, None
    schema_cls, *metadata = get_args(item)
    name = next(
        (m.name for m in reversed(metadata) if isinstance(m, PatchName)),
        None,
    )
    return schema_cls, name


class PatchDict[T](dict[str, Any]):
    """Validate supplied fields of T and pass them to the endpoint as a dict."""

    def __class_getitem__(cls, item: Any) -> Any:
        schema_cls, name = _unwrap_annotated(item)
        patch = create_patch_schema(schema_cls, name=name)
        return Body[patch]  # type: ignore
