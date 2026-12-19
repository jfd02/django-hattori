"""End-to-end tests for the permissions layer.

Permissions run *after* authentication (so ``request.auth`` is populated), with
AND semantics, and each ``check`` receives the route's path parameters. ``True``
or ``Allow`` passes, ``False`` or ``None`` is a ``403``, and a response short-circuits
the checks. Other results raise ``ConfigError``.
"""

import asyncio
import functools
from enum import Enum
from typing import Literal

import pytest
from django.http import HttpResponseForbidden

from hattori import ApiError, BasePermission, Forbidden, HattoriAPI, Router, Schema
from hattori.errors import AuthorizationError, ConfigError
from hattori.security import HttpBearer
from hattori.testing import TestAsyncClient, TestClient

# --------------------------------------------------------------------------
# A tiny finance-app domain: users belong to households with a role on the edge.
# --------------------------------------------------------------------------

# household_id -> {username: role}
MEMBERSHIPS: dict[int, dict[str, str]] = {
    1: {"alice": "admin", "bob": "member"},
    2: {"carol": "admin"},
}


class TokenAuth(HttpBearer):
    """Trivial bearer auth: the token *is* the username."""

    def authenticate(self, request, token: str):
        return token or None


class Out(Schema):
    ok: bool


class Whoami(Schema):
    auth: str


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------


class IsHouseholdMember(BasePermission):
    message = "Not a member of this household"

    def check(self, request, household_id) -> bool:
        members = MEMBERSHIPS.get(int(household_id), {})
        return request.auth in members


class IsHouseholdAdmin(BasePermission):
    message = "Must be a household admin"

    def check(self, request, household_id) -> bool:
        members = MEMBERSHIPS.get(int(household_id), {})
        return members.get(request.auth) == "admin"


class NotAdmin(ApiError):
    code = 403
    error_code = "not_admin"
    message = "Admin role required"


class IsHouseholdAdminTyped(BasePermission):
    """Same check, but returns a typed 403 so it lands in the OpenAPI spec."""

    def check(self, request, household_id) -> Literal[True] | NotAdmin:
        members = MEMBERSHIPS.get(int(household_id), {})
        if members.get(request.auth) == "admin":
            return True
        return NotAdmin()


# ==========================================================================
# Headline scenario: JWT + household-scoped admin role
# ==========================================================================

household_api = HattoriAPI(urls_namespace="perm-household")


@household_api.get(
    "/households/{household_id}/budget",
    auth=TokenAuth(),
    permissions=[IsHouseholdAdmin()],
)
def budget(request, household_id: int) -> Out:
    return Out(ok=True)


# Reading is open to any member; only admins may write — different permission per
# operation on the same resource.
@household_api.get(
    "/households/{household_id}/ledger",
    auth=TokenAuth(),
    permissions=[IsHouseholdMember()],
)
def read_ledger(request, household_id: int) -> Out:
    return Out(ok=True)


household_client = TestClient(household_api)


# A separate module-level API for the OpenAPI test: get_openapi_schema() reverses
# the api root, which needs the namespace registered at import time.
openapi_api = HattoriAPI(urls_namespace="perm-openapi")


@openapi_api.get(
    "/households/{household_id}/doc",
    auth=TokenAuth(),
    permissions=[IsHouseholdAdminTyped()],
)
def documented(request, household_id: int) -> Out:
    return Out(ok=True)


openapi_client = TestClient(openapi_api)


def _bearer(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user}"}


def test_admin_of_the_household_is_allowed():
    r = household_client.get("/households/1/budget", headers=_bearer("alice"))
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_member_but_not_admin_is_forbidden():
    r = household_client.get("/households/1/budget", headers=_bearer("bob"))
    assert r.status_code == 403
    assert r.json() == {"detail": "Must be a household admin"}


def test_admin_of_a_different_household_is_forbidden():
    # carol is admin of household 2, a stranger to household 1.
    r = household_client.get("/households/1/budget", headers=_bearer("carol"))
    assert r.status_code == 403


