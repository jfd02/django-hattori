import collections.abc
import inspect
from collections import Counter
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from dataclasses import dataclass, replace
from functools import partial
from io import IOBase
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    TypeAliasType,
    TypedDict,
    Unpack,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

import pydantic
from asgiref.sync import async_to_sync, sync_to_async
from django.db import connections, transaction
from django.http import (
    HttpRequest,
    HttpResponse,
    StreamingHttpResponse,
)
from django.http.response import HttpResponseBase
from pydantic import BaseModel

from hattori.compatibility.files import FIX_MIDDLEWARE_PATH, need_to_fix_request_files
from hattori.compatibility.util import UNION_TYPES
from hattori.constants import NOT_SET, NOT_SET_TYPE
from hattori.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    HttpError,
    ValidationErrorContext,
)
from hattori.http_errors import ApiError, error_value_as_declared
from hattori.params.models import TModels
from hattori.responses import APIReturn, dump_model
from hattori.returns import (
    DeclaredResponse,
    DeclaredResponses,
    alias_value,
    declared_response,
    is_alias,
    union_arms,
    without_metadata,
)
from hattori.schema import Schema
from hattori.security.base import (
    auth_can_decline,
    auth_challenges,
    declared_auth_responses,
)
from hattori.security.permissions import Allow, BasePermission, validate_permissions
from hattori.signature import OperationSignature
from hattori.streaming import StreamFormat, _serialize_item
from hattori.utils import await_result, close_unawaited, is_async_callable

if TYPE_CHECKING:
    from hattori import HattoriAPI  # pragma: no cover

__all__ = ["Guard", "Operation", "PathOperations", "SchemaVisibility"]

# Sentinel marking that a streamed generator produced no items at all.
_NO_FIRST_ITEM = object()


class _StreamContent:
    """A stream's chunks, which close the iterator the endpoint gave when closed.

    Django closes a streaming response's content once the server is done with
    it, whether the stream ran out, failed or was cut short, as it closes a
    FileResponse's file. Closing only the chunks would leave the endpoint's
    iterator as it was: a generator suspended in its ``try`` or ``with``, an
    iterator still holding its cursor or file.
    """

    def __init__(self, chunks: Generator[str], source: Any) -> None:
        self._chunks = chunks
        self._source = source

    def __iter__(self) -> Iterator[str]:
        return self._chunks

    def close(self) -> None:
        try:
            self._chunks.close()
        finally:
            close = getattr(self._source, "close", None)
            if close is not None:
                close()


def rollback_atomic_requests(request: HttpRequest) -> None:
    """Fail the request's ATOMIC_REQUESTS transaction, as an error response does."""
    # A database the route opted out of with non_atomic_requests has no
    # request transaction, and one opened further out is not ours to end.
    match = request.resolver_match
    non_atomic = getattr(match.func, "_non_atomic_requests", ()) if match else ()
    for db in connections.all():
        if (
            db.settings_dict.get("ATOMIC_REQUESTS")
            and db.alias not in non_atomic
            and db.in_atomic_block
        ):
            transaction.set_rollback(True, using=db.alias)


def _rollback_returned_error(request: HttpRequest, result: Any) -> None:
    # Mark the request transaction only after permission contexts have exited.
    # Otherwise a nested savepoint can consume the rollback or a cleanup query
    # can run against a transaction already marked as broken.
    if isinstance(result, APIReturn) and type(result).code >= 400:
        rollback_atomic_requests(request)


_SCOPED_STREAM_ERROR = "Allow contexts cannot be used with streaming responses."
_TEMPLATE_ERROR = (
    "Hattori does not support template responses or deferred rendering. "
    "Return data matching the endpoint's declared response type."
)


def _is_html(content_type: str) -> bool:
    return content_type.partition(";")[0].strip().lower() in {
        "text/html",
        "application/xhtml+xml",
    }


def _response_error(response: HttpResponseBase, scoped: bool) -> str | None:
    if scoped and isinstance(response, StreamingHttpResponse):
        return _SCOPED_STREAM_ERROR
    # Django calls render() after dispatch, even on an already rendered template.
    if callable(getattr(response, "render", None)):
        return _TEMPLATE_ERROR
    if _is_html(response.get("Content-Type", "")):
        disposition = response.get("Content-Disposition", "").partition(";")[0]
        if disposition.strip().lower() == "attachment":
            return None
        # Django gives even empty responses and redirects a default HTML type.
        if isinstance(response, HttpResponse) and not response.content:
            del response["Content-Type"]
            return None
        return (
            "Hattori does not serve HTML. Return API data or specify a non-HTML "
            "content_type for a raw response."
        )
    return None


def _close_stream_resources(response: StreamingHttpResponse) -> None:
    # Django exposes no body-only close. Calling response.close() here would
    # send request_finished before the request transaction has ended.
    closers = getattr(response, "_resource_closers", [])
    while closers:
        close = closers.pop()
        with suppress(Exception):
            close()
    response.closed = True


async def _aclose_stream_resources(response: StreamingHttpResponse) -> None:
    # Django's closers only cover synchronous close(). Run aclose() in the
    # endpoint's task so it can reset any ContextVar tokens the iterator holds.
    if response.is_async:
        aclose = getattr(getattr(response, "_iterator", None), "aclose", None)
        if aclose is not None:
            with suppress(Exception):
                await aclose()
    # A sync iterator may also hold tokens from this task. Only move
    # file cleanup to a worker thread.
    file = getattr(response, "file_to_stream", None)
    closers = getattr(response, "_resource_closers", [])
    while closers:
        close = closers.pop()
        owner = getattr(close, "__self__", None)
        with suppress(Exception):
            if isinstance(owner, IOBase) or (file is not None and owner is file):
                await sync_to_async(close)()
            else:
                close()
    response.closed = True


def _check_response(response: HttpResponseBase, *, scoped: bool = False) -> None:
    error = _response_error(response, scoped)
    if error is None:
        return
    if isinstance(response, StreamingHttpResponse):
        if response.is_async:
            async_to_sync(_aclose_stream_resources)(response)
        else:
            _close_stream_resources(response)
    raise ConfigError(error)


