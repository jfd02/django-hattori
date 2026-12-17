import inspect
import warnings
from collections import defaultdict
from collections.abc import Callable, Generator
from typing import Annotated, Any, NamedTuple, get_args, get_origin

import pydantic
from django.http import HttpResponse
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from hattori import UploadedFile
from hattori.compatibility.util import UNION_TYPES
from hattori.errors import ConfigError
from hattori.params.models import (
    Body,
    BodyModel,
    File,
    FileModel,
    FormModel,
    Param,
    ParamBinding,
    ParamModel,
    Path,
    Query,
    TModels,
    _MultiPartBodyModel,
    body_validator,
    is_comma_separated,
)
from hattori.returns import alias_value, is_alias
from hattori.signature.utils import get_path_param_names, get_typed_signature
from hattori.utils import is_optional_type

__all__ = [
    "ViewSignature",
    "is_pydantic_model",
    "is_collection_type",
    "detect_collection_fields",
]


class FuncParam(NamedTuple):
    name: str
    alias: str
    source: Param
    annotation: Any
    is_collection: bool


def _read_name(field: FieldInfo, name: str, by_alias: bool = True) -> str:
    """The name ``field`` is read from a request by.

    Its validation alias, where it has a plain one, else its alias, else the
    name it is declared under. A model that does not validate by alias
    (``validate_by_alias=False``) reads every field by its name.
    """
    if not by_alias:
        return name
    alias = field.validation_alias
    return alias if isinstance(alias, str) else field.alias or name


def _reads_by_alias(model: Any) -> bool:
    by_alias: bool = model.model_config.get("validate_by_alias", True)
    return by_alias


