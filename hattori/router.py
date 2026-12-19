import collections.abc
import re
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Unpack,
)

from django.urls import URLPattern
from django.urls import path as django_path
from django.utils.module_loading import import_string
from django.views.decorators.csrf import csrf_exempt

from hattori.constants import NOT_SET
from hattori.errors import ConfigError
from hattori.operation import (
    PathOperations,
    SchemaVisibility,
    _OperationKwargs,
    _OperationOptions,
    _resolve_schema_visibility,
)
from hattori.security.permissions import validate_permissions
from hattori.types import TCallable
from hattori.utils import normalize_path, replace_path_param_notation

if TYPE_CHECKING:
    from hattori import HattoriAPI  # pragma: no cover


__all__ = ["Router", "RouterMount", "BoundRouter"]


@dataclass
class RouterMount:
    """
    Configuration for how a Router template is mounted to an API.

    This class stores the mount-time configuration without mutating the
    original Router template, enabling router reuse across multiple APIs
    or multiple mount points within the same API.
    """

    template: Router
    prefix: str
    url_name_prefix: str | None = None
    auth: Any = NOT_SET
    permissions: Any = NOT_SET
    tags: list[str] | None = None
    inherited_decorators: list[Callable[..., Any]] = field(default_factory=list)
    # Inherited auth/permissions/tags from parent routers (for nested inheritance)
    inherited_auth: Any = NOT_SET
    inherited_permissions: Any = NOT_SET
    inherited_tags: list[str] | None = None
    schema_visibility: SchemaVisibility = "public"

    @property
    def effective_schema_visibility(self) -> SchemaVisibility:
        return _resolve_schema_visibility(
            self.template.schema_visibility, self.schema_visibility
        )

    # Effective auth/permissions priority:
    # 1. mount override (from the add_router auth/permissions params on this mount)
    # 2. template's own settings (set on the Router itself)
    # 3. inherited from parent (the parent's effective value)
    @property
    def effective_auth(self) -> Any:
        return _first_set(self.auth, self.template.auth, self.inherited_auth)

    @property
    def effective_permissions(self) -> Any:
        return _first_set(
            self.permissions, self.template.permissions, self.inherited_permissions
        )

    # Tags from the add_router call replace the inherited chain and the
    # template's own tags. Otherwise they accumulate: inherited, then own.
    @property
    def effective_tags(self) -> list[str] | None:
        if self.tags is not None:
            return self.tags
        return ((self.inherited_tags or []) + (self.template.tags or [])) or None


def _first_set(*values: Any) -> Any:
    # Falsy values (None, []) are explicit settings; only NOT_SET is skipped.
    for value in values:
        if value is not NOT_SET:
            return value
    return NOT_SET


@dataclass(frozen=True)
class _RouterRegistration:
    """A router passed to add_router(), with the options given for that mount."""

    prefix: str
    router: Router
    auth: Any = NOT_SET
    permissions: Any = NOT_SET
    tags: list[str] | None = None
    url_name_prefix: str | None = None
    schema_visibility: SchemaVisibility = "public"

    def build_mounts(
        self,
        path: str,
        inherited_decorators: list[Callable[..., Any]],
        *,
        inherited_auth: Any = NOT_SET,
        inherited_tags: list[str] | None = None,
        inherited_permissions: Any = NOT_SET,
        inherited_visibility: SchemaVisibility = "public",
    ) -> list[RouterMount]:
        visibility = _resolve_schema_visibility(
            inherited_visibility, self.schema_visibility, self.router.schema_visibility
        )
        mounts = self.router.build_routers(
            path,
            inherited_decorators,
            inherited_auth,
            inherited_tags,
            inherited_permissions,
            mount_auth=self.auth,
            mount_permissions=self.permissions,
            mount_tags=self.tags,
        )
        if visibility == "public" and not self.url_name_prefix:
            return mounts

        # Apply registration settings to the entire subtree after the builder
        # returns. A builder can reuse mounts or require custom constructor
        # arguments, so copy each mount without reconstructing it.
        registered = []
        for mount in mounts:
            bound = copy(mount)
            bound.schema_visibility = _resolve_schema_visibility(
                visibility, mount.schema_visibility
            )
            if self.url_name_prefix:
                bound.url_name_prefix = (
                    f"{self.url_name_prefix}_{mount.url_name_prefix}"
                    if mount.url_name_prefix
                    else self.url_name_prefix
                )
            registered.append(bound)
        return registered


