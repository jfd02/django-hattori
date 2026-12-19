"""Contexts granted by permissions belong to one authorized operation."""

import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import ContextVar

import pytest
from django.http import HttpResponse, StreamingHttpResponse
from pydantic import field_serializer

from hattori import JSONL, SSE, Allow, ApiError, BasePermission, HattoriAPI, Schema
from hattori.errors import ConfigError, HttpError
from hattori.testing import TestAsyncClient, TestClient


class Scoped(BasePermission):
    def __init__(self, context):
        super().__init__()
        self.context = context

    def check(self, request) -> Allow:
        return Allow(self.context())


class NotMember(ApiError):
    code = 403
    error_code = "not_member"
    message = "Membership required"


def test_household_context_covers_rendering_and_only_documents_typed_denial():
    household = ContextVar("household", default=None)

    @contextmanager
    def household_context(household_id):
        with household.set(household_id):
            yield

    class HouseholdMember(BasePermission):
        def check(self, request, household_id) -> Allow | NotMember:
            if household_id not in request.auth:
                return NotMember()
            return Allow(household_context(household_id))

    class Tag(Schema):
        name: str

        @field_serializer("name")
        def qualified(self, name):
            return f"{household.get()}/{name}"

    api = HattoriAPI(auth=lambda request: {"1", "2"})

    @api.get("/households/{household_id}/tags", permissions=[HouseholdMember()])
    def tags(request, household_id: int) -> list[Tag]:
        assert household.get() == str(household_id)
        return [Tag(name="food")]

    client = TestClient(api)
    for value in ("1", "2"):
        response = client.get(f"/households/{value}/tags")
        assert response.json() == [{"name": f"{value}/food"}]
        assert household.get() is None
    denied = client.get("/households/3/tags")
    assert denied.status_code == 403
    assert denied.json()["code"] == "not_member"
    spec = api.get_openapi_schema(path_prefix="")
    responses = spec["paths"]["/households/{household_id}/tags"]["get"]["responses"]
    assert responses[403]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/NotMember"
    }


@pytest.mark.parametrize(
    "verdict",
    [False, None, NotMember(), HttpResponse(status=403), HttpError(403, "denied")],
)
def test_later_denial_never_enters_an_earlier_context(verdict):
    @contextmanager
    def unopened():
        pytest.fail("Entered before all checks passed")
        yield

    class Deny(BasePermission):
        def check(self, request) -> bool | None | NotMember | HttpResponse:
            if isinstance(verdict, HttpError):
                raise verdict
            return verdict

    api = HattoriAPI(permissions=[Scoped(unopened), Deny()])

    @api.get("/")
    def view(request) -> None:
        pytest.fail("Denied")

    assert TestClient(api).get("/").status_code == 403


@pytest.mark.parametrize("fail_at", ["enter", "view", "exit", None])
def test_contexts_unwind_before_exception_handling(fail_at):
    events = []

    @contextmanager
    def outer():
        events.append("enter outer")
        try:
            yield
        except HttpError as exc:
            events.append(str(exc))
            raise
        finally:
            events.append("exit outer")

    @contextmanager
    def inner():
        events.append("enter inner")
        if fail_at == "enter":
            raise HttpError(409, "enter failed")
        try:
            yield
        finally:
            events.append("exit inner")
        if fail_at == "exit":
            raise HttpError(409, "exit failed")

    api = HattoriAPI()

    @api.exception_handler(HttpError)
    def handle(request, exc):
        events.append("handler")
        return HttpResponse(status=exc.status_code)

    @api.get("/", permissions=[Scoped(outer), Scoped(inner)])
    def view(request) -> str:
        events.append("view")
        if fail_at == "view":
            raise HttpError(409, "view failed")
        return "ok"

    response = TestClient(api).get("/")
    assert response.status_code == (409 if fail_at else 200)
    expected = ["enter outer", "enter inner"]
    if fail_at != "enter":
        expected.extend(["view", "exit inner"])
    if fail_at:
        expected.append(f"{fail_at} failed")
    expected.append("exit outer")
    if fail_at:
        expected.append("handler")
    assert events == expected


@pytest.mark.asyncio
async def test_sync_and_async_contexts_are_local_to_each_async_request():
    household = ContextVar("household", default=None)
    active = ContextVar("active", default=False)
    both_running = asyncio.Barrier(2)

    @contextmanager
    def sync_scope():
        with active.set(True):
            yield

    @asynccontextmanager
    async def async_scope(value):
        assert active.get()
        with household.set(value):
            try:
                yield
            finally:
                assert active.get()

    class HouseholdMember(BasePermission):
        async def check(self, request, household_id) -> Allow:
            assert not active.get()
            return Allow(async_scope(household_id))

    api = HattoriAPI(permissions=[Scoped(sync_scope), HouseholdMember()])

    @api.get("/{household_id}")
    async def view(request, household_id: str) -> str:
        await both_running.wait()
        if household.get() == "2":
            raise HttpError(409, "conflict")
        return household.get()

    client = TestAsyncClient(api)

    async def fetch(value):
        response = await client.get(f"/{value}")
        assert household.get() is None
        assert not active.get()
        return response

    async with asyncio.timeout(5):
        first, second = await asyncio.gather(fetch("1"), fetch("2"))
    assert first.json() == "1"
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_async_cancellation_unwinds_the_context():
    events = []

    @asynccontextmanager
    async def scope():
        events.append("enter")
        try:
            yield
        finally:
            await asyncio.sleep(0)
            events.append("exit")

    api = HattoriAPI(permissions=[Scoped(scope)])

    @api.get("/")
    async def view(request) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await TestAsyncClient(api).get("/")
    assert events == ["enter", "exit"]