class ViewSignature:
    response_arg: str | None = None

    def __init__(self, path: str, view_func: Callable[..., Any]) -> None:
        self.view_func = view_func
        self.signature = get_typed_signature(self.view_func)
        self.path = path
        self.path_params_names = get_path_param_names(path)
        self.docstring = inspect.cleandoc(view_func.__doc__ or "")

        self.params = []
        for name, arg in self.signature.parameters.items():
            if name == "request":
                # TODO: maybe better assert that 1st param is request or check by type?
                # maybe even have attribute like `has_request`
                # so that users can ignore passing request if not needed
                continue

            if arg.kind == arg.VAR_KEYWORD:
                # Skipping **kwargs
                continue

            if arg.kind == arg.VAR_POSITIONAL:
                # Skipping *args
                continue

            if arg.annotation is HttpResponse:
                self.response_arg = name
                continue

            if (
                arg.annotation is inspect.Parameter.empty
                and isinstance(arg.default, type)
                and issubclass(arg.default, pydantic.BaseModel)
            ):
                raise ConfigError(
                    f"Looks like you are using `{name}={arg.default.__name__}` instead of `{name}: {arg.default.__name__}` (annotation)"
                )

            func_param = self._get_param_type(name, arg)
            self.params.append(func_param)

        if hasattr(view_func, "_hattori_contribute_args"):
            # _hattori_contribute_args is a special attribute
            # which allows developers to create custom function params
            # inside decorators or other functions
            for p_name, p_type, p_source in view_func._hattori_contribute_args:
                self.params.append(
                    FuncParam(
                        p_name, _read_name(p_source, p_name), p_source, p_type, False
                    )
                )

        self.models: TModels = self._create_models()

        self._validate_view_path_params()

    def _validate_view_path_params(self) -> None:
        """verify all path params are present in the path model fields"""
        if self.path_params_names:
            path_model = next(
                (m for m in self.models if m.__hattori_param_source__ == "path"), None
            )
            missing = tuple(
                sorted(
                    name
                    for name in self.path_params_names
                    if not (path_model and name in path_model._binding.flatten_map)
                )
            )
            if missing:
                warnings.warn_explicit(
                    UserWarning(
                        f"Field(s) {missing} are in the view path, but were not found in the view signature."
                    ),
                    category=None,
                    filename=inspect.getfile(self.view_func),
                    lineno=inspect.getsourcelines(self.view_func)[1],
                    source=None,
                )

    def _create_models(self) -> TModels:
        groups: dict[type[ParamModel], list[FuncParam]] = defaultdict(list)
        for param in self.params:
            groups[param.source._model].append(param)

        if BodyModel in groups and (FileModel in groups or FormModel in groups):
            groups[_MultiPartBodyModel] = groups.pop(BodyModel)

        result = []
        for base, args in groups.items():
            fields: dict[str, Any] = {
                arg.name: (arg.annotation, arg.source) for arg in args
            }
            model = pydantic.create_model(
                base.__name__.removesuffix("Model") + "Params",
                __base__=base,
                **fields,
            )
            model._binding = self._param_binding(base, args)
            if issubclass(base, BodyModel):
                model._binding.body_validator = body_validator(model)
            result.append(model)
        return result

    def _param_binding(
        self, base: type[ParamModel], args: list[FuncParam]
    ) -> ParamBinding:
        binding = ParamBinding()
        source = base.__hattori_param_source__
        if base is _MultiPartBodyModel:
            binding.multipart_parts = {
                arg.alias: multipart_part_kind(arg.annotation) for arg in args
            }
        elif source == "body":
            if len(args) == 1:
                binding.body_key = self._single_body_key(args[0])
        elif source != "file":
            self._bind_fields(binding, args)

        for name, field in _collection_fields(args, binding.flatten_map):
            binding.collection_fields.append(name)
            # Cookies always carry a single value. Headers and paths already
            # use OpenAPI's simple style, so only query/form can opt into CSV.
            if source == "cookie" or (
                source in ("query", "form") and is_comma_separated(field)
            ):
                binding.csv_fields.append(name)
        return binding

    @staticmethod
    def _single_body_key(arg: FuncParam) -> str:
        """The key a body that is one parameter is handed to pydantic under.

        The body is that parameter's value, so the key names nothing a client
        sends: it only has to be one pydantic reads the parameter by. That is
        its validation alias where it has a plain one, and its own name
        otherwise.
        """
        alias = arg.source.validation_alias
        return alias if isinstance(alias, str) else arg.name

    @staticmethod
    def _bind_fields(binding: ParamBinding, args: list[FuncParam]) -> None:
        """Map each flat request name to its path in the validation model."""
        owners: dict[str, str] = {}

        def bind(
            arg: FuncParam, annotation: Any, field: FieldInfo, path: tuple[str, ...]
        ) -> None:
            if is_pydantic_model(annotation):
                # A non-nullable model defaulted to None is built from its
                # fields' defaults instead of taking None when omitted.
                if not field.is_required() and (
                    _allows_none(annotation) or field.default is not None
                ):
                    binding.defaulted_models.append(path)
                model = _unwrap_union_model(annotation)
                by_alias = _reads_by_alias(model)
                for attr, child in model.model_fields.items():
                    name = _read_name(child, attr, by_alias)
                    bind(arg, child.annotation, child, (*path, name))
                return

            name = path[-1]
            if name in owners:
                if len(path) == 1:
                    raise ConfigError(
                        f"Duplicated name: '{name}' also in '{owners[name]}'"
                    )
                raise ConfigError(
                    f"Duplicated name: '{name}' in params: '{owners[name]}' & '{arg.name}'"
                )
            owners[name] = arg.name
            binding.flatten_map[name] = path
            binding.reverse_map[path] = (name,)

        for arg in args:
            bind(arg, arg.annotation, arg.source, (arg.alias,))

    def _get_param_type(self, name: str, arg: inspect.Parameter) -> FuncParam:
        annotation = arg.annotation
        default = arg.default

        if get_origin(annotation) is Annotated:
            # Nested Annotated flattens, so Annotated[Query[T], Field(...)]
            # puts the Param before the Field: it need not come last.
            base, *metadata = get_args(annotation)
            params = [i for i, item in enumerate(metadata) if isinstance(item, Param)]
            if params:
                prev_default = default
                default = metadata.pop(params[-1])
                annotation = Annotated[(base, *metadata)] if metadata else base
                if prev_default != self.signature.empty:
                    # The Param belongs to the annotation, which other params
                    # may be declared with too: each takes its own default.
                    default = default.with_default(prev_default)

        if annotation == self.signature.empty:
            if default == self.signature.empty:
                annotation = str
            else:
                if isinstance(default, Param):
                    annotation = type(default.default)
                else:
                    annotation = type(default)

            if annotation == PydanticUndefined.__class__:
                # TODO: ^ check why is that so
                annotation = str

        if annotation == type(None) or annotation == type(Ellipsis):  # noqa
            annotation = str

        is_collection = is_collection_type(annotation)
        # What an optional param holds when it is sent.
        named = _without_none(annotation)

        if named == UploadedFile or (
            is_collection and getattr(named, "__args__", (None,))[0] == UploadedFile
        ):
            # People often forgot to mark UploadedFile as a File, so we better assign it automatically
            if default == self.signature.empty or default is None:
                default = default == self.signature.empty and ... or default
                return FuncParam(name, name, File(default), annotation, is_collection)

        # 1) if type of the param is defined as one of the Param's subclasses - we just use that definition
        if isinstance(default, Param):
            param_source = default

        # 2) if param name is a part of the path parameter
        elif name in self.path_params_names:
            assert default == self.signature.empty, (
                f"'{name}' is a path param, default not allowed"
            )
            param_source = Path(...)

        # 3) if param is a collection, or annotation is part of pydantic model:
        elif is_collection or is_pydantic_model(annotation):
            if default == self.signature.empty:
                param_source = Body(...)
            else:
                param_source = Body(default)

        # 4) the last case is query param
        else:
            if default == self.signature.empty:
                param_source = Query(...)
            else:
                param_source = Query(default)

        # If default is None but annotation is not Optional,
        # wrap it in Optional to allow None values in Pydantic v2
        if default is None and not is_optional_type(annotation):
            annotation = annotation | None

        return FuncParam(
            name,
            _read_name(param_source, name),
            param_source,
            annotation,
            is_collection,
        )