def drop_stream_for_head(
    request: HttpRequest, response: HttpResponseBase
) -> HttpResponseBase:
    """Keep a HEAD request from pulling a streamed body.

    The server drops a HEAD body, but only after reading a stream or a file to
    its end. The original is still closed with the response.
    """
    if request.method == "HEAD" and isinstance(response, StreamingHttpResponse):
        response.streaming_content = _no_chunks() if response.is_async else ()
    return response


async def _no_chunks() -> collections.abc.AsyncIterator[bytes]:
    empty: tuple[bytes, ...] = ()
    for chunk in empty:
        yield chunk


def _reject_unrun_result(result: Any, owner: str) -> None:
    """Refuse a ``result`` that stands for code which has not run.

    An awaitable, a generator and an async generator are all truthy before
    their body has decided anything, so taking one for a principal or for a
    passed check would let the request through unchecked. Whether to await is
    read off the result, not off whether the callback looks async - a sync
    decorator around an ``async def`` hands back a coroutine all the same - and
    it is awaited once: what is still unrun after that is refused here.
    """
    if not (
        inspect.isawaitable(result)
        or inspect.isgenerator(result)
        or inspect.isasyncgen(result)
    ):
        return
    close_unawaited(result)
    raise ConfigError(
        f"{owner} returned {type(result).__name__} where a result was expected: "
        f"its code has not run, so nothing was checked."
    )


@dataclass(slots=True)
class _Refused:
    permission: BasePermission | None = None

    def exception(self) -> AuthenticationError | AuthorizationError:
        if self.permission is None:
            return AuthenticationError()
        return AuthorizationError(message=self.permission.message)


type _CheckCall = tuple[Callable[[], Any], bool]
type _CheckFailure = APIReturn | HttpResponseBase | _Refused


async def _call_async_permission(
    permission: BasePermission, request: HttpRequest, path_params: dict[str, Any]
) -> Any:
    # A marked coroutine function may create a Task as soon as it is called.
    # Invoke it on the loop that will await it, even for a synchronous endpoint.
    result = _call_permission(permission, request, path_params)
    return await result if inspect.isawaitable(result) else result


def _call_permission(
    permission: BasePermission, request: HttpRequest, path_params: dict[str, Any]
) -> Any:
    return permission.check(request, **permission.select_path_kwargs(path_params))


def _permission_outcome(
    permission: BasePermission, result: Any
) -> _CheckFailure | Allow | None:
    """A permission passes, answers the request itself, or refuses it."""
    owner = f"{type(permission).__name__}.check"
    _reject_unrun_result(result, owner)
    if result is True:
        return None
    if isinstance(result, (Allow, APIReturn, HttpResponseBase)):
        return result
    if result is False or result is None:
        return _Refused(permission)
    raise ConfigError(
        f"{owner} returned {type(result).__name__}, which neither allows nor "
        f"refuses the request: return True, Allow(context_manager), False, None, or a response."
    )


@contextmanager
def _permission_contexts(grants: list[Allow]) -> Iterator[None]:
    with ExitStack() as stack:
        for grant in grants:
            manager = grant.context_manager
            if not isinstance(manager, AbstractContextManager):
                raise ConfigError(
                    "An async permission context requires an async endpoint."
                )
            stack.enter_context(manager)
        yield
        return
    # A suppressed exception would leave the operation without a response.
    raise ConfigError("Permission contexts must not suppress exceptions.")


@asynccontextmanager
async def _async_permission_contexts(grants: list[Allow]) -> AsyncIterator[None]:
    async with AsyncExitStack() as stack:
        for grant in grants:
            manager = grant.context_manager
            if isinstance(manager, AbstractAsyncContextManager):
                await stack.enter_async_context(manager)
            else:
                # Keep ContextVar tokens in the same task as the endpoint.
                stack.enter_context(manager)
        yield
        return
    raise ConfigError("Permission contexts must not suppress exceptions.")


class _ParsedAnnotation:
    __slots__ = ("responses", "stream_format", "stream_status")

    def __init__(self) -> None:
        self.responses = DeclaredResponses()
        self.stream_format: type[StreamFormat] | None = None
        self.stream_status: int | None = None


def _find_model_dump_override(schema: Any) -> type | None:
    """The first model in a pydantic core schema that overrides ``model_dump``."""
    if isinstance(schema, dict):
        cls = schema.get("cls")
        if (
            schema.get("type") == "model"
            and isinstance(cls, type)
            and getattr(cls, "model_dump", None) is not BaseModel.model_dump
        ):
            return cls
        schema = list(schema.values())
    if isinstance(schema, (list, tuple)):
        for item in schema:
            found = _find_model_dump_override(item)
            if found is not None:
                return found
    return None


def _stream_format(tp: Any) -> type[StreamFormat] | None:
    """The format ``tp`` streams in, if it is a stream such as ``JSONL[Item]``."""
    origin = get_origin(tp)
    if isinstance(origin, type) and issubclass(origin, StreamFormat):
        return origin
    return None


def _is_response(arm: Any) -> bool:
    """Whether ``arm`` is a response of its own: an ``APIReturn`` or a stream."""
    arm = without_metadata(arm)
    cls = get_origin(arm) or arm
    return isinstance(cls, type) and issubclass(cls, (APIReturn, StreamFormat))


def _response_arms(annotation: Any) -> Iterator[Any]:
    """The arms of an endpoint's return annotation.

    A ``type`` alias, or ``Annotated``, is opened up where a response of its
    own stands behind it, an ``APIReturn`` or a stream, so the union may be
    written behind one. With none behind it, it names a body: it stays whole,
    to be documented as it is written, but for a generic alias, which is
    filled in.
    """
    if get_origin(annotation) in UNION_TYPES:
        for arm in get_args(annotation):
            yield from _response_arms(arm)
        return
    wraps = is_alias(annotation) or get_origin(annotation) is Annotated
    if wraps and any(_is_response(arm) for arm in union_arms(annotation)):
        behind = (
            alias_value(annotation)
            if is_alias(annotation)
            else without_metadata(annotation)
        )
        yield from _response_arms(behind)
    elif isinstance(get_origin(annotation), TypeAliasType):
        yield alias_value(annotation)
    else:
        yield annotation


