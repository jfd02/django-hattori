import sys
from datetime import datetime
from enum import IntEnum

import pytest
from pydantic import BaseModel, Field

from hattori import HattoriAPI, P, Query, QueryEx, Schema
from hattori.testing.client import TestClient

PY_310 = sys.version_info >= (3, 10)


class Range(IntEnum):
    TWENTY = 20
    FIFTY = 50
    TWO_HUNDRED = 200


class Filter(BaseModel):
    to_datetime: datetime = Field(alias="to")
    from_datetime: datetime = Field(alias="from")
    range: Range = Range.TWENTY


class Data(Schema):
    an_int: int = Field(alias="int", default=0)
    a_float: float = Field(alias="float", default=1.5)


class FilterResult(Schema):
    to_datetime: datetime
    from_datetime: datetime
    range: int


class DataResult(Schema):
    an_int: int
    a_float: float


class MixedResult(Schema):
    query1: int
    query2: int
    filters: FilterResult
    data: DataResult


api = HattoriAPI()


@api.get("/test")
def query_params_schema(request, filters: Filter = Query(...)) -> FilterResult:
    return filters.model_dump()


@api.get("/test-mixed")
def query_params_mixed_schema(
    request,
    query1: int,
    query2: int = 5,
    filters: Filter = Query(...),
    data: Data = Query(...),
) -> MixedResult:
    return dict(
        query1=query1,
        query2=query2,
        filters=filters.model_dump(),
        data=data.model_dump(),
    )


def test_request():
    client = TestClient(api)
    response = client.get("/test?from=1&to=2&range=20&foo=1&range2=50")
    print("!", response.json())
    assert response.json() == {
        "to_datetime": "1970-01-01T00:00:02Z",
        "from_datetime": "1970-01-01T00:00:01Z",
        "range": 20,
    }

    response = client.get("/test?from=1&to=2&range=21")
    assert response.status_code == 422


def test_request_mixed():
    client = TestClient(api)
    response = client.get(
        "/test-mixed?from=1&to=2&range=20&foo=1&range2=50&query1=2&int=3&float=1.6"
    )
    print(response.json())
    assert response.json() == {
        "data": {"a_float": 1.6, "an_int": 3},
        "filters": {
            "from_datetime": "1970-01-01T00:00:01Z",
            "range": 20,
            "to_datetime": "1970-01-01T00:00:02Z",
        },
        "query1": 2,
        "query2": 5,
    }

    response = client.get(
        "/test-mixed?from=1&to=2&range=20&foo=1&range2=50&query1=2&query2=10"
    )
    print(response.json())
    assert response.json() == {
        "data": {"a_float": 1.5, "an_int": 0},
        "filters": {
            "from_datetime": "1970-01-01T00:00:01Z",
            "range": 20,
            "to_datetime": "1970-01-01T00:00:02Z",
        },
        "query1": 2,
        "query2": 10,
    }

    response = client.get("/test-mixed?from=1&to=2")
    assert response.status_code == 422


def test_request_query_params_using_basemodel():
    class Foo(BaseModel):
        start: int
        optional: int = 42

    temp_api = HattoriAPI()

    @temp_api.get("/foo")
    def view(request, foo: Foo = Query(...)) -> Foo:
        return foo.model_dump()

    client = TestClient(temp_api)
    resp = client.get("/foo?start=1")

    assert resp.status_code == 200
    assert resp.json() == {"start": 1, "optional": 42}


def test_schema():
    schema = api.get_openapi_schema()
    params = schema["paths"]["/api/test"]["get"]["parameters"]
    print(params)
    assert params == [
        {
            "in": "query",
            "name": "to",
            "schema": {"format": "date-time", "title": "To", "type": "string"},
            "required": True,
        },
        {
            "in": "query",
            "name": "from",
            "schema": {"format": "date-time", "title": "From", "type": "string"},
            "required": True,
        },
        {
            "in": "query",
            "name": "range",
            "schema": {
                "allOf": [{"$ref": "#/components/schemas/Range"}],
                "default": 20,
            },
            "required": False,
        },
    ]