def _unalias(annotation: Any) -> Any:
    """What ``annotation`` names, through any ``type`` aliases it is written as."""
    while is_alias(annotation):
        annotation = alias_value(annotation)
    return annotation


def _without_none(annotation: Any) -> Any:
    """What ``annotation`` names, without the None of a ``T | None``."""
    annotation = _unalias(annotation)
    if get_origin(annotation) in UNION_TYPES:
        arms = [arm for arm in get_args(annotation) if arm is not type(None)]
        if len(arms) == 1:
            return _unalias(arms[0])
    return annotation


def _allows_none(annotation: Any) -> bool:
    annotation = _unalias(annotation)
    return get_origin(annotation) in UNION_TYPES and type(None) in get_args(annotation)


def _unwrap_union_model(annotation: Any) -> Any:
    """If annotation is a Union containing a pydantic model, return that model class."""
    annotation = _unalias(annotation)
    if get_origin(annotation) in UNION_TYPES:
        for arg in get_args(annotation):
            if arg is not type(None) and is_pydantic_model(arg):
                return _unwrap_union_model(arg)
    return annotation


def is_pydantic_model(cls: Any) -> bool:
    cls = _unalias(cls)
    try:
        origin = get_origin(cls)

        # Handle Annotated types - extract the actual type
        if origin is Annotated:
            args = get_args(cls)
            return is_pydantic_model(args[0])

        # Handle Union types
        if origin in UNION_TYPES:
            return any(is_pydantic_model(arg) for arg in get_args(cls))
        return issubclass(cls, pydantic.BaseModel)
    except TypeError:  # pragma: no cover
        return False


