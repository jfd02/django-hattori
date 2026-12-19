import asyncio
import logging

import pytest
from django.core.exceptions import (
    BadRequest,
    DisallowedHost,
    PermissionDenied,
    RequestDataTooBig,
    SuspiciousOperation,
    TooManyFieldsSent,
)
from django.core.handlers.exception import response_for_exception
from django.http import Http404, HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.test import RequestFactory

from hattori import BasePermission, Form, HattoriAPI, Schema
from hattori.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    HttpError,
)
from hattori.testing import TestAsyncClient, TestClient

api = HattoriAPI()


class CustomException(Exception):
    pass


@api.exception_handler(CustomException)
def on_custom_error(request, exc):
    return api.create_response(request, {"custom": True}, status=422)


class Payload(Schema):
    test: int


@api.post("/error/{code}")
def err_thrower(request, code: str, payload: Payload = None) -> None:
    if code == "base":
        raise RuntimeError("test")
    if code == "404":
        raise Http404("test")
    if code == "404-bare":
        raise Http404
    if code == "403":
        raise PermissionDenied("test")
    if code == "403-bare":
        raise PermissionDenied
    if code == "400":
        raise BadRequest("test")
    if code == "suspicious":
        raise SuspiciousOperation("test")
    if code == "host":
        raise DisallowedHost("test")
    if code == "custom":
        raise CustomException("test")
    return None


client = TestClient(api)