def _parse_return_annotation(endpoint: Callable[..., Any]) -> _ParsedAnnotation:
    """Read the responses declared by the function's return type annotation.

    Supports two arm forms (mixable in a Union):
        -> UserOut                    # bare type = implicit status 200
        -> UserOut | UserNotFound     # APIReturn subclass = its .code
    """
    hints = get_type_hints(endpoint, include_extras=True)
    annotation = hints.get("return", inspect.Parameter.empty)

    # If the function has no return annotation, check __wrapped__ (for decorators
    # that don't use functools.wraps)
    if annotation is inspect.Parameter.empty and hasattr(endpoint, "__wrapped__"):
        hints = get_type_hints(endpoint.__wrapped__, include_extras=True)
        annotation = hints.get("return", inspect.Parameter.empty)

    if annotation is inspect.Parameter.empty:
        raise ConfigError(
            f"Function {endpoint.__name__} must have a return type annotation."
        )

    parsed = _ParsedAnnotation()
    arms_per_status: Counter[int] = Counter()
    bare_bodies = 0
    for arm in _response_arms(annotation):
        declared = declared_response(arm, endpoint.__name__)
        is_bare = declared is None
        if declared is None:
            declared = DeclaredResponse(code=200, body=arm, description="")

        # Bare, or as the body of a response: ``Created[JSONL[Item]]``.
        body = declared.body
        stream = without_metadata(body)
        if (
            isinstance(stream, type)
            and issubclass(stream, HttpResponseBase)
            and callable(getattr(stream, "render", None))
        ):
            raise ConfigError(_TEMPLATE_ERROR)
        stream_format = _stream_format(stream)
        if stream_format is not None:
            if parsed.stream_format is not None:
                raise ConfigError(
                    f"{endpoint.__name__} declares more than one stream in its "
                    f"return type. An operation streams one thing."
                )
            parsed.stream_format = stream_format
            parsed.stream_status = declared.code
            body = get_args(stream)[0]
        elif is_bare:
            bare_bodies += 1

        # Arms that share a status (e.g. two different 409 error types) are
        # combined into a union.
        parsed.responses.add(declared.code, body, declared.description)
        arms_per_status[declared.code] += 1

    if parsed.stream_status is not None and arms_per_status[parsed.stream_status] > 1:
        # Which of the two a result is could only be guessed at.
        raise ConfigError(
            f"{endpoint.__name__} declares both a stream and another response "
            f"for status {parsed.stream_status}. Give the other one a status of "
            f"its own."
        )
    if parsed.stream_format is not None and bare_bodies:
        # What the endpoint returns bare is its stream, so the other could not be
        # told from it either.
        raise ConfigError(
            f"{endpoint.__name__} declares a stream and a bare response beside "
            f"it. What it returns bare is its stream: declare the other as a "
            f"response class."
        )

    return parsed


def _merge_response_schemas(
    collected: dict[Any, Any], responses: dict[int, Any]
) -> None:
    """Fold ``{code: schema}`` entries from auth/permissions into ``collected``.

    A code already present with a different schema becomes a union of the two so
    every declared variant is documented; ``None``-bodied entries are overwritten.
    """
    for code, schema_type in responses.items():
        existing = collected.get(code)
        if existing is None or existing is type(None):
            collected[code] = schema_type
        elif existing is schema_type:
            continue
        else:
            collected[code] = existing | schema_type