def is_collection_type(annotation: Any) -> bool:
    annotation = _unalias(annotation)
    while get_origin(annotation) is Annotated:
        # Constraints such as Field(min_length=1) leave a list a list.
        annotation = _unalias(get_args(annotation)[0])
    origin = get_origin(annotation)

    if origin in UNION_TYPES:
        for arg in get_args(annotation):
            if is_collection_type(arg):
                return True
        return False

    collection_types = (list, set, tuple)
    if origin is None:
        return (
            isinstance(annotation, collection_types)
            if not isinstance(annotation, type)
            else issubclass(annotation, collection_types)
        )
    else:
        return origin in collection_types  # TODO: I guess we should handle only list


_JSON_PRIMITIVE_TYPES = {"string", "integer", "number", "boolean", "null"}


def multipart_part_kind(annotation: Any) -> str:
    """How a Body param sent beside File/Form params is read from its part.

    The spec documents it as a property of the multipart body, so it is read
    the way OpenAPI's default multipart encoding reads that property: anything
    that is not a primitive (schemas, lists, dicts, TypedDict, Any, ...) is
    JSON ("json"), and a primitive is plain text. A primitive that can be a
    string (str, date, Enum, UUID, Decimal, int | str, ...) is that text as it
    is ("text"); one that cannot (int, bool, Literal[1, 2], StrictInt, ...) is
    the number, boolean or null its text spells ("scalar"), since its
    validator would not take that from a string.
    """
    try:
        schema = pydantic.TypeAdapter(annotation).json_schema()
    except Exception:  # no JSON schema to go by: read it as JSON
        return "json"
    types = _primitive_types(schema, schema.get("$defs", {}))
    if types is None:
        return "json"
    return "text" if "string" in types else "scalar"


def _primitive_types(schema: dict[str, Any], defs: dict[str, Any]) -> set[str] | None:
    """The JSON types a primitive schema takes, or None if it is not one."""
    if "$ref" in schema:
        return _primitive_types(defs[schema["$ref"].rsplit("/", 1)[-1]], defs)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            types: set[str] = set()
            for sub in schema[key]:
                sub_types = _primitive_types(sub, defs)
                if sub_types is None:
                    return None
                types |= sub_types
            return types
    if "type" not in schema:
        # An untyped Literal[1, "a"] is primitive, {} (Any) is not. Its string
        # members are fixed values, so its text is read as a scalar first.
        return set() if "enum" in schema or "const" in schema else None
    declared = schema["type"]
    types = set(declared if isinstance(declared, list) else [declared])
    return types if types <= _JSON_PRIMITIVE_TYPES else None


def detect_collection_fields(
    args: list[FuncParam], flatten_map: dict[str, tuple[str, ...]]
) -> list[str]:
    """Names whose values should be read as lists from a Django QueryDict."""
    return [name for name, _ in _collection_fields(args, flatten_map)]


def _collection_fields(
    args: list[FuncParam], flatten_map: dict[str, tuple[str, ...]]
) -> Generator[tuple[str, FieldInfo]]:
    for arg in args:
        if arg.is_collection:
            yield arg.alias or arg.name, arg.source
    for name, field in _flattened_fields(args, flatten_map):
        if is_collection_type(field.annotation):
            yield name, field


def _flattened_fields(
    args: list[FuncParam], flatten_map: dict[str, tuple[str, ...]]
) -> Generator[tuple[str, FieldInfo]]:
    """The schema fields a flatten map reaches, by the parameter name each takes."""
    args_d = {arg.alias: arg for arg in args}
    for path in (p for p in flatten_map.values() if len(p) > 1):
        annotation_or_field: Any = args_d[path[0]].annotation
        for attr in path[1:]:
            if hasattr(annotation_or_field, "annotation"):
                annotation_or_field = annotation_or_field.annotation
            annotation_or_field = _unwrap_union_model(annotation_or_field)
            by_alias = _reads_by_alias(annotation_or_field)
            annotation_or_field = next(
                field
                for name, field in annotation_or_field.model_fields.items()
                if _read_name(field, name, by_alias) == attr
            )

        yield path[-1], annotation_or_field
