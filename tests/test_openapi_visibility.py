import json
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import path

from hattori import HattoriAPI, Query, Router, Schema
from hattori.constants import NOT_SET
from hattori.errors import ConfigError
from hattori.openapi import get_schema
from hattori.openapi.schema import OpenAPISchema
from hattori.router import RouterMount
from hattori.security import APIKeyHeader
from hattori.testing import TestClient


class AppKey(APIKeyHeader):
    param_name = "X-App-Key"

    def authenticate(self, request, key):
        return key or None


class AppInput(Schema):
    name: str


class AppResult(Schema):
    accepted: bool


class Webhook(Schema):
    event: str


@pytest.fixture
def api():
    api = HattoriAPI()

    @api.get("/profile")
    def profile(request) -> str:
        return "profile"

    @api.post("/profile", auth=AppKey(), schema_visibility="internal")
    def update_profile(request, data: AppInput) -> AppResult:
        return {"accepted": bool(data.name)}

    @api.post("/webhook", schema_visibility="hidden")
    def webhook(request, data: Webhook) -> str:
        return data.event

    return api


def assert_visibility(schema, internal, prefix=""):
    assert set(schema["paths"]) == {f"{prefix}/profile"}
    methods = schema["paths"][f"{prefix}/profile"]
    assert set(methods) == ({"get", "post"} if internal else {"get"})
    components = schema["components"]
    for name in ("AppInput", "AppResult"):
        assert (name in components.get("schemas", {})) is internal
    assert ("AppKey" in components.get("securitySchemes", {})) is internal
    assert "Webhook" not in components.get("schemas", {})


@pytest.mark.parametrize("first", [True, False])
def test_public_and_internal_documents_are_independent(api, first):
    documents = {}
    for internal in (first, not first, first, not first):
        schema = api.get_openapi_schema(path_prefix="", include_internal=internal)
        assert_visibility(schema, internal)
        assert documents.setdefault(internal, schema) is schema
        mounted = api.get_openapi_schema(path_prefix="/v2/", include_internal=internal)
        assert_visibility(mounted, internal, "/v2")
        assert_visibility(get_schema(api, include_internal=internal), internal)


@pytest.mark.parametrize("internal", [False, True])
def test_schema_extensions_only_receive_selected_operations(api, internal):
    calls = []

    class CustomSchema(OpenAPISchema):
        def methods(self, operations, bound_router):
            calls.append([method for op in operations for method in op.methods])
            return super().methods(operations, bound_router)

    document = CustomSchema(api, "", include_internal=internal)
    assert_visibility(document, internal)
    assert calls == ([["GET", "POST"]] if internal else [["GET"]])


@pytest.mark.parametrize("internal_first", [False, True])
def test_extra_tags_are_local_to_one_operation_in_one_export(internal_first):
    api = HattoriAPI()
    router = Router(tags=["group"])

    @router.get("/profile", openapi_extra={"tags": ["profile"]})
    def profile(request) -> str:
        return "profile"

    @router.get(
        "/app", schema_visibility="internal", openapi_extra={"tags": ["app-only"]}
    )
    def app(request) -> str:
        return "app"

    api.add_router("", router)
    client = TestClient(api)
    if not internal_first:
        client.get("/openapi.json")
    full = api.get_openapi_schema(path_prefix="", include_internal=True)
    public = client.get("/openapi.json").json()

    assert public["paths"]["/api/profile"]["get"]["tags"] == ["group", "profile"]
    assert full["paths"]["/profile"]["get"]["tags"] == ["group", "profile"]
    assert full["paths"]["/app"]["get"]["tags"] == ["group", "app-only"]
    assert api._get_bound_routers()[-1].tags == ["group"]


def test_concurrent_exports_keep_separate_caches(api):
    def export(internal):
        return api.get_openapi_schema(path_prefix="", include_internal=internal)

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(export, [True, False] * 4))
    for i, document in enumerate(results):
        assert_visibility(document, i % 2 == 0)
        assert document is results[i % 2]


def test_http_schema_cannot_opt_into_internal_operations(api, settings):
    settings.ROOT_URLCONF = (path("api/", api.urls),)
    settings.ALLOWED_HOSTS = ["testserver"]
    assert_visibility(api.get_openapi_schema(include_internal=True), True, "/api")
    client = Client()
    response = client.get("/api/openapi.json?include_internal=true")
    assert_visibility(response.json(), False, "/api")
    assert client.post("/api/profile").status_code == 401
    response = client.post(
        "/api/profile",
        {"name": "Ada"},
        content_type="application/json",
        headers={"X-App-Key": "ok"},
    )
    assert response.json() == {"accepted": True}
    assert (
        client.post(
            "/api/webhook", {"event": "ready"}, content_type="application/json"
        ).json()
        == "ready"
    )