class Guard:
    """Shared access checks for operations and the OpenAPI schema."""

    def __init__(
        self,
        api: HattoriAPI | None = None,
        *,
        auth: collections.abc.Sequence[Callable[..., Any]]
        | Callable[..., Any]
        | NOT_SET_TYPE
        | None = NOT_SET,
        permissions: collections.abc.Sequence[Any]
        | Any
        | NOT_SET_TYPE
        | None = NOT_SET,
        csrf_exempt: bool = False,
        responses: DeclaredResponses | None = None,
        by_alias: bool = False,
        exclude_unset: bool = False,
        exclude_defaults: bool = False,
        exclude_none: bool = False,
    ) -> None:
        # An operation is given its API when it is bound to one.
        self.api: HattoriAPI = cast("HattoriAPI", api)
        self.csrf_exempt: bool = csrf_exempt

        self.auth_param: (
            collections.abc.Sequence[Callable[..., Any]]
            | Callable[..., Any]
            | object
            | None
        ) = auth
        self.auth_callbacks: collections.abc.Sequence[Callable[..., Any]] = []
        self._set_auth(auth)

        self.permissions_param: collections.abc.Sequence[Any] | Any | None = permissions
        self.permission_callbacks: collections.abc.Sequence[Any] = []
        self._set_permissions(permissions)

        # Exporting models params
        self.by_alias = by_alias
        self.exclude_unset = exclude_unset
        self.exclude_defaults = exclude_defaults
        self.exclude_none = exclude_none

        # The responses declared by what is guarded itself, kept separate so
        # response_models can be rebuilt whenever auth/permissions are attached
        # after __init__ (e.g. inherited from a router or the API at bind time).
        declared = responses or DeclaredResponses()
        self._annotated_responses: dict[Any, Any] = declared.schemas
        self._annotated_descriptions: dict[int, list[str]] = declared.descriptions
        self.response_models: dict[Any, Any]
        self._build_response_models()

    def _label(self) -> str:
        """What this is called in an error message."""
        return "The guard"

    def _build_response_models(self) -> None:
        """(Re)build ``response_models`` from the responses declared by what is
        guarded plus any auth/permission-declared ones currently attached.

        Auth and permissions may be attached *after* ``__init__`` — inherited
        from a router or the API when the operation is bound — so this folds
        their typed ``APIReturn`` responses in again. Keeping this idempotent and
        callable at bind time keeps both the OpenAPI spec and the runtime
        short-circuit dispatch (:meth:`_result_to_response`) in sync with the
        effective auth, no matter how it was supplied.
        """
        # Their APIReturn subclasses become valid response types both at
        # runtime (short-circuit) and in the OpenAPI spec. What each response
        # class says of itself goes to the spec: the endpoint's own first, then
        # its auth's and its permissions'.
        collected = dict(self._annotated_responses)
        described = [self._annotated_descriptions]
        for auth_cb in self.auth_callbacks:
            declared = declared_auth_responses(auth_cb)
            _merge_response_schemas(collected, declared.schemas)
            described.append(declared.descriptions)
        for permission in self.permission_callbacks:
            _merge_response_schemas(collected, permission.permission_responses)
            described.append(permission.permission_descriptions)

        self.response_models = {}
        for status_code, schema_type in collected.items():
            if schema_type is type(None):
                self.response_models[status_code] = None
            else:
                self.response_models[status_code] = self._create_response_model(
                    schema_type
                )

        # Descriptions that share a status follow one another, without repeats.
        by_code: dict[int, list[str]] = {}
        for descriptions in described:
            for code, found in descriptions.items():
                known = by_code.setdefault(code, [])
                known.extend(text for text in found if text not in known)
        self.response_descriptions: dict[int, str] = {
            code: "\n\n".join(found) for code, found in by_code.items()
        }

    def _set_auth(
        self,
        auth: collections.abc.Sequence[Callable[..., Any]]
        | Callable[..., Any]
        | object
        | None,
    ) -> None:
        if auth is not None and auth is not NOT_SET:
            self.auth_callbacks = (
                auth
                if isinstance(auth, collections.abc.Sequence)
                else [cast("Callable[..., Any]", auth)]
            )
        self._index_auth_callbacks()

    def _index_auth_callbacks(self) -> None:
        """Precompute each auth callback's async-ness once, off the request path.

        ``is_async_callable`` walks ``inspect`` internals and the async-ness of a
        callback never changes, so pairing each callback with its flag here keeps
        that work off the per-request authentication loop. Called from every place
        that assigns ``auth_callbacks`` (``__init__`` and bind-time inheritance via
        ``_set_auth``) so the cache can never go stale.

        Which of them say they never decline is read here too: the spec and the
        check on what they return then go by the same answer.
        """
        self.auth_challenge = auth_challenges(self.auth_callbacks)
        self.auth_callbacks_with_async: list[tuple[Callable[..., Any], bool]] = [
            (cb, is_async_callable(cb) or getattr(cb, "is_async", False))
            for cb in self.auth_callbacks
        ]
        self.auth_never_declining: list[Callable[..., Any]] = [
            cb for cb in self.auth_callbacks if not auth_can_decline(cb)
        ]

    def _set_permissions(
        self, permissions: collections.abc.Sequence[Any] | Any | None
    ) -> None:
        validate_permissions(permissions)
        if permissions is not None and permissions is not NOT_SET:
            self.permission_callbacks = (
                permissions
                if isinstance(permissions, collections.abc.Sequence)
                else [permissions]
            )

    def refuse(
        self, request: HttpRequest, path_params: dict[str, Any]
    ) -> HttpResponseBase | None:
        """Check access alone. Use guard_call to keep contexts open around a callback."""
        return self.guard_call(request, path_params, lambda: None)

    def guard_call[T](
        self, request: HttpRequest, path_params: dict[str, Any], call: Callable[[], T]
    ) -> HttpResponseBase | T:
        """Run a callback under the same checks as an endpoint."""
        try:
            outcome = self._run_checks(
                request, self.api.create_temporal_response(request), path_params
            )
            if isinstance(outcome, HttpResponseBase):
                return self._with_auth_challenge(outcome)
            with _permission_contexts(outcome) if outcome else nullcontext():
                response = call()
                if isinstance(response, HttpResponseBase):
                    _check_response(response, scoped=bool(outcome))
                return response
        except Exception as exc:
            return self._with_auth_challenge(self._escaped_exception(request, exc))

    def _with_auth_challenge(self, response: HttpResponseBase) -> HttpResponseBase:
        if (
            response.status_code == 401
            and self.auth_challenge
            and not response.has_header("WWW-Authenticate")
        ):
            response["WWW-Authenticate"] = self.auth_challenge
        return response

    def _checks(
        self, request: HttpRequest, path_params: dict[str, Any]
    ) -> Generator[_CheckCall, Any, _CheckFailure | list[Allow]]:
        """Yield each callback to the execution shell and receive its resolved result."""
        if self.csrf_exempt:
            request._hattori_csrf_exempt = True  # type: ignore

        if self.auth_callbacks:
            for callback, is_async in self.auth_callbacks_with_async:
                result = yield partial(callback, request), is_async
                verdict = self._auth_outcome(callback, result)
                if isinstance(verdict, (APIReturn, HttpResponseBase)):
                    return verdict
                if verdict:
                    request.auth = result  # type: ignore
                    break
            else:
                return _Refused()

        grants: list[Allow] = []
        for permission in self.permission_callbacks:
            check = _call_async_permission if permission.is_async else _call_permission
            call = partial(check, permission, request, path_params)
            result = yield call, permission.is_async
            outcome = _permission_outcome(permission, result)
            if isinstance(outcome, Allow):
                grants.append(outcome)
            elif outcome is not None:
                return outcome
        return grants  # noqa: B901 - the caller reads the final verdict

    def _auth_outcome(
        self, callback: Callable[..., Any], result: Any
    ) -> APIReturn | HttpResponseBase | bool:
        """An auth callback answers, accepts its principal, or declines."""
        name = getattr(callback, "__name__", type(callback).__name__)
        _reject_unrun_result(result, f"Auth {name}")
        if isinstance(result, (APIReturn, HttpResponseBase)):
            return result
        if result:
            return True
        if any(callback is never for never in self.auth_never_declining):
            # Its promise keeps the default 401 out of the spec. The result
            # itself may hold a credential, so report only its type.
            raise ConfigError(
                f"Auth {name} has can_decline=False but returned a falsy "
                f"{type(result).__name__}. Return a truthy principal or a "
                f"response, or set can_decline=True."
            )
        return False

    def _run_checks(
        self,
        request: HttpRequest,
        temporal_response: HttpResponse,
        path_params: dict[str, Any],
    ) -> HttpResponseBase | list[Allow]:
        checks = self._checks(request, path_params)
        result = None
        while True:
            try:
                call, _ = checks.send(result)
            except StopIteration as done:
                outcome = done.value
                break
            try:
                result = call()
                if inspect.isawaitable(result):
                    result = async_to_sync(await_result)(result)
            except Exception as exc:
                return self._on_exception(request, exc)
        if isinstance(outcome, list):
            return outcome
        return self._answer_check(request, outcome, temporal_response)

    def _answer_check(
        self,
        request: HttpRequest,
        failure: _CheckFailure,
        temporal_response: HttpResponse,
    ) -> HttpResponseBase:
        if isinstance(failure, _Refused):
            return self._on_exception(request, failure.exception())
        response = self._result_to_response(request, failure, temporal_response)
        _check_response(response)
        _rollback_returned_error(request, failure)
        return response

    def _escaped_exception(self, request: HttpRequest, exc: Exception) -> HttpResponse:
        """Answer an exception that got out of the checks or of ``run``.

        Handlers may already have declined it. Only offer each error once.
        """
        if self.api.left_unanswered(request, exc):
            raise exc
        return self._on_exception(request, exc)

    def _on_exception(self, request: HttpRequest, exc: Exception) -> HttpResponse:
        response = self.api.on_exception(request, exc)
        rollback_atomic_requests(request)
        return response

    def _result_to_response(
        self, request: HttpRequest, result: Any, temporal_response: HttpResponse
    ) -> HttpResponseBase:
        """
        The protocol for results:
         - if HttpResponse - returns as is
         - if APIReturn instance - code from type(result).code, body from result.value
         - otherwise - bare value, dispatched as the declared 200 schema
        """
        if isinstance(result, HttpResponseBase):
            return result

        status: int
        error = result if isinstance(result, ApiError) else None
        if isinstance(result, APIReturn):
            status = type(result).code
            # The return annotation is the contract: a status it does not
            # declare is not answered with the schema of a neighbouring one.
            if status not in self.response_models:
                raise ConfigError(
                    f"{self._label()} returned {type(result).__name__} "
                    f"({status}), which is not declared in its return "
                    f"annotation. Declared: {sorted(self.response_models)}"
                )
            result = result.value
        else:
            # Bare return value - dispatch as the declared success code (200).
            if 200 not in self.response_models:
                raise ConfigError(
                    f"{self._label()} returned a bare value but no "
                    f"200 response is declared in its return annotation. "
                    f"Got: {type(result).__name__}"
                )
            status = 200

        response_model = self.response_models[status]
        temporal_response.status_code = status

        if response_model is None:
            # Nothing is rendered. Unless the endpoint wrote a body of its own to
            # the response it was handed, there is none, and so no media type
            # to name for it either.
            if not temporal_response.content:
                del temporal_response["Content-Type"]
            return temporal_response

        ctx = {"request": request, "response_status": status}

        if error is not None:
            result = error_value_as_declared(
                error, response_model.model_fields["response"].annotation
            )

        # Whatever the endpoint returned is validated against the declared type and
        # dumped through it, so only the fields that type declares go out. An
        # instance of the declared model, or of a subclass, passes validation
        # as is; it is never dumped by its own class.
        validated_object = response_model.model_validate(
            {"response": result}, context=ctx
        )

        result = self._dump_model(validated_object, ctx)
        return self.api.create_response(
            request, result, temporal_response=temporal_response
        )

    def _dump_model(
        self, model: BaseModel, ctx: dict[str, Any], *, stream: bool = False
    ) -> Any:
        """What the declared type writes for a validated response."""
        mode = (
            "json"
            if stream
            else getattr(self.api.renderer, "serialization_mode", "python")
        )
        dumped: dict[str, Any] = dump_model(
            model,
            mode,
            # An instance passes validation as is, so a value it holds that
            # never went through validation (model_construct, or assignment
            # without validate_assignment) reaches the serializer unchecked.
            # Pydantic would only warn and write it out whole, fields the
            # declared type does not have included. Refuse it instead.
            warnings="error",
            context=ctx,
            by_alias=self.by_alias,
            exclude_unset=self.exclude_unset,
            exclude_defaults=self.exclude_defaults,
            exclude_none=self.exclude_none,
        )
        # The exclusions are for what the response holds. A response that is
        # itself None is left out with them, and is still the response.
        return dumped.get("response")

    def _create_response_model(self, response_param: Any) -> type[Schema] | None:
        if response_param is None:
            return None
        attrs = {"__annotations__": {"response": response_param}}
        model: type[Schema] = type("HattoriResponseSchema", (Schema,), attrs)
        # Responses are dumped by the declared type's pydantic serializer, which
        # never calls model_dump. Refuse an override rather than ignore it.
        overriding = _find_model_dump_override(model.__pydantic_core_schema__)
        if overriding is not None:
            raise ConfigError(
                f"{self._label()} responds with "
                f"{overriding.__name__}, which overrides model_dump. Responses "
                f"are serialized without calling model_dump, so the override "
                f"would be ignored. Use @model_serializer or Field(exclude=True) "
                f"to shape the output instead."
            )
        return model


