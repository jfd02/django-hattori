"""Parameterized-generic response schemas under APIReturn.

Each domain error subclass pins its own `ErrorResponse[Literal[...]]` schema,
preserving per-code narrowing in the OpenAPI spec.
"""

from enum import Enum
from typing import Generic, Literal, TypeVar

import pytest
from pydantic import ValidationError, model_validator

from hattori import APIReturn, HattoriAPI, Schema
from hattori.testing import TestClient

C = TypeVar("C", default=str)


class ErrorResponse(Schema, Generic[C]):
    code: C
    message: str


class GetError(Enum):
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"


class SyncError(Enum):
    ACCOUNT_BELONGS_TO_ANOTHER = "account_belongs_to_another"
    LIKELY_DUPLICATE = "likely_duplicate"


class NotFound(APIReturn[ErrorResponse[Literal[GetError.NOT_FOUND]]]):
    code = 404


class Forbidden(APIReturn[ErrorResponse[Literal[GetError.FORBIDDEN]]]):
    code = 403


class CustomError(APIReturn[ErrorResponse[Literal["custom_error"]]]):
    code = 400


class AccountBelongsToAnother(
    APIReturn[ErrorResponse[Literal[SyncError.ACCOUNT_BELONGS_TO_ANOTHER]]]
):
    code = 409


class LikelyDuplicate(APIReturn[ErrorResponse[Literal[SyncError.LIKELY_DUPLICATE]]]):
    code = 409


api = HattoriAPI()


@api.get("/items/{item_id}")
def get_item(request, item_id: int) -> dict | NotFound | Forbidden:
    # The body is built as the declared parameterization: a bare ErrorResponse
    # types `code` as str, which is not the enum member the response declares.
    if item_id == 0:
        return NotFound(
            ErrorResponse[Literal[GetError.NOT_FOUND]](
                code=GetError.NOT_FOUND, message="Not found"
            )
        )
    if item_id == -1:
        return Forbidden(
            ErrorResponse[Literal[GetError.FORBIDDEN]](
                code=GetError.FORBIDDEN, message="Forbidden"
            )
        )
    return {"id": item_id}


@api.get("/string-literal")
def string_literal(request) -> dict | CustomError:
    return CustomError(ErrorResponse(code="custom_error", message="Bad"))


@api.get("/wrong-code")
def wrong_code(request) -> dict | CustomError:
    return CustomError(ErrorResponse(code="something_else", message="Bad"))


@api.post("/sync")
def sync_account(
    request,
) -> dict | AccountBelongsToAnother | LikelyDuplicate:
    return {"ok": True}


client = TestClient(api)


class TestParameterizedGenericResponses:
    def test_enum_literal_404(self):
        response = client.get("/items/0")
        assert response.status_code == 404
        assert response.json() == {"code": "not_found", "message": "Not found"}

    def test_enum_literal_403(self):
        response = client.get("/items/-1")
        assert response.status_code == 403
        assert response.json() == {"code": "forbidden", "message": "Forbidden"}

    def test_success_200(self):
        response = client.get("/items/1")
        assert response.status_code == 200
        assert response.json() == {"id": 1}

    def test_string_literal(self):
        response = client.get("/string-literal")
        assert response.status_code == 400
        assert response.json() == {"code": "custom_error", "message": "Bad"}

    def test_body_not_matching_the_parameterization_is_rejected(self):
        with pytest.raises(ValidationError):
            client.get("/wrong-code")


class TestSchemaCleanNaming:
    def test_literal_string_naming(self):
        model = ErrorResponse[Literal["not_found"]]
        assert model.__name__ == "ErrorResponse_not_found"
        assert model.__qualname__ == "ErrorResponse_not_found"

    def test_literal_enum_naming(self):
        model = ErrorResponse[Literal[GetError.NOT_FOUND]]
        assert model.__name__ == "ErrorResponse_not_found"

    def test_multiple_literal_values(self):
        model = ErrorResponse[Literal[GetError.NOT_FOUND, GetError.FORBIDDEN]]
        assert model.__name__ == "ErrorResponse_not_found_forbidden"

    def test_plain_type_keeps_default_name(self):
        model = ErrorResponse[str]
        assert "ErrorResponse" in model.__name__

    def test_openapi_schema_uses_clean_names(self):
        schema = api.get_openapi_schema()
        defs = schema.get("components", {}).get("schemas", {})
        def_names = set(defs.keys())
        assert "ErrorResponse_not_found" in def_names
        assert "ErrorResponse_forbidden" in def_names

    def test_openapi_responses_reference_clean_names(self):
        schema = api.get_openapi_schema()
        item_get = schema["paths"]["/api/items/{item_id}"]["get"]
        resp_404 = item_get["responses"][404]
        ref = resp_404["content"]["application/json"]["schema"]["$ref"]
        assert ref == "#/components/schemas/ErrorResponse_not_found"