def _register_router(
    registrations: list[_RouterRegistration],
    parent: str,
    prefix: str,
    router: Router | str,
    *,
    auth: Any,
    permissions: Any,
    tags: list[str] | None,
    url_name_prefix: str | None,
    schema_visibility: SchemaVisibility,
) -> None:
    validate_permissions(permissions)
    if isinstance(router, str):
        router = import_string(router)
        assert isinstance(router, Router)

    if url_name_prefix is None and any(r.router == router for r in registrations):
        raise ConfigError(
            f"Router is already mounted to this {parent}. When mounting the same router "
            "multiple times, you must provide unique url_name_prefix for each mount."
        )
    registrations.append(
        _RouterRegistration(
            prefix,
            router,
            auth=auth,
            permissions=permissions,
            tags=tags,
            url_name_prefix=url_name_prefix,
            schema_visibility=_resolve_schema_visibility(schema_visibility),
        )
    )


class BoundRouter:
    """
    A Router template bound to a specific API instance.

    Contains cloned operations with decorators applied. Each mount of a router
    creates a new BoundRouter instance, ensuring complete isolation between mounts.
    """

    def __init__(self, mount: RouterMount, api: HattoriAPI) -> None:
        self.mount = mount
        self.template = mount.template
        self.api = api
        self.prefix = mount.prefix
        self.url_name_prefix = mount.url_name_prefix

        self.auth = mount.effective_auth
        self.permissions = mount.effective_permissions

        self.tags = mount.effective_tags
        self.schema_visibility = mount.effective_schema_visibility

        # Clone operations and apply decorators
        self.path_operations: dict[str, PathOperations] = {}
        self._bind_operations()

    def _bind_operations(self) -> None:
        """Clone operations from template and apply effective settings."""
        effective_decorators = (
            self.mount.inherited_decorators + self.template._decorators
        )

        for path, route_ops in self.template.path_operations.items():
            cloned_ops = route_ops.clone()

            for operation in cloned_ops.operations:
                # Bind to API
                operation.api = self.api
                operation.schema_visibility = _resolve_schema_visibility(
                    self.schema_visibility, operation.schema_visibility
                )

                auth_or_perms_changed = False

                # Apply auth inheritance
                if operation.auth_param == NOT_SET:
                    if self.auth != NOT_SET:
                        operation._set_auth(self.auth)
                        auth_or_perms_changed = True
                    elif self.api.auth != NOT_SET:
                        operation._set_auth(self.api.auth)
                        auth_or_perms_changed = True

                # Apply permission inheritance (same priority as auth)
                if operation.permissions_param == NOT_SET:
                    if self.permissions != NOT_SET:
                        operation._set_permissions(self.permissions)
                        auth_or_perms_changed = True
                    elif self.api.permissions != NOT_SET:
                        operation._set_permissions(self.api.permissions)
                        auth_or_perms_changed = True

                # Inherited auth/permissions can declare typed APIReturn responses;
                # response_models was built in __init__ before they were attached,
                # so rebuild it now to fold those responses into both the spec and
                # the runtime short-circuit dispatch.
                if auth_or_perms_changed:
                    operation._build_response_models()

                # Apply tags inheritance
                if operation.tags is None and self.tags is not None:
                    operation.tags = self.tags

                # Apply decorators (fresh application - no tracking needed)
                for decorator in effective_decorators:
                    operation.endpoint = decorator(operation.endpoint)

            self.path_operations[path] = cloned_ops

    def urls_paths(self, prefix: str) -> collections.abc.Iterator[URLPattern]:
        """Generate URL patterns for this bound router."""
        return _url_patterns(
            prefix,
            self.path_operations,
            self.api,
            self.template,
            self.url_name_prefix,
        )


def _url_patterns(
    prefix: str,
    path_operations: dict[str, PathOperations],
    api: HattoriAPI | None,
    router: Router,
    url_name_prefix: str | None = None,
) -> collections.abc.Iterator[URLPattern]:
    # An operation without an explicit url_name is named by the API; without
    # an API it is left unnamed.
    prefix = replace_path_param_notation(prefix)
    for path, route_ops in path_operations.items():
        route = "/".join([i for i in (prefix, replace_path_param_notation(path)) if i])
        # to skip lot of checks we simply treat double slash as a mistake:
        route = normalize_path(route).lstrip("/")

        for operation in route_ops.operations:
            url_name = getattr(operation, "url_name", "")
            if not url_name and api is not None:
                url_name = api.get_operation_url_name(operation, router=router)
                if url_name_prefix and url_name:
                    url_name = f"{url_name_prefix}_{url_name}"

            yield django_path(route, _django_callback(route_ops), name=url_name)


def _django_callback(route: PathOperations) -> Callable[..., Any]:
    """Adapt a path's dispatcher to Django's URL and middleware conventions."""
    # Cookie auth handles CSRF inside the operation.
    callback = csrf_exempt(route._dispatch_async if route.is_async else route._dispatch)
    # Django checks the resolved callback once for all HTTP methods. Only opt
    # out of a database transaction if every endpoint on the path opted out.
    non_atomic = set.intersection(
        *(
            set(getattr(op.endpoint, "_non_atomic_requests", ()))
            for op in route.operations
        )
    )
    if non_atomic:
        callback._non_atomic_requests = non_atomic  # type: ignore
    return callback


