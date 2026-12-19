from collections.abc import Callable, Iterator
from functools import partial
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.checks import CheckMessage, Error
from django.http import Http404, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.urls import URLPattern, URLResolver, get_resolver, path
from django.urls.resolvers import RoutePattern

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

__all__ = ["get_openapi_urls", "get_root_url", "shared_namespace_error"]


def get_openapi_urls(api: HattoriAPI) -> list[Any]:
    if not api.openapi_url:
        return []

    return [
        path(api.openapi_url.lstrip("/"), _schema_callback(api), name="openapi-json")
    ]


def _api_root(request: HttpRequest, api: HattoriAPI, **kwargs: Any) -> HttpResponseBase:
    """Answer requests for the mount point with an API 404."""
    hint = ""
    if settings.DEBUG and api.openapi_url:
        url = f"{request.path}{api.openapi_url}".replace("//", "/")
        hint = f"openapi_url = {url}"
    response = api.on_exception(request, Http404(hint))
    rollback_atomic_requests(request)
    return drop_stream_for_head(request, response)


def _schema_callback(api: HattoriAPI) -> Callable[..., HttpResponseBase]:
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
        response = guard.guard_call(
            request, kwargs, lambda: openapi_json(request, **kwargs)
        )
        return drop_stream_for_head(request, response)

    return guarded


class APIRoot(URLPattern):
    """An API's root url, which also marks where the API is mounted."""

    def __init__(self, api: HattoriAPI) -> None:
        super().__init__(
            RoutePattern("", name="api-root", is_endpoint=True),
            partial(_api_root, api=api),
            name="api-root",
        )
        self.api = api

    def check(self) -> list[CheckMessage]:
        # Django checks every pattern of the URLconf, so this runs whether or
        # not hattori is an installed app.
        messages = super().check()
        mounts = _sharing_namespace(self.api, get_resolver())
        # The first mount speaks for all of them, to report the clash once.
        if mounts and mounts[0][1] is self:
            messages.append(
                Error(_shared_namespace_message(self.api, mounts), id="hattori.E001")
            )
        return messages


def get_root_url(api: HattoriAPI) -> APIRoot:
    return APIRoot(api)


def shared_namespace_error(api: HattoriAPI, resolver: URLResolver) -> str | None:
    """Why the API can't find its own urls, if another API shares its namespace.

    Django reverses a namespace to the first place it is mounted, so an API
    that shares one would be handed another API's urls.
    """
    mounts = _sharing_namespace(api, resolver)
    return _shared_namespace_message(api, mounts) if mounts else None


def _sharing_namespace(
    api: HattoriAPI, resolver: URLResolver
) -> list[tuple[str, APIRoot]]:
    # One API mounted twice is left alone: both mounts describe the same API.
    mounts = [
        (route, root)
        for namespace, route, root in _api_mounts(resolver)
        if namespace == api.urls_namespace
    ]
    return mounts if len({id(root.api) for _, root in mounts}) > 1 else []


def _api_mounts(
    resolver: URLResolver, namespace: str = "", route: str = ""
) -> Iterator[tuple[str, str, APIRoot]]:
    for pattern in resolver.url_patterns:
        if isinstance(pattern, APIRoot):
            yield namespace, route, pattern
        elif isinstance(pattern, URLResolver):
            names = filter(None, (namespace, pattern.namespace))
            yield from _api_mounts(
                pattern, ":".join(names), route + str(pattern.pattern)
            )


def _shared_namespace_message(
    api: HattoriAPI, mounts: list[tuple[str, APIRoot]]
) -> str:
    routes = " and ".join(f'"{route}"' for route, _ in mounts)
    return (
        f"The APIs mounted at {routes} share the URL namespace "
        f'"{api.urls_namespace}". Django reverses it to the first of them only, '
        "so the others would be documented with its urls. "
        "Give each API its own urls_namespace= (or version=)."
    )
