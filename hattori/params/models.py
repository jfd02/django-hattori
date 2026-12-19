import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    TypeVar,
    cast,
)

from django.conf import settings
from django.http import HttpRequest
from pydantic import BaseModel
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError, SchemaValidator, core_schema

from hattori.errors import HttpError
from hattori.responses import json_loads

if TYPE_CHECKING:
    from hattori import HattoriAPI  # pragma: no cover

__all__ = [
    "ParamModel",
    "QueryModel",
    "PathModel",
    "HeaderModel",
    "CookieModel",
    "BodyModel",
    "FormModel",
    "FileModel",
]

TModel = TypeVar("TModel", bound="ParamModel")
type TModels = list[type[ParamModel]]


@dataclass
class ParamBinding:
    """How an endpoint's parameters map to the request and back to public error paths."""

    flatten_map: dict[str, tuple[str, ...]] = field(default_factory=dict)
    reverse_map: dict[tuple[str, ...], tuple[str, ...]] = field(default_factory=dict)
    defaulted_models: list[tuple[str, ...]] = field(default_factory=list)
    collection_fields: list[str] = field(default_factory=list)
    csv_fields: list[str] = field(default_factory=list)
    body_key: str | None = None
    body_validator: SchemaValidator | None = None
    multipart_parts: dict[str, str] = field(default_factory=dict)

    def public_error_loc(self, loc: tuple[Any, ...]) -> tuple[Any, ...]:
        """Report the path sent by the client, without the endpoint's argument names."""
        if self.body_key and loc[:1] == (self.body_key,):
            return loc[1:]
        return self.reverse_map.get(loc, loc)


class ParamModel(BaseModel, ABC):
    __hattori_param_source__: ClassVar[str]
    _binding: ClassVar[ParamBinding] = ParamBinding()

    @classmethod
    @abstractmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        pass  # pragma: no cover

    @classmethod
    def resolve(
        cls: type[TModel],
        request: HttpRequest,
        api: HattoriAPI,
        path_params: dict[str, Any],
    ) -> TModel:
        data = cls.get_request_data(request, api, path_params)
        data = cls._map_data_paths(data)
        context = {"request": request}
        if (validator := cls._binding.body_validator) is not None:
            return cast(TModel, validator.validate_python(data, context=context))
        return cls.model_validate(data, context=context)

    @classmethod
    def _map_data_paths(cls, data: dict[str, Any]) -> dict[str, Any]:
        flatten_map = cls._binding.flatten_map
        if not flatten_map:
            return data

        mapped_data: dict[str, Any] = {}
        sent: set[tuple[str, ...]] = set()
        for key, path in flatten_map.items():
            value = data.get(key)
            if value is not None:
                sent.update(path[:depth] for depth in range(1, len(path)))
            cls._map_data_path(mapped_data, value, path)
        # A schema with a default, none of whose fields was sent, takes that
        # default instead of being built from no data at all.
        for path in cls._binding.defaulted_models:
            if path not in sent:
                _pop_path(mapped_data, path)
        return mapped_data

    @classmethod
    def _map_data_path(
        cls, data: dict[str, Any], value: Any, path: tuple[str, ...]
    ) -> None:
        current = data
        for key in path[:-1]:
            current = current.setdefault(key, {})
        if value is not None:
            current[path[-1]] = value


def _pop_path(data: dict[str, Any], path: tuple[str, ...]) -> None:
    *parents, last = path
    for key in parents:
        data = data.get(key)  # type: ignore[assignment]
        if not isinstance(data, dict):
            return
    data.pop(last, None)


