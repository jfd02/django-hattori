"""Parameter factories retain the constructor signature and accept any view default type."""

from collections.abc import Callable
from functools import wraps
from typing import Any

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
