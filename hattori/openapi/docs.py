import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse

from hattori.constants import NOT_SET
from hattori.security.base import auth_attribute

if TYPE_CHECKING:
    from hattori import HattoriAPI  # pragma: no cover

ABS_TPL_PATH = Path(__file__).parent.parent / "templates/hattori/"


class DocsBase(ABC):
    @abstractmethod
    def render_page(
        self, request: HttpRequest, api: HattoriAPI, **kwargs: Any
    ) -> HttpResponse:
        pass  # pragma: no cover

    def get_openapi_url(self, api: HattoriAPI, path_params: dict[str, Any]) -> str:
        return api._own_url("openapi-json", path_params)

    def get_request_openapi_url(
        self, request: HttpRequest, api: HattoriAPI, path_params: dict[str, Any]
    ) -> str:
        """The schema url for the page that answers ``request``.

        The query string is passed on: the schema is guarded like the page, and
        a key the page was opened with is the only credential it has to offer.
        """
        url = self.get_openapi_url(api, path_params)
        # Encoded again rather than copied, as it ends up inside the page.
        query = request.GET.urlencode()
        return f"{url}?{query}" if query else url


class Swagger(DocsBase):
    template = "hattori/swagger.html"
    template_cdn = str(ABS_TPL_PATH / "swagger_cdn.html")
    default_settings = {
        "layout": "BaseLayout",
        "deepLinking": True,
    }

    def __init__(self, settings: dict[str, Any] | None = None):
        self.settings = {}
        self.settings.update(self.default_settings)
        if settings:
            self.settings.update(settings)

    def render_page(
        self, request: HttpRequest, api: HattoriAPI, **kwargs: Any
    ) -> HttpResponse:
        # Build the per-request url into a copy; mutating the shared self.settings
        # races across concurrent requests when the openapi url is path-param
        # dependent.
        url = self.get_request_openapi_url(request, api, kwargs)
        page_settings = {**self.settings, "url": url}
        context = {
            "swagger_settings": json.dumps(page_settings, indent=1),
            "api": api,
            "add_csrf": _csrf_needed(api),
        }
        return render_template(request, self.template, self.template_cdn, context)


class Redoc(DocsBase):
    template = "hattori/redoc.html"
    template_cdn = str(ABS_TPL_PATH / "redoc_cdn.html")
    default_settings: dict[str, Any] = {}

    def __init__(self, settings: dict[str, Any] | None = None):
        self.settings = {}
        self.settings.update(self.default_settings)
        if settings:
            self.settings.update(settings)

    def render_page(
        self, request: HttpRequest, api: HattoriAPI, **kwargs: Any
    ) -> HttpResponse:
        context = {
            "redoc_settings": json.dumps(self.settings, indent=1),
            "openapi_json_url": self.get_request_openapi_url(request, api, kwargs),
            "api": api,
        }
        return render_template(request, self.template, self.template_cdn, context)


def render_template(
    request: HttpRequest, template: str, template_cdn: str, context: dict[str, Any]
) -> HttpResponse:
    """Load Django's template helpers only when serving the interactive docs."""
    if "hattori" in settings.INSTALLED_APPS:
        from django.shortcuts import render

        return render(request, template, context)

    from django.template import RequestContext, Template

    tpl = Template(Path(template_cdn).read_text())
    return HttpResponse(tpl.render(RequestContext(request, context)))


def _csrf_needed(api: HattoriAPI) -> bool:
    """
    Check if any of the API's auth handlers require CSRF protection.
    """
    if not api.auth or api.auth == NOT_SET:
        return False

    return any(auth_attribute(a, "csrf") for a in api.auth)  # type: ignore
