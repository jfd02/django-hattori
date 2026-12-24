"""Enum-keyed HTTP error responses.

Lets you bind an `ApiError` subclass to a specific enum member statically, so
the wire ``code`` is derived from the member's ``.value`` and pyright can verify
the response class matches the error variant a service returned.

Usage:

    from enum import Enum
    from typing import Literal
    from hattori import Conflict, NotFound

    class CreateError(Enum):
        DUPLICATE_NAME = "duplicate_name"
        GROUP_NOT_FOUND = "group_not_found"

    class DuplicateName(Conflict[Literal[CreateError.DUPLICATE_NAME]]):
        message = "Already exists"

    class GroupNotFound(NotFound[Literal[CreateError.GROUP_NOT_FOUND]]):
        message = "Group not found"

The status code comes from the semantic base (``Conflict`` -> 409,
``NotFound`` -> 404). The wire ``code`` is set automatically from the enum
member's value.
"""

from collections.abc import Generator
from copy import deepcopy
from dataclasses import replace
from enum import Enum
from typing import (
    Annotated,
    Any,
    ClassVar,
    Generic,
    Literal,
    TypeVar,
    get_args,
    get_origin,
)

import pydantic

from hattori.exceptions import ConfigError
from hattori.responses import APIReturn

__all__ = [
    "ErrorBody",
    "ApiError",
    "EnumT",
    "HTTPError",
    "BadRequest",
    "Unauthorized",
    "PaymentRequired",
    "Forbidden",
    "NotFound",
    "MethodNotAllowed",
    "Conflict",
    "Gone",
    "PayloadTooLarge",
    "UnprocessableEntity",
    "TooManyRequests",
    "InternalServerError",
    "BadGateway",
    "ServiceUnavailable",
    "GatewayTimeout",
    "set_default_error_body",
    "get_default_error_body",
]


class ErrorBody(pydantic.BaseModel):
    """Default error response body shipped with hattori: ``{code, message}``.

    Use with :class:`ApiError` for a zero-boilerplate error pattern. If your API
    uses a different shape, subclass :class:`~hattori.APIReturn` directly with
    your own body type instead.
    """

    code: str = pydantic.Field(
        description=(
            "Stable, machine-readable error code. Branch on this value rather than "
            "on `message`."
        )
    )
    message: str = pydantic.Field(
        description=(
            "Human-readable explanation of the error. The wording can change, so "
            "don't parse it."
        )
    )

    # The error class a narrowed body was generated for, so the OpenAPI schema
    # can show that class's declared message as the example.
    __hattori_error__: ClassVar[type[Any] | None] = None


_default_error_body: type[ErrorBody] = ErrorBody


def set_default_error_body(body: type[ErrorBody]) -> None:
    """Set the project-wide default body shape for error responses.

    Used as the final fallback when an :class:`ApiError` (or
    :class:`~hattori.HTTPError`) subclass — and none of its parents — declares
    its own body via the ``body=`` class kwarg. Call once at startup, e.g. from
    an ``AppConfig.ready()`` hook.

    An error class takes the default in force when its body is first needed:
    when a route that returns it is declared, an auth or a permission that
    returns it is created, or it is instantiated. From then on its body stays
    what it is, so everything that has seen it agrees. Classes merely defined
    before this call take the new default; set it before the routes are
    declared for it to reach all of them.

    The setting is process-wide, like the other two error models: every API in
    the process shares it.
    """
    if not (isinstance(body, type) and issubclass(body, ErrorBody)):
        raise ConfigError(f"{body!r} must subclass hattori.ErrorBody.")
    global _default_error_body
    _default_error_body = body


def get_default_error_body() -> type[ErrorBody]:
    return _default_error_body


def resolve_error_body_base(cls: type) -> type[ErrorBody]:
    """The body shape ``cls`` builds on: nearest ``body=`` kwarg, else the default."""
    for klass in cls.__mro__:
        base: type[ErrorBody] | None = klass.__dict__.get(
            "__hattori_response_body_base__"
        )
        if base is not None:
            return base
    return _default_error_body


def _body_declared_by(cls: type) -> tuple[type | None, type | None]:
    """The classes ``cls`` takes its ``error_code`` and its ``body=`` from."""

    def nearest(name: str) -> type | None:
        declaring = (k for k in cls.__mro__ if vars(k).get(name) is not None)
        return next(declaring, None)

    return nearest("error_code"), nearest("__hattori_response_body_base__")


