import re
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

from hattori.params import models

__all__ = [
    "Body",
    "Cookie",
    "File",
    "Form",
    "Header",
    "Path",
    "Query",
    "BodyEx",
    "CookieEx",
    "FileEx",
    "FormEx",
    "HeaderEx",
    "PathEx",
    "QueryEx",
    "P",
]


if TYPE_CHECKING:
    # An endpoint receives the value T. The Ex spelling also accepts an options
    # expression as metadata, which type checkers allow on Annotated.
    T = TypeVar("T")
    Body = Annotated[T, models.Body()]
    Cookie = Annotated[T, models.Cookie()]
    File = Annotated[T, models.File()]
    Form = Annotated[T, models.Form()]
    Header = Annotated[T, models.Header()]
    Path = Annotated[T, models.Path()]
    Query = Annotated[T, models.Query()]

    from typing import Annotated as BodyEx
    from typing import Annotated as CookieEx
    from typing import Annotated as FileEx
    from typing import Annotated as FormEx
    from typing import Annotated as HeaderEx
    from typing import Annotated as PathEx
    from typing import Annotated as QueryEx
else:
    Body = BodyEx = models.Body
    Cookie = CookieEx = models.Cookie
    File = FileEx = models.File
    Form = FormEx = models.Form
    Header = HeaderEx = models.Header
    Path = PathEx = models.Path
    Query = QueryEx = models.Query


def P(
    *,
    alias: str | None = None,
    title: str | None = None,
    description: str | None = None,
    gt: float | None = None,
    ge: float | None = None,
    lt: float | None = None,
    le: float | None = None,
    min_length: int | None = None,
    max_length: int | None = None,
    pattern: str | re.Pattern[str] | None = None,
    example: Any = None,
    examples: dict[str, Any] | None = None,
    deprecated: bool | None = None,
    include_in_schema: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    "Arguments for BodyEx, QueryEx, etc."
    return dict(
        alias=alias,
        title=title,
        description=description,
        gt=gt,
        ge=ge,
        lt=lt,
        le=le,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
        example=example,
        examples=examples,
        deprecated=deprecated,
        include_in_schema=include_in_schema,
        **extra,
    )