@pytest.mark.parametrize("internal", [False, True])
def test_management_command_exports_internal_only_on_request(api, internal, settings):
    settings.ROOT_URLCONF = (path("api/", api.urls),)
    out = StringIO()
    flags = ["--include-internal"] if internal else []
    call_command("export_openapi_schema", *flags, stdout=out)
    assert_visibility(json.loads(out.getvalue()), internal, "/api")


@pytest.mark.parametrize("invalid", ["false", "true", 1, 0, None])
def test_command_rejects_non_boolean_include_internal(api, settings, invalid):
    settings.ROOT_URLCONF = (path("api/", api.urls),)
    out = StringIO()
    with pytest.raises(CommandError, match="include_internal"):
        call_command("export_openapi_schema", include_internal=invalid, stdout=out)
    assert out.getvalue() == ""


@pytest.mark.parametrize("visibility", ["internal", "hidden"])
@pytest.mark.parametrize("source", ["router", "mount", "parent"])
def test_custom_mount_respects_visibility(visibility, source):
    class CustomRouter(Router):
        def build_routers(self, prefix, *args, **kwargs):
            return [RouterMount(self, prefix)]

    api = HattoriAPI()
    router = CustomRouter(
        schema_visibility=visibility if source == "router" else "public"
    )

    @router.get("/ping")
    def ping(request) -> str:
        return "ok"

    parent = Router(schema_visibility=visibility if source == "parent" else "public")
    parent.add_router(
        "/custom",
        router,
        schema_visibility=visibility if source == "mount" else "public",
    )
    api.add_router("", parent)
    assert not api.get_openapi_schema(path_prefix="")["paths"]
    full = api.get_openapi_schema(path_prefix="", include_internal=True)
    assert ("/custom/ping" in full["paths"]) is (visibility == "internal")
    assert TestClient(api).get("/custom/ping").json() == "ok"


@pytest.mark.parametrize("visibility", ["public", "internal", "hidden"])
def test_custom_builder_with_explicit_signature_keeps_nested_visibility(visibility):
    class CustomRouter(Router):
        def build_routers(
            self,
            prefix,
            inherited_decorators=None,
            inherited_auth=NOT_SET,
            inherited_tags=None,
            inherited_permissions=NOT_SET,
            *,
            mount_auth=NOT_SET,
            mount_permissions=NOT_SET,
            mount_tags=None,
        ):
            return super().build_routers(
                prefix,
                inherited_decorators,
                inherited_auth,
                inherited_tags,
                inherited_permissions,
                mount_auth=mount_auth,
                mount_permissions=mount_permissions,
                mount_tags=mount_tags,
            )

    api = HattoriAPI()
    parent = CustomRouter()
    child = CustomRouter()

    @child.get("/ping")
    def ping(request) -> str:
        return "ok"

    parent.add_router("/child", child, url_name_prefix="child")
    api.add_router("/parent", parent, schema_visibility=visibility)
    url = "/parent/child/ping"
    assert TestClient(api).get(url).json() == "ok"
    public = api.get_openapi_schema(path_prefix="")
    full = api.get_openapi_schema(path_prefix="", include_internal=True)
    assert (url in public["paths"]) is (visibility == "public")
    assert (url in full["paths"]) is (visibility != "hidden")


def test_custom_builder_can_reuse_a_mount_across_apis():
    class CustomMount(RouterMount):
        def __init__(self, router, prefix, marker):
            super().__init__(router, prefix, url_name_prefix="child")
            self.marker = marker

    class CustomRouter(Router):
        def build_routers(self, prefix, *args, **kwargs):
            return [shared]

    router = CustomRouter()
    shared = CustomMount(router, "/shared", object())

    @router.get("/ping")
    def ping(request) -> str:
        return "ok"

    internal = HattoriAPI()
    internal.add_router(
        "/shared", router, schema_visibility="internal", url_name_prefix="app"
    )
    assert not internal.get_openapi_schema(path_prefix="")["paths"]
    bound = internal._get_bound_routers()[-1].mount
    assert isinstance(bound, CustomMount)
    assert bound is not shared
    assert bound.marker is shared.marker
    assert bound.url_name_prefix == "app_child"
    assert bound.effective_schema_visibility == "internal"
    public = HattoriAPI()
    public.add_router("/shared", router)
    assert "/shared/ping" in public.get_openapi_schema(path_prefix="")["paths"]
    assert shared.url_name_prefix == "child"