class TestNestedModelRefsPreserved:
    """A generic with nested model fields, parameterized by a Literal, must
    rename only its own ref — nested model refs must stay intact."""

    def test_nested_ref_not_clobbered(self):
        N = TypeVar("N")

        class Nested(Schema):
            x: int

        class Wrapper(Schema, Generic[N]):
            kind: N
            nested: Nested

        schema = Wrapper[Literal["foo"]].model_json_schema()

        assert list(schema["properties"]) == ["kind", "nested"]
        assert schema["properties"]["nested"]["$ref"] == "#/$defs/Nested"
        assert "Nested" in schema["$defs"]
        assert schema["properties"]["kind"]["const"] == "foo"

    def test_plain_param_with_nested_unaffected(self):
        N = TypeVar("N")

        class Nested(Schema):
            x: int

        class Wrapper(Schema, Generic[N]):
            kind: N
            nested: Nested

        schema = Wrapper[int].model_json_schema()
        assert schema["properties"]["nested"]["$ref"] == "#/$defs/Nested"
        assert list(schema["properties"]) == ["kind", "nested"]


_N = TypeVar("_N")


class SelfRefNode(Schema, Generic[_N]):
    kind: _N
    # Defined at module scope (not inside the test) so the self-reference's
    # forward ref resolves against module globals.
    parent: "SelfRefNode[_N] | None" = None  # noqa: UP037 — self-reference needs the forward ref


def test_recursive_schema_keeps_its_name_after_rebuild():
    model = SelfRefNode[Literal["branch"]]
    model.model_rebuild(force=True)
    schema = model.model_json_schema(ref_template="#/models/{model}")
    assert schema["$ref"] == "#/models/SelfRefNode_branch"
    parent = schema["$defs"]["SelfRefNode_branch"]["properties"]["parent"]
    assert parent["anyOf"][0]["$ref"] == schema["$ref"]
    node = model.model_validate({"kind": "branch", "parent": {"kind": "branch"}})
    assert node.parent.kind == "branch"


def test_literal_name_with_a_model_validator():
    class Checked[T](Schema):
        status: T

        @model_validator(mode="after")
        def check(self):
            return self

    class Result(Schema):
        item: Checked[Literal["ready"]]

    for schema in (Result.model_json_schema(), Result.json_schema()):
        assert set(schema["$defs"]) == {"Checked_ready"}
        assert schema["properties"]["item"]["$ref"] == "#/$defs/Checked_ready"


class TestSelfReferentialRefRenamed:
    """Recursive references must point at the same named definition."""

    def test_self_reference_points_at_renamed_def(self):
        schema = SelfRefNode[Literal["leaf"]].model_json_schema()

        assert "SelfRefNode_leaf" in schema["$defs"]
        node_def = schema["$defs"]["SelfRefNode_leaf"]
        assert node_def["properties"]["kind"]["const"] == "leaf"

        parent_ref = node_def["properties"]["parent"]["anyOf"][0]["$ref"]
        assert parent_ref == "#/$defs/SelfRefNode_leaf"


class TestDuplicateStatusCodesCombined:
    """Multiple response arms with the same status code should be combined, not overwritten."""

    def test_sync_success(self):
        response = client.post("/sync")
        assert response.status_code == 200
        assert response.json() == {"ok": True}

    def test_openapi_409_has_both_variants(self):
        schema = api.get_openapi_schema()
        sync_post = schema["paths"]["/api/sync"]["post"]
        resp_409 = sync_post["responses"][409]
        content_schema = resp_409["content"]["application/json"]["schema"]
        assert "anyOf" not in content_schema
        variants = content_schema["oneOf"]
        assert len(variants) == 2
        assert content_schema["discriminator"] == {
            "propertyName": "code",
            "mapping": {
                "account_belongs_to_another": "#/components/schemas/ErrorResponse_account_belongs_to_another",
                "likely_duplicate": "#/components/schemas/ErrorResponse_likely_duplicate",
            },
        }

    def test_both_409_variants_in_components(self):
        schema = api.get_openapi_schema()
        defs = schema.get("components", {}).get("schemas", {})
        def_names = set(defs.keys())
        assert "ErrorResponse_account_belongs_to_another" in def_names
        assert "ErrorResponse_likely_duplicate" in def_names


class Envelope[S, V](Schema):
    status: S
    value: V


class TestSpecializationsSharingLiterals:
    """Two specializations that share their Literal values but differ in another
    parameter share a name, not a definition: each still validates its own."""

    def test_each_specialization_keeps_its_own_definition(self):
        type IntEnvelope = Envelope[Literal["ok"], int]
        type StrEnvelope = Envelope[Literal["ok"], str]

        api = HattoriAPI()

        @api.get("/envelope")
        def envelope(request, as_int: bool) -> IntEnvelope | StrEnvelope:
            if as_int:
                return Envelope[Literal["ok"], int](status="ok", value=1)
            return Envelope[Literal["ok"], str](status="ok", value="a")

        client = TestClient(api)

        assert client.get("/envelope?as_int=true").json() == {
            "status": "ok",
            "value": 1,
        }
        assert client.get("/envelope?as_int=false").json() == {
            "status": "ok",
            "value": "a",
        }

        schema = api.get_openapi_schema()
        response = schema["paths"]["/api/envelope"]["get"]["responses"][200]
        refs = [
            arm["$ref"].rsplit("/", 1)[-1]
            for arm in response["content"]["application/json"]["schema"]["anyOf"]
        ]
        components = schema["components"]["schemas"]
        assert [components[ref]["properties"]["value"]["type"] for ref in refs] == [
            "integer",
            "string",
        ]