def test_schema_all_of_no_ref():
    details = {
        "default": 1,
        "allOf": [
            {"$ref": "#/components/schemas/Type"},
            {"no-ref-here": "xyzzy"},
        ],
    }
    definitions = {"Type": {"title": "Best Type Ever!"}}

    from hattori.openapi.schema import resolve_allOf

    resolve_allOf(details, definitions)

    assert details == {
        "default": 1,
        "allOf": [{"title": "Best Type Ever!"}, {"no-ref-here": "xyzzy"}],
    }


@pytest.mark.skipif(not PY_310, reason="requires Python 3.10+ pipe syntax")
def test_unwrap_union_model_no_model():
    """_unwrap_union_model returns input as-is when union has no pydantic model."""
    from hattori.signature.details import _unwrap_union_model

    annotation = int | None
    assert _unwrap_union_model(annotation) is annotation
    assert _unwrap_union_model(str) is str


def test_optional_query_schema():
    """Optional[Model] in Query should not crash (issue #1634)."""

    class MyFilter(Schema):
        name: str = "default"

    temp_api = HattoriAPI()

    @temp_api.get("/opt")
    def view(request, f: MyFilter | None = Query(None)) -> MyFilter:
        if f:
            return f.model_dump()
        return {}

    client = TestClient(temp_api)

    resp = client.get("/opt?name=hello")
    assert resp.status_code == 200
    assert resp.json() == {"name": "hello"}

    resp = client.get("/opt")
    assert resp.status_code == 200


@pytest.mark.skipif(not PY_310, reason="requires Python 3.10+ pipe syntax")
def test_union_pipe_syntax_query_schema():
    """Model | None in Query should not crash (issue #1634, Python 3.10+ pipe syntax)."""

    class MyFilter(Schema):
        name: str = "default"

    temp_api = HattoriAPI()

    @temp_api.get("/pipe")
    def view(request, f: MyFilter | None = Query(None)) -> MyFilter:
        if f:
            return f.model_dump()
        return {}

    client = TestClient(temp_api)

    resp = client.get("/pipe?name=world")
    assert resp.status_code == 200
    assert resp.json() == {"name": "world"}

    resp = client.get("/pipe")
    assert resp.status_code == 200


@pytest.mark.skipif(not PY_310, reason="requires Python 3.10+ pipe syntax")
def test_nested_optional_query_schema():
    """Nested optional model fields should also work."""

    class Inner(Schema):
        value: int | None = 0
        items: list[str] = []

    class Outer(Schema):
        inner: Inner | None = None
        label: str = "x"

    temp_api = HattoriAPI()

    @temp_api.get("/nested")
    def view(request, f: Outer = Query(...)) -> Outer:
        return f.model_dump()

    client = TestClient(temp_api)

    resp = client.get("/nested?label=test")
    assert resp.status_code == 200
    assert resp.json()["label"] == "test"


def test_nested_model_field_with_default_flattens_into_params():
    """Nested model fields with a default value wrap in ``allOf`` in the
    hattori-generated schema; flatten_properties must still project their
    properties out as individual query parameters."""

    class Inner(Schema):
        x: int = 0
        y: str = "default"

    class Outer(Schema):
        inner: Inner = Inner()
        label: str = "x"

    temp_api = HattoriAPI()

    @temp_api.get("/nested-default")
    def view(request, f: Outer = Query(...)) -> None:
        return None

    schema = temp_api.get_openapi_schema()
    params = schema["paths"]["/api/nested-default"]["get"]["parameters"]
    assert {p["name"] for p in params} == {"x", "y", "label"}


def test_a_flattened_query_model_is_not_a_component():
    components = api.get_openapi_schema()["components"]["schemas"]
    assert "Filter" not in components
    assert "Data" not in components
    assert "Range" in components


def test_only_definitions_a_parameter_names_become_components():
    class Inner(Schema):
        depth: int = 0

    class Page(Schema):
        limit: int = 10
        inner: Inner = Inner()
        ranges: list[Range] = []

    temp_api = HattoriAPI()

    @temp_api.get("/pages")
    def pages(request, page: Query[Page]) -> None:
        return None

    components = temp_api.get_openapi_schema()["components"]["schemas"]
    assert "Page" not in components
    assert "Inner" not in components
    assert "Range" in components


