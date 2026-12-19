import pytest
from django.http import StreamingHttpResponse

from hattori import ApiError, BasePermission, HattoriAPI, NoContent
from hattori.errors import AuthenticationError, ConfigError
from hattori.security import APIKeyQuery
from hattori.testing import TestClient


class Key(APIKeyQuery):
    def authenticate(self, request, key):
        return key or None


class DocsKey(APIKeyQuery):
    param_name = "docs_key"

    def authenticate(self, request, key):
        return key or None


class StaffOnly(BasePermission):
    def check(self, request) -> bool:
        return request.auth == "staff"


def test_schema_inherits_api_auth():
    client = TestClient(HattoriAPI(auth=Key()))
    response = client.get("/openapi.json")
    assert response.status_code == 401
    assert response.json() == {"detail": "Unauthorized"}
    assert client.get("/openapi.json?key=k").status_code == 200


def test_schema_inherits_api_permissions():
    client = TestClient(HattoriAPI(auth=Key(), permissions=[StaffOnly()]))
    assert client.get("/openapi.json?key=guest").status_code == 403
    assert client.get("/openapi.json?key=staff").status_code == 200


class NoVerdict(BasePermission):
    def check(self, request):
        return 0


def test_schema_check_error_reaches_api_handler():
    api = HattoriAPI(permissions=[NoVerdict()])
    answered = []

    @api.exception_handler(ConfigError)
    def answer(request, exc):
        answered.append(request.path)
        return api.create_response(request, {"detail": str(exc)}, status=503)

    client = TestClient(api)
    response = client.get("/openapi.json")
    assert response.status_code == 503
    assert "NoVerdict.check returned int" in response.json()["detail"]

    assert len(answered) == 1


def test_schema_check_error_is_raised_once():
    api = HattoriAPI(permissions=[NoVerdict()])
    offered = []

    @api.exception_handler(ConfigError)
    def hand_back(request, exc):
        offered.append(exc)
        raise exc

    client = TestClient(api)
    with pytest.raises(ConfigError, match="NoVerdict.check returned int"):
        client.get("/openapi.json")

    assert len(offered) == 1


def test_schema_auth_exception_reaches_handler_once():
    def backend_down(request):
        raise RuntimeError("auth backend down")

    api = HattoriAPI(auth=backend_down)
    offered = []

    @api.exception_handler(RuntimeError)
    def hand_back(request, exc):
        offered.append(exc)
        raise exc

    client = TestClient(api)
    with pytest.raises(RuntimeError, match="auth backend down"):
        client.get("/openapi.json")

    assert len(offered) == 1


def _refused_by_a_handler(chunks):
    api = HattoriAPI(auth=Key())

    @api.exception_handler(AuthenticationError)
    def streamed(request, exc):
        return StreamingHttpResponse(chunks(), status=401)

    return api


def _rejected_and_answered_by_a_handler(chunks):
    api = HattoriAPI(permissions=[NoVerdict()])

    @api.exception_handler(ConfigError)
    def streamed(request, exc):
        return StreamingHttpResponse(chunks(), status=401)

    return api


def _refused_by_the_auth_itself(chunks):
    def streams(request):
        return StreamingHttpResponse(chunks(), status=401)

    return HattoriAPI(auth=streams)


@pytest.mark.parametrize(
    "refusing",
    [
        _refused_by_a_handler,
        _rejected_and_answered_by_a_handler,
        _refused_by_the_auth_itself,
    ],
)
def test_schema_head_does_not_consume_streamed_refusals(refusing):
    pulled = []

    def chunks():
        pulled.append(True)
        yield b"chunk"

    client = TestClient(refusing(chunks))
    response = client.request("HEAD", "/openapi.json")
    assert response.status_code == 401
    assert response.content == b""

    assert pulled == []
    # A request that does want the body still gets it.
    assert client.get("/openapi.json").content == b"chunk"


def test_docs_auth_none_makes_the_schema_public():
    client = TestClient(HattoriAPI(auth=Key(), docs_auth=None))
    assert client.get("/openapi.json").status_code == 200


def test_docs_auth_stands_in_for_the_api_checks():
    api = HattoriAPI(auth=Key(), permissions=[StaffOnly()], docs_auth=DocsKey())
    client = TestClient(api)
    assert client.get("/openapi.json?key=staff").status_code == 401
    # API permissions depend on the identity returned by the API's auth.
    assert client.get("/openapi.json?docs_key=anyone").status_code == 200


def test_schema_can_require_auth_on_a_public_api():
    client = TestClient(HattoriAPI(docs_auth=DocsKey()))
    assert client.get("/openapi.json").status_code == 401
    assert client.get("/openapi.json?docs_key=k").status_code == 200


def test_schema_returns_the_typed_response_of_the_auth():
    class BadKey(ApiError):
        code = 401
        error_code = "bad_key"
        message = "Unknown key"

    class TypedKey(APIKeyQuery):
        def authenticate(self, request, key) -> str | BadKey:
            return key or BadKey()

    client = TestClient(HattoriAPI(auth=TypedKey()))
    response = client.get("/openapi.json")
    assert response.status_code == 401
    assert response.json() == {"code": "bad_key", "message": "Unknown key"}


def test_schema_returns_a_bodyless_response_the_auth_declares():
    def auth(request) -> NoContent:
        return NoContent()

    client = TestClient(HattoriAPI(docs_auth=auth))
    response = client.get("/openapi.json")
    assert response.status_code == 204
    assert response.content == b""
    assert not response.has_header("Content-Type")


def test_schema_refuses_a_response_the_auth_does_not_declare():
    # The schema's own 200 does not stand in for a 204 the auth never declared.
    def auth(request):
        return NoContent()

    client = TestClient(HattoriAPI(docs_auth=auth))
    with pytest.raises(ConfigError, match=r"NoContent \(204\)"):
        client.get("/openapi.json")


def test_schema_runs_async_auth():
    async def auth(request):
        return request.GET.get("key")

    client = TestClient(HattoriAPI(auth=auth))
    assert client.get("/openapi.json").status_code == 401
    assert client.get("/openapi.json?key=k").status_code == 200


def test_docs_decorator_wraps_the_guarded_schema():
    def decorator(view):
        def wrapper(request, **kwargs):
            response = view(request, **kwargs)
            response["X-Docs"] = "yes"
            return response

        return wrapper

    client = TestClient(HattoriAPI(auth=Key(), docs_decorator=decorator))
    response = client.get("/openapi.json")
    assert response.status_code == 401
    assert response["X-Docs"] == "yes"