def test_unauthenticated_is_rejected_before_permissions_run():
    # No token -> auth fails with 401; the permission never runs.
    r = household_client.get("/households/1/budget")
    assert r.status_code == 401


def test_member_can_read_but_stranger_cannot():
    # bob is a plain member: allowed to read the ledger, denied the admin budget.
    assert (
        household_client.get("/households/1/ledger", headers=_bearer("bob")).status_code
        == 200
    )
    assert (
        household_client.get(
            "/households/1/ledger", headers=_bearer("carol")
        ).status_code
        == 403
    )


# ==========================================================================
# Result protocol: truthy / falsy / typed APIReturn / custom message
# ==========================================================================


def test_allow_and_deny_with_default_message():
    api = HattoriAPI(urls_namespace="perm-bool")

    class Gate(BasePermission):
        def check(self, request, allow) -> bool:
            return allow == "yes"

    @api.get("/{allow}", permissions=[Gate()])
    def view(request, allow: str) -> Out:
        return Out(ok=True)

    client = TestClient(api)
    assert client.get("/yes").status_code == 200
    denied = client.get("/no")
    assert denied.status_code == 403
    # Falls back to BasePermission.message ("Forbidden") by default.
    assert denied.json() == {"detail": "Forbidden"}


def test_none_return_is_treated_as_denied():
    api = HattoriAPI(urls_namespace="perm-none")

    class AlwaysNone(BasePermission):
        message = "nope"

        def check(self, request):
            return None  # forgetting to return True denies, fail-closed

    @api.get("/x", permissions=[AlwaysNone()])
    def view(request) -> Out:
        return Out(ok=True)

    r = TestClient(api).get("/x")
    assert r.status_code == 403
    assert r.json() == {"detail": "nope"}


def test_typed_apireturn_short_circuits():
    api = HattoriAPI(urls_namespace="perm-typed")

    @api.get(
        "/households/{household_id}/typed",
        auth=TokenAuth(),
        permissions=[IsHouseholdAdminTyped()],
    )
    def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestClient(api)
    ok = client.get("/households/1/typed", headers=_bearer("alice"))
    assert ok.status_code == 200

    denied = client.get("/households/1/typed", headers=_bearer("bob"))
    assert denied.status_code == 403
    assert denied.json() == {"code": "not_admin", "message": "Admin role required"}


def test_check_returning_forbidden_httperror():
    api = HattoriAPI(urls_namespace="perm-httperror")

    class PermError(Enum):
        DENIED = "denied"

    class Denied(Forbidden[Literal[PermError.DENIED]]):
        message = "go away"

    class Gate(BasePermission):
        def check(self, request) -> Literal[True] | Denied:
            return Denied()

    @api.get("/x", permissions=[Gate()])
    def view(request) -> Out:
        return Out(ok=True)

    r = TestClient(api).get("/x")
    assert r.status_code == 403
    assert r.json()["code"] == "denied"


def test_check_returning_a_response_answers_with_it():
    api = HattoriAPI(urls_namespace="perm-response")
    reached = []

    class Gate(BasePermission):
        def check(self, request):
            return HttpResponseForbidden("go away", content_type="text/plain")

    @api.get("/sync", permissions=[Gate()])
    def sync_view(request) -> Out:
        reached.append("sync")
        return Out(ok=True)

    r = TestClient(api).get("/sync")
    assert r.status_code == 403
    assert r.content == b"go away"
    assert reached == []


@pytest.mark.asyncio
async def test_check_returning_a_response_answers_with_it_on_async_view():
    api = HattoriAPI(urls_namespace="perm-response-async")
    reached = []

    class Gate(BasePermission):
        def check(self, request):
            return HttpResponseForbidden("go away", content_type="text/plain")

    @api.get("/async", permissions=[Gate()])
    async def async_view(request) -> Out:
        reached.append("async")
        return Out(ok=True)

    r = await TestAsyncClient(api).get("/async")
    assert r.status_code == 403
    assert r.content == b"go away"
    assert reached == []


class YieldsItsAnswer(BasePermission):
    """A ``check`` that is a generator: calling it runs none of its body."""

    def check(self, request):
        yield False


