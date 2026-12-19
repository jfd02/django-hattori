# The goal of this file is to test that mypy "likes" all the combinations of parametrization

from contextlib import nullcontext
from typing import Annotated, assert_type

from django.http import HttpRequest, QueryDict

from hattori import (
    JSONL,
    SSE,
    Allow,
    AuthedRequest,
    BasePermission,
    Body,
    BodyEx,
    HattoriAPI,
    P,
    PatchDict,
    Query,
    QueryEx,
    Schema,
)
from hattori.params import functions as param_functions
from hattori.security import HttpBearer
from hattori.testing import TestAsyncClient, TestClient
from hattori.testing.client import HattoriTestResponse


class Payload(Schema):
    x: int
    y: float
    s: str


api = HattoriAPI()


@api.post("/old_way")
def old_way(request: HttpRequest, data: Payload = Body()) -> None:
    data.s.capitalize()


@api.post("/annotated_way")
def annotated_way(request: HttpRequest, data: Annotated[Payload, Body()]) -> None:
    data.s.capitalize()


@api.post("/new_way")
def new_way(request: HttpRequest, data: Body[Payload]) -> None:
    data.s.capitalize()


@api.post("/new_way_ex")
def new_way_ex(request: HttpRequest, data: BodyEx[Payload, P(title="A title")]) -> None:
    data.s.find("")


# AuthedRequest[T] types request.auth as T, in views and in permissions alike.
# Plain HttpRequest has no `auth` attribute, so without it every read of
# request.auth needs a suppression at the call site.


class Account(Schema):
    username: str


class AccountAuth(HttpBearer):
    def authenticate(self, request: HttpRequest, token: str) -> Account | None:
        return Account(username=token) if token else None


class IsNamedAlice(BasePermission):
    def check(self, request: AuthedRequest[Account]) -> bool:
        return request.auth.username == "alice"


class WithAccount(BasePermission):
    def check(self, request: AuthedRequest[Account]) -> Allow:
        return Allow(nullcontext(request.auth))


class WithAsyncAccount(BasePermission):
    async def check(self, request: AuthedRequest[Account]) -> Allow:
        return Allow(nullcontext(request.auth))


@api.get("/authed", auth=AccountAuth(), permissions=[IsNamedAlice()])
def authed(request: AuthedRequest[Account]) -> None:
    request.auth.username.capitalize()
    # Inherited HttpRequest members stay available.
    request.headers.get("Authorization")


# Streaming markers accept item types in annotations, while client methods
# expose concrete response types after synchronous calls or awaiting.


def accept_streams(lines: JSONL[Payload], events: SSE[Payload]) -> None:
    pass


def sync_client_responses(client: TestClient) -> None:
    assert_type(client.get("/"), HattoriTestResponse)
    assert_type(client.post("/"), HattoriTestResponse)
    assert_type(client.put("/"), HattoriTestResponse)
    assert_type(client.patch("/"), HattoriTestResponse)
    assert_type(client.delete("/"), HattoriTestResponse)
    assert_type(client.request("GET", "/"), HattoriTestResponse)
    assert_type(client.post("/", data="raw"), HattoriTestResponse)
    assert_type(client.put("/", data=b"raw"), HattoriTestResponse)
    assert_type(client.patch("/", data={"a": [1, 2]}), HattoriTestResponse)
    assert_type(client.get("/", data=QueryDict("a=1&a=2")), HattoriTestResponse)
    assert_type(client.get("/", data="raw"), HattoriTestResponse)
    assert_type(client.get("/", data=b"raw"), HattoriTestResponse)


async def async_client_responses(client: TestAsyncClient) -> None:
    assert_type(await client.get("/"), HattoriTestResponse)
    assert_type(await client.post("/"), HattoriTestResponse)
    assert_type(await client.put("/"), HattoriTestResponse)
    assert_type(await client.patch("/"), HattoriTestResponse)
    assert_type(await client.delete("/"), HattoriTestResponse)
    assert_type(await client.request("GET", "/"), HattoriTestResponse)
    assert_type(await client.post("/", data="raw"), HattoriTestResponse)
    assert_type(await client.put("/", data=b"raw"), HattoriTestResponse)
    assert_type(await client.patch("/", data={"a": [1, 2]}), HattoriTestResponse)
    assert_type(await client.get("/", data=QueryDict("a=1&a=2")), HattoriTestResponse)
    assert_type(await client.get("/", data="raw"), HattoriTestResponse)
    assert_type(await client.get("/", data=b"raw"), HattoriTestResponse)


def param_factory_keywords() -> None:
    param_functions.Query(default_factory=list, explode=False)
    P(validation_alias="count")
    param_functions.Query(explode="no")  # type: ignore[arg-type]
    P(min_length="short")  # type: ignore[arg-type]


def parameter_types(
    body: PatchDict[Payload],
    ids: Query[list[int]],
    limit: QueryEx[int, P(gt=0)],
    offset: int = param_functions.Query(0, ge=0),
) -> None:
    assert_type(ids, list[int])
    assert_type(limit, int)
    assert_type(offset, int)
    body.update({"x": 1})
