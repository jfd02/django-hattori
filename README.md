# Django Hattori - Fast Django REST Framework

**Django Hattori** is an opinionated fork of [Django Ninja](https://github.com/vitalik/django-ninja), a web framework for building APIs with **Django** and Python **type hints**.

**Documentation**: [https://github.com/jfd02/django-hattori](https://github.com/jfd02/django-hattori)

*Fast to learn, fast to code, fast to run*

**Key features:**

  - **Easy**: Designed to be easy to use and intuitive.
  - **Fast to code** — Hattori generates the API schema from your type hints.
  - **Standards-based** — Hattori supports **OpenAPI** and **JSON Schema**.
  - **Django friendly**: good integration with the Django core and ORM.

---

## Installation

Install directly from the git repo:

```
pip install git+https://github.com/jfd02/django-hattori.git
```

Or pin a specific commit or tag:

```
pip install git+https://github.com/jfd02/django-hattori.git@<sha-or-tag>
```

## Quick Start

Create `api.py` next to your `urls.py`:

```python
from enum import Enum
from typing import TypeAlias

from django.contrib.auth.models import User

from hattori import (
    ApiError, AuthedRequest, BadRequest, Conflict, Created, HattoriAPI, Schema,
)
from hattori.security import HttpBearer


api = HattoriAPI()


# --- Schemas ---

class SignupIn(Schema):
    username: str
    password: str

class UserOut(Schema):
    id: int
    username: str


# --- Service layer (HTTP-agnostic) ---

class SignupFailure(Enum):
    USERNAME_TAKEN = "username_taken"
    WEAK_PASSWORD = "weak_password"

SignupResult: TypeAlias = User | SignupFailure


def signup_user(username: str, password: str) -> SignupResult:
    if User.objects.filter(username=username).exists():
        return SignupFailure.USERNAME_TAKEN
    if len(password) < 8:
        return SignupFailure.WEAK_PASSWORD
    return User.objects.create_user(username=username, password=password)


# --- HTTP responses ---
#
# Bind each failure variant to a semantic status base (Conflict, NotFound,
# BadRequest, Unauthorized, PaymentRequired, Forbidden, Gone, PayloadTooLarge,
# UnprocessableEntity, TooManyRequests, InternalServerError, BadGateway,
# ServiceUnavailable, GatewayTimeout, MethodNotAllowed) parameterized on the
# enum member it represents. The wire `code` is derived from the member's
# `.value` — no string duplication.

class UsernameTaken(Conflict[SignupFailure.USERNAME_TAKEN]):
    message = "Username already exists"

class WeakPassword(BadRequest[SignupFailure.WEAK_PASSWORD]):
    message = "Password must be at least 8 characters"


# `Created[T]` (201), `Accepted[T]` (202), and `NoContent` (204) ship with
# hattori too — no need to declare your own success-status subclasses.


# --- Auth ---
#
# For one-off errors that don't correspond to a service-enum variant, use
# plain `ApiError` and set `code` and `error_code` directly.

class InvalidToken(ApiError):
    code = 401
    error_code = "invalid_token"
    message = "Invalid or missing token"


class BearerAuth(HttpBearer):
    def authenticate(self, request, token: str) -> User | InvalidToken:
        # `verify_token` is your own function — DB lookup, JWT verification,
        # whatever your app needs. Returning `InvalidToken()` short-circuits
        # to the 401 response; returning a User stores it on `request.auth`.
        user = verify_token(token)
        if user is None:
            return InvalidToken()
        return user


# --- Endpoints ---

@api.post("/signup")
def signup(
    request, data: SignupIn,
) -> Created[UserOut] | UsernameTaken | WeakPassword:
    match signup_user(data.username, data.password):
        case User() as user:
            return Created(UserOut(id=user.id, username=user.username))
        case SignupFailure.USERNAME_TAKEN:
            return UsernameTaken()
        case SignupFailure.WEAK_PASSWORD:
            return WeakPassword()


@api.get("/me", auth=BearerAuth())
def me(request: AuthedRequest[User]) -> UserOut:
    user = request.auth              # typed as User, no cast needed
    return UserOut(id=user.id, username=user.username)
```

The service layer (`signup_user`) is HTTP-agnostic: it returns a `User` on success or a `SignupFailure` enum variant on any modeled failure. No status codes, no response bodies, no framework types — you could call it from a cron job or a management command and it'd just work.

The endpoint is where the translation happens. The `match` statement maps each service outcome to its HTTP response type. mypy sees the signatures on both sides, so adding a new `SignupFailure` variant without a matching arm fails type-checking before it hits runtime.

Wire it up in `urls.py`:

```python
from .api import api

urlpatterns = [
    path("api/", api.urls),
]
```

**That's it.** Every status code, request body, and response schema is auto-documented in your OpenAPI spec — no extra configuration needed.

### Return, don't raise

Signal any response — success or failure — by **returning** a typed value. The return annotation is the contract between your code and its clients: it drives runtime dispatch, the OpenAPI spec, and type-checking at the call site. Raising for control flow sidesteps all three.

```python
# good - explicit in the signature, type-checked, in the spec
def signup(request, data: SignupIn) -> UserRegistered | UsernameTaken:
    if taken: return UsernameTaken()
    ...

# avoid - not in the annotation, not in the spec, not type-checked
def signup(request, data: SignupIn) -> UserRegistered:
    if taken: raise HttpError(409, "Username taken")
    ...
```

This applies equally to endpoints and to auth, whether `auth=` is given an auth class or a plain function annotated the same way. Exceptions like `AuthenticationError` are framework-internal — hattori raises them when every auth callback declines — not public API. A callback declines by returning `None` or any other falsy value, so `return key == SECRET` rejects a wrong key; a truthy result authenticates and becomes `request.auth`.

The annotation is held to its word at runtime: returning a response it doesn't declare (a `201` from an endpoint that declares only `200`, or a `404` from one that declares only `400`) raises a `ConfigError` instead of being answered with the schema of a neighbouring code.

### What you get for free

- **Input validation** — `SignupIn` validates and type-casts the request body
- **Output filtering** — `UserOut` strips fields like `password` from the response
- **Multiple responses** — `UserRegistered | UsernameTaken` union types map directly to OpenAPI response schemas
- **Auth** — `401 Unauthorized` is auto-documented when `auth=` is set, unless the auth says it never declines, and `403 Forbidden` when a permission can deny the request
- **422 errors** — validation error responses are added to the schema automatically
- **OpenAPI schema** — fetch `/api/openapi.json` for the generated schema

## Endpoints and responses

An endpoint takes a request and validated arguments and returns data matching its return annotation. Hattori serializes the data as JSON by default. To set a header or cookie, declare a response parameter.

```python
from django.http import HttpResponse

@api.get("/version")
def version(request, response: HttpResponse) -> str:
    response["Cache-Control"] = "no-store"
    return api.version
```

For a raw response with a body, set its media type explicitly, for example `HttpResponse("ready", content_type="text/plain")`. Django defaults to `text/html` even for raw streams. Hattori rejects inline HTML, XHTML, template responses and deferred rendering. File attachments, JSONL, SSE and other non-HTML streams are supported.

Apply a regular Python decorator below the route decorator, or use `router.add_decorator(fn)` or `api.add_decorator(fn)`. These decorators run after authentication, permission checks and input validation. They receive the endpoint's arguments and return its data. Use `functools.wraps` to preserve the signature and name.

**Migration** — `@decorate_view` and `mode="view"` have been removed. Move access checks into auth or permissions. Put logic that needs the finished HTTP response in Django middleware. Schema extensions can read the endpoint callable from `operation.endpoint`. When registering an operation by keyword, use `endpoint=` in place of `view_func=`.

## Multi-variant auth errors

The Quick Start's `BearerAuth` returns one failure type. For finer-grained errors — different reasons at different codes — model the failures as an enum and bind each variant to a typed response, the same way endpoints do:

```python
from enum import Enum
from hattori import Forbidden, Unauthorized
from hattori.security import HttpBearer


class TokenError(Enum):
    BAD_TOKEN = "bad_token"
    TOKEN_EXPIRED = "token_expired"
    ACCOUNT_LOCKED = "account_locked"


class BadToken(Unauthorized[TokenError.BAD_TOKEN]):
    message = "Token invalid or malformed"

class ExpiredToken(Unauthorized[TokenError.TOKEN_EXPIRED]):
    message = "Token has expired"

class AccountLocked(Forbidden[TokenError.ACCOUNT_LOCKED]):
    message = "Account is locked"


class BearerAuth(HttpBearer):
    def authenticate(
        self, request, token: str,
    ) -> User | BadToken | ExpiredToken | AccountLocked:
        if not parseable(token): return BadToken()
        if is_expired(token):    return ExpiredToken()
        if locked(user):         return AccountLocked()
        return user
```

Every operation using `auth=BearerAuth()` auto-documents `401` (with the union of `BadToken` + `ExpiredToken` bodies) and `403` (`AccountLocked`) in its OpenAPI response map — no per-endpoint wiring. The `401` also lists the default `{"detail": "Unauthorized"}` body, which is what a request with no token at all gets.

That default `401` is what the framework answers when every auth on the operation declines. An auth that never declines, because it answers every request itself with a principal or a response of its own, can say so:

```python
class SessionAuth(APIKeyCookie):
    param_name = "session"
    can_decline = False

    def authenticate(self, request, key) -> Customer | NotLoggedIn:
        return customer_for(key) or NotLoggedIn()
```

The default `401` is then left out of the spec for the operations it guards, and the auth is held to its word: a falsy result from it is a `ConfigError`, not a declined request. It is not for `HttpBearer` or `HttpBasicAuth`, which decline by themselves when the header is missing. A plain function says it with an attribute, `by_session.can_decline = False`.

### Authentication challenges

On a `401` response, Hattori advertises the operation's configured HTTP authentication
schemes in `WWW-Authenticate`: `Bearer` for `HttpBearer`, and `Basic realm="api"` for
`HttpBasicAuth`. This covers returned errors and exception handlers, sync and async
operations, and authentication guarding the OpenAPI schema. An explicit response header
always wins. Other status codes are left alone.

Override `www_authenticate` on your auth class to set a realm or use a custom scheme:

```python
class BearerAuth(HttpBearer):
    www_authenticate = 'Bearer realm="customers"'

    def authenticate(self, request, token):
        return customer_for_token(token)
```

Multiple configured challenges are combined, with duplicates removed. Plain functions
can also declare a `www_authenticate` attribute; wrappers and partials inherit it unless
they override it. Set it to `None` to leave the challenge to the application.

Cookie and API-key authentication do not have a standard HTTP challenge, so Hattori
invents none. Their applications must choose an appropriate authentication response.
The framework does not infer a challenge from OpenAPI metadata. Configured challenges
are also documented as a header on the operation's OpenAPI `401` response.

## Typing `request.auth`

Successful authentication stashes its result on `request.auth`, but Django's `HttpRequest` doesn't declare that attribute — so annotating the parameter honestly makes every `request.auth` read a type error, and leaving it unannotated makes `request.auth` an untyped `Any`. `AuthedRequest[T]` is the annotation for it, parameterized on whatever your auth class returns:

```python
from hattori import AuthedRequest

@api.get("/me", auth=BearerAuth())
def me(request: AuthedRequest[User]) -> UserOut:
    return UserOut(id=request.auth.id, username=request.auth.username)
```

Permissions take the same annotation, since they run after authentication. Declare exactly the path params the check needs — the framework passes only those:

```python
class IsHouseholdAdmin(BasePermission):
    def check(self, request: AuthedRequest[User], household_id: str) -> bool:
        return is_admin(request.auth, household_id)
```

`check` returns `True` or `Allow(context_manager)` to allow the request, `False` or `None` to refuse it with a 403, or a response of its own such as a typed `Forbidden` or an `HttpResponse`. Any other value raises a `ConfigError`, even if it's truthy.

`AuthedRequest` is annotation-only: the object your endpoint receives is Django's own `WSGIRequest`/`ASGIRequest`, so don't use it with `isinstance`. Only operations with `auth=` set populate `auth` — annotating an unauthenticated endpoint with it claims an attribute that won't be there.

## Permission contexts

Return `Allow` with a fresh context manager to make the authorized household available to code called by the endpoint. For example, a service such as `tags_for_current_household()` can read `current_household.get()` without taking the request as an argument.

```python
from contextlib import contextmanager
from contextvars import ContextVar

from hattori import Allow, BasePermission

current_household = ContextVar[str]("current_household")

@contextmanager
def household_context(household_id):
    with current_household.set(household_id):
        yield

class HouseholdMember(BasePermission):
    def check(self, request, household_id: str) -> Allow | NotHouseholdMember:
        if not is_member(request.auth, household_id):
            return NotHouseholdMember()
        return Allow(household_context(household_id))

@router.get("/households/{household_id}/tags", auth=USER_AUTH,
            permissions=[HouseholdMember()])
def list_tags(request, household_id: str) -> list[Tag]:
    return tags_for_current_household()
```

Hattori waits for **every permission to pass** before entering any context. Keep setup inside the context manager so a later denial skips it. Contexts enter in permission order, cover input validation, the endpoint and response serialization, then exit in reverse order. If setup or the operation raises, the entered contexts unwind before Hattori handles the exception.

Async endpoints accept async context managers and nonblocking sync ones. Both run in the endpoint's task. Sync endpoints require sync context managers.

Keep setup lazy. In particular, `Allow(current_household.set(household_id))` would set the value during the check itself, before later permissions can deny the request. Use a context manager like `household_context` above.

With Django's `ATOMIC_REQUESTS`, a returned typed error marks the request for rollback after the contexts exit. Cleanup can still use the database, and the rollback includes writes made during permission checks.

Return data matching the endpoint's response type. Hattori serializes it while the permission context is active.

**Streaming responses are incompatible with `Allow`.** Django consumes the body after the operation returns. Hattori raises `ConfigError` before calling a declared JSONL or SSE endpoint if any permission grants a context. It also rejects a directly returned `StreamingHttpResponse`. For streams, use a permission that returns `True` on success and scope any household-specific work inside the iterator.

## OpenAPI schema

Hattori serves the schema as JSON at `/openapi.json` relative to the API mount point. An API mounted at `/api/` exposes `/api/openapi.json`. Change the path with `openapi_url=` or set `openapi_url=None` to disable the endpoint. You can still call `api.get_openapi_schema()` in Python.

By default, requests for the schema use the API-wide `auth` and `permissions` checks. Setting `docs_auth` replaces both checks for this endpoint. Use `docs_auth=None` to make the schema public.

```python
from hattori.security import django_auth

api = HattoriAPI(auth=BearerAuth(), docs_auth=django_auth)  # logged-in users
api = HattoriAPI(auth=BearerAuth(), docs_auth=None)         # everyone
```

If you used `docs_decorator=`, migrate its access checks to `docs_auth=` before upgrading. Hattori no longer accepts the decorator argument.

**Upgrading from the built-in UI** — Hattori no longer registers `/docs` or needs a Django template engine. Remove imports of `Swagger` and `Redoc` and the `docs=` and `docs_url=` arguments, including `docs_url=None`. To keep an interactive UI, point a separate viewer at the schema endpoint.

### Public and internal schemas

Use `schema_visibility` on an operation, a `Router`, or an `add_router()` call to choose which documents describe an endpoint.

| `schema_visibility` | HTTP schema and default export | Export with `include_internal=True` |
| --- | --- | --- |
| `"public"` (default) | Included | Included |
| `"internal"` | Omitted | Included |
| `"hidden"` | Omitted | Omitted |

```python
@router.get("/profile")
def profile(request) -> Profile:
    return current_profile(request)

@router.delete("/profile", schema_visibility="internal")
def delete_profile(request) -> None:
    delete_current_profile(request)

@router.post("/webhook", schema_visibility="hidden")
def webhook(request, event: Event) -> None:
    process_event(event)

api.add_router("", router)
api.add_router("/sync", sync_router, schema_visibility="internal")

app_schema = api.get_openapi_schema(include_internal=True)
```

The most restrictive setting wins across an operation, its routers and their mounts. Use `Router(schema_visibility="internal")` to keep a whole group internal wherever it is mounted. Use a mount setting to restrict only that copy of a reused router. Hattori skips omitted operations before collecting request models, response models and authentication schemes.

The HTTP endpoint always serves the default schema. Query parameters cannot select the internal export. For client generation, use the Python call above or run `python manage.py export_openapi_schema --include-internal`. When using Django’s `call_command()`, pass a boolean for `include_internal`. Strings such as `"false"` raise `CommandError`.

**Visibility only affects documentation.** All routes remain callable and still need their own authentication and permissions. If you previously filtered by `operation.view_func.__name__`, move the visibility setting onto the operation or router and remove the name filter.

**Migration** — Replace `include_in_schema=False` on routes, routers and mounts with `schema_visibility="hidden"`. Replace `include_in_schema="internal"` with `schema_visibility="internal"`. Omit `include_in_schema=True` to use the public default. Individual request parameters still use `include_in_schema=False` to omit them from both documents.

## More than one API

Each `HattoriAPI` finds its own urls through a Django URL namespace, `api-<version>` by default. APIs mounted in the same URLconf need different ones, so give each a `version=` or a `urls_namespace=`:

```python
public = HattoriAPI()
internal = HattoriAPI(urls_namespace="internal")

urlpatterns = [
    path("api/", public.urls),
    path("internal/", internal.urls),
]
```

Two APIs that share a namespace fail Django's system check (`hattori.E001`), and schema generation raises `ConfigError` for both APIs.

### URL names for nested routers

When mounting the same router more than once, supply a distinct `url_name_prefix` for each mount. Hattori joins nested prefixes from the outermost router inward. For example, a parent prefix of `v1` and a child prefix of `orders` give the endpoint `list_items` the URL name `v1_orders_list_items`. Update any `reverse()` calls that previously used only the parent prefix. Explicit `url_name=` values stay unchanged and must be unique within the API.

## Naming a schema in the spec

A schema's OpenAPI component is named after its class. To give it a different name, for example when the natural name is already taken by another class in your code, set a `title`:

```python
class MoneySchema(Schema):
    model_config = ConfigDict(title="Money")

    amount: str
    currency: str
```

The component is then `Money`, and every reference to it uses that name. Only the class that sets the title is renamed: a subclass keeps its own class name, as its component name and its title, unless it sets a title of its own. If another schema already has that name, the two are told apart the same way as two classes that share a name.

## Response types reference

Hattori ships typed response classes for the common status codes. Use these directly in return annotations — no need to declare your own subclasses for them.

### Success

| Class | Status | When |
|---|---|---|
| *(bare schema)* | 200 | Default — `-> UserOut` is implicitly 200 |
| `Created[T]` | 201 | `return Created(body)` |
| `Accepted[T]` | 202 | `return Accepted(body)` (queued / async work) |
| `NoContent` | 204 | `return NoContent()` (no body) |
| `None` | 200 | `-> None` (no body) |

A response with no body is sent without a `Content-Type`, whichever of the two declares it.

Give a response class a `description` and the spec uses it for that status in place of the stock phrase ("Not Found"), on every operation, auth or permission that returns the class. A subclass inherits it, and classes that share a status have their descriptions put one after the other.

```python
class UserNotFound(ApiError):
    code = 404
    error_code = "user_not_found"
    message = "No such user"
    description = "No user has this id, or the caller may not see them."
```

### Streams

`-> JSONL[Item]` or `-> SSE[Item]` streams what the endpoint yields. Its other responses are declared beside the stream, in a union, like any operation's:

```python
@api.get("/exports/{id}")
def export(request, id: int) -> JSONL[Row] | ExportNotFound:
    if not exists(id):
        return ExportNotFound()      # a plain 404, as JSON
    return rows(id)                  # a generator: the stream
```

Such a response has to be returned before anything is streamed, since the status line leaves with the first item. An endpoint that returns its stream, as above, can do that whether it is sync or `async`. One that is itself a generator can `return` it before its first `yield`, if it is sync; an async generator cannot return a value.

A stream answers with a 200. Declared inside a response class it answers with that class's status: `-> Created[JSONL[Row]]` streams as a 201, and may be returned as `Created(rows(id))`. What an endpoint returns bare is its stream, so the responses beside it are response classes: `JSONL[Row] | Row` is refused when the route is declared.

Type checkers accept the annotation but not a generator returned as `JSONL[Row]`; that part of the declaration is for hattori and the spec.

### Errors (semantic `HTTPError` bases)

Subclass parameterized on a service enum member; the wire `code` is derived from `member.value`. The base class supplies the HTTP status, and OpenAPI emits a per-subclass error schema whose `code` field is `Literal[member.value]`. When errors share an HTTP status and each requires a distinct constant string `code`, OpenAPI groups them in a single `oneOf` discriminated by `code`.

| Base | Status |
|---|---|
| `BadRequest[E]` | 400 |
| `Unauthorized[E]` | 401 |
| `PaymentRequired[E]` | 402 |
| `Forbidden[E]` | 403 |
| `NotFound[E]` | 404 |
| `MethodNotAllowed[E]` | 405 |
| `Conflict[E]` | 409 |
| `Gone[E]` | 410 |
| `PayloadTooLarge[E]` | 413 |
| `UnprocessableEntity[E]` | 422 |
| `TooManyRequests[E]` | 429 |
| `InternalServerError[E]` | 500 |
| `BadGateway[E]` | 502 |
| `ServiceUnavailable[E]` | 503 |
| `GatewayTimeout[E]` | 504 |

```python
class DuplicateName(Conflict[CreateError.DUPLICATE_NAME]):
    message = "Already exists"
```

`Conflict[E.X]` and `Conflict[Literal[E.X]]` are interchangeable — pyright auto-promotes a bare enum member to a `Literal`.

For a status hattori doesn't ship a base for, declare your own with the exported `EnumT`:

```python
from hattori import EnumT, HTTPError

class NotImplementedYet(HTTPError[EnumT]):
    code: ClassVar[int] = 501
```

### Escape hatches

For a one-off error that doesn't bind to a service-enum variant (typical for auth and infra), use plain `ApiError`:

```python
class InvalidToken(ApiError):
    code = 401
    error_code = "invalid_token"
    message = "Invalid or missing token"
```

`ApiError` narrows `code` the same way the enum-keyed bases do: each subclass declaring an `error_code` gets its own OpenAPI schema with `code: Literal["invalid_token"]`, so generated clients can switch on it.

To add fields to the body of every error, set a default body once, e.g. from `AppConfig.ready()`. A class that names its own `body=` keeps it:

```python
from hattori import ErrorBody, set_default_error_body

class TracedError(ErrorBody):
    trace_id: str = ""

set_default_error_body(TracedError)
```

An error class takes the default in force when its body is first needed: when a route that returns it is declared, an auth or a permission that returns it is created, or it is instantiated. So it does not matter whether the error classes were defined before the call, but it has to come before the routes that return them are declared. From then on a class's body stays what it is. Like `set_http_error_model` and `set_validation_error_model` below, this is one setting for the whole process, shared by every API in it.

For a different wire shape than `{code, message}`, subclass `APIReturn[YourBody]` directly:

```python
from hattori import APIReturn, Schema

class ProblemDetail(Schema):
    type: str
    title: str
    detail: str

class Gone(APIReturn[ProblemDetail]):
    code = 410
    def __init__(self, detail: str) -> None:
        super().__init__(ProblemDetail(
            type="https://example.com/probs/gone",
            title="Resource Gone",
            detail=detail,
        ))
```

### Validation errors (422)

The 422 body is one model: its schema is what OpenAPI documents, and its `from_errors` is what the default handler sends. Swap it to change the shape without the spec and the response drifting apart:

```python
from hattori import ValidationErrorBody, set_validation_error_model

class Problem(ValidationErrorBody):
    code: Literal["validation_error"] = "validation_error"
    problems: list[FieldProblem]

    @classmethod
    def from_errors(cls, errors):
        return cls(problems=[FieldProblem(path=e["loc"], reason=e["msg"]) for e in errors])

set_validation_error_model(Problem)   # e.g. from AppConfig.ready()
```

The default is `{"detail": [{"loc": [...], "msg": ..., "type": ...}]}`. `loc` describes the request — `["body", "email"]`, `["query", "count"]` — never the handler's argument names.

### `HttpError` responses

The default `HttpError` handler calls the configured model's `from_error` method to build the response. OpenAPI uses that same model wherever the framework can send the status. For example, an operation that reads JSON documents a 400 for malformed JSON. On `POST`, operations with form or file parameters also document a 400 for malformed multipart data or requests that exceed Django's upload limits. On other methods, `fix_request_files_middleware` parses multipart data before the API runs, so Django handles these failures.

The default body is `{"detail": "<message>"}`. Use `set_http_error_model` to change the fallback for all statuses, then pass `status=` to override an individual status.

```python
from http import HTTPStatus
from typing import Literal
from hattori import HttpErrorBody, set_http_error_model

class Problem(HttpErrorBody):
    code: str
    message: str

    @classmethod
    def from_error(cls, error):
        return cls(code=HTTPStatus(error.status_code).name.lower(), message=str(error))

class BadRequestBody(HttpErrorBody):
    code: Literal["bad_request"] = "bad_request"
    message: str

    @classmethod
    def from_error(cls, error):
        return cls(message=str(error))

set_http_error_model(Problem)   # e.g. from AppConfig.ready()
set_http_error_model(BadRequestBody, status=400)
```

Here `get_http_error_model(400)` returns `BadRequestBody`, while `get_http_error_model(415)` and `get_http_error_model()` return `Problem`. Changing the fallback leaves overrides in place. Use `set_http_error_model(None, status=400)` to remove the override. Request validation still uses `set_validation_error_model` for its 422 responses.

If an operation also declares a 400 with `code="name_taken"`, OpenAPI combines `name_taken` and `bad_request` in a single `oneOf` with a `code` discriminator. Hattori also recognizes constant codes declared through named `Literal` aliases and single-member string enums. The same rule applies to authentication, permission and validation errors. Hattori considers alternatives added through `openapi_extra` before building the discriminator. If a code is optional, missing, variable, duplicated or non-string, the framework response stays alongside the declared response in an `anyOf`.

Hattori dumps HTTP and validation error models in JSON mode for every renderer. OpenAPI describes that output, including field serializers, computed fields and exclusions. A defaulted constant string `code` is required in the output schema whenever serialization always includes it. That field may still be optional in requests, so the same Python model can have separate input and output schemas. If the field allows Pydantic’s `MISSING` sentinel or serialization settings can omit the code, Hattori skips the discriminator. The model's `serialize_by_alias` setting controls field names throughout the body. Hattori rejects models that override `model_dump` because an override could produce a response that differs from the schema.

The following errors also use the model for their status and respect an `@api.exception_handler(HttpError)` override.

| Raised or requested | Answer |
| --- | --- |
| Django's `Http404` | 404 |
| Django's `PermissionDenied` | 403, as an `AuthorizationError` |
| Django's `BadRequest`, `SuspiciousOperation`, unreadable multipart data | 400 |
| A method the path doesn't declare | 405, with an `Allow` header |
| A JSON body sent as anything but JSON | 415 |
| The API's root URL | 404 |

This holds wherever the exception is raised: the endpoint, its auth or permissions, or an operation decorator around it. The Django exception is the `__cause__` of the `HttpError` your handler receives, and a handler registered for the Django exception itself takes precedence. A handler written as a plain function runs in a sync thread, so it can use the ORM even for an `async` endpoint; one written as `async def` is awaited, on the request's event loop where it has one. A handler has to return a response: one that returns anything else raises a `ConfigError`, so a handler that forgets its `return` can't turn a 401 or 403 into a request that goes through.

A `GET` route also answers `HEAD`: the endpoint runs and the body is not sent. A streaming route is the exception. Every path answers `OPTIONS` with its `Allow` header, without running auth or the endpoint. Declare either operation yourself to replace that.

Two cases are left to Django: a path under the API that matches no route gets its 404 (shaped by `handler404`), and an exception no handler answers is re-raised outside `DEBUG`, so Django reports it. Register `@api.exception_handler(Exception)` to answer the latter yourself.

## Custom authentication schemes in OpenAPI

`AuthBase` reads the standard security scheme fields from `openapi_type`,
`openapi_description`, `openapi_scheme`, `openapi_bearerFormat`, `openapi_name`,
`openapi_in`, `openapi_flows` and `openapi_openIdConnectUrl`. Other attributes
with the `openapi_` prefix are ignored. To add an extension, override
`get_security_schema()` on your auth class.

```python
def get_security_schema(self):
    scheme = super().get_security_schema()
    scheme["x-audience"] = "users"
    return scheme
```

## Decimals in JSON

Send a `Decimal` field as a quoted string, including for whole amounts.
For example, send `{"price": "19.90", "count": 2}` when `price` is a
`Decimal` and `count` is an `int`. A JSON number such as `19.90` can lose
precision before validation. Hattori returns HTTP 422 for numeric inputs
to decimal fields, including in nested objects and lists.

JSON responses also encode decimals as strings. OpenAPI describes both
directions as strings and includes the decimal digit constraints. This
change requires Pydantic 2.14 or later. Existing clients that send JSON
numbers to decimal fields must switch to strings before upgrading.

## Request bodies and CSRF

A body is read as JSON only when the request says it is JSON: its
`Content-Type` has to be `application/json` or another `application/*+json`
type. A body sent as anything else, or as nothing, is answered with a 415 before
it is decoded, and the spec documents that 415 on every operation with a JSON
body. A request with no body is not held to a media type.

The reason is the browser. A page on another site can make a visitor's browser
send a form, cookies included, as `text/plain`, as form data or with no type,
without asking the API first; a JSON type it has to ask for with a CORS
preflight. Reading only what is labelled JSON keeps a forged body off JSON
endpoints.

It does not keep a forged request off the rest: an endpoint that takes a form,
or no body, or a JSON body it can do without. That is what CSRF checks are for. Every
Hattori endpoint is exempt from Django's CSRF middleware, because an API that
authenticates by header gives a forged request nothing to ride on. Auth that
reads a cookie does, so the cookie auth hattori ships checks the token itself:

- `APIKeyCookie`, and `SessionAuth` / `django_auth` built on it, check CSRF on
  every unsafe method and answer a failure with a 403. Pass `csrf=False` to turn
  that off for one auth, or mark one endpoint with Django's `csrf_exempt`.
- Auth that reads a cookie any other way is **not** checked: a plain callable,
  or an `AuthBase` subclass of your own. hattori cannot tell that it reads a
  cookie. Write cookie auth as an `APIKeyCookie` subclass so that it is.

```python
class SessionKey(APIKeyCookie):
    param_name = "sid"

    def authenticate(self, request, key):
        return lookup_session(key)
```

A form is parsed by Django for `POST` only. A `Form` or `File` parameter on `PUT`, `PATCH` or `DELETE` needs `hattori.compatibility.files.fix_request_files_middleware` in `MIDDLEWARE`, and a route that declares one without it is refused when it is declared, so the middleware has to be in the settings by then. `HATTORI_FIX_REQUEST_FILES_METHODS` names the methods this holds for.

A list in the query is repeated, `?id=1&id=2`, or comma-separated with `Query(..., explode=False)`. A path, a header and a cookie each have one value, so a list in one of them is comma-separated: `X-Ids: 1,2`. Spaces around an item are dropped, and so is an item that is empty. A validator on such a list is handed the list, not the value as it came.

## Transactions

A returned error fails the request as fully as a raised one. With Django's
`ATOMIC_REQUESTS` on, any response of 400 or above that hattori produces —
returned or raised, from the endpoint, its auth or its permissions — rolls the
request's transaction back:

```python
@api.post("/signup")
def signup(request, data: SignupIn) -> Created[UserOut] | UsernameTaken:
    user = User.objects.create(username=data.username)
    if is_reserved(user):
        return UsernameTaken()       # the insert above is rolled back
    return Created(UserOut(id=user.id, username=user.username))
```

Only a hand-built `HttpResponse` is passed through on Django's own terms, which
commit unless an exception escapes.

For a write that has to outlive a failed request — a failed-login counter, an
audit row — opt the endpoint out with Django's own `non_atomic_requests` and
scope its transactions yourself:

```python
from django.db import transaction

@api.post("/login")
@transaction.non_atomic_requests
def login(request, data: LoginIn) -> SessionOut | BadCredentials:
    user = check_credentials(data.username, data.password)
    if user is None:
        FailedLogin.objects.create(username=data.username)   # kept
        return BadCredentials()
    return SessionOut(token=start_session(user))
```

Django applies the opt-out per URL, so it takes effect once every method
registered on that path carries it. It is also what lets an `async` endpoint run
in a project with `ATOMIC_REQUESTS` on, which Django otherwise refuses.

## Testing

Hattori ships a lightweight test client that calls your endpoints in-process —
no live server, no `urls.py` wiring. Point it at a `HattoriAPI` or a `Router`:

```python
from hattori.testing import TestClient

from .api import api

client = TestClient(api)


def test_signup():
    resp = client.post("/signup", json={"username": "neo", "password": "trinity!"})
    assert resp.status_code == 201
    assert resp.json() == {"id": 1, "username": "neo"}
```

Requests are built with Django's `RequestFactory`, so your handlers receive a
real `HttpRequest` — real `request.user` (an `AnonymousUser` by default), headers,
cookies, and body parsing — rather than a mock. Default headers and cookies can
be set once on the client:

```python
client = TestClient(api, headers={"Authorization": "Bearer t0ken"})
```

Per request, pass `json=`, form `data=`, `headers=`, `COOKIES=`, `FILES=`,
`query_params=`, or a custom authenticated `user=`:

```python
from django.core.files.uploadedfile import SimpleUploadedFile

client.get("/me", headers={"Authorization": "Bearer t0ken"})
client.post("/avatar", FILES={"file": SimpleUploadedFile("a.png", b"...")})
client.get("/dashboard", user=some_user)
```

`json=` is sent as `application/json`; pass `content_type=` to send it as
something else. As in Django's test client, a dict (or `QueryDict`) given as
the `data=` of a `GET` or `HEAD` is its query string, and of any other method
its form; a string or bytes is the raw body whatever the method. The query is
built from the path's own query string, then that `data=`, then
`query_params=`: each replaces the keys it shares with what came before and
leaves the rest.

Requests also include the resolved route in `request.resolver_match`, an async
`request.auser()` returning `request.user`, and a fresh dictionary for
`request.session`. Pass `session=` or `auser=` to override those defaults.

The response exposes `.status_code`, `.json()`, `.content`, and proxies header
access (`resp["Content-Type"]`).

With `ATOMIC_REQUESTS` on, each request runs in that transaction just as it does
behind Django's handler, so a failed request's writes are rolled back in tests
too.

### Async endpoints

Use `TestAsyncClient` and `await` the calls:

```python
from hattori.testing import TestAsyncClient

client = TestAsyncClient(api)


async def test_me():
    resp = await client.get("/me")
    assert resp.status_code == 200
```

Either client reaches either kind of endpoint: `TestClient` runs an `async`
endpoint to its end, and `TestAsyncClient` runs a sync one in a thread, as
Django does for each. The one thing `TestClient` cannot do is call an `async`
endpoint, or a sync one that returns an async stream, from inside a running
event loop, such as an `async def` test: use `TestAsyncClient` there.

### pytest fixtures

Opt in to the shipped fixtures by adding the plugin to your top-level
`conftest.py`:

```python
# conftest.py
pytest_plugins = ["hattori.testing.plugin"]
```

You then get `hattori_client` and `hattori_async_client` factory fixtures — call
them with the API or router under test (extra kwargs are forwarded to the
client):

```python
def test_signup(hattori_client):
    client = hattori_client(api)
    assert client.post("/signup", json={"username": "neo", "password": "x"}).status_code == 422
```

### Checking OpenAPI changes

For package development, run `make test-openapi` to validate exported documents
with `openapi-spec-validator` and check representative runtime responses against
their JSON Schemas. These tests also reject duplicate JSON keys, unresolved local
references, and discriminator mappings that disagree with their union variants.
They run as part of the regular test suite in CI.

When adding a schema feature, add a case in `tests/test_openapi_contract.py` using
`export_contract(api)` and `validate_response(document, path, response)` from
`tests.openapi_contract`. Include both valid and invalid requests when input
validation is involved. Snapshots still document intentional output changes;
contract checks verify that the output is valid and matches runtime behavior.

The same command runs Hypothesis property tests that generate model graphs,
colliding component names, route orders, nullable query schemas, aliases,
serialization options, and error unions. Each generated API must export a valid
contract and its responses must satisfy that contract. The normal profile tries
40 examples per property; `make test-openapi-deep` raises that to 500 and prints
search statistics for both the model properties and HTTP tests.

`make test-openapi-http` runs Schemathesis against a stateless fixture API on
pytest-django's temporary local HTTP server, including middleware and URL routing.
It reads the served OpenAPI document and generates valid and invalid requests for JSON bodies,
discriminated unions, path and query parameters, CSV and repeated arrays, forms,
uploads, typed errors, and async endpoints. Checks cover server errors, documented
statuses, content types, response schemas, valid-input acceptance, and invalid-input
rejection. This suite is also included in `make test-openapi` and normal CI runs;
it starts and stops its own server and needs no external database. Django's request
lifecycle uses the test database, but the fixture endpoints are stateless.
The normal fuzzing budget is 40 examples per operation; schema examples and
boundary cases run in addition.

The fixture's strict JSON models reject coercions, with integral floats accepted
to match JSON Schema's integer semantics. Multipart invalid-input rejection is
checked explicitly for missing files: generated non-string fields can become
valid strings during multipart encoding, so that one automatic check is disabled
for the upload endpoint. Its response and valid-input checks remain enabled.
Add representative routes to `tests/schemathesis_app.py` as features grow.

The integer path fixture also accepts Pydantic's numeric text forms such as
`+0.0`. When that path is the only component generated as invalid and Pydantic
can parse it, the HTTP test skips the invalid-input rejection check for that
case. Response checks still run, and explicit cases verify that nonnumeric and
fractional path values return 422.

Hypothesis shrinks a failure to a small counterexample and saves it locally in
`.hypothesis/` for replay. Keep newly discovered bugs as explicit regression
tests after fixing them. To repeat a generated search, pass a fixed seed, for
example `uv run pytest tests/test_openapi_properties.py --hypothesis-seed=1234`.

Typed responses use Pydantic's JSON serialization when using `JSONRenderer` or
streaming JSON, including serializers with `when_used="json"`. Custom renderers
receive Python values by default; set `serialization_mode = "json"` on a custom
renderer if it needs JSON-compatible values instead.