class YieldsItsAnswerAsync(BasePermission):
    async def check(self, request):
        yield False


class ForgetsAnAwait(BasePermission):
    async def _decide(self):
        return False

    async def check(self, request):
        return self._decide()


class ResolvesToItself(BasePermission):
    async def check(self, request):
        future = asyncio.get_running_loop().create_future()
        future.set_result(future)
        return future


# Each hands back something whose code never decided anything.
_UNRUN = [
    pytest.param(YieldsItsAnswer(), "generator", id="generator"),
    pytest.param(YieldsItsAnswerAsync(), "async_generator", id="async-generator"),
    pytest.param(ForgetsAnAwait(), "coroutine", id="forgotten-await"),
    pytest.param(ResolvesToItself(), "Future", id="self-resolving-future"),
]


@pytest.mark.parametrize("permission,kind", _UNRUN)
def test_check_that_has_not_run_is_refused(permission, kind):
    api = HattoriAPI(urls_namespace=f"perm-unrun-{kind}")
    reached = []

    @api.get("/sync", permissions=[permission])
    def view(request) -> Out:
        reached.append("view")
        return Out(ok=True)

    name = type(permission).__name__
    with pytest.raises(ConfigError, match=f"{name}.check returned {kind} where"):
        TestClient(api).get("/sync")

    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("permission,kind", _UNRUN)
async def test_check_that_has_not_run_is_refused_on_async_view(permission, kind):
    api = HattoriAPI(urls_namespace=f"perm-unrun-async-{kind}")
    reached = []

    @api.get("/async", permissions=[permission])
    async def view(request) -> Out:
        reached.append("view")
        return Out(ok=True)

    name = type(permission).__name__
    with pytest.raises(ConfigError, match=f"{name}.check returned {kind} where"):
        await TestAsyncClient(api).get("/async")

    assert reached == []


class Answers(BasePermission):
    """A ``check`` that returns whatever it was built with."""

    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    def check(self, request):
        return self.answer


class AnswersAsync(Answers):
    async def check(self, request):
        return self.answer


# Truthy or falsy, none of these says "allowed" or "refused".
_NO_VERDICT = [
    pytest.param(1, "int", id="one"),
    pytest.param(0, "int", id="zero"),
    pytest.param("yes", "str", id="string"),
    pytest.param("", "str", id="empty-string"),
    pytest.param((False, "denied"), "tuple", id="verdict-and-reason"),
    pytest.param([], "list", id="empty-list"),
    pytest.param({"admin"}, "set", id="set"),
    pytest.param(Answers(True).check, "method", id="uncalled-method"),
]


@pytest.mark.parametrize("permission", [Answers, AnswersAsync])
@pytest.mark.parametrize("answer,kind", _NO_VERDICT)
def test_check_result_that_is_no_verdict_is_refused(permission, answer, kind):
    api = HattoriAPI(urls_namespace=f"perm-no-verdict-{kind}")
    reached = []

    @api.get("/sync", permissions=[permission(answer)])
    def view(request) -> Out:
        reached.append("view")
        return Out(ok=True)

    owner = f"{permission.__name__}.check"
    with pytest.raises(ConfigError, match=f"{owner} returned {kind}, which"):
        TestClient(api).get("/sync")

    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", [Answers, AnswersAsync])
@pytest.mark.parametrize("answer,kind", _NO_VERDICT)
async def test_check_result_that_is_no_verdict_is_refused_on_async_view(
    permission, answer, kind
):
    api = HattoriAPI(urls_namespace=f"perm-no-verdict-async-{kind}")
    reached = []

    @api.get("/async", permissions=[permission(answer)])
    async def view(request) -> Out:
        reached.append("view")
        return Out(ok=True)

    owner = f"{permission.__name__}.check"
    with pytest.raises(ConfigError, match=f"{owner} returned {kind}, which"):
        await TestAsyncClient(api).get("/async")

    assert reached == []