type SchemaVisibility = Literal["public", "internal", "hidden"]


def _resolve_schema_visibility(*settings: SchemaVisibility) -> SchemaVisibility:
    """Use the most restrictive setting across an operation and its mounts."""
    for value in settings:
        if value not in ("public", "internal", "hidden"):
            raise ConfigError(
                'schema_visibility must be "public", "internal" or "hidden".'
            )
    if "hidden" in settings:
        return "hidden"
    return "internal" if "internal" in settings else "public"


class _OperationKwargs(TypedDict, total=False):
    auth: Any
    permissions: Any
    operation_id: str | None
    summary: str | None
    description: str | None
    tags: list[str] | None
    deprecated: bool | None
    by_alias: bool | None
    exclude_unset: bool | None
    exclude_defaults: bool | None
    exclude_none: bool | None
    url_name: str | None
    schema_visibility: SchemaVisibility
    openapi_extra: dict[str, Any] | None


@dataclass(frozen=True, kw_only=True)
class _OperationOptions:
    auth: Any = NOT_SET
    permissions: Any = NOT_SET
    operation_id: str | None = None
    summary: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    deprecated: bool | None = None
    by_alias: bool | None = None
    exclude_unset: bool | None = None
    exclude_defaults: bool | None = None
    exclude_none: bool | None = None
    url_name: str | None = None
    schema_visibility: SchemaVisibility = "public"
    openapi_extra: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        _resolve_schema_visibility(self.schema_visibility)


