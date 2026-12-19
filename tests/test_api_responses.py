from io import BytesIO

import pytest
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.template.response import SimpleTemplateResponse, TemplateResponse
from django.test import Client
from django.urls import path

from hattori import BasePermission, HattoriAPI
from hattori.errors import ConfigError
from hattori.renderers import JSONRenderer
from hattori.testing import TestAsyncClient, TestClient


@pytest.mark.parametrize(
    "media_type", ["text/html", "Application/XHTML+XML; charset=utf-8"]
)
def test_html_renderer_rejected_at_configuration(media_type):
    renderer = JSONRenderer()
    renderer.media_type = media_type
    with pytest.raises(ConfigError, match="HTML renderers"):
        HattoriAPI(renderer=renderer)


def test_declared_template_response_rejected_at_registration():
    api = HattoriAPI()

    def page(request) -> TemplateResponse:
        pytest.fail("An unsupported response was registered")

    with pytest.raises(ConfigError, match="template responses"):
        api.get("/")(page)


@pytest.mark.parametrize("rendered", [False, True])
def test_django_never_renders_endpoint_responses(settings, rendered):
    api = HattoriAPI()

    @api.get("/report")
    def report(request) -> str:
        response = TemplateResponse(
            request, "missing.html", content_type="application/json"
        )
        if rendered:
            response.content = b'"rendered"'
        return response

    settings.DEBUG = False
    settings.ROOT_URLCONF = (path("api/", api.urls),)
    settings.ALLOWED_HOSTS = ["testserver"]
    with pytest.raises(ConfigError, match="template responses"):
        Client().get("/api/report")


@pytest.mark.asyncio
async def test_async_endpoint_rejects_deferred_rendering_without_permissions():
    api = HattoriAPI()

    @api.get("/")
    async def report(request) -> str:
        return SimpleTemplateResponse("missing.html")

    with pytest.raises(ConfigError, match="deferred rendering"):
        await TestAsyncClient(api).get("/")


@pytest.mark.parametrize("url", ["/data", "/openapi.json"])
@pytest.mark.parametrize("source", ["auth", "permission", "handler"])
def test_early_responses_follow_the_same_rules(url, source):
    def auth(request):
        if source == "auth":
            return HttpResponse("<p>Denied</p>", status=403)
        return True

    class Check(BasePermission):
        def check(self, request):
            if source == "permission":
                return HttpResponse("<p>Denied</p>", status=403)
            raise ValueError

    api = HattoriAPI(auth=auth, permissions=[Check()])

    @api.exception_handler(ValueError)
    def handle(request, exc):
        return HttpResponse("<p>Denied</p>", status=403)

    @api.get("/data")
    def data(request) -> int:
        pytest.fail("The operation should never run")

    with pytest.raises(ConfigError, match="HTML"):
        TestClient(api).get(url)


def test_response_headers_cannot_turn_serialized_data_into_html():
    api = HattoriAPI()

    @api.get("/")
    def page(request, response: HttpResponse) -> str:
        response["Content-Type"] = "Text/HTML ; charset=UTF-8"
        return "hello"

    with pytest.raises(ConfigError, match="HTML"):
        TestClient(api).get("/")


def test_html_file_must_be_a_download():
    api = HattoriAPI()
    files = []

    @api.get("/{download}")
    def report(request, download: bool) -> str:
        files.append(BytesIO(b"<p>report</p>"))
        return FileResponse(files[-1], filename="report.html", as_attachment=download)

    client = TestClient(api)
    with pytest.raises(ConfigError, match="HTML"):
        client.get("/false")
    assert files[-1].closed
    response = client.get("/true")
    assert response["Content-Disposition"].startswith("attachment")
    assert response.content == b"<p>report</p>"


@pytest.mark.asyncio
async def test_rejected_async_html_stream_closes_without_reading_the_body():
    api = HattoriAPI()
    closed = []

    @api.get("/")
    async def page(request) -> str:
        async def body():
            try:
                yield b"primed"
                pytest.fail("Hattori consumed an HTML stream")
            finally:
                closed.append(True)

        chunks = body()
        await anext(chunks)
        return StreamingHttpResponse(chunks, content_type="text/html")

    with pytest.raises(ConfigError, match="HTML"):
        await TestAsyncClient(api).get("/")
    assert closed == [True]


def test_html_in_a_json_value_is_data():
    api = HattoriAPI()

    @api.get("/")
    def data(request, response: HttpResponse) -> str:
        response["X-Report"] = "ready"
        return "<p>Report</p>"

    response = TestClient(api).get("/")
    assert response["Content-Type"].startswith("application/json")
    assert response["X-Report"] == "ready"
    assert response.json() == "<p>Report</p>"