@pytest.mark.parametrize("permission", [Answers, AnswersAsync])
@pytest.mark.parametrize("answer,status", [(True, 200), (False, 403), (None, 403)])
def test_check_verdicts(permission, answer, status):
    api = HattoriAPI(urls_namespace=f"perm-verdict-{answer}")

    @api.get("/sync", permissions=[permission(answer)])
    def view(request) -> Out:
        return Out(ok=True)

    assert TestClient(api).get("/sync").status_code == status


def test_exception_in_check_is_handled():
    api = HattoriAPI(urls_namespace="perm-raises")

    class Boom(BasePermission):
        def check(self, request):
            raise AuthorizationError(message="blown up")

    @api.get("/x", permissions=[Boom()])
    def view(request) -> Out:
        return Out(ok=True)

    r = TestClient(api).get("/x")
    assert r.status_code == 403
    assert r.json() == {"detail": "blown up"}


# ==========================================================================
# AND composition + ordering
# ==========================================================================


def test_permissions_compose_with_and_semantics_and_short_circuit():
    api = HattoriAPI(urls_namespace="perm-and")
    calls: list[str] = []

    class First(BasePermission):
        def __init__(self, allow):
            self.allow = allow
            super().__init__()

        def check(self, request):
            calls.append("first")
            return self.allow

    class Second(BasePermission):
        def check(self, request):
            calls.append("second")
            return True

    @api.get("/pass", permissions=[First(True), Second()])
    def view_pass(request) -> Out:
        return Out(ok=True)

    @api.get("/fail", permissions=[First(False), Second()])
    def view_fail(request) -> Out:
        return Out(ok=True)

    client = TestClient(api)

    calls.clear()
    assert client.get("/pass").status_code == 200
    assert calls == ["first", "second"]

    # First denies -> Second must not be evaluated (short-circuit).
    calls.clear()
    assert client.get("/fail").status_code == 403
    assert calls == ["first"]


def test_permission_runs_after_auth():
    api = HattoriAPI(urls_namespace="perm-after-auth")
    ran: list[str] = []

    class FailingAuth(HttpBearer):
        def authenticate(self, request, token: str):
            return None  # always 401

    class Recorder(BasePermission):
        def check(self, request):
            ran.append("perm")
            return True

    @api.get("/x", auth=FailingAuth(), permissions=[Recorder()])
    def view(request) -> Out:
        return Out(ok=True)

    r = TestClient(api).get("/x", headers=_bearer("alice"))
    assert r.status_code == 401
    assert ran == []  # permission never reached


# ==========================================================================
# request.auth visibility + the "loader" stash pattern
# ==========================================================================


def test_permission_sees_request_auth():
    api = HattoriAPI(urls_namespace="perm-sees-auth")

    class RequireAlice(BasePermission):
        def check(self, request) -> bool:
            return request.auth == "alice"

    @api.get("/x", auth=TokenAuth(), permissions=[RequireAlice()])
    def view(request) -> Whoami:
        return Whoami(auth=request.auth)

    client = TestClient(api)
    assert client.get("/x", headers=_bearer("alice")).json() == {"auth": "alice"}
    assert client.get("/x", headers=_bearer("bob")).status_code == 403


def test_permission_can_stash_loaded_object_for_the_view():
    """The recommended pattern: authz and data-load are one query."""
    api = HattoriAPI(urls_namespace="perm-loader")

    class Membership(Schema):
        household_id: int
        role: str

    class LoadAdminMembership(BasePermission):
        def check(self, request, household_id) -> bool:
            members = MEMBERSHIPS.get(int(household_id), {})
            role = members.get(request.auth)
            if role != "admin":
                return False
            # Stash it so the view doesn't re-query.
            request.membership = Membership(household_id=int(household_id), role=role)
            return True

    @api.get(
        "/households/{household_id}/loader",
        auth=TokenAuth(),
        permissions=[LoadAdminMembership()],
    )
    def view(request, household_id: int) -> Membership:
        return request.membership

    client = TestClient(api)
    r = client.get("/households/1/loader", headers=_bearer("alice"))
    assert r.status_code == 200
    assert r.json() == {"household_id": 1, "role": "admin"}


