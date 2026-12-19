"""The API's own root URL answers with the API's 404, not Django's page."""

import pytest
from django.http import Http404
from django.test import Client
from django.urls import Resolver404, path, resolve, reverse

from hattori import HattoriAPI

api = HattoriAPI(urls_namespace="api-root-test")
echoing = HattoriAPI(urls_namespace="api-root-echo")


@echoing.exception_handler(Http404)
def echo(request, exc):
    return echoing.create_response(request, {"message": str(exc)}, status=404)


urlpatterns = [
    path("api/", api.urls),
    path("echo/", echoing.urls),
]


@pytest.fixture
def client(settings):
    settings.ROOT_URLCONF = __name__
    settings.ALLOWED_HOSTS = ["testserver"]
    settings.DEBUG = False
    return Client()


def test_api_root_answers_with_the_api_404(client):
    response = client.get("/api/")

    assert response.status_code == 404
    assert response["Content-Type"] == "application/json; charset=utf-8"
    assert response.json() == {"detail": "Not Found"}


def test_api_root_names_the_custom_schema_url_in_debug(client, settings):
    settings.DEBUG = True
    api = HattoriAPI(openapi_url="/spec.json")
    settings.ROOT_URLCONF = (path("api/", api.urls),)
    assert client.get("/api/").json() == {
        "detail": "Not Found: openapi_url = /api/spec.json"
    }
    assert reverse(f"{api.urls_namespace}:openapi-json") == "/api/spec.json"
    assert client.get("/api/spec.json").json()["openapi"]


def test_application_can_register_a_docs_route(client, settings):
    api = HattoriAPI()

    @api.get("/docs")
    def documents(request) -> list[str]:
        return ["invoice"]

    settings.ROOT_URLCONF = (path("api/", api.urls),)
    assert client.get("/api/docs").json() == ["invoice"]
    assert "/api/docs" in client.get("/api/openapi.json").json()["paths"]


def test_json_api_and_schema_without_a_template_engine(client, settings):
    settings.TEMPLATES = []
    settings.DEBUG = True
    api = HattoriAPI()

    @api.get("/data")
    def data(request) -> str:
        return "ok"

    settings.ROOT_URLCONF = (path("api/", api.urls),)
    assert client.get("/api/data").json() == "ok"
    assert "/api/data" in client.get("/api/openapi.json").json()["paths"]
    with pytest.raises(Resolver404):
        resolve("/api/docs")
    assert client.get("/api/").json() == {
        "detail": "Not Found: openapi_url = /api/openapi.json"
    }


def test_no_schema_hint_when_schema_is_disabled(client, settings):
    settings.DEBUG = True
    settings.ROOT_URLCONF = (path("api/", HattoriAPI(openapi_url=None).urls),)
    assert client.get("/api/").json() == {"detail": "Not Found"}


def test_api_root_hint_stays_out_of_a_production_handler(client):
    assert client.get("/echo/").json() == {"message": ""}


def test_unmatched_path_under_the_api_is_still_django_s_to_answer(client):
    response = client.get("/api/nope")

    assert response.status_code == 404
    assert response["Content-Type"].startswith("text/html")
