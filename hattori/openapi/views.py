from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase

from hattori.constants import NOT_SET
from hattori.operation import (
    Guard,
    drop_stream_for_head,
    rollback_atomic_requests,
)
from hattori.responses import JsonResponse
from hattori.returns import DeclaredResponses

if TYPE_CHECKING:
    from hattori import HattoriAPI  # pragma: no cover


def default_home(
    request: HttpRequest, api: HattoriAPI, **kwargs: Any
) -> HttpResponseBase:
    "This view is mainly needed to determine the full path for API operations"
    hint = ""
    if settings.DEBUG and api.openapi_url:
        url = f"{request.path}{api.openapi_url}".replace("//", "/")
        hint = f"openapi_url = {url}"
    response = api.on_exception(request, Http404(hint))
    rollback_atomic_requests(request)
    return drop_stream_for_head(request, response)


def get_schema_view(api: HattoriAPI) -> Callable[..., HttpResponseBase]:
    """Apply the API's checks to the schema unless docs_auth overrides them."""

    def openapi_json(request: HttpRequest, **kwargs: Any) -> HttpResponse:
        return JsonResponse(api.get_openapi_schema(path_params=kwargs))

    if api.docs_auth is NOT_SET:
        auth, permissions = api.auth, api.permissions
    else:
        auth, permissions = api.docs_auth, None
    guard = Guard(
        api,
        auth=auth,
        permissions=permissions,
        responses=DeclaredResponses({200: type(None)}),
    )
    if not (guard.auth_callbacks or guard.permission_callbacks):
        return openapi_json

    def guarded(request: HttpRequest, **kwargs: Any) -> HttpResponseBase:
        response = guard.guard_view(
            request, kwargs, lambda: openapi_json(request, **kwargs)
        )
        return drop_stream_for_head(request, response)

    return guarded