def narrowed_error_body(error: type, error_code: str) -> type[ErrorBody]:
    """A body model for ``error`` whose ``code`` is the constant ``error_code``."""
    base = resolve_error_body_base(error)
    code_field = deepcopy(base.model_fields["code"])
    # Literal already restricts both the value and its type; Pydantic cannot
    # apply a str field's Strict metadata to a literal schema. A fixed code
    # must also bypass string normalization, which could change its value.
    code_field.metadata = [
        replace(item, strict=None, to_upper=None, to_lower=None, strip_whitespace=None)
        if isinstance(item, pydantic.StringConstraints)
        else item
        for item in code_field.metadata
        if not isinstance(item, pydantic.Strict)
    ]
    # The base's own field rides along, so a description declared on it is
    # still there once the type is narrowed. A Literal of a runtime value is
    # not a type mypy can check against `create_model`'s field types.
    code_type: Any = Annotated[Literal[error_code], code_field]
    body: type[ErrorBody] = pydantic.create_model(
        error.__name__,
        __base__=base,
        __module__=error.__module__,
        code=(code_type, ...),
    )
    # ApiError supplies code and message by their Python names. Accept names
    # on this generated model while retaining aliases and the base's validators.
    body.model_config["validate_by_name"] = True
    body.model_rebuild(force=True)
    body.__hattori_error__ = error
    return body


# The body of each error class that has its own, once it has been needed.
_narrowed_bodies: dict[type, type[ErrorBody]] = {}


class ApiError(APIReturn[ErrorBody]):
    """Default error-response base.

    Subclass with a concrete ``code``, ``error_code``, and (optionally) a static
    ``message``::

        class UserNotFound(ApiError):
            code = 404
            error_code = "user_not_found"
            message = "No user with that id"

        @api.get("/users/{id}")
        def get_user(request, id: int) -> UserOut | UserNotFound:
            if not found:
                return UserNotFound()              # uses static message
            return user

    Override the message per call when it needs to be dynamic::

        return UserNotFound(f"No user with id {id}")

    Every subclass that declares an ``error_code`` gets a body model of its own
    whose ``code`` is narrowed to ``Literal["<error_code>"]``, so a generated
    client can discriminate on it. To extend the body with extra fields, pass a
    ``body=`` base, on that class or on a subclass that inherits its code::

        class RateLimited(ApiError, body=RetryableErrorBody):
            code = 429
            error_code = "rate_limited"

        return RateLimited("Slow down", retry_after=30)

    To use a completely different error body shape, skip ``ApiError`` and
    subclass :class:`~hattori.APIReturn` directly::

        class MyError(APIReturn[MyErrorShape]):
            code: ClassVar[int]
            def __init__(self, ...): ...
    """

    code: ClassVar[int]
    error_code: ClassVar[str]
    message: ClassVar[str] = ""

    __hattori_response_body_base__: ClassVar[type[ErrorBody] | None] = None

    def __init_subclass__(
        cls, *, body: type[ErrorBody] | None = None, **kwargs: Any
    ) -> None:
        super().__init_subclass__(**kwargs)
        if body is not None:
            cls.__hattori_response_body_base__ = body

    @classmethod
    def body_schema(cls) -> type[ErrorBody]:
        """The body model this error answers with.

        A class that declares an ``error_code`` or a ``body=`` has a body of its
        own, narrowed to its ``error_code``, declared or inherited. So does one
        that inherits the two from different parents. Any other shares its
        parent's body. One with no ``error_code`` even to inherit, such as an
        abstract intermediate, answers with a plain :class:`ErrorBody`.

        The body is built the first time it is asked for, from the nearest
        ``body=`` or else the default body in force then, and is that class's
        body from then on: everything that has seen it agrees.
        """
        body = _narrowed_bodies.get(cls)
        if body is not None:
            return body
        if not hasattr(cls, "error_code"):
            return ErrorBody
        declared_by = _body_declared_by(cls)
        for base in cls.__bases__:
            if issubclass(base, ApiError) and _body_declared_by(base) == declared_by:
                return base.body_schema()
        # Threads that ask together may each build one. The first in is the
        # one all of them are handed.
        built = narrowed_error_body(cls, cls.error_code)
        return _narrowed_bodies.setdefault(cls, built)

    def __init__(self, message: str | None = None, **body_fields: Any) -> None:
        body_type = self.body_schema()
        super().__init__(
            body_type(
                code=self.error_code,
                message=message if message is not None else self.message,
                **body_fields,
            )
        )


def generated_error_bodies(annotation: Any) -> Generator[type[ErrorBody]]:
    """The bodies in ``annotation`` that were generated for an error class."""
    if isinstance(annotation, type) and issubclass(annotation, ErrorBody):
        if annotation.__hattori_error__ is not None:
            yield annotation
    for arg in get_args(annotation):
        yield from generated_error_bodies(arg)