def test_reused_router_respects_the_most_restrictive_visibility_on_each_mount():
    api = HattoriAPI()
    parent = Router()
    child = Router()

    @child.get("/ping", schema_visibility="public")
    def ping(request) -> str:
        return "ok"

    @child.get("/callback", schema_visibility="hidden")
    def callback(request) -> str:
        return "received"

    parent.add_router("/child", child)
    api.add_router("/public", parent)
    api.add_router("/app", parent, schema_visibility="internal", url_name_prefix="app")
    api.add_router(
        "/hidden", parent, schema_visibility="hidden", url_name_prefix="hidden"
    )
    public = api.get_openapi_schema(path_prefix="")
    internal = api.get_openapi_schema(path_prefix="", include_internal=True)
    assert set(public["paths"]) == {"/public/child/ping"}
    assert set(internal["paths"]) == {
        "/public/child/ping",
        "/app/child/ping",
    }
    assert child.path_operations["/ping"].operations[0].schema_visibility == "public"
    assert TestClient(api).get("/hidden/child/callback").json() == "received"


def test_nested_mount_can_narrow_visibility_for_a_shared_child():
    api = HattoriAPI()
    parent = Router()
    child = Router()

    @child.get("/ping")
    def ping(request) -> str:
        return "ok"

    parent.add_router("/one", child)
    parent.add_router(
        "/two", child, schema_visibility="internal", url_name_prefix="two"
    )
    api.add_router("/parent", parent)
    assert set(api.get_openapi_schema(path_prefix="")["paths"]) == {"/parent/one/ping"}
    full = api.get_openapi_schema(path_prefix="", include_internal=True)
    assert set(full["paths"]) == {"/parent/one/ping", "/parent/two/ping"}
    assert TestClient(api).get("/parent/two/ping").json() == "ok"


def test_internal_router_visibility_is_independent_of_endpoint_names():
    api = HattoriAPI()
    router = Router(schema_visibility="internal")

    def rename(endpoint):
        @wraps(endpoint)
        def wrapped(*args, **kwargs):
            return endpoint(*args, **kwargs)

        wrapped.__name__ = "renamed"
        return wrapped

    router.add_decorator(rename)

    @router.get("/orders", schema_visibility="public")
    def orders(request) -> list[int]:
        return [1]

    api.add_router("/app", router)
    assert not api.get_openapi_schema(path_prefix="")["paths"]
    assert (
        "/app/orders"
        in api.get_openapi_schema(path_prefix="", include_internal=True)["paths"]
    )
    assert TestClient(api).get("/app/orders").json() == [1]


def test_internal_operation_ids_must_be_unique_in_full_export():
    api = HattoriAPI()

    @api.get("/one", operation_id="shared")
    def first(request) -> str:
        return "one"

    @api.get("/two", operation_id="shared", schema_visibility="internal")
    def second(request) -> str:
        return "two"

    with pytest.raises(ConfigError, match='Duplicate operation_id "shared"'):
        _ = api.urls


@pytest.mark.parametrize("invalid", ["internl", "false", True, False, None, 1])
def test_bad_visibility_is_rejected(invalid):
    api = HattoriAPI()
    with pytest.raises(ConfigError, match="schema_visibility"):
        Router(schema_visibility=invalid)
    with pytest.raises(ConfigError, match="schema_visibility"):
        api.add_router("", Router(), schema_visibility=invalid)
    with pytest.raises(ConfigError, match="schema_visibility"):
        api.get("/", schema_visibility=invalid)
    assert not api.default_router.path_operations


def test_include_in_schema_is_only_a_parameter_option():
    api = HattoriAPI()
    with pytest.raises(TypeError, match="include_in_schema"):
        api.get("/", include_in_schema=False)
    with pytest.raises(TypeError, match="include_in_schema"):
        Router(include_in_schema=False)
    with pytest.raises(TypeError, match="include_in_schema"):
        api.add_router("", Router(), include_in_schema=False)

    @api.get("/", schema_visibility="public")
    def data(
        request, visible: str, omitted: str = Query("", include_in_schema=False)
    ) -> str:
        return visible + omitted

    for internal in (False, True):
        schema = api.get_openapi_schema(path_prefix="", include_internal=internal)
        parameters = schema["paths"]["/"]["get"]["parameters"]
        assert [param["name"] for param in parameters] == ["visible"]


@pytest.mark.parametrize("invalid", ["false", 1, None])
def test_export_requires_a_boolean_even_when_cached(api, invalid):
    api.get_openapi_schema(path_prefix="", include_internal=True)
    with pytest.raises(ConfigError, match="include_internal"):
        api.get_openapi_schema(path_prefix="", include_internal=invalid)
    with pytest.raises(ConfigError, match="include_internal"):
        get_schema(api, include_internal=invalid)
