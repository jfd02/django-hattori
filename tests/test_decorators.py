from functools import wraps

import pytest
from django.core.exceptions import PermissionDenied

from hattori import HattoriAPI, Router
from hattori.testing import TestAsyncClient, TestClient


def denies(endpoint):
    @wraps(endpoint)
    def wrapper(request, *args, **kwargs):
        raise PermissionDenied("rate limited")

    return wrapper


def test_exception_raised_by_an_operation_decorator_is_answered_by_the_api():
    api = HattoriAPI()

    @api.get("/limited")
    @denies
    def limited(request) -> int:
        return 1

    response = TestClient(api).get("/limited")

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


def test_exception_raised_by_a_router_operation_decorator_is_answered_by_the_api():
    api = HattoriAPI()
    router = Router()
    router.add_decorator(denies)

    @router.get("/limited")
    def limited(request) -> int:
        return 1

    api.add_router("/r", router)

    assert TestClient(api).get("/r/limited").json() == {"detail": "Forbidden"}


@pytest.mark.asyncio
async def test_exception_raised_by_an_async_operation_decorator_is_answered_by_the_api():
    api = HattoriAPI()

    def denies_async(endpoint):
        @wraps(endpoint)
        async def wrapper(request, *args, **kwargs):
            raise PermissionDenied

        return wrapper

    @api.get("/limited")
    @denies_async
    async def limited(request) -> int:
        return 1

    response = await TestAsyncClient(api).get("/limited")

    assert response.status_code == 403


def test_operation_decorator_exception_reaches_a_registered_handler():
    api = HattoriAPI()

    class RateLimited(Exception):
        pass

    def limits(endpoint):
        @wraps(endpoint)
        def wrapper(request, *args, **kwargs):
            raise RateLimited

        return wrapper

    @api.exception_handler(RateLimited)
    def slow_down(request, exc):
        return api.create_response(request, {"slow": "down"}, status=429)

    @api.get("/limited")
    @limits
    def limited(request) -> int:
        return 1

    assert TestClient(api).get("/limited").json() == {"slow": "down"}


def test_exception_no_handler_answers_is_offered_to_the_handlers_once(settings):
    settings.DEBUG = False
    api = HattoriAPI()
    offered = []

    @api.exception_handler(ValueError)
    def decline(request, exc):
        offered.append(exc)
        raise exc

    @api.get("/broken")
    def broken(request) -> int:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        TestClient(api).get("/broken")
    assert len(offered) == 1


def test_operation_decorator_only_receives_authorized_validated_arguments():
    api = HattoriAPI(auth=lambda request: request.GET.get("key"))
    received = []

    def record(endpoint):
        @wraps(endpoint)
        def wrapper(request, **kwargs):
            received.append((request.auth, kwargs))
            return endpoint(request, **kwargs)

        return wrapper

    api.add_decorator(record)

    @api.get("/items/{item_id}")
    def item(request, item_id: int) -> int:
        return item_id

    client = TestClient(api)
    assert client.get("/items/4").status_code == 401
    assert client.get("/items/invalid?key=k").status_code == 422
    assert client.get("/items/4?key=k").json() == 4
    assert received == [("k", {"item_id": 4})]