# ==========================================================================
# Path-param introspection variants
# ==========================================================================


def test_check_signature_variants_receive_the_right_kwargs():
    api = HattoriAPI(urls_namespace="perm-sig")
    captured: dict[str, object] = {}

    class Global(BasePermission):
        # No path params: usable on any route.
        def check(self, request) -> bool:
            captured["global"] = True
            return True

    class Scoped(BasePermission):
        def check(self, request, household_id) -> bool:
            captured["scoped"] = household_id
            return True

    class VarKw(BasePermission):
        def check(self, request, **path) -> bool:
            captured["varkw"] = dict(path)
            return True

    @api.get(
        "/households/{household_id}/items/{item_id}",
        permissions=[Global(), Scoped(), VarKw()],
    )
    def view(request, household_id: int, item_id: int) -> Out:
        return Out(ok=True)

    r = TestClient(api).get("/households/7/items/9")
    assert r.status_code == 200
    assert captured["global"] is True
    # raw path values are strings (documented behavior)
    assert captured["scoped"] == "7"
    assert captured["varkw"] == {"household_id": "7", "item_id": "9"}


def test_single_permission_instance_is_accepted():
    api = HattoriAPI(urls_namespace="perm-single")

    class Deny(BasePermission):
        def check(self, request) -> bool:
            return False

    @api.get("/x", permissions=Deny())  # not a list
    def view(request) -> Out:
        return Out(ok=True)

    assert TestClient(api).get("/x").status_code == 403


# ==========================================================================
# Inheritance: router-level and api-level defaults + overrides
# ==========================================================================


def test_router_level_permissions_are_inherited_and_overridable():
    from hattori import Router

    class DenyAll(BasePermission):
        message = "router-denied"

        def check(self, request) -> bool:
            return False

    class AllowAll(BasePermission):
        def check(self, request) -> bool:
            return True

    api = HattoriAPI(urls_namespace="perm-router")
    router = Router(permissions=[DenyAll()])

    @router.get("/inherits")
    def inherits(request) -> Out:
        return Out(ok=True)

    @router.get("/overrides", permissions=[AllowAll()])
    def overrides(request) -> Out:
        return Out(ok=True)

    @router.get("/disables", permissions=None)
    def disables(request) -> Out:
        return Out(ok=True)

    api.add_router("/r", router)
    client = TestClient(api)

    assert client.get("/r/inherits").status_code == 403
    assert client.get("/r/inherits").json() == {"detail": "router-denied"}
    assert client.get("/r/overrides").status_code == 200
    # permissions=None explicitly opts out of the inherited permission
    assert client.get("/r/disables").status_code == 200


def test_api_level_permissions_apply_to_all_operations():
    class DenyAll(BasePermission):
        def check(self, request) -> bool:
            return False

    api = HattoriAPI(urls_namespace="perm-api-default", permissions=[DenyAll()])

    @api.get("/x")
    def view(request) -> Out:
        return Out(ok=True)

    @api.get("/open", permissions=None)
    def open_view(request) -> Out:
        return Out(ok=True)

    client = TestClient(api)
    assert client.get("/x").status_code == 403
    assert client.get("/open").status_code == 200


def test_mount_level_permissions_override():
    from hattori import Router

    class DenyAll(BasePermission):
        def check(self, request) -> bool:
            return False

    api = HattoriAPI(urls_namespace="perm-mount")
    router = Router()

    @router.get("/x")
    def view(request) -> Out:
        return Out(ok=True)

    api.add_router("/r", router, permissions=[DenyAll()])
    assert TestClient(api).get("/r/x").status_code == 403


def _permission_tree(**child_kwargs):
    """parent (own permissions allow) -> child -> grandchild, each with "/x"."""
    from hattori import Router

    class AllowAll(BasePermission):
        def check(self, request) -> bool:
            return True

    parent = Router(permissions=[AllowAll()])
    child = Router(**child_kwargs)
    grandchild = Router()

    @parent.get("/x")
    def parent_view(request) -> Out:
        return Out(ok=True)

    @child.get("/x")
    def child_view(request) -> Out:
        return Out(ok=True)

    @grandchild.get("/x")
    def grandchild_view(request) -> Out:
        return Out(ok=True)

    parent.add_router("/child", child)
    child.add_router("/grand", grandchild)
    return parent