def _parse_querydict(
    data: Any,
    list_fields: list[str],
    csv_fields: list[str] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in data.keys():
        if key in list_fields:
            values = data.getlist(key)
            if csv_fields and key in csv_fields:
                values = [item for v in values for item in v.split(",") if item]
            result[key] = values
        else:
            result[key] = data[key]
    return result


def _split_lists(data: Any, list_fields: list[str]) -> dict[str, Any]:
    """``data`` with each of ``list_fields`` split on its commas.

    A list in a path, a header or a cookie is one comma-separated value, which
    is how OpenAPI writes an array there.
    """
    result = dict(data)
    for name in list_fields:
        if isinstance(result.get(name), str):
            items = (item.strip() for item in result[name].split(","))
            result[name] = [item for item in items if item]
    return result


class QueryModel(ParamModel):
    __hattori_param_source__ = "query"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        return _parse_querydict(
            request.GET, cls._binding.collection_fields, cls._binding.csv_fields
        )


class PathModel(ParamModel):
    __hattori_param_source__ = "path"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        return _split_lists(path_params, cls._binding.collection_fields)


class HeaderModel(ParamModel):
    __hattori_param_source__ = "header"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        data = {}
        headers = request.headers
        for name in cls._binding.flatten_map:
            if name in headers:
                data[name] = headers[name]
        return _split_lists(data, cls._binding.collection_fields)


class CookieModel(ParamModel):
    __hattori_param_source__ = "cookie"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        return _split_lists(request.COOKIES, cls._binding.collection_fields)


def is_json_media_type(content_type: str) -> bool:
    """Whether ``content_type`` (lowercase, without parameters) is a JSON one."""
    return content_type == "application/json" or (
        content_type.startswith("application/") and content_type.endswith("+json")
    )


def _decimal_input(value: Any) -> Any:
    # A Decimal may come from a validated default or a Python validator.
    # The JSON decoder itself can only supply a string here without rounding.
    if not isinstance(value, (str, Decimal)):
        raise PydanticCustomError(
            "decimal_string",
            "Send decimal values as JSON strings to preserve precision",
        )
    return value


def _decimal_strings(node: Any) -> Any:
    """Copy only the paths to decimals in a request's Pydantic schema.

    A nested model can also serve as a response or be used directly in Python.
    Its own validator and schema must stay untouched.
    """
    if isinstance(node, dict):
        kind = node.get("type")
        if kind == "decimal":
            decimal = node.copy()
            ref = decimal.pop("ref", None)
            # The input type is checked first, even on strict models.
            decimal["strict"] = False
            return core_schema.no_info_before_validator_function(
                _decimal_input, decimal, ref=ref
            )
        result = node
        for key, child in node.items():
            # Model field maps may themselves have fields named "default" or "type".
            if isinstance(kind, str) and key in (
                "default",
                "metadata",
                "config",
                "serialization",
                "expected",
                "function",
            ):
                continue
            updated = _decimal_strings(child)
            if updated is not child:
                if result is node:
                    result = node.copy()
                result[key] = updated
        return result
    if isinstance(node, list | tuple):
        items = [_decimal_strings(child) for child in node]
        if any(a is not b for a, b in zip(items, node, strict=True)):
            return tuple(items) if isinstance(node, tuple) else items
    return node


def body_validator(model: type[ParamModel]) -> SchemaValidator | None:
    """Compile the string requirement once, only for bodies declaring decimals."""
    schema = model.__pydantic_core_schema__
    updated = _decimal_strings(schema)
    if updated is schema:
        return None
    # Reusing a nested model's existing validator would skip its string checks.
    return SchemaValidator(updated, _use_prebuilt=False)


class BodyModel(ParamModel):
    __hattori_param_source__ = "body"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        if request.body:
            # A browser sends a form across sites as text/plain, as form data
            # or as nothing at all, cookies included, without asking first. A
            # JSON type it has to ask for, so a body is only read as JSON when
            # it says it is.
            if not is_json_media_type(request.content_type or ""):
                raise HttpError(
                    415, "Unsupported Media Type: send the body as application/json"
                )
            return cls._decode(request.body)

        # No body sends none of the params, which is not the same as a JSON
        # null: that is a value, which a body of several params cannot be.
        return {}

    @classmethod
    def _decode(cls, body: bytes | str) -> dict[str, Any]:
        try:
            data = json_loads(body)
        except Exception as e:
            msg = "Cannot parse request body"
            if settings.DEBUG:
                msg += f" ({e})"
            raise HttpError(400, msg) from e

        varname = cls._binding.body_key
        if varname:
            data = {varname: data}
        return cast("dict[str, Any]", data)


class FormModel(ParamModel):
    __hattori_param_source__ = "form"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        return _parse_querydict(request.POST, cls._binding.collection_fields)


class FileModel(ParamModel):
    __hattori_param_source__ = "file"

    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        return _parse_querydict(request.FILES, cls._binding.collection_fields)


class _MultiPartBodyModel(BodyModel):
    @classmethod
    def get_request_data(
        cls, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for name, kind in cls._binding.multipart_parts.items():
            if name in request.POST:
                data = request.POST[name]
                if kind == "text":
                    # A primitive that can be a string (str, date, Enum, UUID,
                    # ...) is sent as its plain text value, as the spec's
                    # default multipart encoding has it, and validated as it
                    # is, like a Form field.
                    results[name] = data
                elif kind == "scalar":
                    results[name] = _read_scalar(data)
                else:
                    # A form field, read as JSON by declaration: the request's
                    # media type is the form's, so there is none to hold it to.
                    results[name] = cls._decode(data.encode()) if data else None
        return results


def _read_scalar(text: str) -> Any:
    """The number, boolean or null ``text`` spells, else ``text`` itself.

    A primitive that cannot be a string (int, bool, Literal[1, 2], StrictInt,
    ...) is sent as text too, but its validator would not take it as a string.
    """
    try:
        value = json_loads(text)
    except Exception:
        return text
    return value if value is None or isinstance(value, (bool, int, float)) else text


class CommaSeparated:
    """Field metadata marking a list as one comma-separated value (``explode=False``).

    ``Query(explode=False)`` leaves this in the field's metadata because that is
    what survives when the declaration sits on a field of a schema: pydantic
    rebuilds such a field as a plain ``FieldInfo``, dropping ``Param``'s own
    attributes but keeping its metadata.
    """


def is_comma_separated(field: FieldInfo) -> bool:
    return any(isinstance(item, CommaSeparated) for item in field.metadata)


class Param(FieldInfo):  # type: ignore[misc]
    _model: ClassVar[type[ParamModel]]

    def __class_getitem__(cls, item: Any) -> Any:
        """Query[T] and QueryEx[T, P(...)] both declare Annotated[T, Query(...)]."""
        if isinstance(item, tuple):
            annotation, options = item
            return Annotated[annotation, cls(**options)]
        return Annotated[item, cls()]

    def __init__(
        self,
        default: Any = ...,
        *,
        alias: str | None = None,
        title: str | None = None,
        description: str | None = None,
        gt: float | None = None,
        ge: float | None = None,
        lt: float | None = None,
        le: float | None = None,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | re.Pattern[str] | None = None,
        example: Any = None,
        examples: dict[str, Any] | None = None,
        deprecated: bool | None = None,
        include_in_schema: bool | None = True,
        explode: bool = True,
        **extra: Any,
    ):
        # What it was declared with, to declare it again by ``with_default``.
        self._declared: dict[str, Any] = dict(
            alias=alias,
            title=title,
            description=description,
            gt=gt,
            ge=ge,
            lt=lt,
            le=le,
            min_length=min_length,
            max_length=max_length,
            example=example,
            examples=examples,
            deprecated=deprecated,
            include_in_schema=include_in_schema,
            pattern=pattern,
            explode=explode,
            **extra,
        )
        self.deprecated = deprecated
        self.explode = explode
        self.model_field: FieldInfo | None = None
        json_schema_extra = {}
        if example is not None:
            json_schema_extra["example"] = example
        if examples is not None:
            json_schema_extra["examples"] = examples
        if deprecated:
            json_schema_extra["deprecated"] = deprecated
        if not include_in_schema:
            json_schema_extra["include_in_schema"] = include_in_schema
        if alias and not extra.get("validation_alias"):
            extra["validation_alias"] = alias
        if alias and not extra.get("serialization_alias"):
            extra["serialization_alias"] = alias

        super().__init__(
            default=default,
            alias=alias,
            title=title,
            description=description,
            gt=gt,
            ge=ge,
            lt=lt,
            le=le,
            min_length=min_length,
            max_length=max_length,
            pattern=pattern,
            json_schema_extra=json_schema_extra,
            **extra,
        )
        if not explode:
            self.metadata.append(CommaSeparated())

    def with_default(self, default: Any) -> Param:
        """This param declared again, with ``default`` as its default.

        Declared, not copied and set: pydantic merges a param with the rest of
        an ``Annotated`` by the attributes it was declared with, so a default
        set afterwards would be lost.
        """
        declared = {k: v for k, v in self._declared.items() if k != "default_factory"}
        return type(self)(default, **declared)


class Path(Param):  # type: ignore[misc]
    _model = PathModel


class Query(Param):  # type: ignore[misc]
    _model = QueryModel


class Header(Param):  # type: ignore[misc]
    _model = HeaderModel


class Cookie(Param):  # type: ignore[misc]
    _model = CookieModel


class Body(Param):  # type: ignore[misc]
    _model = BodyModel


class Form(Param):  # type: ignore[misc]
    _model = FormModel


class File(Param):  # type: ignore[misc]
    _model = FileModel
