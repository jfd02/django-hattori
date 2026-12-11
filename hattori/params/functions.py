"""Parameter factories retain the constructor signature and accept any view default type."""

from collections.abc import Callable
from functools import wraps
from inspect import Parameter, signature
from typing import Any, Concatenate

from hattori.params import models


def _factory[**Params](model: Callable[Params, models.Param]) -> Callable[Params, Any]:
    # Any lets a view use Query(...) as the default for an int, a schema, etc.
    @wraps(model, assigned=("__name__", "__qualname__"), updated=())
    def declare(*args: Params.args, **kwargs: Params.kwargs) -> Any:
        return model(*args, **kwargs)

    return declare


Path = _factory(models.Path)
Query = _factory(models.Query)
Header = _factory(models.Header)
Cookie = _factory(models.Cookie)
Body = _factory(models.Body)
Form = _factory(models.Form)
File = _factory(models.File)


def _keyword_options[**Options](
    model: Callable[Concatenate[Any, Options], models.Param],
) -> Callable[Options, dict[str, Any]]:
    # P() includes the shared defaults in its result. Query's explode option
    # has historically appeared in the dictionary only when explicitly given.
    model_signature = signature(model)
    parameters = [
        param
        for param in model_signature.parameters.values()
        if param.kind in (Parameter.KEYWORD_ONLY, Parameter.VAR_KEYWORD)
        and param.name != "explode"
    ]
    defaults = {
        param.name: param.default
        for param in parameters
        if param.kind == Parameter.KEYWORD_ONLY
    }

    def P(*args: Options.args, **kwargs: Options.kwargs) -> dict[str, Any]:
        """Arguments for BodyEx, QueryEx, etc."""
        if args:
            raise TypeError("P accepts only keyword arguments")
        return {**defaults, **kwargs}

    P.__qualname__ = "P"
    P.__signature__ = model_signature.replace(  # type: ignore[attr-defined]
        parameters=parameters, return_annotation=dict[str, Any]
    )
    return P


P = _keyword_options(models.Param)