def _mount_denied(api, parent, nested):
    """Mount parent at /r with a deny-all override, on the API or a router."""
    from hattori import Router

    class DenyAll(BasePermission):
        def check(self, request) -> bool:
            return False

    if nested:
        root = Router()
        root.add_router("/r", parent, permissions=[DenyAll()])
        api.add_router("", root)
    else:
        api.add_router("/r", parent, permissions=[DenyAll()])
    return TestClient(api)


@pytest.mark.parametrize(
    "nested", [False, True], ids=["api.add_router", "router.add_router"]
)
def test_mount_level_permissions_reach_nested_routers(nested):
    api = HattoriAPI(urls_namespace=f"perm-mount-nested-{nested}")
    parent = _permission_tree()
    client = _mount_denied(api, parent, nested)

    assert client.get("/r/x").status_code == 403
    assert client.get("/r/child/x").status_code == 403
    assert client.get("/r/child/grand/x").status_code == 403


@pytest.mark.parametrize(
    "nested", [False, True], ids=["api.add_router", "router.add_router"]
)
def test_nested_router_own_permissions_beat_mount_level_permissions(nested):
    api = HattoriAPI(urls_namespace=f"perm-mount-nested-own-{nested}")
    parent = _permission_tree(permissions=[])
    client = _mount_denied(api, parent, nested)

    assert client.get("/r/x").status_code == 403
    # The child router set its own (empty) permissions, so the override on its
    # ancestor's mount stops there, for the child and for what it nests.
    assert client.get("/r/child/x").status_code == 200
    assert client.get("/r/child/grand/x").status_code == 200


# ==========================================================================
# Misconfiguration: rejected where it is declared, not on every request
# ==========================================================================


def _on_operation(permissions):
    api = HattoriAPI()

    @api.get("/x", permissions=permissions)
    def view(request) -> Out:
        return Out(ok=True)


def _on_api(permissions):
    HattoriAPI(permissions=permissions)


def _on_router(permissions):
    Router(permissions=permissions)


def _on_api_mount(permissions):
    HattoriAPI().add_router("/r", Router(), permissions=permissions)


def _on_router_mount(permissions):
    Router().add_router("/r", Router(), permissions=permissions)


declared_anywhere = pytest.mark.parametrize(
    "declare", [_on_operation, _on_api, _on_router, _on_api_mount, _on_router_mount]
)


@declared_anywhere
@pytest.mark.parametrize(
    "permissions",
    [
        [IsHouseholdAdmin],
        IsHouseholdAdmin,  # not a list
        [IsHouseholdMember(), IsHouseholdAdmin],
    ],
)
def test_permission_class_instead_of_instance_is_rejected(declare, permissions):
    with pytest.raises(ConfigError, match=r"Pass IsHouseholdAdmin\(\) instead"):
        declare(permissions)


@declared_anywhere
def test_permission_init_without_super_is_rejected(declare):
    class HasRole(BasePermission):
        def __init__(self, role):
            self.role = role

        def check(self, request) -> bool:
            return True

    with pytest.raises(ConfigError, match=r"HasRole\.__init__ must call super"):
        declare([HasRole("admin")])


@declared_anywhere
def test_non_permission_is_rejected(declare):
    with pytest.raises(ConfigError, match="must be BasePermission instances"):
        declare([lambda request: True])


def test_permissions_assigned_after_construction_are_rejected_when_urls_build():
    api = HattoriAPI(urls_namespace="perm-assigned-late")
    router = Router()

    @router.get("/x")
    def view(request) -> Out:
        return Out(ok=True)

    router.permissions = [IsHouseholdAdmin]
    api.add_router("/r", router)

    with pytest.raises(ConfigError, match=r"Pass IsHouseholdAdmin\(\) instead"):
        _ = api.urls


# ==========================================================================
# OpenAPI documentation
# ==========================================================================


