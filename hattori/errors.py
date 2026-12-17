"""Public imports for framework exceptions and typed error responses."""

from hattori.exception_handlers import set_default_exc_handlers
from hattori.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    HttpError,
    HttpErrorBody,
    HttpErrorResponse,
    ValidationError,
    ValidationErrorBody,
    ValidationErrorDetail,
    ValidationErrorResponse,
    get_http_error_model,
    get_validation_error_model,
    set_http_error_model,
    set_validation_error_model,
)
from hattori.exceptions import (
    ValidationErrorContext as ValidationErrorContext,
)
from hattori.exceptions import (
    error_body_by_alias as error_body_by_alias,
)
from hattori.http_errors import (
    ApiError,
    ErrorBody,
    get_default_error_body,
    set_default_error_body,
)
from hattori.http_errors import (
    narrowed_error_body as narrowed_error_body,
)
from hattori.http_errors import (
    resolve_error_body_base as resolve_error_body_base,
)

__all__ = [
    "ConfigError",
    "AuthenticationError",
    "AuthorizationError",
    "ValidationError",
    "ValidationErrorBody",
    "ValidationErrorDetail",
    "ValidationErrorResponse",
    "set_validation_error_model",
    "get_validation_error_model",
    "HttpError",
    "HttpErrorBody",
    "HttpErrorResponse",
    "set_http_error_model",
    "get_http_error_model",
    "ErrorBody",
    "ApiError",
    "set_default_error_body",
    "get_default_error_body",
    "set_default_exc_handlers",
]
