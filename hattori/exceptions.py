"""Framework exceptions and the models used to render them."""

from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar

import pydantic

if TYPE_CHECKING:
    from hattori.params.models import ParamModel


class ConfigError(Exception):
    pass


TModel = TypeVar("TModel", bound="ParamModel")


class ValidationErrorContext(Generic[TModel]):
    """
    The full context of a `pydantic.ValidationError`, including all information
    needed to produce a `hattori.errors.ValidationError`.
    """

    def __init__(
        self, pydantic_validation_error: pydantic.ValidationError, model: TModel
    ):
        self.pydantic_validation_error = pydantic_validation_error
        self.model = model


class ValidationError(Exception):
    """
    This exception raised when operation params do not validate
    Note: this is not the same as pydantic.ValidationError
    the errors attribute as well holds the location of the error(body, form, query, etc.)
    """

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.errors = errors
        super().__init__(errors)


class HttpError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(status_code, message)

    def __str__(self) -> str:
        return self.message


class AuthenticationError(HttpError):
    def __init__(self, status_code: int = 401, message: str = "Unauthorized") -> None:
        super().__init__(status_code=status_code, message=message)


class AuthorizationError(HttpError):
    def __init__(self, status_code: int = 403, message: str = "Forbidden") -> None:
        super().__init__(status_code=status_code, message=message)


class HttpErrorBody(pydantic.BaseModel):
    """Base for the body of an :class:`HttpError` response.

    One model drives both sides of the contract: the default ``HttpError``
    handler builds the response by calling :meth:`from_error`, and OpenAPI
    documents its schema for the corresponding framework responses. Subclass
    it and install the subclass with :func:`set_http_error_model` to change the
    shape without the spec and the wire drifting apart. It is dumped in JSON
    mode, whatever the renderer, and by alias if its own config sets
    ``serialize_by_alias``, which then holds for everything inside it::

        class Problem(HttpErrorBody):
            code: str
            message: str

            @classmethod
            def from_error(cls, error):
                status = HTTPStatus(error.status_code)
                return cls(code=status.name.lower(), message=str(error))

        set_http_error_model(Problem)
    """

    # The handler includes defaults, including a literal code used as a
    # discriminator. Clients can rely on those fields being present.
    model_config = pydantic.ConfigDict(json_schema_serialization_defaults_required=True)

    @classmethod
    def from_error(cls, error: HttpError) -> Self:
        """Build the response body from the :class:`HttpError` that was raised."""
        raise NotImplementedError


# The default body: ``{"detail": "<message>"}``.
class HttpErrorResponse(HttpErrorBody):
    detail: str

    @classmethod
    def from_error(cls, error: HttpError) -> Self:
        return cls(detail=str(error))


_http_error_models: dict[int | None, type[HttpErrorBody]] = {None: HttpErrorResponse}


def set_http_error_model(
    model: type[HttpErrorBody] | None, *, status: int | None = None
) -> None:
    """Set the project-wide :class:`HttpError` body for one status or as a fallback.

    The default handler and OpenAPI use the same model. Setting the fallback
    leaves status overrides in place. Pass ``None`` with a status to remove
    its override and use the fallback again.
    """
    if status is not None:
        if not isinstance(status, int) or not 100 <= status <= 599:
            raise ConfigError(f"{status!r} is not a valid HTTP status code.")
        if model is None:
            _http_error_models.pop(status, None)
            return
    if not (isinstance(model, type) and issubclass(model, HttpErrorBody)):
        raise ConfigError(
            f"{model!r} must subclass hattori.HttpErrorBody and implement from_error()."
        )
    _refuse_model_dump_override(model)
    _http_error_models[status] = model


def get_http_error_model(status: int | None = None) -> type[HttpErrorBody]:
    """Return the model for this status, or the project-wide fallback."""
    return _http_error_models.get(status, _http_error_models[None])


def _refuse_model_dump_override(model: type[pydantic.BaseModel]) -> None:
    # The body is documented as pydantic's serializer writes it, and an
    # override could send something else. Only the model itself is looked at:
    # pydantic calls no override on a model inside it.
    if model.model_dump is not pydantic.BaseModel.model_dump:
        raise ConfigError(
            f"{model.__name__} overrides model_dump. An error body is sent and "
            f"documented as pydantic's serializer writes it, which an override "
            f"has no say in. Use @model_serializer or Field(exclude=True) to "
            f"shape the output instead."
        )


class ValidationErrorBody(pydantic.BaseModel):
    """Base for the body of a 422 response.

    One model drives both sides of the contract: the OpenAPI 422 schema is
    generated from it, and the default ``ValidationError`` handler builds the
    response by calling :meth:`from_errors`. Subclass it and install the
    subclass with :func:`set_validation_error_model` to change the shape
    without the spec and the wire drifting apart. It is sent the way an
    :class:`HttpErrorBody` is::

        class Problem(ValidationErrorBody):
            code: Literal["validation_error"] = "validation_error"
            fields: list[FieldProblem]

            @classmethod
            def from_errors(cls, errors):
                return cls(fields=[FieldProblem.of(e) for e in errors])

        set_validation_error_model(Problem)
    """

    model_config = pydantic.ConfigDict(json_schema_serialization_defaults_required=True)

    @classmethod
    def from_errors(cls, errors: list[dict[str, Any]]) -> Self:
        """Build the response body from a :class:`ValidationError`'s errors.

        Each entry has ``loc`` (a tuple, request-relative — see
        ``HattoriAPI.validation_error_from_error_contexts``), ``msg``, ``type``,
        and for some error types a ``ctx``.
        """
        raise NotImplementedError


class ValidationErrorDetail(pydantic.BaseModel):
    # pydantic attaches a ``ctx`` to many error types, and it is part of what
    # the API actually sends. Carrying it through keeps the documented shape
    # honest instead of quietly narrower than the response.
    model_config = pydantic.ConfigDict(extra="allow")

    loc: list[str | int]
    msg: str
    type: str


# The default 422 body: ``{"detail": [{loc, msg, type}, ...]}``.
class ValidationErrorResponse(ValidationErrorBody):
    detail: list[ValidationErrorDetail]

    @classmethod
    def from_errors(cls, errors: list[dict[str, Any]]) -> Self:
        return cls.model_validate({"detail": errors})


_validation_error_model: type[ValidationErrorBody] = ValidationErrorResponse


def set_validation_error_model(model: type[ValidationErrorBody]) -> None:
    """Set the project-wide 422 response body model.

    Drives the OpenAPI 422 schema and the default ``ValidationError`` handler
    together. Call once at startup, e.g. from an ``AppConfig.ready()`` hook.
    """
    if not (isinstance(model, type) and issubclass(model, ValidationErrorBody)):
        raise ConfigError(
            f"{model!r} must subclass hattori.ValidationErrorBody and implement "
            "from_errors()."
        )
    _refuse_model_dump_override(model)
    global _validation_error_model
    _validation_error_model = model


def get_validation_error_model() -> type[ValidationErrorBody]:
    return _validation_error_model


def error_body_by_alias(model: type[pydantic.BaseModel]) -> bool:
    """Whether one of the framework's own error bodies is written by alias.

    Its own config says, for everything inside it too. The response is dumped
    with this answer and the OpenAPI schema is generated with it.
    """
    return bool(model.model_config.get("serialize_by_alias"))