class _HTTPMethodDecorators:
    """Operation decorators shared by HattoriAPI and Router."""

    def _api_operation_from_options(
        self, methods: list[str], path: str, options: _OperationKwargs
    ) -> Callable[[TCallable], TCallable]:
        raise NotImplementedError  # pragma: no cover

    def api_operation(
        self, methods: list[str], path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        return self._api_operation_from_options(methods, path, options)

    def get(
        self, path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        """Register a GET operation."""
        return self._api_operation_from_options(["GET"], path, options)

    def post(
        self, path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        """Register a POST operation."""
        return self._api_operation_from_options(["POST"], path, options)

    def delete(
        self, path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        """Register a DELETE operation."""
        return self._api_operation_from_options(["DELETE"], path, options)

    def patch(
        self, path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        """Register a PATCH operation."""
        return self._api_operation_from_options(["PATCH"], path, options)

    def put(
        self, path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        """Register a PUT operation."""
        return self._api_operation_from_options(["PUT"], path, options)


class Router(_HTTPMethodDecorators):
    def __init__(
        self,
        *,
        auth: Any = NOT_SET,
        permissions: Any = NOT_SET,
        tags: list[str] | None = None,
        schema_visibility: SchemaVisibility = "public",
        by_alias: bool | None = None,
        exclude_unset: bool | None = None,
        exclude_defaults: bool | None = None,
        exclude_none: bool | None = None,
    ) -> None:
        self._frozen = False
        self.auth = auth
        validate_permissions(permissions)
        self.permissions = permissions
        self.tags = tags
        self.schema_visibility = _resolve_schema_visibility(schema_visibility)
        self.by_alias = by_alias
        self.exclude_unset = exclude_unset
        self.exclude_defaults = exclude_defaults
        self.exclude_none = exclude_none

        self.path_operations: dict[str, PathOperations] = {}
        self._routers: list[_RouterRegistration] = []
        self._decorators: list[Callable[..., Any]] = []

    def _freeze(self) -> None:
        """Mark router as frozen - no more modifications allowed."""
        self._frozen = True
        for registration in self._routers:
            registration.router._freeze()

    def _check_not_frozen(self) -> None:
        """Raise error if attempting to modify a frozen router."""
        if self._frozen:
            raise ConfigError(
                "Cannot modify router after URLs have been generated. "
                "Routers become frozen when api.urls is accessed."
            )

    def _api_operation_from_options(
        self, methods: list[str], path: str, options: _OperationKwargs
    ) -> Callable[[TCallable], TCallable]:
        config = _OperationOptions(**options)
        if self.api_operation != self._default_api_operation:
            return self.api_operation(methods, path, **vars(config))
        return self._operation_decorator(methods, path, config)

    def api_operation(
        self, methods: list[str], path: str, **options: Unpack[_OperationKwargs]
    ) -> Callable[[TCallable], TCallable]:
        return self._operation_decorator(methods, path, _OperationOptions(**options))

    # Keep the built-in hooks available for comparison when a subclass or
    # instrumentation replaces either public method.
    _default_api_operation = api_operation

    def _operation_decorator(
        self, methods: list[str], path: str, options: _OperationOptions
    ) -> Callable[[TCallable], TCallable]:
        def decorator(endpoint: TCallable) -> TCallable:
            if self.add_api_operation == self._default_add_api_operation:
                self._add_api_operation(path, methods, endpoint, options)
            else:
                self.add_api_operation(path, methods, endpoint, **vars(options))
            return endpoint

        return decorator

    def add_api_operation(
        self,
        path: str,
        methods: list[str],
        endpoint: Callable[..., Any],
        **options: Unpack[_OperationKwargs],
    ) -> None:
        self._add_api_operation(path, methods, endpoint, _OperationOptions(**options))

    _default_add_api_operation = add_api_operation

    def _add_api_operation(
        self,
        path: str,
        methods: list[str],
        endpoint: Callable[..., Any],
        options: _OperationOptions,
    ) -> None:
        self._check_not_frozen()
        # Let Pydantic handle UUID conversion and validation.
        path = re.sub(r"\{uuid:(\w+)\}", r"{uuidstr:\1}", path, flags=re.IGNORECASE)
        route_ops = self.path_operations.get(path)
        if route_ops is None:
            route_ops = self.path_operations[path] = PathOperations()

        defaults = {}
        for name in ("by_alias", "exclude_unset", "exclude_defaults", "exclude_none"):
            value = getattr(self, name)
            if value is not None and getattr(options, name) is None:
                defaults[name] = value
        if defaults:
            options = replace(options, **defaults)
        route_ops._add_operation(path, methods, endpoint, options)

    def urls_paths(
        self, prefix: str, api: HattoriAPI | None = None
    ) -> collections.abc.Iterator[URLPattern]:
        """
        Generate URL patterns for this router.

        Note: This method is primarily for internal use. For mounting routers to APIs,
        use HattoriAPI.add_router() which handles proper binding via BoundRouter.

        Args:
            prefix: URL prefix for all paths
            api: Optional API instance for generating URL names (for backward compat)
        """
        # Ensure decorators are applied before generating URLs
        self._apply_decorators_to_operations()

        yield from _url_patterns(prefix, self.path_operations, api, self)

    def add_router(
        self,
        prefix: str,
        router: Router | str,
        *,
        auth: Any = NOT_SET,
        permissions: Any = NOT_SET,
        tags: list[str] | None = None,
        url_name_prefix: str | None = None,
        schema_visibility: SchemaVisibility = "public",
    ) -> None:
        self._check_not_frozen()
        _register_router(
            self._routers,
            "parent router",
            prefix,
            router,
            auth=auth,
            permissions=permissions,
            tags=tags,
            url_name_prefix=url_name_prefix,
            schema_visibility=schema_visibility,
        )

    def add_decorator(
        self,
        decorator: Callable[..., Any],
        mode: Literal["operation"] = "operation",
    ) -> None:
        """Wrap each endpoint after access checks and input validation."""
        self._check_not_frozen()
        if mode != "operation":
            raise ValueError(f"Invalid decorator mode: {mode}")
        self._decorators.append(decorator)

    def build_routers(
        self,
        prefix: str,
        inherited_decorators: list[Callable[..., Any]] | None = None,
        inherited_auth: Any = NOT_SET,
        inherited_tags: list[str] | None = None,
        inherited_permissions: Any = NOT_SET,
        *,
        mount_auth: Any = NOT_SET,
        mount_permissions: Any = NOT_SET,
        mount_tags: list[str] | None = None,
    ) -> list[RouterMount]:
        """
        Build mount configurations for this router and all child routers.

        This method does NOT mutate any router state - it returns a list of
        RouterMount objects that describe how to bind routers to an API.
        Hattori applies the registration's schema visibility and URL name
        prefix to the returned mounts, including those from custom builders.

        Args:
            prefix: The URL prefix for this router
            inherited_decorators: Decorators inherited from parent routers/API
            inherited_auth: Auth inherited from parent routers
            inherited_tags: Tags inherited from parent routers
            inherited_permissions: Permissions inherited from parent routers
            mount_auth: Auth override from the add_router() call for this mount
            mount_permissions: Permissions override from the add_router() call
                for this mount
            mount_tags: Tags override from the add_router() call for this mount

        Returns:
            List of RouterMount configurations for this router and all descendants
        """
        if inherited_decorators is None:
            inherited_decorators = []

        # Create mount configuration for this router
        mount = RouterMount(
            template=self,
            prefix=prefix,
            auth=mount_auth,
            permissions=mount_permissions,
            tags=mount_tags,
            inherited_decorators=list(inherited_decorators),
            inherited_auth=inherited_auth,
            inherited_permissions=inherited_permissions,
            inherited_tags=inherited_tags,
        )

        # Calculate values to pass to children
        child_decorators = inherited_decorators + self._decorators

        # Children inherit this router's effective auth/permissions/tags, so a
        # mount-level override reaches descendants just as it reaches this router.
        # Children then add their own tags on top of the inherited ones.
        child_auth = mount.effective_auth
        child_permissions = mount.effective_permissions
        child_tags = mount.effective_tags
        child_visibility = mount.effective_schema_visibility

        # Build mounts for child routers
        child_mounts: list[RouterMount] = []
        for registration in self._routers:
            child_path = normalize_path("/".join((prefix, registration.prefix))).lstrip(
                "/"
            )
            child_mounts.extend(
                registration.build_mounts(
                    child_path,
                    child_decorators,
                    inherited_auth=child_auth,
                    inherited_tags=child_tags,
                    inherited_permissions=child_permissions,
                    inherited_visibility=child_visibility,
                )
            )

        return [mount, *child_mounts]

    def _apply_decorators_to_operations(self) -> None:
        """Apply all stored decorators to operations in this router"""
        for route_ops in self.path_operations.values():
            for operation in route_ops.operations:
                # Track what decorators have already been applied to avoid duplicates
                applied_decorators = getattr(operation, "_applied_decorators", [])

                # Apply decorators that haven't been applied yet
                for decorator in self._decorators:
                    if decorator not in applied_decorators:
                        operation.endpoint = decorator(operation.endpoint)
                        applied_decorators.append(decorator)

                # Store what decorators have been applied
                operation._applied_decorators = applied_decorators  # type: ignore[attr-defined]