def error_value_as_declared(error: ApiError, annotation: Any) -> Any:
    """The body of ``error``, as one of those the response ``annotation`` declares.

    A child error can be returned where only its parent is declared. If it has
    a body of its own that extends the parent's, and the same code, it answers
    with the parent's: the values it holds for those fields, as they are. Any
    other body is returned untouched, for validation to accept or refuse.
    """
    value: Any = error.value
    declared = set(generated_error_bodies(annotation))
    if type(value) in declared:
        return value
    for parent in type(error).__mro__[1:]:
        body = _narrowed_bodies.get(parent)
        if (
            body in declared
            and issubclass(type(value), body.__bases__)
            and issubclass(parent, ApiError)
            and parent.error_code == error.error_code
        ):
            # Not `model_construct`, which reads values by alias first.
            held = body.__new__(body)
            fields = body.model_fields.keys()
            for name, state in {
                "__dict__": {k: v for k, v in vars(value).items() if k in fields},
                "__pydantic_fields_set__": value.model_fields_set & fields,
                "__pydantic_extra__": value.__pydantic_extra__,
                "__pydantic_private__": value.__pydantic_private__,
            }.items():
                object.__setattr__(held, name, state)
            return held
    return value


EnumT = TypeVar("EnumT", bound=Enum)
"""The enum-member TypeVar the semantic bases are generic over.

Exported so you can declare a status base hattori doesn't ship::

    class NotImplementedYet(HTTPError[EnumT]):
        code: ClassVar[int] = 501
"""


def _resolve_enum_member(cls: type) -> Enum | None:
    """Walk ``cls`` MRO looking for ``HTTPError[Literal[E.X]]`` and return E.X.

    Returns None if no enum member is bound (e.g. an intermediate abstract
    subclass that hasn't been parameterized yet).
    """
    for klass in cls.__mro__:
        for base in getattr(klass, "__orig_bases__", ()):
            origin = get_origin(base)
            if origin is None or not isinstance(origin, type):
                continue
            try:
                is_http_error_base = issubclass(origin, HTTPError)
            except TypeError:
                is_http_error_base = False
            if not is_http_error_base:
                continue
            for arg in get_args(base):
                # Conflict[Literal[E.X]] -> arg is Literal[E.X]; unwrap.
                for literal_arg in get_args(arg):
                    if isinstance(literal_arg, Enum):
                        return literal_arg
                # Tolerate a bare enum member if someone bypassed Literal.
                if isinstance(arg, Enum):
                    return arg
    return None


class HTTPError(ApiError, Generic[EnumT]):
    """Generic error response parameterized by a Literal enum member.

    Don't use directly — subclass via a semantic status base
    (:class:`Conflict`, :class:`NotFound`, etc.) and pass a Literal of an
    enum member. ``error_code`` is set automatically from the member's
    ``.value``.
    """

    def __init_subclass__(
        cls, *, body: type[ErrorBody] | None = None, **kwargs: Any
    ) -> None:
        super().__init_subclass__(body=body, **kwargs)
        # Declared on every class a member is bound for, so each has a body of
        # its own whose `code` is narrowed to the member's value.
        member = _resolve_enum_member(cls)
        if member is not None:
            cls.error_code = member.value


class BadRequest(HTTPError[EnumT]):
    code: ClassVar[int] = 400


class Unauthorized(HTTPError[EnumT]):
    code: ClassVar[int] = 401


class PaymentRequired(HTTPError[EnumT]):
    code: ClassVar[int] = 402


class Forbidden(HTTPError[EnumT]):
    code: ClassVar[int] = 403


class NotFound(HTTPError[EnumT]):
    code: ClassVar[int] = 404


class MethodNotAllowed(HTTPError[EnumT]):
    code: ClassVar[int] = 405


class Conflict(HTTPError[EnumT]):
    code: ClassVar[int] = 409


class Gone(HTTPError[EnumT]):
    code: ClassVar[int] = 410


class PayloadTooLarge(HTTPError[EnumT]):
    code: ClassVar[int] = 413


class UnprocessableEntity(HTTPError[EnumT]):
    code: ClassVar[int] = 422


class TooManyRequests(HTTPError[EnumT]):
    code: ClassVar[int] = 429


class InternalServerError(HTTPError[EnumT]):
    code: ClassVar[int] = 500


class BadGateway(HTTPError[EnumT]):
    code: ClassVar[int] = 502


class ServiceUnavailable(HTTPError[EnumT]):
    code: ClassVar[int] = 503


class GatewayTimeout(HTTPError[EnumT]):
    code: ClassVar[int] = 504
