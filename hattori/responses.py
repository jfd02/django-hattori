from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from functools import partial
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from typing import Any, ClassVar, Generic, TypeVar, get_args, get_origin

import pydantic_core
from django.http import HttpResponse
from django.utils.duration import duration_iso_string
from django.utils.functional import Promise
from pydantic import AnyUrl, BaseModel
from pydantic_core import SchemaSerializer, SchemaValidator, Url, core_schema

from hattori.schema import pydantic_version

__all__ = [
    "APIReturn",
    "Created",
    "Accepted",
    "NoContent",
    "resolve_api_return_schema",
    "JsonResponse",
    "dump_model",
    "json_default",
    "json_dumps",
    "json_loads",
]

T = TypeVar("T")


class APIReturn(Generic[T]):
    """Typed API response with status code pinned on the subclass.

    Subclass to bind a status code (and optional description) to a payload type::

        class UserNotFound(APIReturn[ErrorBody]):
            code = 404
            description = "User with given id does not exist"

        @api.get("/users/{id}")
        def get_user(request, id: int) -> UserOut | UserNotFound:
            if not found:
                return UserNotFound(ErrorBody(message="nope"))
            return user                       # bare type = implicit 200

    Bare (non-``APIReturn``) return types in the annotation implicitly map to 200.
    """

    code: ClassVar[int]
    description: ClassVar[str] = ""

    __slots__ = ("value",)

    def __init__(self, value: T) -> None:
        self.value = value

    @classmethod
    def body_schema(cls) -> Any:
        """The body type this response carries: the ``T`` of ``APIReturn[T]``.

        Read off the class's bases, however far up they declare it:
        ``class UserNotFound(AppError)`` where ``AppError`` is
        ``APIReturn[ErrorBody]`` carries an ``ErrorBody``.

        A class whose generic parameter is not its body overrides this to say
        what its body is, as :class:`hattori.ApiError` does.
        """
        for klass in cls.__mro__:
            for base in getattr(klass, "__orig_bases__", ()):
                origin = get_origin(base)
                if origin is None:
                    continue
                try:
                    is_api_return = isinstance(origin, type) and issubclass(
                        origin, APIReturn
                    )
                except TypeError:
                    is_api_return = False
                if not is_api_return:
                    continue
                args = get_args(base)
                if args and not isinstance(args[0], TypeVar):
                    return args[0]
        raise ValueError(
            f"{cls.__name__} must parameterize APIReturn with a schema type, "
            f"e.g. `class {cls.__name__}(APIReturn[MyModel])`."
        )


def resolve_api_return_schema(cls: type[APIReturn[Any]]) -> Any:
    """The body type of an ``APIReturn`` subclass: :meth:`APIReturn.body_schema`."""
    return cls.body_schema()


class Created(APIReturn[T]):
    """201 Created. Use as ``Created[BodyType](body)`` in return positions::

    def create(...) -> Created[UserOut] | DuplicateName:
        return Created(user)
    """

    code: ClassVar[int] = 201


class Accepted(APIReturn[T]):
    """202 Accepted. Use as ``Accepted[BodyType](body)`` for async/queued work."""

    code: ClassVar[int] = 202


class NoContent(APIReturn[None]):
    """204 No Content. No body. Construct with no args::

    def delete(...) -> NoContent | NotFound:
        return NoContent()
    """

    code: ClassVar[int] = 204

    def __init__(self) -> None:
        super().__init__(None)


def _core_nodes(schema: Any) -> Iterator[dict[str, Any]]:
    if isinstance(schema, dict):
        is_node = isinstance(schema.get("type"), str)
        if is_node:
            yield schema
        for key, child in schema.items():
            if not is_node or key not in ("metadata", "default", "config", "expected"):
                yield from _core_nodes(child)
    elif isinstance(schema, (list, tuple)):
        for child in schema:
            yield from _core_nodes(child)


