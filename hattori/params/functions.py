"""Parameter constructors for callers using them as typed endpoint defaults."""

from collections.abc import Callable
from typing import Any

from hattori.params import models


def _as_default[**Params](
    constructor: Callable[Params, models.Param],
) -> Callable[Params, Any]:
    # Keep the constructor signature but allow Query(...) as a default for any T.
    return constructor


Body = _as_default(models.Body)
Cookie = _as_default(models.Cookie)
File = _as_default(models.File)
Form = _as_default(models.Form)
Header = _as_default(models.Header)
Path = _as_default(models.Path)
Query = _as_default(models.Query)