def test_default_handler(settings):
    settings.DEBUG = True

    response = client.post("/error/base")
    assert response.status_code == 500
    assert b"RuntimeError: test" in response.content

    response = client.post("/error/404")
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found: test"}
    assert client.post("/error/404-bare").json() == {"detail": "Not Found"}

    response = client.post("/error/403")
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden: test"}
    assert client.post("/error/403-bare").json() == {"detail": "Forbidden"}

    response = client.post("/error/400")
    assert response.status_code == 400
    assert response.json() == {"detail": "Bad Request: test"}

    response = client.post(
        "/error/custom", body="invalid_json", content_type="application/json"
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Cannot parse request body (")

    settings.DEBUG = False
    with pytest.raises(RuntimeError):
        response = client.post("/error/base")

    response = client.post(
        "/error/custom", body="invalid_json", content_type="application/json"
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "Cannot parse request body"}


@pytest.mark.parametrize(
    "route,status_code,json",
    [
        ("/error/404", 404, {"detail": "Not Found"}),
        ("/error/403", 403, {"detail": "Forbidden"}),
        ("/error/400", 400, {"detail": "Bad Request"}),
        ("/error/suspicious", 400, {"detail": "Bad Request"}),
        ("/error/host", 400, {"detail": "Bad Request"}),
        ("/error/custom", 422, {"custom": True}),
    ],
)
def test_exceptions(route, status_code, json):
    response = client.post(route)
    assert response.status_code == status_code
    assert response.json() == json


def _log_entries(caplog):
    return [
        (r.name, r.levelname, r.getMessage(), r.status_code, bool(r.exc_info))
        for r in caplog.records
        if r.name.startswith("django.")
    ]


@pytest.mark.parametrize(
    "exc",
    [
        Http404("gone"),
        PermissionDenied("staff only"),
        PermissionDenied(),
        BadRequest("unreadable"),
        MultiPartParserError("no boundary"),
        SuspiciousOperation("tampered"),
        DisallowedHost("evil.example"),
        RequestDataTooBig("too big"),
        TooManyFieldsSent("too many"),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_django_exceptions_keep_django_status_and_log_entries(caplog, exc):
    # Django's own handler is the reference for the status and the log entries.
    caplog.set_level(logging.DEBUG, logger="django")
    request = RequestFactory().get("/error")
    django_response = response_for_exception(request, exc)
    django_entries = _log_entries(caplog)
    caplog.clear()

    response = api.on_exception(RequestFactory().get("/error"), exc)

    assert response.status_code == django_response.status_code
    assert response["Content-Type"] == "application/json; charset=utf-8"
    assert _log_entries(caplog) == django_entries


def test_django_log_entry_survives_a_handler_that_fails(caplog):
    api = HattoriAPI()

    @api.exception_handler(HttpError)
    def broken(request, exc):
        raise RuntimeError("renderer failed")

    @api.get("/tampered")
    def tampered(request) -> None:
        raise SuspiciousOperation("tampered")

    caplog.set_level(logging.DEBUG, logger="django")
    with pytest.raises(RuntimeError, match="renderer failed"):
        TestClient(api).get("/tampered")

    assert _log_entries(caplog) == [
        ("django.security.SuspiciousOperation", "ERROR", "tampered", 400, True)
    ]


def test_exception_handed_back_to_django_is_left_for_django_to_log(caplog):
    # Django logs it when it answers; logging it here as well would double it.
    api = HattoriAPI()

    @api.exception_handler(HttpError)
    def delegate(request, exc):
        raise exc.__cause__

    @api.get("/tampered")
    def tampered(request) -> None:
        raise SuspiciousOperation("tampered")

    caplog.set_level(logging.DEBUG, logger="django")
    with pytest.raises(SuspiciousOperation):
        TestClient(api).get("/tampered")

    assert _log_entries(caplog) == []


def test_over_limit_form_can_be_reported_without_raising_again(settings, caplog):
    # Django's error reporting reads request.POST, which is what raised.
    settings.DATA_UPLOAD_MAX_NUMBER_FIELDS = 2
    api = HattoriAPI()

    @api.post("/form")
    def form(request, name: Form[str]) -> str:
        return name

    seen = []

    class ReadsPost(logging.Handler):
        def emit(self, record):
            seen.append(dict(record.request.POST))

    logger = logging.getLogger("django.security.TooManyFieldsSent")
    handler = ReadsPost()
    logger.addHandler(handler)
    try:
        response = TestClient(api).post(
            "/form",
            body=b"a=1&b=2&c=3&name=x",
            content_type="application/x-www-form-urlencoded",
        )
    finally:
        logger.removeHandler(handler)

    assert response.status_code == 400
    assert response.json() == {"detail": "Bad Request"}
    assert seen == [{}]


def test_django_exception_is_the_cause_of_the_http_error():
    api = HattoriAPI()
    seen = []

    @api.exception_handler(HttpError)
    def record(request, exc):
        seen.append(exc)
        return api.create_response(request, {}, status=exc.status_code)

    @api.get("/missing")
    def missing(request) -> None:
        raise Http404("gone")

    TestClient(api).get("/missing")

    assert isinstance(seen[0].__cause__, Http404)


def test_permission_denied_is_an_authorization_error():
    api = HattoriAPI()

    @api.exception_handler(AuthorizationError)
    def forbidden(request, exc):
        return api.create_response(request, {"forbidden": True}, status=403)

    @api.get("/private")
    def private(request) -> None:
        raise PermissionDenied

    assert TestClient(api).get("/private").json() == {"forbidden": True}


def test_unreadable_form_data_is_a_bad_request():
    api = HattoriAPI()

    @api.post("/form")
    def form(request, name: Form[str]) -> str:
        return name

    response = TestClient(api).post(
        "/form", body=b"not multipart", content_type="multipart/form-data"
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Bad Request"}


def test_request_body_over_the_size_limit_is_a_bad_request(settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 10

    response = client.post("/error/none", json={"test": 12345678901234567890})

    assert response.status_code == 400
    assert response.json() == {"detail": "Bad Request"}


def test_handler_that_returns_no_response_is_a_config_error():
    api = HattoriAPI()

    @api.exception_handler(CustomException)
    def forgetful(request, exc):
        pass

    @api.get("/error")
    def thrower(request) -> None:
        raise CustomException()

    with pytest.raises(ConfigError, match="CustomException returned NoneType") as e:
        TestClient(api).get("/error")

    assert isinstance(e.value.__cause__, CustomException)


def test_handler_that_returns_nothing_for_a_django_exception_is_a_config_error():
    api = HattoriAPI()

    @api.exception_handler(HttpError)
    def forgetful(request, exc):
        pass

    @api.get("/denied")
    def denied(request) -> None:
        raise PermissionDenied("no")

    with pytest.raises(ConfigError, match="AuthorizationError returned NoneType") as e:
        TestClient(api).get("/denied")

    assert isinstance(e.value.__cause__, AuthorizationError)
    assert isinstance(e.value.__cause__.__cause__, PermissionDenied)


def _declines(request):
    return None


class _Refuses(BasePermission):
    def check(self, request) -> bool:
        return False


_REFUSALS = [
    pytest.param({"auth": _declines}, AuthenticationError, id="auth"),
    pytest.param({"permissions": [_Refuses()]}, AuthorizationError, id="permissions"),
]


@pytest.mark.parametrize("guard,refusal", _REFUSALS)
def test_handler_that_returns_nothing_lets_no_refusal_through(guard, refusal):
    api = HattoriAPI()
    reached = []

    @api.exception_handler(refusal)
    def forgetful(request, exc):
        reached.append("handler")

    @api.get("/guarded", **guard)
    def guarded(request) -> None:
        reached.append("view")

    with pytest.raises(ConfigError, match=f"{refusal.__name__} returned NoneType"):
        TestClient(api).get("/guarded")

    assert reached == ["handler"]


@pytest.mark.asyncio
@pytest.mark.parametrize("guard,refusal", _REFUSALS)
async def test_handler_that_returns_nothing_lets_no_async_refusal_through(
    guard, refusal
):
    api = HattoriAPI()
    reached = []

    @api.exception_handler(refusal)
    def forgetful(request, exc):
        reached.append("handler")

    @api.get("/guarded", **guard)
    async def guarded(request) -> None:
        reached.append("view")

    with pytest.raises(ConfigError, match=f"{refusal.__name__} returned NoneType"):
        await TestAsyncClient(api).get("/guarded")

    assert reached == ["handler"]


@pytest.mark.parametrize("guard,refusal", _REFUSALS)
def test_refusal_answered_with_a_falsy_response_is_still_a_refusal(guard, refusal):
    class SizedResponse(HttpResponse):
        def __len__(self):
            return len(self.content)

    api = HattoriAPI()
    reached = []

    @api.exception_handler(refusal)
    def bodiless(request, exc):
        return SizedResponse(status=exc.status_code)

    @api.get("/guarded", **guard)
    def guarded(request) -> None:
        reached.append("view")

    assert not SizedResponse(status=401)

    response = TestClient(api).get("/guarded")

    assert response.status_code == refusal().status_code
    assert reached == []


def _api_answering_asynchronously(loops):
    """An API whose handlers are all ``async def``, and note the loop they ran on."""
    api = HattoriAPI()

    @api.exception_handler(CustomException)
    async def on_custom(request, exc):
        loops.append(asyncio.get_running_loop())
        await asyncio.sleep(0)
        return api.create_response(request, {"custom": True}, status=418)

    @api.exception_handler(HttpError)
    async def on_http_error(request, exc):
        loops.append(asyncio.get_running_loop())
        await asyncio.sleep(0)
        return api.create_response(
            request, {"status": exc.status_code}, status=exc.status_code
        )

    @api.get("/sync")
    def sync_view(request) -> None:
        raise CustomException

    @api.get("/async")
    async def async_view(request) -> None:
        raise CustomException

    @api.get("/guarded", auth=_declines)
    def guarded(request) -> None:
        return None

    @api.get("/async-guarded", auth=_declines)
    async def async_guarded(request) -> None:
        return None

    return api


def test_async_handler_answers_for_a_sync_view():
    loops = []
    client = TestClient(_api_answering_asynchronously(loops))

    response = client.get("/sync")
    assert response.status_code == 418
    assert response.json() == {"custom": True}

    # And for the errors the API answers itself, wherever they come from.
    assert client.get("/guarded").json() == {"status": 401}
    assert client.post("/sync").json() == {"status": 405}
    assert client.get("/").json() == {"status": 404}
    assert len(loops) == 4


@pytest.mark.asyncio
async def test_async_handler_answers_for_an_async_view_on_its_event_loop():
    loops = []
    client = TestAsyncClient(_api_answering_asynchronously(loops))

    response = await client.get("/async")
    assert response.status_code == 418
    assert response.json() == {"custom": True}

    assert (await client.get("/async-guarded")).json() == {"status": 401}
    assert (await client.post("/async")).json() == {"status": 405}
    assert loops == [asyncio.get_running_loop()] * 3


def test_async_handler_answers_a_refusal_on_the_schema():
    loops = []
    api = HattoriAPI(auth=_declines)

    @api.exception_handler(HttpError)
    async def on_http_error(request, exc):
        loops.append(asyncio.get_running_loop())
        return api.create_response(request, {"status": exc.status_code}, status=401)

    assert TestClient(api).get("/openapi.json").json() == {"status": 401}
    assert len(loops) == 1


def test_async_handler_that_returns_no_response_is_a_config_error():
    api = HattoriAPI()

    @api.exception_handler(CustomException)
    async def forgetful(request, exc):
        pass

    @api.get("/error")
    def thrower(request) -> None:
        raise CustomException()

    with pytest.raises(ConfigError, match="CustomException returned NoneType"):
        TestClient(api).get("/error")


def test_async_handler_that_forgets_an_await_is_a_config_error(recwarn):
    api = HattoriAPI()

    async def answer(request, exc):
        return api.create_response(request, {"custom": True}, status=418)

    @api.exception_handler(CustomException)
    async def forgets_an_await(request, exc):
        return answer(request, exc)

    @api.get("/error")
    def thrower(request) -> None:
        raise CustomException()

    with pytest.raises(ConfigError, match="CustomException returned coroutine"):
        TestClient(api).get("/error")

    assert not recwarn


def test_async_handler_that_fails_is_not_offered_the_exception_twice():
    api = HattoriAPI()
    offered = []

    @api.exception_handler(CustomException)
    async def broken(request, exc):
        offered.append(exc)
        raise RuntimeError("renderer failed")

    @api.get("/error")
    def thrower(request) -> None:
        raise CustomException()

    with pytest.raises(RuntimeError, match="renderer failed"):
        TestClient(api).get("/error")

    assert len(offered) == 1


@pytest.mark.asyncio
async def test_asyncio_exceptions():
    api = HattoriAPI()

    @api.get("/error")
    async def thrower(request) -> None:
        raise Http404("test")

    client = TestAsyncClient(api)
    response = await client.get("/error")
    assert response.status_code == 404


def test_no_handlers():
    api = HattoriAPI()
    api._exception_handlers = {}

    @api.get("/error")
    def thrower(request) -> None:
        raise RuntimeError("test")

    client = TestClient(api)

    with pytest.raises(RuntimeError):
        client.get("/error")