def test_a_query_model_also_returned_keeps_its_name():
    temp_api = HattoriAPI()

    @temp_api.get("/filter")
    def read(request, filters: Query[Filter]) -> Filter:
        return filters

    schema = temp_api.get_openapi_schema()
    response = schema["paths"]["/api/filter"]["get"]["responses"][200]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Filter"
    }
    assert "Filter_2" not in schema["components"]["schemas"]


class Required(Schema):
    x: int


class AllOptional(Schema):
    a: int | None = None


def test_nullable_schema_with_nothing_sent_takes_its_default():
    temp_api = HattoriAPI()

    @temp_api.get("/required")
    def required(request, f: Required | None = Query(None)) -> dict:
        return {"f": f and f.model_dump()}

    @temp_api.get("/all-optional")
    def all_optional(request, f: AllOptional | None = Query(None)) -> dict:
        return {"f": f and f.model_dump()}

    @temp_api.get("/instance-default")
    def instance_default(
        request, f: AllOptional | None = Query(AllOptional(a=5))
    ) -> dict:
        return {"f": f and f.model_dump()}

    @temp_api.get("/other-param")
    def other_param(request, q: int = 0, f: Required | None = Query(None)) -> dict:
        return {"q": q, "f": f and f.model_dump()}

    client = TestClient(temp_api)

    assert client.get("/required").json() == {"f": None}
    assert client.get("/required?x=1").json() == {"f": {"x": 1}}
    assert client.get("/all-optional").json() == {"f": None}
    assert client.get("/all-optional?a=2").json() == {"f": {"a": 2}}
    assert client.get("/instance-default").json() == {"f": {"a": 5}}
    assert client.get("/instance-default?a=1").json() == {"f": {"a": 1}}
    assert client.get("/other-param?q=3").json() == {"q": 3, "f": None}


def test_nullable_schema_in_header_and_form_takes_its_default():
    from hattori import Form, Header

    temp_api = HattoriAPI()

    @temp_api.get("/header")
    def header(request, f: Required | None = Header(None)) -> dict:
        return {"f": f and f.model_dump()}

    @temp_api.post("/form")
    def form(request, f: Required | None = Form(None)) -> dict:
        return {"f": f and f.model_dump()}

    client = TestClient(temp_api)

    assert client.get("/header").json() == {"f": None}
    assert client.get("/header", headers={"x": "1"}).json() == {"f": {"x": 1}}
    assert client.post("/form").json() == {"f": None}
    assert client.post("/form", POST={"x": "1"}).json() == {"f": {"x": 1}}


def test_schema_that_is_not_nullable_is_still_built_from_its_defaults():
    class Inner(Schema):
        y: int | None = None

    class Outer(Schema):
        i: Inner
        z: int | None = None

    class Strict(Schema):
        s: Required

    temp_api = HattoriAPI()

    @temp_api.get("/none-default")
    def none_default(request, f: AllOptional = Query(None)) -> dict:
        return f.model_dump()

    @temp_api.get("/nested")
    def nested(request, f: Outer = Query(...)) -> dict:
        return f.model_dump()

    @temp_api.get("/strict")
    def strict(request, f: Strict = Query(...)) -> dict:
        return f.model_dump()

    client = TestClient(temp_api)

    assert client.get("/none-default").json() == {"a": None}
    assert client.get("/nested").json() == {"i": {"y": None}, "z": None}
    assert client.get("/nested?z=1").json() == {"i": {"y": None}, "z": 1}
    assert client.get("/strict").status_code == 422


def test_nullable_schema_declared_required_is_built_from_no_data():
    temp_api = HattoriAPI()

    @temp_api.get("/all-optional")
    def all_optional(request, f: AllOptional | None = Query(...)) -> dict:
        return {"f": f and f.model_dump()}

    client = TestClient(temp_api)

    assert client.get("/all-optional").json() == {"f": {"a": None}}