class Operation(Guard):
    def __init__(
        self,
        path: str,
        methods: list[str],
        endpoint: Callable[..., Any],
        *,
        _options: _OperationOptions = _OperationOptions(),
        **overrides: Unpack[_OperationKwargs],
    ) -> None:
        options = replace(_options, **overrides) if overrides else _options
        self.is_async = False
        self.path: str = path
        self.methods: list[str] = methods
        self.endpoint: Callable[..., Any] = endpoint
        if options.url_name is not None:
            self.url_name = options.url_name

        # Refused before the endpoint is read: reading its return type settles the
        # bodies of the errors it names.
        validate_permissions(options.permissions)

        self.signature = OperationSignature(self.path, self.endpoint)
        self.models: TModels = self.signature.models

        # Parse response schema from return type annotation
        parsed = _parse_return_annotation(endpoint)
        self.stream_format: type[StreamFormat] | None = parsed.stream_format
        self.stream_item_model: type[Schema] | None = None
        self._stream_status: int | None = parsed.stream_status

        super().__init__(
            auth=options.auth,
            permissions=options.permissions,
            csrf_exempt=getattr(endpoint, "csrf_exempt", False),
            responses=parsed.responses,
            by_alias=options.by_alias or False,
            exclude_unset=options.exclude_unset or False,
            exclude_defaults=options.exclude_defaults or False,
            exclude_none=options.exclude_none or False,
        )

        if need_to_fix_request_files(methods, self.models):
            raise ConfigError(
                f"Router '{path}' has method(s) {methods} that read a form or a "
                f"file, which Django parses for POST only. "
                f"Please add '{FIX_MIDDLEWARE_PATH}' to settings.MIDDLEWARE"
            )

        self.operation_id = options.operation_id
        self.summary = options.summary or self.endpoint.__name__.title().replace(
            "_", " "
        )
        self.description = options.description or self.signature.docstring
        self.tags = options.tags
        self.deprecated = options.deprecated
        self.schema_visibility = options.schema_visibility
        self.openapi_extra = options.openapi_extra

        if hasattr(endpoint, "_hattori_contribute_to_operation"):
            # Allow 3rd party code to contribute to the operation behavior
            callbacks: list[Callable[..., Any]] = (
                endpoint._hattori_contribute_to_operation
            )
            for callback in callbacks:
                callback(self)

    def _label(self) -> str:
        return f"Operation {self.endpoint.__name__}"

    def _build_response_models(self) -> None:
        super()._build_response_models()
        if self.stream_format:
            # The stream's own response, wherever in the annotation it stands.
            self.stream_item_model = self.response_models[self._stream_status]

    def clone(self) -> Operation:
        """
        Create a fresh copy of this operation for binding to an API.

        This method is used when mounting the same router multiple times
        to ensure each mount has independent operation instances.
        """
        # Create instance without calling __init__ to avoid expensive processing
        cloned = object.__new__(self.__class__)

        cloned.is_async = self.is_async
        cloned.path = self.path
        cloned.methods = list(self.methods)
        cloned.endpoint = self.endpoint
        cloned.api = cast("HattoriAPI", None)  # Will be set during binding
        cloned.csrf_exempt = self.csrf_exempt

        if hasattr(self, "url_name"):
            cloned.url_name = self.url_name

        cloned.auth_param = self.auth_param
        cloned.auth_callbacks = list(self.auth_callbacks)
        cloned.auth_challenge = self.auth_challenge
        cloned.auth_callbacks_with_async = list(self.auth_callbacks_with_async)
        cloned.auth_never_declining = list(self.auth_never_declining)

        cloned.permissions_param = self.permissions_param
        cloned.permission_callbacks = list(self.permission_callbacks)

        # Copy signature and models (immutable after creation, safe to share)
        cloned.signature = self.signature
        cloned.models = self.models

        cloned.stream_format = self.stream_format
        cloned.stream_item_model = self.stream_item_model
        cloned._stream_status = self._stream_status

        # Copy response models (dict copy for isolation)
        cloned.response_models = dict(self.response_models)
        # Return-annotation responses, so the clone can rebuild response_models
        # if auth/permissions are attached during binding (read-only, safe to share).
        cloned._annotated_responses = self._annotated_responses
        cloned._annotated_descriptions = self._annotated_descriptions
        cloned.response_descriptions = dict(self.response_descriptions)

        cloned.operation_id = self.operation_id
        cloned.summary = self.summary
        cloned.description = self.description
        cloned.tags = list(self.tags) if self.tags else None
        cloned.deprecated = self.deprecated
        cloned.schema_visibility = self.schema_visibility
        cloned.openapi_extra = dict(self.openapi_extra) if self.openapi_extra else None

        cloned.by_alias = self.by_alias
        cloned.exclude_unset = self.exclude_unset
        cloned.exclude_defaults = self.exclude_defaults
        cloned.exclude_none = self.exclude_none

        return cloned

    def run(self, request: HttpRequest, **kw: Any) -> HttpResponseBase:
        temporal_response = self.api.create_temporal_response(request)
        outcome = self._run_checks(request, temporal_response, kw)
        if isinstance(outcome, HttpResponseBase):
            return outcome
        try:
            with _permission_contexts(outcome) if outcome else nullcontext():
                result = self._call_endpoint(
                    request, kw, temporal_response, scoped=bool(outcome)
                )
                response = self._render_result(
                    request, result, temporal_response, self._stream_response
                )
                _check_response(response, scoped=bool(outcome))
            _rollback_returned_error(request, result)
            return response
        except Exception as e:
            self._add_wraps_hint(e)
            return self._on_exception(request, e)

    def _add_wraps_hint(self, exc: Exception) -> None:
        if isinstance(exc, TypeError) and "required positional argument" in str(exc):
            msg = "Did you fail to use functools.wraps() in a decorator?"
            msg = f"{exc.args[0]}: {msg}" if exc.args else msg
            exc.args = (msg,) + exc.args[1:]

    def _call_endpoint(
        self,
        request: HttpRequest,
        path_params: dict[str, Any],
        temporal_response: HttpResponse,
        *,
        scoped: bool,
    ) -> Any:
        # Priming under a grant and resuming outside it can restore an expired
        # ContextVar token when a generator unwinds its own nested context.
        if scoped and self.stream_format:
            raise ConfigError(_SCOPED_STREAM_ERROR)
        values = self._get_values(request, path_params, temporal_response)
        if self._stream_status is not None:
            # The endpoint can override the stream's declared status before yielding.
            temporal_response.status_code = self._stream_status
        return self.endpoint(request, **values)

    def _render_result[T](
        self,
        request: HttpRequest,
        result: Any,
        temporal_response: HttpResponse,
        stream_response: Callable[[HttpRequest, Any, HttpResponse], T],
    ) -> HttpResponseBase | T:
        if self.stream_format:
            # A stream declared as Created[JSONL[Item]] may be wrapped in Created.
            if (
                isinstance(result, APIReturn)
                and type(result).code == self._stream_status
            ):
                result = result.value
            if not isinstance(result, (APIReturn, HttpResponseBase)):
                return stream_response(request, result, temporal_response)
        return self._result_to_response(request, result, temporal_response)

    def _create_streaming_response(
        self, content: Any, temporal_response: HttpResponse
    ) -> StreamingHttpResponse:
        assert self.stream_format is not None
        response = StreamingHttpResponse(
            content,
            content_type=self.stream_format.media_type,
            status=temporal_response.status_code,
        )
        for key, value in self.stream_format.response_headers().items():
            response[key] = value
        for key, value in temporal_response.items():
            if key.lower() != "content-type":
                response[key] = value
        for cookie_name, cookie in temporal_response.cookies.items():
            response.cookies[cookie_name] = cookie
        return response

    def _stream_encoder(
        self, request: HttpRequest, temporal_response: HttpResponse
    ) -> Callable[[Any], str]:
        # Capture the status after priming, when headers are ready to be sent.
        ctx = {"request": request, "response_status": temporal_response.status_code}
        model = self.stream_item_model
        fmt = self.stream_format
        assert fmt is not None

        def encode(item: Any) -> str:
            assert model is not None
            validated = model.model_validate({"response": item}, context=ctx)
            data = self._dump_model(validated, ctx, stream=True)
            return fmt.format_chunk(_serialize_item(data))

        return encode

    def _stream_response(
        self,
        request: HttpRequest,
        generator: Any,
        temporal_response: HttpResponse,
    ) -> HttpResponseBase:
        """Prime the stream before the server commits its status, headers and cookies."""
        try:
            first_item = next(generator)
        except StopIteration as stop:
            if isinstance(stop.value, (APIReturn, HttpResponseBase)):
                # A generator that returned one before its first yield. After
                # that the headers are out, and a returned value has no way out.
                response = self._result_to_response(
                    request, stop.value, temporal_response
                )
                _rollback_returned_error(request, stop.value)
                return response
            first_item = _NO_FIRST_ITEM

        encode = self._stream_encoder(request, temporal_response)

        def content_iter() -> Generator[str]:
            if first_item is _NO_FIRST_ITEM:
                return
            yield encode(first_item)
            for item in generator:
                yield encode(item)

        return self._create_streaming_response(
            _StreamContent(content_iter(), generator), temporal_response
        )

    def _get_values(
        self, request: HttpRequest, path_params: Any, temporal_response: HttpResponse
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        error_contexts: list[ValidationErrorContext] = []
        for model in self.models:
            try:
                data = model.resolve(request, self.api, path_params)
                values.update(data)
            except pydantic.ValidationError as e:
                error_contexts.append(
                    ValidationErrorContext(pydantic_validation_error=e, model=model)
                )
        if error_contexts:
            validation_error = self.api.validation_error_from_error_contexts(
                error_contexts
            )
            raise validation_error
        if self.signature.response_arg:
            values[self.signature.response_arg] = temporal_response
        return values


class AsyncOperation(Operation):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.is_async = True

    async def run(self, request: HttpRequest, **kw: Any) -> HttpResponseBase:  # type: ignore
        temporal_response = self.api.create_temporal_response(request)
        outcome = await self._arun_checks(request, temporal_response, kw)
        if isinstance(outcome, HttpResponseBase):
            return outcome
        try:
            async with (
                _async_permission_contexts(outcome) if outcome else nullcontext()
            ):
                result = self._call_endpoint(
                    request, kw, temporal_response, scoped=bool(outcome)
                )
                # A streaming endpoint can be an async generator or a coroutine returning one.
                if not self.stream_format or inspect.isawaitable(result):
                    result = await result
                response = self._render_result(
                    request, result, temporal_response, self._async_stream_response
                )
                if not isinstance(response, HttpResponseBase):
                    response = await response
                error = _response_error(response, scoped=bool(outcome))
                if error is not None:
                    if isinstance(response, StreamingHttpResponse):
                        await _aclose_stream_resources(response)
                    raise ConfigError(error)
            _rollback_returned_error(request, result)
            return response
        except Exception as e:
            self._add_wraps_hint(e)
            return await self._aon_exception(request, e)

    async def _aon_exception(
        self, request: HttpRequest, exc: Exception
    ) -> HttpResponse:
        # Handlers are sync code that may use the ORM: never on the event loop.
        return await sync_to_async(self._on_exception)(request, exc)

    async def _async_stream_response(
        self,
        request: HttpRequest,
        generator: Any,
        temporal_response: HttpResponse,
    ) -> HttpResponseBase:
        first_item = await anext(generator, _NO_FIRST_ITEM)
        encode = self._stream_encoder(request, temporal_response)

        async def content_iter() -> Any:
            # Django has no way to close an async stream's content, so the
            # chunks close the endpoint's iterator themselves: when the stream
            # runs out or fails, or the chunks are closed for being cut short.
            try:
                if first_item is _NO_FIRST_ITEM:
                    return
                yield encode(first_item)
                async for item in generator:
                    yield encode(item)
            finally:
                aclose = getattr(generator, "aclose", None)
                if aclose is not None:
                    await aclose()

        return self._create_streaming_response(content_iter(), temporal_response)

    async def _arun_checks(
        self,
        request: HttpRequest,
        temporal_response: HttpResponse,
        path_params: dict[str, Any],
    ) -> HttpResponseBase | list[Allow]:
        checks = self._checks(request, path_params)
        result = None
        while True:
            try:
                call, is_async = checks.send(result)
            except StopIteration as done:
                outcome = done.value
                break
            try:
                if is_async:
                    result = call()
                else:
                    result = await sync_to_async(call)()
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:
                return await self._aon_exception(request, exc)
        if isinstance(outcome, list):
            return outcome
        # Both exception handlers and typed short-circuit renderers can use the ORM.
        return await sync_to_async(self._answer_check)(
            request, outcome, temporal_response
        )


class PathOperations:
    def __init__(self) -> None:
        self.operations: list[Operation] = []
        self._method_map: dict[str, Operation] = {}
        self.is_async = False  # if at least one operation is async - will become True
        self.url_name: str | None = None

    def add_operation(
        self,
        path: str,
        methods: list[str],
        endpoint: Callable[..., Any],
        **options: Unpack[_OperationKwargs],
    ) -> Operation:
        return self._add_operation(
            path, methods, endpoint, _OperationOptions(**options)
        )

    def _add_operation(
        self,
        path: str,
        methods: list[str],
        endpoint: Callable[..., Any],
        options: _OperationOptions,
    ) -> Operation:
        # Django names a request's method in capitals, whatever case it is
        # declared in here.
        methods = list(dict.fromkeys(method.upper() for method in methods))
        duplicate_methods = set(methods) & self._method_map.keys()
        if duplicate_methods:
            raise ConfigError(
                f"Duplicate method(s) {sorted(duplicate_methods)} for path '{path}'"
            )

        if options.url_name:
            self.url_name = options.url_name

        OperationClass = Operation
        if is_async_callable(endpoint) or inspect.isasyncgenfunction(endpoint):
            self.is_async = True
            OperationClass = AsyncOperation

        operation = OperationClass(path, methods, endpoint, _options=options)

        self.operations.append(operation)
        for method in methods:
            self._method_map[method] = operation
        endpoint._hattori_operation = operation  # type: ignore

        return operation

    @property
    def api(self) -> HattoriAPI:
        return self.operations[0].api

    def clone(self) -> PathOperations:
        """Give each router mount its own operations and method lookup."""
        cloned = PathOperations()
        cloned.is_async = self.is_async
        cloned.url_name = self.url_name
        cloned.operations = [op.clone() for op in self.operations]
        cloned._method_map = {
            method: op for op in cloned.operations for method in op.methods
        }
        return cloned

    def _dispatch(self, request: HttpRequest, *a: Any, **kw: Any) -> HttpResponseBase:
        response: HttpResponseBase
        operation = self._find_operation(request)
        if operation is None:
            response = self._undeclared_method(request)
        else:
            response = self._run(operation, request, *a, **kw)
        if operation is not None:
            response = operation._with_auth_challenge(response)
        return drop_stream_for_head(request, response)

    async def _dispatch_async(
        self, request: HttpRequest, *a: Any, **kw: Any
    ) -> HttpResponseBase:
        # Whatever is answered here may run a handler, so not on the event loop.
        response: HttpResponseBase
        operation = self._find_operation(request)
        if operation is None:
            response = await sync_to_async(self._undeclared_method)(request)
        elif not operation.is_async:
            response = await sync_to_async(self._run)(operation, request, *a, **kw)
        else:
            try:
                response = await cast(AsyncOperation, operation).run(request, *a, **kw)
            except Exception as exc:
                response = await sync_to_async(operation._escaped_exception)(
                    request, exc
                )
        if operation is not None:
            response = operation._with_auth_challenge(response)
        return drop_stream_for_head(request, response)

    def _run(
        self, operation: Operation, request: HttpRequest, /, *a: Any, **kw: Any
    ) -> HttpResponseBase:
        try:
            return operation.run(request, *a, **kw)
        except Exception as exc:
            return operation._escaped_exception(request, exc)

    def _find_operation(self, request: HttpRequest) -> Operation | None:
        method = request.method or ""
        operation = self._method_map.get(method)
        if operation is None and method == "HEAD":
            operation = self._implicit_head()
        return operation

    def _implicit_head(self) -> Operation | None:
        """The GET operation, where it also answers HEAD, for this path.

        Not when HEAD is declared, nor for a declared stream, whose response is
        only built by starting it.
        """
        if "HEAD" in self._method_map:
            return None
        operation = self._method_map.get("GET")
        if operation is None or operation.stream_format:
            return None
        return operation

    def _allowed_methods(self) -> list[str]:
        methods = list(self._method_map)
        if self._implicit_head():
            methods.append("HEAD")
        if "OPTIONS" not in self._method_map:
            methods.append("OPTIONS")
        return methods

    def _undeclared_method(self, request: HttpRequest) -> HttpResponse:
        """Answer a method that no operation on this path declares."""
        if request.method == "OPTIONS":
            # OPTIONS has no body, only Allow.
            response = self.api.create_temporal_response(request)
            response["Content-Length"] = "0"
        else:
            response = self.api.on_exception(
                request, HttpError(405, "Method Not Allowed")
            )
            rollback_atomic_requests(request)
        response["Allow"] = ", ".join(self._allowed_methods())
        return response