def _can_dump_json(schema: Any) -> bool:
    # A nested model can select its own NaN encoding, even under a serializer
    # configured for null. An untyped field can hold such a model at runtime.
    for node in _core_nodes(schema):
        config = node.get("config", {})
        keys = node.get("keys_schema", {})
        if (
            config.get("ser_json_inf_nan", "null") != "null"
            or config.get("extra_fields_behavior") == "allow"
            or config.get("polymorphic_serialization")
            or node.get("extra_behavior") == "allow"
            or node["type"] in ("any", "is-instance")
            or (
                node["type"] == "dict"
                and (
                    keys.get("type") not in ("str", "int")
                    or "serialization" in keys
                    or "values_schema" not in node
                )
            )
            or (
                node["type"] in ("function-wrap", "function-plain")
                and "function" in node
                and callable(node["function"])
                and "return_schema" not in node
            )
        ):
            return False
        # Dumping to a dict used to collapse aliases with the same wire name.
        # Writing both keys directly would also expose the shadowed value.
        if node["type"] in ("model-fields", "typed-dict", "dataclass-args"):
            fields = node["fields"]
            entries = (
                fields.items()
                if isinstance(fields, dict)
                else ((f["name"], f) for f in fields)
            )
            names = [field.get("serialization_alias", name) for name, field in entries]
            names.extend(
                f.get("alias", f["property_name"])
                for f in node.get("computed_fields", ())
            )
            if len(names) != len(set(names)):
                return False
    return True


def _validate_response(
    value: Any, handler: core_schema.ValidatorFunctionWrapHandler
) -> Any:
    # Keep the location of response validation errors, including custom errors.
    return handler(value, "response")


class _ResponseAdapter:
    def __init__(self, schema: core_schema.CoreSchema, title: str) -> None:
        self.validator = SchemaValidator(
            core_schema.no_info_wrap_validator_function(_validate_response, schema),
            config={"title": title},
        )
        self.serializer = SchemaSerializer(schema, config={"ser_json_inf_nan": "null"})
        self.direct_json = _can_dump_json(schema)

    @classmethod
    def from_model(cls, model: type[BaseModel]) -> _ResponseAdapter | None:
        # Use the field schema Pydantic already built, including its resolved
        # annotations, custom type hooks and recursive definitions.
        schema: Any = model.__pydantic_core_schema__
        if not isinstance(schema, dict):
            return None  # An unresolved forward reference defers the wrapper build.
        wrapper = schema["schema"] if schema["type"] == "definitions" else schema
        field = wrapper["schema"]["fields"]["response"]
        body = field["schema"]
        if field.keys() - {"type", "schema", "metadata"} or body["type"] == "default":
            # Aliases, defaults and exclusion rules can apply to the wrapper
            # field itself. Only its model can apply those rules.
            return None
        if schema["type"] == "definitions":
            body = core_schema.definitions_schema(body, schema["definitions"])
        if any(node["type"] == "with-info" for node in _core_nodes(body)):
            # A validator can read the enclosing field's name and sibling data.
            return None
        return cls(body, model.__name__)


def json_default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump()
    if isinstance(obj, (Url, AnyUrl)):
        return str(obj)
    if isinstance(obj, (IPv4Address, IPv4Network, IPv6Address, IPv6Network)):
        return str(obj)
    if isinstance(obj, timedelta):
        return duration_iso_string(obj)
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Promise):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def dump_model(model: BaseModel, mode: str, **options: Any) -> Any:
    """``model.model_dump`` in the renderer's ``mode``, with its ``options``.

    In JSON mode what pydantic cannot encode goes to :func:`json_default`.
    """
    dump = model.model_dump
    if mode == "json":
        if pydantic_version < [2, 11]:
            # Older model_dump versions do not expose fallback.
            dump = partial(model.__pydantic_serializer__.to_python, model)
        options["fallback"] = json_default
    return dump(mode=mode, **options)


def json_dumps(data: Any) -> bytes:
    try:
        # A model is written by field name, as json_default dumps one; NaN
        # and infinity, which JSON cannot spell, are written as null.
        return pydantic_core.to_json(
            data, by_alias=False, inf_nan_mode="null", fallback=json_default
        )
    except pydantic_core.PydanticSerializationError as exc:
        # The TypeError json.dumps raises for a value it cannot encode.
        raise TypeError(str(exc)) from exc


def json_loads(data: Any) -> Any:
    """``data`` read as JSON, every integer in it whole."""
    raw = data.encode() if isinstance(data, str) else bytes(data)
    return pydantic_core.from_json(raw, allow_inf_nan=False)


class JsonResponse(HttpResponse):
    def __init__(self, data: Any, **kwargs: Any) -> None:
        kwargs.setdefault("content_type", "application/json")
        super().__init__(content=json_dumps(data), **kwargs)