def test_nullable_schema_nested_in_a_schema_takes_its_default():
    class Outer(Schema):
        r: Required | None = None
        z: int = 0

    temp_api = HattoriAPI()

    @temp_api.get("/nested")
    def nested(request, f: Outer | None = Query(None)) -> dict:
        return {"f": f and f.model_dump()}

    client = TestClient(temp_api)

    assert client.get("/nested").json() == {"f": None}
    assert client.get("/nested?z=1").json() == {"f": {"r": None, "z": 1}}
    assert client.get("/nested?x=2").json() == {"f": {"r": {"x": 2}, "z": 0}}


type MaybeRequired = Required | None


def test_nullable_schema_named_by_an_alias_takes_its_default():
    temp_api = HattoriAPI()

    @temp_api.get("/alias")
    def alias(request, f: MaybeRequired = Query(None)) -> dict:
        return {"f": f and f.model_dump()}

    client = TestClient(temp_api)

    [parameter] = temp_api.get_openapi_schema()["paths"]["/api/alias"]["get"][
        "parameters"
    ]
    assert (parameter["name"], parameter["required"]) == ("x", False)
    assert client.get("/alias").json() == {"f": None}
    assert client.get("/alias?x=1").json() == {"f": {"x": 1}}


def test_nullable_schema_fields_are_not_required_in_the_spec():
    class Filters(Schema):
        x: int
        y: str | None = None

    class Outer(Schema):
        r: Required | None = None
        z: int = 0

    temp_api = HattoriAPI()

    @temp_api.get("/optional")
    def optional(
        request, f: Filters | None = Query(None), order: Range | None = None
    ) -> None:
        pass

    @temp_api.get("/required")
    def required(request, f: Filters = Query(...)) -> None:
        pass

    @temp_api.get("/declared-required")
    def declared_required(request, f: Filters | None = Query(...)) -> None:
        pass

    @temp_api.get("/nested")
    def nested(request, f: Outer = Query(...)) -> None:
        pass

    paths = temp_api.get_openapi_schema()["paths"]

    def required_params(path):
        return {p["name"]: p["required"] for p in paths[path]["get"]["parameters"]}

    assert required_params("/api/optional") == {"x": False, "y": False, "order": False}
    assert required_params("/api/required") == {"x": True, "y": False}
    assert required_params("/api/declared-required") == {"x": True, "y": False}
    assert required_params("/api/nested") == {"x": False, "z": False}


def test_nested_alias_with_record_separator_is_one_query_key():
    class Filters(Schema):
        count: int = Field(alias="item\x1ecount")

    api = HattoriAPI()

    @api.get("/counts")
    def counts(request, filters: Query[Filters]) -> int:
        return filters.count

    client = TestClient(api)
    assert client.get("/counts?item%1Ecount=2").json() == 2
    error = client.get("/counts?item%1Ecount=bad")
    assert error.status_code == 422
    assert error.json()["detail"][0]["loc"] == ["query", "item\x1ecount"]
    params = api.get_openapi_schema()["paths"]["/api/counts"]["get"]["parameters"]
    assert [p["name"] for p in params] == ["item\x1ecount"]


def test_query_subclass_keeps_its_request_source():
    class PageSize(Query):
        pass

    api = HattoriAPI()

    @api.get("/items")
    def items(request, size: int = PageSize(..., ge=1)) -> int:
        return size

    client = TestClient(api)
    assert client.get("/items?size=3").json() == 3
    assert client.get("/items?size=0").json()["detail"][0]["loc"] == ["query", "size"]
    params = api.get_openapi_schema()["paths"]["/api/items"]["get"]["parameters"]
    assert params[0]["in"] == "query"


def test_query_declarations_share_alias_and_list_handling():
    api = HattoriAPI()

    @api.get("/items")
    def items(
        request,
        ids: QueryEx[list[int], P(alias="id", explode=False)],
        counts: Query[list[int]],
        size: int = Query(10, alias="limit", gt=0),
    ) -> list[int]:
        return [*ids, *counts, size]

    client = TestClient(api)
    assert client.get("/items?id=1,2&counts=3&counts=4").json() == [1, 2, 3, 4, 10]
    assert client.get("/items?id=1&counts=2&limit=0").status_code == 422
    params = api.get_openapi_schema()["paths"]["/api/items"]["get"]["parameters"]
    assert [p["name"] for p in params] == ["id", "counts", "limit"]
    assert params[0]["explode"] is False
    assert "explode" not in params[1]
