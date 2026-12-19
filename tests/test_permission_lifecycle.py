"""Exercise permission order and cleanup through Django's request handlers."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from itertools import product, starmap

import pytest
from django.http import HttpResponse
from django.test import AsyncClient, Client
from django.urls import path

from hattori import Allow, ApiError, BasePermission, HattoriAPI
from hattori.errors import HttpError
from hattori.renderers import JSONRenderer

active = ContextVar("active", default=())
trace = ContextVar("trace")


class Conflict(ApiError):
    code = 409
    error_code = "conflict"
    message = "Conflict"


@contextmanager
def scope(index, action, tenant):
    trace.get().append(f"enter {index}")
    if action == "enter_error":
        raise HttpError(412, "entry")
    with active.set((*active.get(), (tenant, index))):
        try:
            yield
        finally:
            assert active.get()[-1] == (tenant, index)
            trace.get().append(f"exit {index}")
            if action == "exit_error":
                raise HttpError(413, "exit")


@asynccontextmanager
async def async_scope(*args):
    with scope(*args):
        await asyncio.sleep(0)
        yield


class Check(BasePermission):
    def __init__(self, index):
        super().__init__()
        self.index = index

    def check(self, request, steps, tenant) -> bool | None | Allow | Conflict:
        assert active.get() == ()
        trace.get().append(f"check {self.index}")
        action = steps.split("-")[self.index]
        if action == "pass":
            return True
        if action == "deny":
            return False
        if action == "none":
            return None
        if action == "conflict":
            return Conflict()
        if action == "raise":
            raise HttpError(402, "check")
        manager = (
            async_scope
            if self.index != 1 and request.path.startswith("/async/")
            else scope
        )
        return Allow(manager(self.index, action, tenant))


class AsyncCheck(Check):
    async def check(self, request, steps, tenant) -> bool | None | Allow | Conflict:
        await asyncio.sleep(0)
        return super().check(request, steps, tenant)


class Renderer(JSONRenderer):
    def render(self, request, data, *, response_status):
        if response_status in (200, 409):
            trace.get().append(("render", active.get()))
            if data == "render_error":
                raise HttpError(408, "renderer")
        return super().render(request, data, response_status=response_status)


api = HattoriAPI(
    urls_namespace="permission-lifecycle",
    permissions=[Check(0), AsyncCheck(1), Check(2)],
    renderer=Renderer(),
)


@api.exception_handler(HttpError)
def handle(request, exc):
    assert active.get() == ()
    trace.get().append("handler")
    return HttpResponse(status=exc.status_code)


def respond(mode):
    trace.get().append(("view", active.get()))
    if mode == "raise":
        raise HttpError(410, "view")
    if mode == "typed":
        return Conflict()
    if mode == "raw":
        return HttpResponse(status=404)
    return mode


@api.get("/sync/{steps}/{tenant}/{mode}")
def sync_view(
    request, steps: str, tenant: str, mode: str, q: int = 0
) -> str | Conflict:
    return respond(mode)


@api.get("/async/{steps}/{tenant}/{mode}")
async def async_view(
    request, steps: str, tenant: str, mode: str, q: int = 0
) -> str | Conflict:
    await asyncio.sleep(0)
    return respond(mode)


urlpatterns = [path("", api.urls)]


# Enumerate only distinguishable paths. A refusal skips the remaining checks,
# and an entry error makes the choice of view result irrelevant.
REFUSALS = {"deny": 403, "none": 403, "conflict": 409, "raise": 402}
PASSES = ("pass", "scope", "enter_error", "exit_error")
RESULTS = {
    "ok": 200,
    "typed": 409,
    "raw": 404,
    "raise": 410,
    "render_error": 408,
    "invalid": 422,
}


def cases():
    for index in range(3):
        for earlier in product(PASSES, repeat=index):
            for denial, status in REFUSALS.items():
                steps = (*earlier, denial, *(["scope"] * (2 - index)))
                checks = [f"check {i}" for i in range(index + 1)]
                last = ("render", ()) if denial == "conflict" else "handler"
                yield steps, "ok", status, [*checks, last]

    for steps in product(PASSES, repeat=3):
        checks = ["check 0", "check 1", "check 2"]
        tenant = "-".join(steps)
        stop = steps.index("enter_error") if "enter_error" in steps else 3
        opened = [i for i in range(stop) if steps[i] != "pass"]
        enter = [f"enter {i}" for i in opened]
        leave = [f"exit {i}" for i in reversed(opened)]
        exit_error = any(steps[i] == "exit_error" for i in opened)
        if stop < 3:
            events = [*checks, *enter, f"enter {stop}", *leave, "handler"]
            yield steps, "ok", 413 if exit_error else 412, events
            continue
        expected = tuple((tenant, i) for i in opened)
        for mode, status in RESULTS.items():
            events = [*checks, *enter]
            if mode != "invalid":
                events.append(("view", expected))
            if mode in ("ok", "typed", "render_error"):
                events.append(("render", expected))
            events.extend(leave)
            if exit_error or mode in ("raise", "render_error"):
                events.append("handler")
            yield steps, mode, 413 if exit_error else status, events


def url(kind, steps, mode):
    name = "-".join(steps)
    query = "?q=bad" if mode == "invalid" else ""
    return f"/{kind}/{name}/{name}/{mode}{query}"


@pytest.fixture(autouse=True)
def urlconf(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = []


def test_sync_lifecycle():
    client = Client()
    for steps, mode, status, events in cases():
        endpoint = url("sync", steps, mode)
        with trace.set([]):
            response = client.get(endpoint)
            assert response.status_code == status, endpoint
            assert trace.get() == events, endpoint
            assert active.get() == (), endpoint


@pytest.mark.asyncio
async def test_concurrent_async_lifecycle():
    client = AsyncClient()
    limit = asyncio.Semaphore(12)

    async def run(steps, mode, status, events):
        endpoint = url("async", steps, mode)
        async with limit:
            with trace.set([]):
                response = await client.get(endpoint)
                assert response.status_code == status, endpoint
                assert trace.get() == events, endpoint
                assert active.get() == (), endpoint

    await asyncio.gather(*starmap(run, cases()))