def test_typed_permission_is_documented_in_openapi():
    # path_prefix is passed explicitly so the schema doesn't depend on the demo
    # project's root urlconf registering this api's (custom) namespace.
    schema = openapi_api.get_openapi_schema(path_prefix="/api")
    responses = schema["paths"]["/api/households/{household_id}/doc"]["get"][
        "responses"
    ]
    # View declares Out -> 200; the permission contributes a typed 403 (NotAdmin).
    assert 200 in responses
    assert 403 in responses


# ==========================================================================
# Async permissions
# ==========================================================================


@pytest.mark.asyncio
async def test_async_permission_on_async_view():
    api = HattoriAPI(urls_namespace="perm-async-async")

    class AsyncAdmin(BasePermission):
        async def check(self, request, household_id) -> bool:
            members = MEMBERSHIPS.get(int(household_id), {})
            return members.get(request.auth) == "admin"

    @api.get(
        "/households/{household_id}/a",
        auth=TokenAuth(),
        permissions=[AsyncAdmin()],
    )
    async def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestAsyncClient(api)
    ok = await client.get("/households/1/a", headers=_bearer("alice"))
    assert ok.status_code == 200
    denied = await client.get("/households/1/a", headers=_bearer("bob"))
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_sync_permission_on_async_view():
    api = HattoriAPI(urls_namespace="perm-sync-async")

    @api.get(
        "/households/{household_id}/b",
        auth=TokenAuth(),
        permissions=[IsHouseholdAdmin()],
    )
    async def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestAsyncClient(api)
    assert (
        await client.get("/households/1/b", headers=_bearer("alice"))
    ).status_code == 200
    assert (
        await client.get("/households/1/b", headers=_bearer("bob"))
    ).status_code == 403


def test_async_permission_on_sync_view(recwarn):
    calls = []
    api = HattoriAPI(urls_namespace="perm-async-sync")

    class AsyncAdmin(BasePermission):
        async def check(self, request, household_id) -> bool:
            calls.append(request.auth)
            members = MEMBERSHIPS.get(int(household_id), {})
            return members.get(request.auth) == "admin"

    @api.get(
        "/households/{household_id}/c",
        auth=TokenAuth(),
        permissions=[AsyncAdmin()],
    )
    def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestClient(api)
    assert client.get("/households/1/c", headers=_bearer("alice")).status_code == 200
    assert client.get("/households/1/c", headers=_bearer("bob")).status_code == 403

    assert calls == ["alice", "bob"]
    assert not recwarn


def _sync_decorator(func):
    """Wrap ``func`` so that nothing about the wrapper says ``func`` is async."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)

    return wrapper


class WrappedAsyncAdmin(BasePermission):
    @_sync_decorator
    async def check(self, request, household_id) -> bool:
        members = MEMBERSHIPS.get(int(household_id), {})
        return members.get(request.auth) == "admin"


@pytest.mark.asyncio
async def test_async_permission_behind_a_sync_decorator_on_async_view(recwarn):
    api = HattoriAPI(urls_namespace="perm-wrapped-async")

    @api.get(
        "/households/{household_id}/d",
        auth=TokenAuth(),
        permissions=[WrappedAsyncAdmin()],
    )
    async def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestAsyncClient(api)
    ok = await client.get("/households/1/d", headers=_bearer("alice"))
    assert ok.status_code == 200
    denied = await client.get("/households/1/d", headers=_bearer("bob"))
    assert denied.status_code == 403

    assert not recwarn


def test_async_permission_behind_a_sync_decorator_on_sync_view(recwarn):
    api = HattoriAPI(urls_namespace="perm-wrapped-sync")

    @api.get(
        "/households/{household_id}/e",
        auth=TokenAuth(),
        permissions=[WrappedAsyncAdmin()],
    )
    def view(request, household_id: int) -> Out:
        return Out(ok=True)

    client = TestClient(api)
    assert client.get("/households/1/e", headers=_bearer("alice")).status_code == 200
    assert client.get("/households/1/e", headers=_bearer("bob")).status_code == 403

    assert not recwarn
