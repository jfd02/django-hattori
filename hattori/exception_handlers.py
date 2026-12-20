"""Default Django and Hattori exception handlers."""

import logging
import traceback
from functools import partial
from typing import TYPE_CHECKING

import pydantic
from django.conf import settings
from django.core.exceptions import BadRequest as DjangoBadRequest
from django.core.exceptions import (
    PermissionDenied,
    RequestDataTooBig,
    SuspiciousOperation,
    TooManyFieldsSent,
    TooManyFilesSent,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.utils.log import log_response

from hattori.exceptions import (
    AuthorizationError,
    HttpError,
    ValidationError,
    error_body_by_alias,
    get_http_error_model,
    get_validation_error_model,
)
from hattori.responses import dump_model

if TYPE_CHECKING:
    from hattori import HattoriAPI

logger = logging.getLogger("django")


def set_default_exc_handlers(api: HattoriAPI) -> None:
    api.add_exception_handler(
        Exception,
        partial(_default_exception, api=api),
    )
    for exc_class, answer in _DJANGO_EXCEPTIONS.items():
        api.add_exception_handler(
            exc_class,
            partial(_default_django_exception, api=api, answer=answer),
        )
    api.add_exception_handler(
        HttpError,
        partial(_default_http_error, api=api),
    )
    api.add_exception_handler(
        ValidationError,
        partial(_default_validation_error, api=api),
    )


# Django's own exceptions and the HttpError each is answered as: the non-500
# arms of ``django.core.handlers.exception.response_for_exception``.
_DJANGO_EXCEPTIONS: dict[type[Exception], HttpError] = {
    Http404: HttpError(404, "Not Found"),
    PermissionDenied: AuthorizationError(),
    MultiPartParserError: HttpError(400, "Bad Request"),
    DjangoBadRequest: HttpError(400, "Bad Request"),
    SuspiciousOperation: HttpError(400, "Bad Request"),
}


def _default_django_exception(
    request: HttpRequest, exc: Exception, api: HattoriAPI, answer: HttpError
) -> HttpResponse:
    if isinstance(exc, (RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent)):
        # Otherwise error reporting, which reads request.POST, raises it again.
        request._mark_post_parse_error()  # type: ignore[attr-defined]
    message = answer.message
    # The exception's own message is for the developer: DEBUG only.
    if settings.DEBUG and str(exc):
        message = f"{message}: {exc}"
    error = type(answer)(answer.status_code, message)
    error.__cause__ = exc
    try:
        response = api.on_exception(request, error)
    except Exception as failure:
        # A handler that failed still owes the exception's own log entry. One
        # that handed the exception back to Django leaves the logging to it.
        if failure is not exc:
            stand_in = HttpResponse(status=error.status_code)
            _log_as_django_does(request, exc, stand_in)
        raise
    _log_as_django_does(request, exc, response)
    return response


def _log_as_django_does(
    request: HttpRequest, exc: Exception, response: HttpResponse
) -> None:
    # What each arm of ``response_for_exception`` logs; Http404 logs nothing.
    log = partial(log_response, response=response, request=request, exception=exc)
    if isinstance(exc, PermissionDenied):
        log("Forbidden (Permission denied): %s", request.path)
    elif isinstance(exc, MultiPartParserError):
        log("Bad request (Unable to parse request body): %s", request.path)
    elif isinstance(exc, DjangoBadRequest):
        log("%s: %s", str(exc), request.path)
    elif isinstance(exc, SuspiciousOperation):
        security = logging.getLogger(f"django.security.{type(exc).__name__}")
        log(str(exc), level="error", logger=security)


def _default_http_error(
    request: HttpRequest, exc: HttpError, api: HattoriAPI
) -> HttpResponse:
    body = get_http_error_model(exc.status_code).from_error(exc)
    return _error_body_response(request, api, body, exc.status_code)


def _default_validation_error(
    request: HttpRequest, exc: ValidationError, api: HattoriAPI
) -> HttpResponse:
    body = get_validation_error_model().from_errors(exc.errors)
    return _error_body_response(request, api, body, 422)


def _error_body_response(
    request: HttpRequest, api: HattoriAPI, body: pydantic.BaseModel, status: int
) -> HttpResponse:
    # In JSON mode whatever the renderer, which is what the schema that
    # documents the body describes.
    data = dump_model(body, "json", by_alias=error_body_by_alias(type(body)))
    return api.create_response(request, data, status=status)


def _default_exception(
    request: HttpRequest, exc: Exception, api: HattoriAPI
) -> HttpResponse:
    if not settings.DEBUG:
        raise exc  # let django deal with it

    logger.exception(exc)
    tb = traceback.format_exc()
    return HttpResponse(tb, status=500, content_type="text/plain")