def test_api_permission_wraps_docs():
    active = ContextVar("active", default=False)

    @contextmanager
    def scope():
        with active.set(True):
            yield

    api = HattoriAPI(permissions=[Scoped(scope)])

    def render_page(request, api, **kwargs):
        assert active.get()
        return HttpResponse("docs")

    api.docs.render_page = render_page
    assert TestClient(api).get("/docs").content == b"docs"
    assert not active.get()


def test_invalid_permission_context_is_refused():
    with pytest.raises(ConfigError, match="context manager"):
        Allow(True)


def test_async_only_context_requires_async_operation():
    @asynccontextmanager
    async def scope():
        yield

    api = HattoriAPI(permissions=[Scoped(scope)])

    @api.get("/")
    def view(request) -> None:
        pytest.fail("No sync context")

    with pytest.raises(ConfigError, match="async view"):
        TestClient(api).get("/")


def test_suppressing_an_exception_cannot_allow_a_request_to_continue():
    api = HattoriAPI(permissions=[Scoped(lambda: suppress(HttpError))])

    @api.get("/")
    def view(request) -> None:
        raise HttpError(409, "conflict")

    with pytest.raises(ConfigError, match="suppress"):
        TestClient(api).get("/")


@pytest.mark.parametrize("fail_at", ["enter", "exit"])
def test_docs_context_errors_reach_handlers_once(fail_at):
    @contextmanager
    def scope():
        if fail_at == "enter":
            raise HttpError(403, "enter")
        yield
        raise HttpError(403, "exit")

    api = HattoriAPI(permissions=[Scoped(scope)])
    handled = []

    @api.exception_handler(HttpError)
    def answer(request, exc):
        handled.append(str(exc))
        return HttpResponse(status=exc.status_code)

    client = TestClient(api)
    for url in ("/docs", "/openapi.json"):
        assert client.get(url).status_code == 403
    assert handled == [fail_at, fail_at]


def test_scoped_stream_is_rejected_before_priming():
    household = ContextVar("household", default=None)

    @contextmanager
    def scope():
        with household.set("tenant"):
            yield

    api = HattoriAPI(permissions=[Scoped(scope)])
    started = []

    @api.get("/")
    def stream(request) -> JSONL[str]:
        started.append(True)
        with household.set("inner"):
            yield household.get()
            yield household.get()

    with pytest.raises(ConfigError, match="streaming"):
        TestClient(api).get("/")
    assert started == []
    assert household.get() is None


@pytest.mark.asyncio
async def test_scoped_async_stream_is_rejected_before_priming():
    api = HattoriAPI(permissions=[Scoped(nullcontext)])

    @api.get("/")
    async def stream(request) -> SSE[str]:
        pytest.fail("Scoped stream started")
        yield "item"

    with pytest.raises(ConfigError, match="streaming"):
        await TestAsyncClient(api).get("/")


def test_scoped_raw_stream_is_closed_without_reading():
    events = []

    class Body:
        def __iter__(self):
            pytest.fail("Scoped stream consumed")
            yield b"item"

        def close(self):
            events.append("close")

    api = HattoriAPI(permissions=[Scoped(nullcontext)])

    @api.get("/")
    def view(request) -> str:
        return StreamingHttpResponse(Body())

    with pytest.raises(ConfigError, match="streaming"):
        TestClient(api).get("/")
    assert events == ["close"]


@pytest.mark.asyncio
async def test_scoped_raw_async_stream_is_closed_without_reading():
    events = []
    task = asyncio.current_task()

    class Body:
        def __aiter__(self):
            return self

        async def __anext__(self):
            pytest.fail("Scoped stream consumed")

        async def aclose(self):
            events.append(asyncio.current_task())

    api = HattoriAPI(permissions=[Scoped(nullcontext)])

    @api.get("/")
    async def view(request) -> str:
        return StreamingHttpResponse(Body())

    with pytest.raises(ConfigError, match="streaming"):
        await TestAsyncClient(api).get("/")
    assert events == [task]


def test_stream_restriction_depends_on_grant_for_this_request():
    class Permission(BasePermission):
        def check(self, request, mode) -> bool | Allow:
            if mode == "scoped":
                return Allow(nullcontext())
            return mode == "public"

    api = HattoriAPI(permissions=[Permission()])

    @api.get("/{mode}")
    def view(request, mode: str) -> JSONL[str]:
        yield mode

    client = TestClient(api)
    with pytest.raises(ConfigError, match="streaming"):
        client.get("/scoped")
    assert client.get("/denied").status_code == 403
    assert client.get("/public").content == b'"public"\n'
