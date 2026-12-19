import pytest
from pydantic import Field

from hattori import HattoriAPI, Router, Schema
from hattori.testing import TestClient


class SomeResponse(Schema):
    field1: int | None = 1
    field2: str | None = "default value"
    field3: int | None = Field(None, alias="aliased")


@pytest.mark.parametrize(
    "oparg,retdict,assertone,asserttwo",
    [
        (
            "exclude_defaults",
            {"field1": 3},
            {"field1": 3},
            {"field1": 3, "field2": "default value", "field3": None},
        ),
        (
            "exclude_unset",
            {"field2": "test"},
            {"field2": "test"},
            {"field1": 1, "field2": "test", "field3": None},
        ),
        (
            "exclude_none",
            {"field1": None, "field2": None, "aliased": 10},
            {"field3": 10},
            {"field1": None, "field2": None, "field3": 10},
        ),
        (
            "by_alias",
            {"aliased": 10},
            {"field1": 1, "field2": "default value", "aliased": 10},
            {"field1": 1, "field2": "default value", "field3": 10},
        ),
    ],
)
def test_router_defaults(oparg, retdict, assertone, asserttwo):
    """Test that the router level settings work and can be overridden at the op level"""
    api = HattoriAPI()
    router = Router(**{oparg: True})
    api.add_router("/", router)

    @router.get("/test1")
    def test1_endpoint(request) -> SomeResponse:
        return retdict

    @router.get("/test2", **{oparg: False})
    def test2_endpoint(request) -> SomeResponse:
        return retdict

    func1 = test1_endpoint
    func2 = test2_endpoint

    client = TestClient(api)

    assert getattr(func1._hattori_operation, oparg) is True
    assert getattr(func2._hattori_operation, oparg) is False

    assert client.get("/test1").json() == assertone
    assert client.get("/test2").json() == asserttwo


def test_custom_router_registration_hooks():
    class CustomRouter(Router):
        def api_operation(self, methods, path, **options):
            assert options["schema_visibility"] == "public"
            options["tags"] = ["custom"]
            return super().api_operation(methods, path, **options)

        def add_api_operation(self, path, methods, endpoint, **options):
            assert options["deprecated"] is None
            options["url_name"] = "custom_url"
            return super().add_api_operation(path, methods, endpoint, **options)

    router = CustomRouter()
    api = HattoriAPI(default_router=router)

    @api.get("/custom")
    def endpoint(request) -> bool:
        return True

    (operation,) = router.path_operations["/custom"].operations
    assert operation.tags == ["custom"]
    assert operation.url_name == "custom_url"


@pytest.mark.parametrize("hook_name", ["api_operation", "add_api_operation"])
def test_decorators_call_wrapped_router_hook(monkeypatch, hook_name):
    original = getattr(Router, hook_name)
    calls = []

    def wrapped(router, *args, **kwargs):
        calls.append(router)
        return original(router, *args, **kwargs)

    monkeypatch.setattr(Router, hook_name, wrapped)
    api = HattoriAPI()

    @api.post("/wrapped")
    def endpoint(request) -> bool:
        return True

    assert calls == [api.default_router]


def test_unknown_operation_option_fails_at_declaration():
    router = Router()
    api = HattoriAPI(default_router=router)
    with pytest.raises(
        TypeError, match="unexpected keyword argument 'exclude_default'"
    ):
        api.get("/typo", exclude_default=True)
    assert not router.path_operations
